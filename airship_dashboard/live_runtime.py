"""Application-owned live resources and bounded WebSocket fan-out.

Import/construction opens nothing. Only start(), called by FastAPI's lifespan,
starts the passive receiver and session tasks. All state belongs to that event
loop. No network writes to the receiver or aircraft exist in this module.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
import logging
import math
from typing import Any

from fastapi import WebSocket
from fastapi.encoders import jsonable_encoder

from .config import Settings
from .live_session import LiveDashboardSession, LiveSnapshot, TrajectorySample
from .mavlink_receiver import MavlinkUdpReceiver, error_summary
from .models import TelemetryFrame
from .thresholds import IncidentRecord, load_rules


logger = logging.getLogger(__name__)


def incident_payload(record: IncidentRecord) -> dict[str, Any]:
    """Preserve the existing flat Incident fields, adding live metadata."""
    metadata = jsonable_encoder(record)
    return {**metadata.pop("incident"), **metadata}


def live_status(view: LiveSnapshot) -> dict[str, Any]:
    return {
        "session_id": view.session_id, "state": view.state,
        "heartbeat_age_s": view.heartbeat_age_s, "error": view.error, "closed": view.closed,
        "validity": jsonable_encoder(view.validity), "counters": asdict(view.counters),
        "incident_counters": asdict(view.incident_counters),
        "incidents": [incident_payload(record) for record in view.incidents],
        "metrics": asdict(view.metrics), "warnings": jsonable_encoder(view.warnings),
    }


@dataclass(slots=True)
class _Client:
    queue: asyncio.Queue[dict[str, Any]]
    sender: asyncio.Task[None] | None = None


class LiveConnectionManager:
    """Drop oldest pending updates per client; sends never run in acquisition.

    Each client has at most queue_limit pending envelopes and one in-flight
    send. A stalled send times out and disconnects that client. Only its sender
    writes to the WebSocket, including pong replies, avoiding concurrent sends.
    """

    def __init__(self, *, queue_limit: int = 2, send_timeout_s: float = 1.0):
        if (isinstance(queue_limit, bool) or not isinstance(queue_limit, int)
                or not 1 <= queue_limit <= 128 or not math.isfinite(send_timeout_s)
                or send_timeout_s <= 0):
            raise ValueError("Invalid WebSocket queue/send limits")
        self._queue_limit = queue_limit
        self._send_timeout = send_timeout_s
        self._clients: dict[WebSocket, _Client] = {}
        self._closing = False
        self.dropped_updates = 0
        self.send_timeouts = 0

    @property
    def connections(self) -> set[WebSocket]:
        return set(self._clients)

    async def connect(self, websocket: WebSocket) -> None:
        if self._closing:
            await websocket.close(code=1013)
            return
        await websocket.accept()
        # Shutdown can run while the ASGI accept is pending.
        if self._closing:
            await websocket.close(code=1001)
            return
        client = _Client(asyncio.Queue(maxsize=self._queue_limit))
        self._clients[websocket] = client
        client.sender = asyncio.create_task(self._send(websocket, client), name="airship-live-ws")

    def offer(self, websocket: WebSocket, payload: dict[str, Any]) -> None:
        client = self._clients.get(websocket)
        if client is None:
            return
        if client.queue.full():
            client.queue.get_nowait()
            client.queue.task_done()
            self.dropped_updates += 1
        client.queue.put_nowait(payload)

    def broadcast(self, payload: dict[str, Any]) -> None:
        # No await, socket operation or per-client acquisition task here.
        for websocket in tuple(self._clients):
            self.offer(websocket, payload)

    async def _send(self, websocket: WebSocket, client: _Client) -> None:
        try:
            while True:
                payload = await client.queue.get()
                try:
                    await asyncio.wait_for(websocket.send_json(payload), self._send_timeout)
                finally:
                    client.queue.task_done()
        except TimeoutError:
            self.send_timeouts += 1
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # A broken client must not terminate the telemetry publisher.
        finally:
            await self._close_socket(websocket)
            self._clients.pop(websocket, None)

    async def _close_socket(self, websocket: WebSocket) -> None:
        try:
            await asyncio.wait_for(websocket.close(code=1001 if self._closing else 1013),
                                   self._send_timeout)
        except Exception:
            pass

    async def disconnect(self, websocket: WebSocket) -> None:
        client = self._clients.pop(websocket, None)
        if client is not None and client.sender is not None:
            client.sender.cancel()
            await asyncio.gather(client.sender, return_exceptions=True)

    async def close(self) -> None:
        self._closing = True
        clients = tuple(self._clients.items())
        self._clients.clear()
        tasks = [client.sender for _, client in clients if client.sender is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A sender canceled before its first scheduling never enters its finally.
        await asyncio.gather(*(self._close_socket(websocket) for websocket, _ in clients))


@dataclass(frozen=True, slots=True)
class RetainedLiveSnapshot:
    """Detached, single-event-loop capture, ready for future export consumers.

    Capture contains no awaits, so status, history, trajectory and receiver
    counters cannot straddle an ingest, publication, acknowledgment or reboot.
    No exporter or export endpoint consumes this type in this phase.
    """

    view: LiveSnapshot
    frames: tuple[TelemetryFrame, ...]
    trajectory: tuple[TrajectorySample, ...]
    receiver: dict[str, Any]
    service_running: bool


class LiveRuntime:
    def __init__(self, settings: Settings, manager: LiveConnectionManager, *,
                 receiver_factory: Callable[..., MavlinkUdpReceiver] = MavlinkUdpReceiver,
                 session_factory: Callable[..., LiveDashboardSession] = LiveDashboardSession):
        self.settings = replace(settings)
        self.manager = manager
        self._receiver_factory = receiver_factory
        self._session_factory = session_factory
        self.rules: list[dict[str, Any]] = []
        self.session: LiveDashboardSession | None = None
        self.receiver: MavlinkUdpReceiver | None = None
        self.consumer: asyncio.Task[None] | None = None
        self.publisher: asyncio.Task[None] | None = None
        self.running = False
        self._stopping = False
        self._started = False

    async def start(self) -> None:
        if self._started:
            raise RuntimeError("LiveRuntime instances are single-use")
        self._started = True
        self.rules = load_rules(self.settings.thresholds_path)
        self.session = self._session_factory(self.settings, rules=self.rules)
        self.running = True
        try:
            self.receiver = self._receiver_factory(self.settings)
            await self.receiver.start()
        except Exception as exc:
            # Keep HTTP/status publication available to diagnose missing extras,
            # bind errors, etc. Never fall back to synthetic/playback telemetry.
            self.session.fail(exc)
            if self.receiver is not None:
                await self.receiver.close()
        else:
            self.consumer = asyncio.create_task(self._consume(), name="airship-live-consumer")
        self.publisher = asyncio.create_task(self._publish(), name="airship-live-publisher")

    async def _consume(self) -> None:
        assert self.session is not None and self.receiver is not None
        try:
            await self.session.consume(self.receiver)
            if not self._stopping and self.session.snapshot().error is None:
                self.session.fail("MAVLink receiver stopped unexpectedly")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.session.fail(exc)
        finally:
            if not self._stopping:
                await self.receiver.close()

    def receiver_status(self) -> dict[str, Any]:
        receiver = self.receiver
        return {
            "running": receiver.running if receiver is not None else False,
            "error": error_summary(receiver.error) if receiver is not None and receiver.error is not None else None,
            "address": self.settings.mavlink_udp_address, "port": self.settings.mavlink_udp_port,
            "local_address": receiver.local_address if receiver is not None else None,
            "queued_messages": receiver.queued_messages if receiver is not None else 0,
            "counters": asdict(receiver.stats) if receiver is not None else {},
        }

    def envelope(self, view: LiveSnapshot) -> dict[str, Any]:
        assert self.session is not None
        route_count, last_point = self.session.trajectory_tail()
        return {
            "type": "telemetry",
            "frame": view.frame.model_dump(mode="json") if view.frame is not None else None,
            "playback": None,
            "live": {**live_status(view), "receiver": self.receiver_status(),
                "route": {"retained_count": route_count, "limit": self.settings.mavlink_route_limit,
                    "latest": ({**last_point.point.model_dump(mode="json"), "segment": last_point.segment}
                               if last_point is not None else None)}},
        }

    async def _publish(self) -> None:
        assert self.session is not None
        try:
            async for view in self.session.publications():
                self.manager.broadcast(self.envelope(view))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Live publication failed")
            self.session.fail(f"Live publication failed: {error_summary(exc)}")
            # Acquisition is no longer useful without a working publisher.
            if self.consumer is not None:
                self.consumer.cancel()
                await asyncio.gather(self.consumer, return_exceptions=True)
            if self.receiver is not None:
                await self.receiver.close()

    def capture(self) -> RetainedLiveSnapshot:
        if self.session is None:
            raise RuntimeError("Live runtime has not started")
        return RetainedLiveSnapshot(self.session.snapshot(), self.session.history(),
            self.session.trajectory(), self.receiver_status(), self.running)

    async def close(self) -> None:
        self._stopping = True
        self.running = False
        if self.session is not None:
            self.session.close()
        tasks = [task for task in (self.consumer, self.publisher) if task is not None]
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            try:
                if self.receiver is not None:
                    await self.receiver.close()
            finally:
                await self.manager.close()


def retained_interval(snapshot: RetainedLiveSnapshot) -> dict[str, Any]:
    first = snapshot.frames[0] if snapshot.frames else None
    last = snapshot.frames[-1] if snapshot.frames else None
    return {
        "frame_count": len(snapshot.frames),
        "start_elapsed_s": first.elapsed_s if first is not None else None,
        "end_elapsed_s": last.elapsed_s if last is not None else None,
        "start_utc": first.timestamp_utc if first is not None else None,
        "end_utc": last.timestamp_utc if last is not None else None,
        "first_sequence": first.sequence if first is not None else None,
        "last_sequence": last.sequence if last is not None else None,
    }

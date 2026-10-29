"""FastAPI lifecycle/HTTP/WebSocket tests using ASGI directly (no httpx/SITL)."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from airship_dashboard.config import Settings
from airship_dashboard.live_runtime import LiveConnectionManager
from airship_dashboard.live_session import LiveDashboardSession
from airship_dashboard.main import create_app
from airship_dashboard.mavlink_receiver import ReceiverClosed, ReceiverError, ReceiverStats
from airship_dashboard.models import MetadataSummary, TelemetryFrame
from test_live_session import Clock, UTC, envelope


class DrivenClock(Clock):
    def __init__(self):
        super().__init__()
        self.sleepers = set()

    async def sleep(self, delay):
        future = asyncio.get_running_loop().create_future()
        self.sleepers.add(future)
        try:
            await future
        finally:
            self.sleepers.discard(future)

    def advance(self, seconds):
        super().advance(seconds)
        for future in tuple(self.sleepers):
            if not future.done():
                future.set_result(None)


async def until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0)
    await asyncio.wait_for(poll(), 2)


class Receiver:
    """Decoded-envelope source only; no writer/control API or actual socket."""

    def __init__(self, settings, *, error=None):
        self.running = False
        self.error = error
        self.stats = ReceiverStats()
        self.local_address = (settings.mavlink_udp_address, settings.mavlink_udp_port)
        self.queue = asyncio.Queue()
        self.started = self.closed = 0

    @property
    def queued_messages(self):
        return self.queue.qsize()

    async def start(self):
        self.started += 1
        if self.error is not None:
            raise self.error
        self.running = True

    async def receive(self):
        value = await self.queue.get()
        if isinstance(value, Exception):
            self.running = False
            if not isinstance(value, ReceiverClosed):
                self.error = value
            raise value
        self.stats.messages_delivered += 1
        return value

    async def close(self):
        self.closed += 1
        self.running = False


def application(*, error=None, **config):
    clock = DrivenClock()
    receivers = []

    def receiver_factory(settings):
        result = Receiver(settings, error=error)
        receivers.append(result)
        return result

    def session_factory(settings, **kwargs):
        result = LiveDashboardSession(settings, clock=clock, utc_clock=lambda: UTC,
                                      session_id=f"API-{len(receivers)}", **kwargs)
        publications = result.publications
        result.publications = lambda: publications(sleep=clock.sleep)
        return result

    app = create_app(Settings(source="mavlink", **config), receiver_factory=receiver_factory,
                     session_factory=session_factory)
    return app, clock, receivers


async def request(app, path, *, method="GET", body=None):
    path, _, query = path.partition("?")
    content = json.dumps(body).encode() if body is not None else b""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "scheme": "http", "method": method, "path": path, "raw_path": path.encode(),
             "query_string": query.encode(), "root_path": "", "server": ("test", 8000),
             "client": ("127.0.0.1", 1234), "headers": [(b"content-type", b"application/json")]}
    sent = []
    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": content, "more_body": False})
    async def send(event):
        sent.append(event)
    await app(scope, incoming.get, send)
    start = next(event for event in sent if event["type"] == "http.response.start")
    content = b"".join(event.get("body", b"") for event in sent if event["type"] == "http.response.body")
    try:
        value = json.loads(content)
    except (ValueError, UnicodeDecodeError):
        value = content.decode()
    return start["status"], value


class Socket:
    def __init__(self, app, *, block_sends=False):
        self.app = app
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.send_started = asyncio.Event()
        self.release_send = asyncio.Event()
        if not block_sends:
            self.release_send.set()
        self.task = None

    async def send(self, event):
        if event["type"] == "websocket.send":
            self.send_started.set()
            await self.release_send.wait()
        self.outgoing.put_nowait(event)
        if event["type"] == "websocket.close":
            self.incoming.put_nowait({"type": "websocket.disconnect", "code": event["code"]})

    async def open(self):
        scope = {"type": "websocket", "asgi": {"version": "3.0"}, "scheme": "ws",
                 "path": "/ws/telemetry", "raw_path": b"/ws/telemetry", "query_string": b"",
                 "root_path": "", "headers": [], "subprotocols": [],
                 "server": ("test", 8000), "client": ("127.0.0.1", 1234)}
        self.incoming.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.create_task(self.app(scope, self.incoming.get, self.send))
        return await asyncio.wait_for(self.outgoing.get(), 2)

    async def receive(self):
        event = await asyncio.wait_for(self.outgoing.get(), 2)
        assert event["type"] == "websocket.send", event
        return json.loads(event["text"])

    async def close(self):
        if self.task is not None:
            self.incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(self.task, 2)


@asynccontextmanager
async def socket(app, **kwargs):
    client = Socket(app, **kwargs)
    try:
        assert (await client.open())["type"] == "websocket.accept"
        yield client
    finally:
        await client.close()


async def push(app, clock, kind, **fields):
    runtime = app.state.runtime
    count = runtime.session.counters.messages_received
    runtime.receiver.queue.put_nowait(envelope(clock, kind, **fields))
    await until(lambda: runtime.session.counters.messages_received > count)


async def tick(app, clock, seconds=0.25):
    await until(lambda: bool(clock.sleepers))
    count = app.state.runtime.session.counters.publications
    clock.advance(seconds)
    await until(lambda: app.state.runtime.session.counters.publications > count)


def test_live_api_waiting_capabilities_and_inert_construction():
    async def scenario():
        app, clock, receivers = application(mavlink_udp_port=15555, port=8088)
        assert not receivers and app.state.runtime is None
        assert (await request(app, "/api/health"))[0] == 503
        async with app.router.lifespan_context(app):
            assert receivers[0].started == 1
            status, health = await request(app, "/api/health")
            assert status == 200 and health["status"] == "ok"
            assert health["source"] == "mavlink" and health["mavlink"]["state"] == "waiting"
            assert health["receiver"]["port"] == 15555 and health["receiver"]["running"]
            assert (await request(app, "/api/latest"))[0] == 404
            assert (await request(app, "/api/history"))[1] == []
            assert (await request(app, "/api/route"))[1] == []
            assert (await request(app, "/api/topics"))[1] == []
            config = (await request(app, "/api/config"))[1]
            assert config["capabilities"]["live"] and not config["capabilities"]["playback"]
            assert not config["capabilities"]["json_export"]
            assert config["mavlink"]["udp_port"] != app.state.settings.port
            summary = (await request(app, "/api/session"))[1]
            assert summary["sample_count"] == 0 and summary["retained"]["start_utc"] is None
            assert summary["metrics"]["scope"] == "retained_window"
            assert (await request(app, "/api/playback"))[0] == 409
            for action in ("play", "pause", "reset", "seek", "speed", "loop"):
                assert (await request(app, "/api/playback", method="POST",
                                      body={"action": action, "value": 1}))[0] == 409
            for path in ("/api/export/csv", "/api/export/json", "/api/report/pdf"):
                assert (await request(app, path))[0] == 409
            assert (await request(app, "/api/schema"))[0] == 200
        assert not receivers[0].running and receivers[0].closed >= 1
    asyncio.run(scenario())


def test_websocket_route_metadata_is_retained_segmented_bounded_and_detached():
    async def scenario():
        app, clock, _ = application(mavlink_route_limit=2)
        async with app.router.lifespan_context(app):
            runtime = app.state.runtime
            metadata = runtime.envelope(runtime.session.snapshot())["live"]["route"]
            assert metadata == {"retained_count": 0, "limit": 2, "latest": None}
            await push(app, clock, "HEARTBEAT")
            for index in range(3):
                await push(app, clock, "GLOBAL_POSITION_INT", lat=index * 10000000)
                await tick(app, clock)
            metadata = runtime.envelope(runtime.session.snapshot())["live"]["route"]
            assert metadata["retained_count"] == metadata["limit"] == 2
            assert metadata["latest"]["latitude"] == 2
            assert metadata["latest"]["segment"] == runtime.session.trajectory()[-1].segment
            elapsed = metadata["latest"]["elapsed_s"]
            metadata["latest"]["latitude"] = 999
            await tick(app, clock)
            unchanged = runtime.envelope(runtime.session.snapshot())["live"]["route"]
            assert unchanged["latest"]["latitude"] == 2 and unchanged["latest"]["elapsed_s"] == elapsed
            runtime.session.close()
            assert runtime.session.trajectory_tail()[0] == 2
    asyncio.run(scenario())


def test_retained_api_snapshot_incidents_and_acknowledgments():
    async def scenario():
        app, clock, _ = application(mavlink_history_limit=2, mavlink_route_limit=2)
        async with app.router.lifespan_context(app):
            await until(lambda: bool(clock.sleepers))
            await push(app, clock, "HEARTBEAT")
            for index in range(4):
                await push(app, clock, "GLOBAL_POSITION_INT", lat=index * 10000000,
                           lon=index * 10000000, alt=index * 1000)
                await push(app, clock, "SYS_STATUS", voltage_battery=21000)
                await tick(app, clock)
            history = (await request(app, "/api/history"))[1]
            assert len(history) == 2 and history[0]["navigation"]["latitude"] == 2
            assert (await request(app, "/api/latest"))[1] == history[-1]
            assert len((await request(app, "/api/history?limit=1"))[1]) == 1
            route = (await request(app, "/api/route"))[1]
            assert [point["latitude"] for point in route] == [2, 3]
            summary = (await request(app, "/api/session"))[1]
            assert summary["retained"]["first_sequence"] == history[0]["sequence"]
            assert summary["retained"]["frame_count"] == summary["metrics"]["frame_count"] == 2
            assert summary["counters"]["frames_published"] == 4
            incidents = (await request(app, "/api/incidents"))[1]
            incident = next(item for item in incidents if item["rule_id"] == "battery_voltage_low")
            status, ack = await request(app, f"/api/incidents/{incident['id']}/acknowledge", method="POST")
            assert status == 200 and ack["acknowledged"]
            await push(app, clock, "SYS_STATUS", voltage_battery=24000)
            recovered = next(item for item in (await request(app, "/api/incidents"))[1]
                             if item["id"] == incident["id"])
            assert recovered["end_reason"] == "recovered" and recovered["acknowledged"]
            assert (await request(app, "/api/incidents/missing/acknowledge", method="POST"))[0] == 404
            captured = app.state.runtime.capture()
            captured.frames[-1].navigation.latitude = 999
            captured.view.incidents[0].incident.acknowledged = False
            await tick(app, clock)
            assert captured.view.counters.frames_published == 4
            assert len(captured.frames) == captured.view.metrics.frame_count == 2
            assert app.state.runtime.capture().frames[-1].navigation.latitude == 3
            assert (await request(app, "/api/history?limit=0"))[0] == 422
    asyncio.run(scenario())


def test_websocket_waiting_canonical_frames_loss_and_reconnection():
    async def scenario():
        app, clock, _ = application(mavlink_heartbeat_timeout_s=0.5)
        async with app.router.lifespan_context(app):
            async with socket(app) as client:
                waiting = await client.receive()
                assert waiting["type"] == "telemetry" and waiting["frame"] is None
                assert waiting["playback"] is None and waiting["live"]["state"] == "waiting"
                client.incoming.put_nowait({"type": "websocket.receive", "text": '{"type":"ping"}'})
                assert await client.receive() == {"type": "pong"}
                for kind in ("HEARTBEAT", "ATTITUDE", "GPS_RAW_INT", "GLOBAL_POSITION_INT", "SYS_STATUS"):
                    await push(app, clock, kind, **({"voltage_battery": 24000} if kind == "SYS_STATUS" else {}))
                await tick(app, clock)
                connected = await client.receive()
                assert connected["live"]["state"] == "connected" and connected["playback"] is None
                canonical = TelemetryFrame.model_validate(connected["frame"])
                assert canonical.source == "mavlink" and canonical.navigation.latitude == 0
                await tick(app, clock)
                disconnected = await client.receive()
                assert disconnected["live"]["state"] == "disconnected"
                assert disconnected["frame"]["navigation"]["latitude"] is None
                health = (await request(app, "/api/health"))[1]
                assert health["status"] == "degraded" and health["receiver"]["running"]
                await push(app, clock, "HEARTBEAT")
                await tick(app, clock)
                reconnected = await client.receive()
                assert reconnected["live"]["state"] == "degraded"
                assert reconnected["live"]["counters"]["reconnections"] == 1
                assert reconnected["frame"]["navigation"]["latitude"] is None
                # Incoming messages never dispatch to an aircraft-control API.
                client.incoming.put_nowait({"type": "websocket.receive", "text": '{"type":"arm"}'})
                await tick(app, clock)
                assert (await client.receive())["type"] == "telemetry"
    asyncio.run(scenario())


@pytest.mark.parametrize("error", ["optional pymavlink missing", "UDP port occupied"])
def test_startup_errors_remain_visible_without_fallback(error):
    async def scenario():
        app, clock, receivers = application(error=ReceiverError(error))
        async with app.router.lifespan_context(app):
            health = (await request(app, "/api/health"))[1]
            assert health["status"] == "error" and health["source"] == "mavlink"
            assert error in health["mavlink"]["error"] and not health["receiver"]["running"]
            assert app.state.controller is None and (await request(app, "/api/latest"))[0] == 404
            async with socket(app) as client:
                update = await client.receive()
                assert update["frame"] is None and update["live"]["state"] == "error"
                assert error in update["live"]["error"]
            assert receivers[0].closed >= 1
    asyncio.run(scenario())


@pytest.mark.parametrize("error", [ReceiverError("socket failed"), ReceiverClosed("closed")])
def test_receiver_failure_is_published_and_resources_stop(error):
    async def scenario():
        app, clock, receivers = application()
        async with app.router.lifespan_context(app):
            await push(app, clock, "HEARTBEAT")
            await push(app, clock, "SYS_STATUS")
            async with socket(app) as client:
                await client.receive()
                receivers[0].queue.put_nowait(error)
                await until(lambda: app.state.runtime.consumer.done())
                await tick(app, clock)
                failed = await client.receive()
                assert failed["live"]["state"] == "error"
                assert failed["frame"]["power"]["battery_voltage_v"] is None
                health = (await request(app, "/api/health"))[1]
                assert health["status"] == "error" and not health["receiver"]["running"]
    asyncio.run(scenario())


def test_repeated_lifespans_create_new_resources_and_await_all_tasks():
    async def scenario():
        app, clock, receivers = application()
        for index in range(3):
            async with app.router.lifespan_context(app):
                runtime = app.state.runtime
                await push(app, clock, "HEARTBEAT")
                client = Socket(app)
                assert (await client.open())["type"] == "websocket.accept"
                await client.receive()
                assert app.state.session is runtime.session
            await asyncio.wait_for(client.task, 2)
            assert runtime.consumer.done() and runtime.publisher.done()
            assert runtime.session.snapshot().closed
            assert not runtime.manager.connections and not receivers[index].running
            assert not clock.sleepers
            assert not any(task.get_name().startswith("airship-") for task in asyncio.all_tasks()
                           if not task.done())
        assert len(receivers) == 3 and all(receiver.started == 1 for receiver in receivers)
    asyncio.run(scenario())


def test_slow_websocket_drops_updates_times_out_without_blocking_acquisition():
    async def scenario():
        app, clock, _ = application()
        async with app.router.lifespan_context(app):
            manager = app.state.runtime.manager
            manager._send_timeout = 1.0
            async with socket(app, block_sends=True) as slow, socket(app) as fast:
                await asyncio.wait_for(slow.send_started.wait(), 2)
                await fast.receive()
                await push(app, clock, "HEARTBEAT")
                for index in range(6):
                    await push(app, clock, "SYS_STATUS", voltage_battery=24000 + index * 100)
                    await tick(app, clock)
                    assert (await fast.receive())["frame"]["power"]["battery_voltage_v"] == 24 + index / 10
                assert app.state.runtime.session.counters.messages_received == 7
                assert manager.dropped_updates >= 4
                assert all(client.queue.qsize() <= 2 for client in manager._clients.values())
                await until(lambda: manager.send_timeouts == 1)
                assert (await asyncio.wait_for(slow.outgoing.get(), 2))["type"] == "websocket.close"
                await until(lambda: len(manager.connections) == 1)
                assert (await request(app, "/api/health"))[1]["service"]["publishing"]
    asyncio.run(scenario())


def test_manager_shutdown_before_sender_first_runs_closes_client():
    class Client:
        def __init__(self):
            self.closed = False
        async def accept(self):
            pass
        async def close(self, code):
            self.closed = True
    async def scenario():
        manager = LiveConnectionManager()
        client = Client()
        await manager.connect(client)
        await manager.close()
        assert client.closed and not manager.connections
    asyncio.run(scenario())


def test_actual_receiver_startup_dependency_failure_opens_no_socket(monkeypatch):
    from airship_dashboard import mavlink_receiver
    def missing():
        raise ReceiverError("optional pymavlink dependency unavailable")
    def forbidden(*args, **kwargs):
        raise AssertionError("No socket may open before the optional parser loads")
    async def scenario():
        monkeypatch.setattr(mavlink_receiver, "_load_dialect", missing)
        monkeypatch.setattr(mavlink_receiver.socket, "socket", forbidden)
        app = create_app(Settings(source="mavlink"))
        async with app.router.lifespan_context(app):
            health = (await request(app, "/api/health"))[1]
            assert health["status"] == "error" and health["receiver"]["counters"]["socket_errors"] == 0
            assert "optional pymavlink" in health["mavlink"]["error"]
    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["demo", "rosbag"])
def test_playback_api_and_websocket_contract_remain_compatible(source, monkeypatch):
    if source == "rosbag":
        from airship_dashboard import session
        sample = TelemetryFrame(timestamp_utc=UTC.isoformat(), elapsed_s=0,
                                source="rosbag", session_id="ROS", sequence=0)
        monkeypatch.setattr(session, "load_rosbag_frames", lambda *a, **kw:
                            SimpleNamespace(frames=[sample], warnings=[]))
        monkeypatch.setattr(session, "parse_metadata", lambda *a: MetadataSummary())
    def forbidden(*args, **kwargs):
        raise AssertionError("Playback must not construct live resources")
    async def scenario():
        settings = Settings(source=source, bag_dir=Path("simulated-bag") if source == "rosbag" else None)
        app = create_app(settings, receiver_factory=forbidden, session_factory=forbidden)
        async with app.router.lifespan_context(app):
            assert app.state.runtime is None and app.state.controller is not None
            assert (await request(app, "/api/health"))[1]["source"] == source
            capabilities = (await request(app, "/api/config"))[1]["capabilities"]
            assert capabilities["playback"] and not capabilities["live"]
            assert capabilities["csv_export"] and capabilities["pdf_report"]
            assert (await request(app, "/api/session"))[1]["source"] == source
            assert (await request(app, "/api/latest"))[1]["source"] == source
            assert (await request(app, "/api/history"))[0] == 200
            assert (await request(app, "/api/route"))[0] == 200
            assert (await request(app, "/api/export/json"))[0] == 200
            assert (await request(app, "/api/export/csv"))[0] == 200
            for action, value in (("pause", None), ("seek", 0), ("speed", 2), ("loop", False), ("play", None)):
                status, result = await request(app, "/api/playback", method="POST",
                                               body={"action": action, "value": value})
                assert status == 200 and result["frame_count"] == len(app.state.session.frames)
            async with socket(app) as client:
                value = await client.receive()
                assert set(value) == {"type", "frame", "playback"}
                assert value["frame"]["source"] == source and value["playback"] is not None
    asyncio.run(scenario())


def test_import_and_create_app_open_no_udp_or_optional_imports():
    code = textwrap.dedent("""
        import asyncio, builtins, socket, fastapi, uvicorn
        original = builtins.__import__
        def guarded(name, *args, **kwargs):
            if name == 'pymavlink' or name.startswith('pymavlink.'):
                raise AssertionError('Unexpected optional import')
            return original(name, *args, **kwargs)
        def forbidden(*args, **kwargs):
            raise AssertionError('Socket/task opened during import/construction')
        builtins.__import__ = guarded
        socket.socket = forbidden
        asyncio.create_task = forbidden
        from airship_dashboard.main import app, create_app
        from airship_dashboard.config import Settings
        assert app.state.settings.source == 'mavlink'
        assert app.state.runtime is None
        for source in ('demo', 'mavlink'):
            create_app(Settings(source=source))
    """)
    env = {key: value for key, value in os.environ.items() if not key.startswith("AIRSHIP_")}
    env["AIRSHIP_SOURCE"] = "mavlink"
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                            text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("arguments,source,port", [([], "mavlink", 8088),
                                                (["--source", "demo", "--port", "8001"], "demo", 8001)])
def test_cli_honors_environment_and_explicit_overrides(arguments, source, port, monkeypatch):
    from airship_dashboard import main
    monkeypatch.setenv("AIRSHIP_SOURCE", "mavlink")
    monkeypatch.setenv("AIRSHIP_PORT", "8088")
    monkeypatch.setenv("AIRSHIP_MAVLINK_UDP_PORT", "15555")
    monkeypatch.setattr(sys, "argv", ["airship-dashboard", *arguments])
    seen = {}
    def run(app, **kwargs):
        seen.update(source=app.state.settings.source, port=kwargs["port"],
                    udp_port=app.state.settings.mavlink_udp_port)
    monkeypatch.setattr(main.uvicorn, "run", run)
    main.run()
    assert seen == dict(source=source, port=port, udp_port=15555)

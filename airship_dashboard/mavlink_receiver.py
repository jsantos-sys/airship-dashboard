"""Passive, standalone asyncio UDP receiver for decoded MAVLink observations.

Import and construction require neither pymavlink nor a running event loop.
``start()`` lazily imports the ardupilotmega v2 parser (which also reads v1),
binds a nonblocking UDP socket and starts one receive task. No application,
telemetry session, adapter, heartbeat or command sender is started here.

Each UDP datagram may contain multiple complete MAVLink frames. Parsing is
isolated per datagram: truncated tails are discarded, never joined to a later
datagram or another sender. CRC validation must remain enabled. CRC is integrity
checking, not sender authentication; MAVLink signing keys are outside this stage.

The bounded queue drops its oldest observation on overflow, retaining the newest.
Counters describe application reception, not an estimate of UDP/network loss.
Instances are single-use and confined to one event loop. Close is idempotent,
wakes pending consumers and lets them drain already queued observations before
raising ReceiverClosed (or ReceiverError following a failure).

Example, deliberately not connected to FastAPI or the playback loader::

    async with MavlinkUdpReceiver(settings) as receiver:
        observation = await receiver.receive()
        # observation.message can later be passed to MavlinkAdapter.apply_message.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from ipaddress import ip_address
import logging
import socket
import struct
import time
from typing import Any, Callable

from .config import Settings


MAX_DATAGRAM_BYTES = 65535
logger = logging.getLogger(__name__)
PeerAddress = tuple[str, int] | tuple[str, int, int, int]


class ReceiverError(RuntimeError):
    """Startup, decoding infrastructure or socket failure."""


class ReceiverClosed(ReceiverError):
    """The receiver was closed and its queue is empty."""


def error_summary(error: Exception) -> str:
    """API-safe summary: exception type/message, never traceback or locals."""
    message = str(error)
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


@dataclass(frozen=True, slots=True)
class ReceivedMavlinkMessage:
    """Decoded message with local last-byte arrival time and UDP source address.

    The timestamp is monotonic seconds, not UTC or autopilot measurement time.
    The envelope is immutable; the dialect's message object is not frozen.
    IPv6 peers retain flowinfo/scope ID from the socket's address tuple.
    """

    message: Any
    received_monotonic: float
    peer: PeerAddress


@dataclass(slots=True)
class ReceiverStats:
    """Independent counter snapshot. Invalid chunks need not be whole frames."""

    datagrams_received: int = 0
    bytes_received: int = 0
    messages_decoded: int = 0
    messages_filtered: int = 0
    messages_enqueued: int = 0
    messages_delivered: int = 0
    messages_dropped: int = 0
    invalid_datagrams: int = 0
    invalid_chunks: int = 0
    unknown_messages: int = 0
    socket_errors: int = 0


class _RejectWrites:
    """No network writer is ever handed to the MAVLink parser."""

    def write(self, data: bytes) -> None:
        raise ReceiverError("MAVLink receiver is receive-only; writes are forbidden")


def _load_dialect() -> Any:
    # Keep this import out of module scope, construction and all playback paths.
    try:
        from pymavlink.dialects.v20 import ardupilotmega
    except ImportError as exc:
        raise ReceiverError(
            "MAVLink UDP reception requires the optional 'pymavlink' dependency "
            "from the project's 'mavlink' extra. From the Dashboard checkout, run "
            'python -m pip install -e ".[mavlink]" in this Python environment.'
        ) from exc
    return ardupilotmega


def _require_crc(dialect: Any) -> None:
    if dialect.MAVLINK_IGNORE_CRC:
        raise ReceiverError("CRC validation must be enabled; remove MAV_IGNORE_CRC")


class MavlinkUdpReceiver:
    """Receive only the configured system/component; never transmit UDP data.

    Settings are validated and relevant scalar values copied at construction,
    so later mutations of the caller's Settings cannot change an active receiver.
    Timeouts, battery selection and normalisation belong to later consumers.
    The injected clock exists to make arrival metadata deterministic in tests.
    """

    def __init__(self, settings: Settings, *, clock: Callable[[], float] = time.monotonic):
        settings.validate()
        self._address = settings.mavlink_udp_address
        self._port = settings.mavlink_udp_port
        self._system_id = settings.mavlink_system_id
        self._component_id = settings.mavlink_component_id
        self._queue: asyncio.Queue[ReceivedMavlinkMessage] = asyncio.Queue(
            maxsize=settings.mavlink_receive_queue_limit)
        self._available = asyncio.Event()
        self._clock = clock
        self._stats = ReceiverStats()
        self._socket: socket.socket | None = None
        self._task: asyncio.Task[None] | None = None
        self._dialect: Any = None
        self._started = False
        self._terminal = False
        self._error: ReceiverError | None = None
        self._local_address: PeerAddress | None = None

    @property
    def stats(self) -> ReceiverStats:
        return replace(self._stats)

    @property
    def queued_messages(self) -> int:
        return self._queue.qsize()

    @property
    def running(self) -> bool:
        return self._started and not self._terminal

    @property
    def local_address(self) -> PeerAddress | None:
        return self._local_address

    @property
    def error(self) -> ReceiverError | None:
        return self._error

    async def start(self) -> None:
        """Open reception once; failures close all acquired resources."""
        if self._terminal:
            raise ReceiverClosed("Receiver instances are single-use; create a new receiver")
        if self._started:
            raise ReceiverError("Receiver is already started")
        try:
            self._dialect = _load_dialect()
            _require_crc(self._dialect)
            family = socket.AF_INET6 if ip_address(self._address).version == 6 else socket.AF_INET
            self._socket = socket.socket(family, socket.SOCK_DGRAM)
            self._socket.setblocking(False)
            # Deliberately no SO_REUSEADDR/SO_REUSEPORT: a competing listener
            # must report a bind error rather than silently share this stream.
            self._socket.bind((self._address, self._port))
            self._local_address = self._socket.getsockname()
            self._task = asyncio.create_task(self._run(), name="airship-mavlink-udp")
            self._started = True
        except Exception as exc:
            logger.exception("Unable to start MAVLink UDP receiver")
            if isinstance(exc, OSError):
                self._stats.socket_errors += 1
            error = exc if isinstance(exc, ReceiverError) else ReceiverError(
                f"Unable to open UDP receiver at {self._address}:{self._port}: {error_summary(exc)}")
            self._error = error
            self._finish()
            if error is exc:
                raise
            raise error from exc

    async def _run(self) -> None:
        try:
            loop = asyncio.get_running_loop()
            sock = self._socket
            assert sock is not None
            while True:
                data, peer = await loop.sock_recvfrom(sock, MAX_DATAGRAM_BYTES)
                received = self._clock()
                self._process_datagram(data, peer, received)
                # Buffered UDP reads can complete synchronously. Yield even
                # under a sustained stream so unrelated coroutines can run.
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("MAVLink UDP receiver failed")
            if isinstance(exc, OSError):
                self._stats.socket_errors += 1
            self._error = ReceiverError(f"MAVLink UDP receiver failed: {error_summary(exc)}")
            self._error.__cause__ = exc
        finally:
            self._finish()

    def _process_datagram(self, data: bytes, peer: PeerAddress, received: float) -> None:
        self._stats.datagrams_received += 1
        self._stats.bytes_received += len(data)
        # The generated module is shared process state. Refuse reception if
        # another caller disables CRC checking after this receiver was started.
        _require_crc(self._dialect)
        invalid = False
        parser = self._dialect.MAVLink(_RejectWrites())
        parser.robust_parsing = True
        try:
            messages = parser.parse_buffer(data) or []
        except (self._dialect.MAVError, ValueError, struct.error):
            self._stats.invalid_chunks += 1
            self._stats.invalid_datagrams += 1
            return
        for message in messages:
            kind = message.get_type()
            if kind == "BAD_DATA":
                invalid = True
                self._stats.invalid_chunks += 1
                continue
            if kind.startswith("UNKNOWN"):
                # The parser cannot validate a dialect-unknown CRC_EXTRA.
                self._stats.unknown_messages += 1
                continue
            self._stats.messages_decoded += 1
            if (message.get_srcSystem() != self._system_id
                    or message.get_srcComponent() != self._component_id):
                self._stats.messages_filtered += 1
                continue
            if self._queue.full():
                self._queue.get_nowait()
                self._queue.task_done()
                self._stats.messages_dropped += 1
            self._queue.put_nowait(ReceivedMavlinkMessage(message, received, peer))
            self._stats.messages_enqueued += 1
            self._available.set()
        if not data or parser.buf_len():
            invalid = True
            self._stats.invalid_chunks += 1
        if invalid:
            self._stats.invalid_datagrams += 1

    async def receive(self) -> ReceivedMavlinkMessage:
        """Wait without polling; cancellation does not consume an observation."""
        if not self._started and not self._terminal:
            raise ReceiverError("Receiver has not been started")
        while True:
            try:
                observation = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                if self._terminal:
                    if self._error is not None:
                        raise self._error
                    raise ReceiverClosed("Receiver is closed")
                # There is no await between inspecting the queue and clearing
                # this event. Producers/consumers run on this same event loop.
                self._available.clear()
                await self._available.wait()
            else:
                self._queue.task_done()
                self._stats.messages_delivered += 1
                return observation

    def _finish(self) -> None:
        sock, self._socket = self._socket, None
        try:
            if sock is not None:
                sock.close()
        except OSError as exc:
            logger.exception("Unable to close MAVLink UDP receiver")
            self._stats.socket_errors += 1
            if self._error is None:
                self._error = ReceiverError(f"Unable to close UDP receiver: {error_summary(exc)}")
                self._error.__cause__ = exc
        finally:
            self._terminal = True
            self._dialect = None
            self._available.set()

    async def close(self) -> None:
        """Cancel and await the receive task, close its socket and wake readers."""
        try:
            if self._task is not None:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)
        finally:
            self._finish()

    async def __aenter__(self) -> MavlinkUdpReceiver:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self.close()

    def __aiter__(self) -> MavlinkUdpReceiver:
        return self

    async def __anext__(self) -> ReceivedMavlinkMessage:
        try:
            return await self.receive()
        except ReceiverClosed:
            raise StopAsyncIteration from None

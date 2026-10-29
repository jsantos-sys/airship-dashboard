"""Receiver lifecycle/UDP tests without SITL or installed optional dependencies.

ScriptedParser tests exercise real asyncio UDP, queues and failures, NOT MAVLink
wire decoding. Tests named test_real_* additionally require installed pymavlink
and are explicitly skipped when it is absent; they verify real v1/v2 and CRCs.
Only test-generator sockets send to ephemeral loopback ports. Application socket
writes are forbidden and checked separately.
"""

import asyncio
import builtins
import errno
from pathlib import Path
import socket
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from airship_dashboard.config import Settings
from airship_dashboard import mavlink_receiver as receiver_module
from airship_dashboard.mavlink_receiver import MavlinkUdpReceiver, ReceiverClosed, ReceiverError


class FakeMessage:
    def __init__(self, kind="HEARTBEAT", system=1, component=1, sequence=0):
        self.kind, self.system, self.component, self.sequence = kind, system, component, sequence

    def get_type(self):
        return self.kind

    def get_srcSystem(self):
        return self.system

    def get_srcComponent(self):
        return self.component


class FakeMavError(Exception):
    pass


class ScriptedParser:
    """Explicit decoder double: tokens are test instructions, not MAVLink bytes."""

    def __init__(self, writer):
        self.writer = writer
        self.robust_parsing = False
        self.remaining = 0

    def parse_buffer(self, data):
        assert self.robust_parsing
        messages = []
        for token in data.split(b"|"):
            if token == b"BAD":
                messages.append(FakeMessage("BAD_DATA"))
            elif token == b"UNKNOWN":
                messages.append(FakeMessage("UNKNOWN_999999"))
            elif token == b"TRUNCATED":
                self.remaining = 3
            elif token == b"ERROR":
                raise FakeMavError("corrupted data")
            elif token == b"BUG":
                raise RuntimeError("unexpected parser failure")
            elif token:
                kind, system, component, sequence = token.decode().split(",")
                messages.append(FakeMessage(kind, int(system), int(component), int(sequence)))
        return messages

    def buf_len(self):
        return self.remaining


@pytest.fixture
def fake_dialect(monkeypatch):
    dialect = SimpleNamespace(MAVLink=ScriptedParser, MAVError=FakeMavError, MAVLINK_IGNORE_CRC=False)
    monkeypatch.setattr(receiver_module, "_load_dialect", lambda: dialect)
    return dialect


def local_settings(**overrides):
    # Reserve then release an ephemeral local port; production config continues
    # to reject port 0. start() binds synchronously without an intervening await.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return Settings(mavlink_udp_port=port, **overrides)


def sender_socket():
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sender.bind(("127.0.0.1", 0))
    sender.setblocking(False)
    return sender


async def send(sender, receiver, data):
    await asyncio.get_running_loop().sock_sendto(sender, data, receiver.local_address)


async def wait_for_datagrams(receiver, count):
    async with asyncio.timeout(2):
        while receiver.stats.datagrams_received < count:
            if receiver.error is not None:
                raise receiver.error
            await asyncio.sleep(0.001)


def test_udp_metadata_and_event_loop_responsiveness(fake_dialect):
    async def scenario():
        receiver = MavlinkUdpReceiver(local_settings(), clock=lambda: 123.25)
        with sender_socket() as sender:
            async with receiver:
                waiting = asyncio.create_task(receiver.receive())
                tick = asyncio.Event()
                asyncio.get_running_loop().call_soon(tick.set)
                await asyncio.wait_for(tick.wait(), 1)
                assert not waiting.done()
                await send(sender, receiver, b"HEARTBEAT,1,1,7")
                observation = await asyncio.wait_for(waiting, 1)
                assert observation.message.sequence == 7
                assert observation.received_monotonic == 123.25
                assert observation.peer == sender.getsockname()
                assert receiver.running
        assert not receiver.running
        assert receiver.stats.messages_delivered == 1
    asyncio.run(scenario())


def test_multiple_messages_and_system_component_filters(fake_dialect):
    async def scenario():
        settings = local_settings(mavlink_system_id=42, mavlink_component_id=191)
        async with MavlinkUdpReceiver(settings) as receiver:
            with sender_socket() as sender:
                await send(sender, receiver, b"HEARTBEAT,42,191,1|ATTITUDE,42,191,2|HEARTBEAT,1,191,3|ATTITUDE,42,1,4")
                await wait_for_datagrams(receiver, 1)
                first = await receiver.receive()
                second = await receiver.receive()
                assert [first.message.sequence, second.message.sequence] == [1, 2]
                assert first.received_monotonic == second.received_monotonic
                assert first.peer == second.peer
                assert receiver.queued_messages == 0
                assert receiver.stats.messages_decoded == 4
                assert receiver.stats.messages_filtered == 2
    asyncio.run(scenario())


def test_queue_overflow_retains_newest_and_counts_only_queue_drops(fake_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings(mavlink_receive_queue_limit=2)) as receiver:
            with sender_socket() as sender:
                await send(sender, receiver, b"HEARTBEAT,1,1,1|HEARTBEAT,1,1,2|HEARTBEAT,2,1,9|HEARTBEAT,1,1,3")
                await wait_for_datagrams(receiver, 1)
                assert receiver.queued_messages == 2
                assert receiver.stats.messages_dropped == 1
                assert receiver.stats.messages_filtered == 1
                assert receiver.stats.messages_enqueued == 3
                assert [(await receiver.receive()).message.sequence for _ in range(2)] == [2, 3]
                snapshot = receiver.stats
                snapshot.messages_dropped = 999
                assert receiver.stats.messages_dropped == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("bad", [b"BAD", b"ERROR", b"TRUNCATED", b""])
def test_invalid_datagram_does_not_stop_receiver_or_contaminate_next(fake_dialect, bad):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as sender:
                await send(sender, receiver, bad)
                await send(sender, receiver, b"HEARTBEAT,1,1,2")
                observation = await asyncio.wait_for(receiver.receive(), 1)
                assert observation.message.sequence == 2
                assert receiver.stats.invalid_datagrams == 1
                assert receiver.stats.invalid_chunks == 1
                assert receiver.error is None
    asyncio.run(scenario())


def test_mixed_bad_and_valid_frames_and_unknown_messages(fake_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as sender:
                await send(sender, receiver, b"BAD|HEARTBEAT,1,1,1|UNKNOWN|ATTITUDE,1,1,2")
                await wait_for_datagrams(receiver, 1)
                assert [(await receiver.receive()).message.sequence for _ in range(2)] == [1, 2]
                assert receiver.stats.invalid_datagrams == 1
                assert receiver.stats.unknown_messages == 1
                assert receiver.stats.messages_decoded == 2
    asyncio.run(scenario())


def test_two_udp_peers_keep_distinct_origin_metadata(fake_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as first, sender_socket() as second:
                await send(first, receiver, b"HEARTBEAT,1,1,1")
                await send(second, receiver, b"HEARTBEAT,1,1,2")
                observations = [await asyncio.wait_for(receiver.receive(), 1) for _ in range(2)]
                peers = {item.message.sequence: item.peer for item in observations}
                assert peers == {1: first.getsockname(), 2: second.getsockname()}
    asyncio.run(scenario())


def test_ipv6_loopback_and_peer_address_preserve_scope_metadata(fake_dialect):
    async def scenario():
        try:
            sender = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        except OSError as exc:
            if exc.errno == errno.EAFNOSUPPORT:
                pytest.skip("IPv6 is unavailable on this host")
            raise
        with sender:
            try:
                sender.bind(("::1", 0))
            except OSError as exc:
                if exc.errno in {errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL}:
                    pytest.skip("IPv6 loopback is unavailable on this host")
                raise
            sender.setblocking(False)
            with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
                probe.bind(("::1", 0))
                port = probe.getsockname()[1]
            settings = Settings(mavlink_udp_address="::1", mavlink_udp_port=port)
            async with MavlinkUdpReceiver(settings) as receiver:
                await send(sender, receiver, b"HEARTBEAT,1,1,1")
                item = await asyncio.wait_for(receiver.receive(), 1)
                assert item.peer == sender.getsockname()
                assert len(item.peer) == 4
    asyncio.run(scenario())


def test_close_wakes_all_waiters_and_releases_port(fake_dialect):
    async def scenario():
        settings = local_settings()
        receiver = MavlinkUdpReceiver(settings)
        await receiver.start()
        waiters = [asyncio.create_task(receiver.receive()) for _ in range(3)]
        await asyncio.sleep(0)
        await receiver.close()
        await receiver.close()
        results = await asyncio.wait_for(asyncio.gather(*waiters, return_exceptions=True), 1)
        assert all(isinstance(result, ReceiverClosed) for result in results)
        assert not receiver.running
        assert receiver.error is None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((settings.mavlink_udp_address, settings.mavlink_udp_port))
        with pytest.raises(ReceiverClosed):
            await receiver.start()
    asyncio.run(scenario())


def test_close_before_start_and_immediately_after_start(fake_dialect):
    async def scenario():
        receiver = MavlinkUdpReceiver(local_settings())
        await receiver.close()
        with pytest.raises(ReceiverClosed):
            await receiver.receive()
        receiver = MavlinkUdpReceiver(local_settings())
        await receiver.start()
        await receiver.close()  # The background coroutine may not have run yet.
        assert not receiver.running
        with pytest.raises(ReceiverClosed):
            await receiver.receive()
    asyncio.run(scenario())


def test_close_preserves_queued_messages_then_ends_async_iteration(fake_dialect):
    async def scenario():
        receiver = MavlinkUdpReceiver(local_settings())
        async with receiver:
            with sender_socket() as sender:
                await send(sender, receiver, b"HEARTBEAT,1,1,3")
                await wait_for_datagrams(receiver, 1)
        assert [(item.message.sequence) async for item in receiver] == [3]
    asyncio.run(scenario())


def test_cancelled_consumer_does_not_steal_next_message(fake_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            cancelled = asyncio.create_task(receiver.receive())
            await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            with sender_socket() as sender:
                await send(sender, receiver, b"HEARTBEAT,1,1,8")
                item = await asyncio.wait_for(receiver.receive(), 1)
                assert item.message.sequence == 8
    asyncio.run(scenario())


def test_receive_before_start_and_duplicate_start_are_rejected(fake_dialect):
    async def scenario():
        receiver = MavlinkUdpReceiver(local_settings())
        with pytest.raises(ReceiverError, match="not been started"):
            await receiver.receive()
        async with receiver:
            with pytest.raises(ReceiverError, match="already started"):
                await receiver.start()
    asyncio.run(scenario())


def test_busy_port_fails_without_sharing_or_leaking_listener(fake_dialect):
    async def scenario():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
            occupied.bind(("127.0.0.1", 0))
            settings = Settings(mavlink_udp_port=occupied.getsockname()[1])
            receiver = MavlinkUdpReceiver(settings)
            with pytest.raises(ReceiverError) as caught:
                await receiver.start()
            assert isinstance(caught.value.__cause__, OSError)
            assert caught.value.__cause__.errno == errno.EADDRINUSE
            assert receiver.stats.socket_errors == 1
            assert not receiver.running
            await receiver.close()
        async with MavlinkUdpReceiver(settings) as replacement:
            assert replacement.running
    asyncio.run(scenario())


def test_socket_creation_failure_is_reported(monkeypatch, fake_dialect):
    async def scenario():
        def broken_socket(*args, **kwargs):
            raise OSError(errno.EMFILE, "descriptor limit")

        monkeypatch.setattr(receiver_module.socket, "socket", broken_socket)
        receiver = MavlinkUdpReceiver(Settings())
        with pytest.raises(ReceiverError, match="descriptor limit"):
            await receiver.start()
        assert receiver.stats.socket_errors == 1
        await receiver.close()
    asyncio.run(scenario())


def test_socket_receive_failure_wakes_consumers_and_closes_port(monkeypatch, fake_dialect):
    async def scenario():
        async def broken_receive(*args, **kwargs):
            raise OSError(errno.EIO, "read failure")

        receiver = MavlinkUdpReceiver(local_settings())
        monkeypatch.setattr(asyncio.get_running_loop(), "sock_recvfrom", broken_receive)
        await receiver.start()
        with pytest.raises(ReceiverError, match="read failure"):
            await asyncio.wait_for(receiver.receive(), 1)
        assert receiver.stats.socket_errors == 1
        assert not receiver.running
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(receiver.local_address)
        await receiver.close()
    asyncio.run(scenario())


def test_unexpected_decoder_failure_is_not_silently_ignored(fake_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as sender:
                await send(sender, receiver, b"BUG")
                with pytest.raises(ReceiverError, match="unexpected parser failure"):
                    await asyncio.wait_for(receiver.receive(), 1)
                assert not receiver.running
    asyncio.run(scenario())


def test_dependency_failure_occurs_only_at_start_and_before_socket_creation(monkeypatch):
    original_import = builtins.__import__

    def without_optional(name, *args, **kwargs):
        if name == "pymavlink" or name.startswith("pymavlink."):
            raise ModuleNotFoundError("optional dependency unavailable")
        return original_import(name, *args, **kwargs)

    receiver = MavlinkUdpReceiver(Settings())

    async def scenario():
        def forbidden_socket(*args, **kwargs):
            raise AssertionError("No socket should open without a decoder")

        monkeypatch.setattr(builtins, "__import__", without_optional)
        monkeypatch.setattr(receiver_module.socket, "socket", forbidden_socket)
        with pytest.raises(ReceiverError, match="optional 'pymavlink'"):
            await receiver.start()
        assert receiver.local_address is None
        assert not receiver.running
        await receiver.close()
    asyncio.run(scenario())


def test_disabled_crc_is_rejected_before_opening_socket(fake_dialect):
    async def scenario():
        fake_dialect.MAVLINK_IGNORE_CRC = True
        receiver = MavlinkUdpReceiver(Settings())
        with pytest.raises(ReceiverError, match="CRC validation must be enabled"):
            await receiver.start()
        assert receiver.local_address is None
        await receiver.close()
    asyncio.run(scenario())


def test_crc_cannot_be_disabled_while_receiver_is_running(fake_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            fake_dialect.MAVLINK_IGNORE_CRC = True
            with sender_socket() as sender:
                await send(sender, receiver, b"HEARTBEAT,1,1,1")
                with pytest.raises(ReceiverError, match="CRC validation must be enabled"):
                    await asyncio.wait_for(receiver.receive(), 1)
                assert receiver.queued_messages == 0
    asyncio.run(scenario())


def test_receiver_copies_configuration_instead_of_observing_mutations(fake_dialect):
    async def scenario():
        settings = local_settings()
        receiver = MavlinkUdpReceiver(settings)
        original_port = settings.mavlink_udp_port
        settings.mavlink_udp_port = 14550
        settings.mavlink_system_id = 42
        settings.mavlink_receive_queue_limit = 0
        async with receiver:
            assert receiver.local_address[1] == original_port
            with sender_socket() as sender:
                await send(sender, receiver, b"HEARTBEAT,1,1,1")
                assert (await asyncio.wait_for(receiver.receive(), 1)).message.system == 1
    asyncio.run(scenario())


def test_application_socket_and_parser_have_no_transmission_path(monkeypatch, fake_dialect):
    async def scenario():
        original_socket = socket.socket
        writes = []

        class ReadOnlySocket:
            def __init__(self, *args, **kwargs):
                self.inner = original_socket(*args, **kwargs)

            def __getattr__(self, name):
                if name in {"send", "sendto", "sendmsg", "sendall", "connect", "connect_ex"}:
                    def forbidden(*args, **kwargs):
                        writes.append(name)
                        raise AssertionError(f"Receiver attempted {name}")
                    return forbidden
                return getattr(self.inner, name)

        receiver = MavlinkUdpReceiver(local_settings())
        with sender_socket() as sender:
            monkeypatch.setattr(receiver_module.socket, "socket", ReadOnlySocket)
            async with receiver:
                await send(sender, receiver, b"HEARTBEAT,1,1,0")
                assert (await asyncio.wait_for(receiver.receive(), 1)).message.get_type() == "HEARTBEAT"
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.get_running_loop().sock_recvfrom(sender, 1024), 0.03)
                with pytest.raises(ReceiverError, match="writes are forbidden"):
                    receiver_module._RejectWrites().write(b"anything")
                assert writes == []
    asyncio.run(scenario())


def test_receiver_import_and_construction_need_no_optional_library_or_sockets():
    code = textwrap.dedent("""
        import asyncio
        import builtins
        import socket
        original_import = builtins.__import__
        def guarded_import(name, *args, **kwargs):
            if name == 'pymavlink' or name.startswith('pymavlink.'):
                raise AssertionError('Optional import before start')
            return original_import(name, *args, **kwargs)
        def forbidden_socket(*args, **kwargs):
            raise AssertionError('Socket before start')
        builtins.__import__ = guarded_import
        socket.socket = forbidden_socket
        from airship_dashboard.config import Settings
        from airship_dashboard.mavlink_receiver import MavlinkUdpReceiver
        receiver = MavlinkUdpReceiver(Settings())
        assert not receiver.running
        assert receiver.local_address is None
    """)
    result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def real_dialect():
    return pytest.importorskip("pymavlink.dialects.v20.ardupilotmega",
                               reason="pymavlink not installed; real MAVLink/CRC validation pending")


def real_packet(dialect, *, v1=False, system=1, component=1, mode=0, kind="HEARTBEAT"):
    encoder = dialect.MAVLink(receiver_module._RejectWrites(), srcSystem=system, srcComponent=component)
    if kind == "WIND":  # ArduPilot dialect message, beyond common.xml.
        message = dialect.MAVLink_wind_message(direction=90.0, speed=2.0, speed_z=0.0)
    else:
        message = dialect.MAVLink_heartbeat_message(type=2, autopilot=3, base_mode=1,
            custom_mode=mode, system_status=4, mavlink_version=3)
    # pack() builds bytes in memory. No generated _send method is used.
    return message.pack(encoder, force_mavlink1=v1)


@pytest.mark.parametrize("v1", [True, False])
def test_real_mavlink_versions_over_udp(real_dialect, v1):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as sender:
                await send(sender, receiver, real_packet(real_dialect, v1=v1, mode=4))
                item = await asyncio.wait_for(receiver.receive(), 1)
                assert item.message.custom_mode == 4
                assert item.message.get_srcSystem() == item.message.get_srcComponent() == 1
                assert receiver.stats.invalid_datagrams == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("v1", [True, False])
def test_real_ardupilot_dialect_message(real_dialect, v1):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as sender:
                await send(sender, receiver, real_packet(real_dialect, v1=v1, kind="WIND"))
                item = await asyncio.wait_for(receiver.receive(), 1)
                assert item.message.get_type() == "WIND"
                assert item.message.speed == 2.0
    asyncio.run(scenario())


def test_real_multiple_mixed_versions_and_filters(real_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as sender:
                data = (real_packet(real_dialect, v1=True, mode=1)
                        + real_packet(real_dialect, mode=2)
                        + real_packet(real_dialect, system=2)
                        + real_packet(real_dialect, component=2))
                await send(sender, receiver, data)
                items = [await asyncio.wait_for(receiver.receive(), 1) for _ in range(2)]
                assert [item.message.custom_mode for item in items] == [1, 2]
                assert receiver.stats.messages_filtered == 2
                assert receiver.queued_messages == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("v1", [True, False])
def test_real_crc_corruption_is_rejected_and_valid_frame_survives(real_dialect, v1):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as sender:
                bad = bytearray(real_packet(real_dialect, v1=v1, mode=9))
                bad[-1] ^= 0x80
                await send(sender, receiver, bytes(bad) + real_packet(real_dialect, v1=v1, mode=4))
                item = await asyncio.wait_for(receiver.receive(), 1)
                assert item.message.custom_mode == 4
                assert receiver.queued_messages == 0
                assert receiver.stats.messages_decoded == 1
                assert receiver.stats.invalid_datagrams == 1
    asyncio.run(scenario())


def test_real_garbage_and_truncated_datagrams_do_not_poison_following_data(real_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as sender:
                packet = real_packet(real_dialect, mode=5)
                await send(sender, receiver, b"garbage")
                await send(sender, receiver, packet[:-3])
                await send(sender, receiver, packet)
                item = await asyncio.wait_for(receiver.receive(), 1)
                assert item.message.custom_mode == 5
                assert receiver.stats.invalid_datagrams == 2
    asyncio.run(scenario())


def test_real_queue_overflow(real_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings(mavlink_receive_queue_limit=1)) as receiver:
            with sender_socket() as sender:
                await send(sender, receiver, b"".join(real_packet(real_dialect, mode=n) for n in range(3)))
                await wait_for_datagrams(receiver, 1)
                assert (await receiver.receive()).message.custom_mode == 2
                assert receiver.stats.messages_dropped == 2
    asyncio.run(scenario())


def test_real_receiver_never_responds_to_heartbeat(real_dialect):
    async def scenario():
        async with MavlinkUdpReceiver(local_settings()) as receiver:
            with sender_socket() as sender:
                await send(sender, receiver, real_packet(real_dialect))
                await asyncio.wait_for(receiver.receive(), 1)
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.get_running_loop().sock_recvfrom(sender, 1024), 0.03)
    asyncio.run(scenario())

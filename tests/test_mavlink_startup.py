"""Regression tests for the uvloop failure and receiver startup race.

No SITL, MAVLink transmissions or fixed UDP port. UDP sockets bind ephemeral
loopback ports only; receive failure is injected before reading any datagrams.
"""

import asyncio
import errno
import json
import logging
import socket
import sys
from types import SimpleNamespace

import pytest

from airship_dashboard import main, mavlink_receiver
from airship_dashboard.config import Settings
from airship_dashboard.live_session import LiveDashboardSession
from airship_dashboard.mavlink_receiver import MavlinkUdpReceiver, ReceiverError
from test_live_api import request, until
from test_mavlink_receiver import local_settings


@pytest.mark.parametrize("source,expected", [("mavlink", "asyncio"), ("demo", "auto"), ("rosbag", "auto")])
def test_cli_selects_supported_loop_only_for_mavlink(source, expected, monkeypatch):
    application = object()
    monkeypatch.setattr(sys, "argv", ["airship-dashboard", "--source", source])
    monkeypatch.setattr(main.Settings, "from_env", lambda: Settings())
    monkeypatch.setattr(main, "create_app", lambda settings: application)
    captured = {}
    monkeypatch.setattr(main.uvicorn, "run", lambda app, **kwargs: captured.update(app=app, **kwargs))
    main.run()
    assert captured["app"] is application
    assert captured["loop"] == expected
    assert captured["port"] == 8000


@pytest.fixture
def parser_not_used(monkeypatch):
    # Startup only checks CRC configuration. No datagram reaches a parser.
    monkeypatch.setattr(mavlink_receiver, "_load_dialect",
                        lambda: SimpleNamespace(MAVLINK_IGNORE_CRC=False))


@pytest.mark.parametrize("failure", [NotImplementedError(), RuntimeError("initial read failed")])
def test_immediate_receiver_failure_preserves_cause_in_health_and_logs(
        failure, parser_not_used, monkeypatch, caplog):
    class AlreadyFailedReceiver(MavlinkUdpReceiver):
        async def start(self):
            await super().start()
            # Deterministically schedule the UDP failure before session.consume.
            await asyncio.wait_for(self._task, 1)

    async def scenario():
        async def unsupported_receive(*args):
            private_local = "do-not-expose-this-local-in-api"
            raise failure

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "sock_recvfrom", unsupported_receive)
        settings = local_settings(source="mavlink")
        app = main.create_app(settings, receiver_factory=AlreadyFailedReceiver)
        async with app.router.lifespan_context(app):
            runtime = app.state.runtime
            await until(lambda: runtime.consumer.done())
            receiver = runtime.receiver
            assert receiver.error.__cause__ is failure
            status, health = await request(app, "/api/health")
            assert status == 200 and health["status"] == "error"
            assert health["service"]["running"] and health["service"]["publishing"]
            assert not health["receiver"]["running"]
            assert health["mavlink"]["error"] == health["receiver"]["error"]
            assert type(failure).__name__ in health["mavlink"]["error"]
            assert "already be started" not in health["mavlink"]["error"]
            assert health["receiver"]["counters"]["datagrams_received"] == health["frames"] == 0
            assert health["receiver"]["counters"]["socket_errors"] == 0
            assert "Traceback" not in json.dumps(health)
            assert "do-not-expose-this-local-in-api" not in json.dumps(health)
            # A stopped receiver with an actual error retains its exception
            # identity/cause; an unstarted error-free receiver is still rejected
            # by the existing ownership test in test_live_session.py.
            session = LiveDashboardSession(settings)
            with pytest.raises(ReceiverError) as caught:
                await session.consume(receiver)
            assert caught.value is receiver.error and caught.value.__cause__ is failure
            session.close()
        assert receiver._socket is None and receiver._task.done()
        assert runtime.consumer.done() and runtime.publisher.done()
        assert not runtime.manager.connections
        assert not any(task.get_name().startswith("airship-") for task in asyncio.all_tasks()
                       if not task.done())
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((settings.mavlink_udp_address, settings.mavlink_udp_port))

    with caplog.at_level(logging.ERROR, logger="airship_dashboard.mavlink_receiver"):
        asyncio.run(scenario())
    assert any(record.exc_info and record.exc_info[1] is failure and record.exc_info[2] is not None
               for record in caplog.records)
    assert "Traceback" in caplog.text and type(failure).__name__ in caplog.text


def test_busy_port_preserves_oserror_in_health_and_cleans_up(parser_not_used, caplog):
    async def scenario():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
            occupied.bind(("127.0.0.1", 0))
            address = occupied.getsockname()
            app = main.create_app(Settings(source="mavlink", mavlink_udp_port=address[1]))
            async with app.router.lifespan_context(app):
                runtime = app.state.runtime
                assert runtime.consumer is None
                root = runtime.receiver.error.__cause__
                assert isinstance(root, OSError) and root.errno == errno.EADDRINUSE
                status, health = await request(app, "/api/health")
                assert status == 200 and health["status"] == "error"
                assert type(root).__name__ in health["receiver"]["error"]
                assert "Unable to open UDP receiver" in health["mavlink"]["error"]
                assert health["mavlink"]["error"] == health["receiver"]["error"]
                assert health["receiver"]["counters"]["socket_errors"] == 1
                assert runtime.receiver.local_address is None
                assert "Traceback" not in json.dumps(health)
            assert runtime.publisher.done() and runtime.receiver._socket is None
            assert occupied.getsockname() == address  # Never close another owner's socket.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(address)
    with caplog.at_level(logging.ERROR, logger="airship_dashboard.mavlink_receiver"):
        asyncio.run(scenario())
    assert any(record.exc_info and isinstance(record.exc_info[1], OSError)
               and record.exc_info[1].errno == errno.EADDRINUSE for record in caplog.records)

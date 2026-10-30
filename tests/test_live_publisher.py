"""Publisher diagnostics and cleanup without SITL or MAVLink transmissions."""

import asyncio
import json
import logging
import socket
from types import SimpleNamespace

import pytest

from airship_dashboard import mavlink_receiver
from airship_dashboard.live_session import LiveDashboardSession
from airship_dashboard.main import create_app
from test_live_api import DrivenClock, Socket, request, until
from test_live_session import UTC
from test_mavlink_receiver import local_settings


@pytest.mark.parametrize("failure", [RuntimeError("publication interrupted"), NotImplementedError()],
                         ids=["with-message", "empty-message"])
def test_publisher_failure_preserves_diagnostics_health_and_cleanup(failure, monkeypatch, caplog):
    # No datagrams are sent: only the CRC setting is needed to start reception.
    monkeypatch.setattr(mavlink_receiver, "_load_dialect",
                        lambda: SimpleNamespace(MAVLINK_IGNORE_CRC=False))

    async def scenario():
        clock = DrivenClock()
        fail_next = asyncio.Event()

        class FailingSession(LiveDashboardSession):
            def publish_due(self):
                if fail_next.is_set():
                    private_local = "publisher-local-must-not-appear-in-api"
                    raise failure
                return super().publish_due()

            def publications(self):
                return super().publications(sleep=clock.sleep)

        settings = local_settings(source="mavlink")
        app = create_app(settings, session_factory=lambda settings, **kwargs: FailingSession(
            settings, clock=clock, utc_clock=lambda: UTC, **kwargs))
        client = Socket(app)
        async with app.router.lifespan_context(app):
            runtime = app.state.runtime
            receiver = runtime.receiver
            udp_socket = receiver._socket
            assert (await client.open())["type"] == "websocket.accept"
            initial = await client.receive()
            assert initial["type"] == "telemetry" and initial["playback"] is None
            assert initial["live"]["error"] is None
            await until(lambda: bool(clock.sleepers))
            health = (await request(app, "/api/health"))[1]
            assert health["status"] == "ok"
            assert health["service"]["publishing"] and health["receiver"]["running"]
            assert runtime.session.counters.publications > 0
            sender = next(iter(runtime.manager._clients.values())).sender

            fail_next.set()
            clock.advance(0.25)
            await until(lambda: runtime.publisher.done())
            assert runtime.publisher.exception() is None
            expected = f"Live publication failed: {type(failure).__name__}"
            if str(failure):
                expected += f": {failure}"
            status, health = await request(app, "/api/health")
            assert status == 200 and health["status"] == "error"
            assert health["mavlink"]["state"] == "error"
            assert health["mavlink"]["error"] == expected
            assert runtime.session.snapshot().error == expected
            assert health["service"] == {"running": True, "publishing": False}
            assert not health["receiver"]["running"]
            assert health["receiver"]["error"] is None
            assert "Traceback" not in json.dumps(health)
            assert "publisher-local-must-not-appear-in-api" not in json.dumps(health)
            assert runtime.consumer.done() and receiver._task.done()
            assert receiver._socket is None and udp_socket.fileno() == -1
            assert not clock.sleepers
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind((settings.mavlink_udp_address, settings.mavlink_udp_port))

        # Lifespan shutdown still closes connected clients after publisher failure.
        await asyncio.wait_for(client.task, 2)
        assert sender.done() and not runtime.manager.connections
        assert not runtime.running and runtime.session.snapshot().closed
        assert not any(task.get_name().startswith("airship-") for task in asyncio.all_tasks()
                       if not task.done())
        await runtime.close()  # Cleanup remains idempotent after a failed publisher.

    with caplog.at_level(logging.ERROR, logger="airship_dashboard.live_runtime"):
        asyncio.run(scenario())
    records = [record for record in caplog.records
               if record.name == "airship_dashboard.live_runtime"]
    assert len(records) == 1 and records[0].getMessage() == "Live publication failed"
    assert records[0].exc_info[1] is failure and records[0].exc_info[2] is not None
    assert "Traceback (most recent call last)" in caplog.text
    assert "publish_due" in caplog.text and type(failure).__name__ in caplog.text
    if str(failure):
        assert str(failure) in caplog.text

"""Bounded playback fan-out using ASGI doubles, without network sockets/SITL."""

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from airship_dashboard import main, session
from airship_dashboard.config import Settings
from airship_dashboard.main import ConnectionManager
from airship_dashboard.models import MetadataSummary, TelemetryFrame
from test_live_api import Socket, request, socket as connected_socket, until
from test_live_session import UTC


@pytest.fixture(params=["demo", "rosbag"])
def playback_app(request, monkeypatch):
    source = request.param
    frames = [TelemetryFrame(timestamp_utc=UTC.isoformat(), elapsed_s=index / 40,
                             source=source, session_id="PLAYBACK-TEST", sequence=index)
              for index in range(100)]
    monkeypatch.setattr(session, "generate_demo_frames", lambda *a, **kw: frames)
    monkeypatch.setattr(session, "load_rosbag_frames", lambda *a, **kw:
                        SimpleNamespace(frames=frames, warnings=[]))
    monkeypatch.setattr(session, "parse_metadata", lambda *a: MetadataSummary())
    # The progress assertion must finish before a stalled client's timeout, so
    # progress cannot be explained by waiting for that client to disconnect.
    monkeypatch.setattr(main, "ConnectionManager", lambda: ConnectionManager(send_timeout_s=10))
    return main.create_app(Settings(source=source, sample_hz=40,
                                   bag_dir=Path("simulated-bag") if source == "rosbag" else None))


def assert_no_background_tasks():
    assert not any(task.get_name().startswith("airship-") for task in asyncio.all_tasks()
                   if not task.done())


def test_slow_client_does_not_block_playback_or_other_client(playback_app):
    async def scenario():
        app = playback_app
        async with app.router.lifespan_context(app):
            manager = app.state.manager
            async with connected_socket(app, block_sends=True) as slow:
                await asyncio.wait_for(slow.send_started.wait(), 2)
                slow_client = next(iter(manager._clients.values()))
                async with connected_socket(app) as fast:
                    initial = await fast.receive()
                    received = [initial]

                    async def progress():
                        target = initial["frame"]["sequence"] + 6
                        while received[-1]["frame"]["sequence"] < target:
                            received.append(await fast.receive())

                    await asyncio.wait_for(progress(), 2)
                    sequences = [item["frame"]["sequence"] for item in received]
                    assert sequences == sorted(sequences)
                    for item in received:
                        assert set(item) == {"type", "frame", "playback"}
                        assert item["frame"]["source"] == app.state.settings.source
                        assert item["playback"]["index"] == item["frame"]["sequence"]
                    assert app.state.controller.index >= sequences[-1]
                    assert not slow.release_send.is_set() and not slow_client.sender.done()
                    assert manager.send_timeouts == 0 and manager.dropped_updates >= 4
                    assert slow_client.queue.qsize() == 2
                    assert len(manager.connections) == 2
                    assert (await request(app, "/api/health"))[1]["clients"] == 2

                    # Disconnecting an in-flight sender releases only its resources.
                    await slow.close()
                    assert slow_client.sender.done() and len(manager.connections) == 1
                    index = app.state.controller.index
                    await until(lambda: app.state.controller.index > index)
                    assert not fast.task.done()
        assert_no_background_tasks()

    asyncio.run(scenario())


def test_repeated_playback_lifespans_close_blocked_clients(playback_app):
    async def scenario():
        app = playback_app
        previous = None
        for _ in range(3):
            client = Socket(app, block_sends=True)
            async with app.router.lifespan_context(app):
                manager = app.state.manager
                assert manager is not previous
                assert (await client.open())["type"] == "websocket.accept"
                await asyncio.wait_for(client.send_started.wait(), 2)
                sender = next(iter(manager._clients.values())).sender
            await asyncio.wait_for(client.task, 2)
            assert sender.done() and not manager.connections
            assert_no_background_tasks()
            previous = manager

    asyncio.run(scenario())


def test_cancelled_playback_handler_cleans_up_sender(playback_app):
    async def scenario():
        app = playback_app
        async with app.router.lifespan_context(app):
            client = Socket(app, block_sends=True)
            assert (await client.open())["type"] == "websocket.accept"
            await asyncio.wait_for(client.send_started.wait(), 2)
            sender = next(iter(app.state.manager._clients.values())).sender
            client.task.cancel()
            await asyncio.wait_for(asyncio.gather(client.task, return_exceptions=True), 2)
            assert client.task.cancelled()
            assert sender.done() and not app.state.manager.connections
        assert_no_background_tasks()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [RuntimeError("playback interrupted"), NotImplementedError()],
                         ids=["with-message", "empty-message"])
def test_playback_failure_is_logged_visible_and_cleaned_up(playback_app, failure, monkeypatch, caplog):
    async def scenario():
        app = playback_app
        fail_next = asyncio.Event()
        advance = app.state.controller.advance

        async def failing_advance():
            if fail_next.is_set():
                private_local = "playback-local-must-not-appear-in-api"
                raise failure
            await advance()

        monkeypatch.setattr(app.state.controller, "advance", failing_advance)
        client = Socket(app, block_sends=True)
        async with app.router.lifespan_context(app):
            task = app.state.playback_task
            manager = app.state.manager
            assert (await client.open())["type"] == "websocket.accept"
            await asyncio.wait_for(client.send_started.wait(), 2)
            sender = next(iter(manager._clients.values())).sender
            assert (await request(app, "/api/health"))[1]["status"] == "ok"
            fail_next.set()
            await until(task.done)
            # The supervisor handles the exception before the task finishes.
            assert not task.cancelled() and task.exception() is None
            expected = f"Playback failed: {type(failure).__name__}"
            if str(failure):
                expected += f": {failure}"
            status, health = await request(app, "/api/health")
            assert status == 200
            assert health == {"status": "error", "source": app.state.settings.source,
                              "frames": len(app.state.session.frames), "clients": 1,
                              "error": expected}
            assert app.state.playback_error == expected
            assert "Traceback" not in json.dumps(health)
            assert "playback-local-must-not-appear-in-api" not in json.dumps(health)
            # Playback commands retain their contract and cannot hide a failure.
            for action in ("pause", "play"):
                assert (await request(app, "/api/playback", method="POST",
                                      body={"action": action}))[0] == 200
                assert (await request(app, "/api/health"))[1]["error"] == expected

        await asyncio.wait_for(client.task, 2)
        assert sender.done() and not manager.connections
        assert_no_background_tasks()

        # A fresh lifespan resets the error and starts a new working task.
        fail_next.clear()
        index = app.state.controller.index
        async with app.router.lifespan_context(app):
            restarted = app.state.playback_task
            assert restarted is not task and app.state.playback_error is None
            await until(lambda: app.state.controller.index > index)
            status, health = await request(app, "/api/health")
            assert status == 200 and health["status"] == "ok"
            assert set(health) == {"status", "source", "frames", "clients"}
            assert not restarted.done()
        assert restarted.cancelled()
        assert_no_background_tasks()

    with caplog.at_level(logging.ERROR, logger="airship_dashboard.main"):
        asyncio.run(scenario())
    records = [record for record in caplog.records if record.name == "airship_dashboard.main"]
    assert len(records) == 1
    assert type(failure).__name__ in records[0].getMessage()
    assert records[0].exc_info[1] is failure and records[0].exc_info[2] is not None
    assert "Traceback (most recent call last)" in caplog.text
    assert "playback_loop" in caplog.text and "failing_advance" in caplog.text
    if str(failure):
        assert str(failure) in records[0].getMessage()


@pytest.mark.parametrize("state", ["playing", "paused", "end", "empty"])
def test_normal_playback_states_and_shutdown_are_not_failures(playback_app, state, monkeypatch, caplog):
    async def scenario():
        app = playback_app
        controller = app.state.controller
        if state == "paused":
            await controller.command("pause")
        elif state == "end":
            await controller.command("loop", False)
            await controller.command("seek", 100)
        elif state == "empty":
            app.state.session.frames.clear()
            controller.frame_count = 0
        snapshot = controller.snapshot
        calls = 0

        async def observed_snapshot(frames):
            nonlocal calls
            calls += 1
            return await snapshot(frames)

        monkeypatch.setattr(controller, "snapshot", observed_snapshot)
        async with app.router.lifespan_context(app):
            task = app.state.playback_task
            await until(lambda: calls >= 2)
            assert not task.done() and app.state.playback_error is None
            if state in {"paused", "end"}:
                assert not controller.playing
            status, health = await request(app, "/api/health")
            assert status == 200 and health["status"] == "ok"
            assert set(health) == {"status", "source", "frames", "clients"}
        assert task.cancelled() and app.state.playback_error is None
        assert not app.state.manager.connections
        assert_no_background_tasks()

    with caplog.at_level(logging.ERROR, logger="airship_dashboard.main"):
        asyncio.run(scenario())
    assert not [record for record in caplog.records if record.name == "airship_dashboard.main"]


class GatedClient:
    def __init__(self):
        self.started = asyncio.Queue()
        self.permits = asyncio.Queue()
        self.delivered = []
        self.closed = asyncio.Event()
        self.close_code = None
        self.sending = 0

    async def accept(self):
        pass

    async def send_json(self, payload):
        self.sending += 1
        try:
            assert self.sending == 1, "Concurrent writes to one client"
            self.started.put_nowait(payload)
            await self.permits.get()
            self.delivered.append(payload)
        finally:
            self.sending -= 1

    async def close(self, code):
        assert self.sending == 0
        self.close_code = code
        self.closed.set()


def test_playback_queue_drops_oldest_and_preserves_delivery_order():
    async def scenario():
        manager = ConnectionManager(send_timeout_s=10)
        client = GatedClient()
        try:
            await manager.connect(client)
            state = manager._clients[client]
            # Initial telemetry, broadcasts and pong share the same sender.
            manager.offer(client, {"sequence": 0})
            assert await asyncio.wait_for(client.started.get(), 2) == {"sequence": 0}
            for index in (1, 2, 3):
                await manager.broadcast({"sequence": index})
            manager.offer(client, {"type": "pong"})
            assert state.queue.qsize() == 2 and manager.dropped_updates == 2
            client.permits.put_nowait(None)
            assert await asyncio.wait_for(client.started.get(), 2) == {"sequence": 3}
            client.permits.put_nowait(None)
            assert await asyncio.wait_for(client.started.get(), 2) == {"type": "pong"}
            client.permits.put_nowait(None)
            await asyncio.wait_for(state.queue.join(), 2)
            assert client.delivered == [{"sequence": 0}, {"sequence": 3}, {"type": "pong"}]
        finally:
            await manager.close()
        assert state.sender.done() and client.closed.is_set() and not manager.connections
        assert_no_background_tasks()

    asyncio.run(scenario())


@pytest.mark.parametrize("broken", [False, True], ids=["blocked-timeout", "send-failure"])
def test_playback_sender_timeout_or_failure_closes_client(broken):
    class BrokenClient(GatedClient):
        async def send_json(self, payload):
            raise ConnectionError("client disconnected")

    async def scenario():
        manager = ConnectionManager(send_timeout_s=0.02)
        client = BrokenClient() if broken else GatedClient()
        try:
            await manager.connect(client)
            sender = manager._clients[client].sender
            await manager.broadcast({"type": "telemetry"})
            await asyncio.wait_for(client.closed.wait(), 2)
            await until(lambda: sender.done())
            assert not manager.connections and client.close_code == 1013
            assert manager.send_timeouts == (0 if broken else 1)
        finally:
            await manager.close()
        assert_no_background_tasks()

    asyncio.run(scenario())

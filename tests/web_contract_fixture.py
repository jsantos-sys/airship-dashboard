"""Emit real HTTP/WS contracts for dependency-free browser tests; no sockets.

Usage: .venv/bin/python tests/web_contract_fixture.py > /tmp/airship-web-contracts.json
Then: AIRSHIP_UI_CONTRACT_FIXTURE=/tmp/airship-web-contracts.json node --test tests/test_web.cjs
"""

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from airship_dashboard.config import Settings
from airship_dashboard.main import create_app
from airship_dashboard.models import MetadataSummary
from airship_dashboard.mavlink_receiver import ReceiverError
from test_live_api import application, push, request, tick, until


async def capture(app):
    result = {}
    for key, path in {"config": "/api/config", "health": "/api/health", "session": "/api/session",
                      "latest": "/api/latest", "history": "/api/history?limit=240", "route": "/api/route?limit=10000"}.items():
        status, value = await request(app, path)
        result[key] = None if status == 404 else value
        result[f"{key}_status"] = status
    if app.state.runtime is not None:
        result["envelope"] = app.state.runtime.envelope(app.state.runtime.session.snapshot())
    else:
        result["incidents"] = (await request(app, "/api/incidents"))[1]
        result["topics"] = (await request(app, "/api/topics"))[1]
        result["playback"] = (await request(app, "/api/playback"))[1]
    return result


async def contracts():
    samples = {}
    app, clock, _ = application(mavlink_history_limit=3, mavlink_route_limit=2,
                                 mavlink_heartbeat_timeout_s=1)
    async with app.router.lifespan_context(app):
        await until(lambda: bool(clock.sleepers))
        samples["waiting"] = await capture(app)
        for kind in ("HEARTBEAT", "GPS_RAW_INT", "GLOBAL_POSITION_INT", "ATTITUDE", "SYS_STATUS"):
            await push(app, clock, kind, **({"voltage_battery": 24000} if kind == "SYS_STATUS" else {}))
        await tick(app, clock)
        samples["connected"] = await capture(app)
        await push(app, clock, "SYS_STATUS", voltage_battery=0, current_battery=0, battery_remaining=0)
        await tick(app, clock)
        samples["zero"] = await capture(app)
        incident_id = app.state.runtime.session.incidents()[0].incident.id
        await request(app, f"/api/incidents/{incident_id}/acknowledge", method="POST")
        samples["acknowledged"] = await capture(app)
        await tick(app, clock, 1)
        samples["disconnected"] = await capture(app)
        await push(app, clock, "HEARTBEAT")
        await tick(app, clock)
        samples["degraded"] = await capture(app)
        app.state.runtime.receiver.queue.put_nowait(ReceiverError("Synthetic receiver failure"))
        await until(lambda: app.state.runtime.consumer.done())
        await tick(app, clock)
        samples["error"] = await capture(app)
    sitl, clock, _ = application(thresholds_path=Path(__file__).resolve().parents[1] / "config" / "thresholds_sitl.yaml")
    async with sitl.router.lifespan_context(sitl):
        await push(sitl, clock, "HEARTBEAT")
        await push(sitl, clock, "SYS_STATUS", voltage_battery=12600, battery_remaining=100)
        samples["sitl"] = await capture(sitl)
    demo = create_app(Settings(source="demo"))
    async with demo.router.lifespan_context(demo):
        samples["demo"] = await capture(demo)
    frames = [frame.model_copy(update={"source": "rosbag"}) for frame in demo.state.session.frames[:4]]
    with patch("airship_dashboard.session.load_rosbag_frames", return_value=SimpleNamespace(frames=frames, warnings=[])), \
         patch("airship_dashboard.session.parse_metadata", return_value=MetadataSummary()):
        rosbag = create_app(Settings(source="rosbag", bag_dir=Path("simulated-bag")))
    async with rosbag.router.lifespan_context(rosbag):
        samples["rosbag"] = await capture(rosbag)
    return samples


if __name__ == "__main__":
    print(json.dumps(asyncio.run(contracts())))

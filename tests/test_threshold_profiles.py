"""Explicit SITL threshold selection, no sockets or ArduPilot parameter I/O."""

import asyncio
from pathlib import Path
import sys

import pytest

from airship_dashboard import main
from airship_dashboard.config import Settings
from airship_dashboard.models import TelemetryFrame
from airship_dashboard.thresholds import IncrementalIncidentEvaluator, evaluate_incidents, load_rules
from test_live_api import application, push, request


ROOT = Path(__file__).resolve().parents[1]
GLOBAL = ROOT / "config" / "thresholds.yaml"
SITL = ROOT / "config" / "thresholds_sitl.yaml"


def test_sitl_profile_changes_only_voltage_thresholds_and_preserves_global_limits():
    original = load_rules(GLOBAL)
    profile = load_rules(SITL)
    assert len(original) == len(profile) == 10
    expected = [dict(rule) for rule in original]
    original_voltage = next(rule for rule in original if rule["id"] == "battery_voltage_low")
    assert (original_voltage["warning"], original_voltage["critical"]) == (22.5, 21.5)
    adapted = next(rule for rule in expected if rule["id"] == "battery_voltage_low")
    adapted.update(warning=10.5, critical=None)
    assert profile == expected


@pytest.mark.parametrize("source", ["demo", "rosbag", "mavlink"])
def test_source_does_not_implicitly_select_sitl_profile(source):
    settings = Settings(source=source)
    assert settings.thresholds_path == GLOBAL
    voltage = next(rule for rule in load_rules(settings.thresholds_path)
                   if rule["id"] == "battery_voltage_low")
    assert voltage["critical"] == 21.5


@pytest.mark.parametrize("argument", [None, "config/thresholds_sitl.yaml", str(SITL)])
def test_cli_selects_explicit_threshold_path_and_keeps_default_when_omitted(argument, monkeypatch):
    monkeypatch.chdir(ROOT)
    arguments = ["airship-dashboard", "--source", "mavlink", "--port", "8001"]
    if argument is not None:
        arguments.extend(["--thresholds", argument])
    monkeypatch.setattr(sys, "argv", arguments)
    monkeypatch.setattr(main.Settings, "from_env", lambda: Settings())
    captured = {}
    # Real app construction validates the selected settings but starts no sockets.
    monkeypatch.setattr(main.uvicorn, "run", lambda app, **kwargs: captured.update(app=app, **kwargs))
    main.run()
    settings = captured["app"].state.settings
    assert settings.thresholds_path == (GLOBAL if argument is None else SITL)
    assert settings.source == "mavlink" and captured["port"] == 8001
    assert captured["loop"] == "asyncio" and captured["app"].state.runtime is None


@pytest.mark.parametrize("voltage,severity", [
    (12.6, None), (10.5, None), (10.49, "warning"),
    (9.0, "warning"), (0.0, "warning"), (None, None),
])
def test_sitl_voltage_rule_has_no_inferred_critical_in_live_or_playback(voltage, severity):
    rules = load_rules(SITL)
    frame = TelemetryFrame(timestamp_utc="2026-10-30T10:00:00+00:00", elapsed_s=0,
        source="mavlink", session_id="SITL-PROFILE", sequence=0,
        power={"battery_voltage_v": voltage, "battery_remaining_pct": 100, "battery_current_a": 0})
    evaluator = IncrementalIncidentEvaluator(rules, session_id=frame.session_id)
    evaluator.update(frame)
    live = [record.incident for record in evaluator.incidents()]
    playback = evaluate_incidents([frame], rules)
    for incidents in (live, playback):
        assert [incident.rule_id for incident in incidents] == ([] if severity is None else ["battery_voltage_low"])
        assert [incident.severity for incident in incidents] == ([] if severity is None else [severity])


def test_selected_profile_reaches_live_api_and_alerts_without_receiver_io():
    async def scenario():
        app, clock, _ = application(thresholds_path=SITL)
        async with app.router.lifespan_context(app):
            status, config = await request(app, "/api/config")
            assert status == 200
            rule = next(rule for rule in config["rules"] if rule["id"] == "battery_voltage_low")
            assert rule["warning"] == 10.5 and rule["critical"] is None
            await push(app, clock, "HEARTBEAT")
            await push(app, clock, "SYS_STATUS", voltage_battery=12600, battery_remaining=100)
            assert (await request(app, "/api/incidents"))[1] == []
            await push(app, clock, "SYS_STATUS", voltage_battery=10400, battery_remaining=100)
            incidents = (await request(app, "/api/incidents"))[1]
            assert len(incidents) == 1 and incidents[0]["severity"] == "warning"
            assert incidents[0]["threshold_text"] == "< 10.5"
    asyncio.run(scenario())

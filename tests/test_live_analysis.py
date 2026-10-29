"""Incremental alarms/window metrics, with deterministic clocks and no I/O."""

import math
import random

import pytest

from airship_dashboard.config import Settings
from airship_dashboard.live_session import LiveDashboardSession, LiveMavlinkSession
from airship_dashboard.metrics import METRIC_PATHS, RollingWindowMetrics
from airship_dashboard.models import TelemetryFrame
from airship_dashboard.session import calculate_metrics
from airship_dashboard.thresholds import IncrementalIncidentEvaluator, evaluate_incidents, load_rules
from test_live_session import Clock, UTC, core, feed, reset_evidence


VOLTAGE = dict(id="voltage", path="power.battery_voltage_v", comparison="below",
               warning=22.5, critical=21.5)
SAFE = dict(id="safe", path="power.safe_return_available", comparison="is_false")


def frame(elapsed=0, *, session="test", **values):
    result = TelemetryFrame(timestamp_utc=UTC.isoformat(), elapsed_s=elapsed,
                            source="mavlink", session_id=session, sequence=0)
    result.power.energy_consumed_wh = None
    for path, value in values.items():
        section, name = path.split(".")
        setattr(getattr(result, section), name, value)
    return result


def voltage(elapsed, value):
    return frame(elapsed, **{"power.battery_voltage_v": value})


def live(*, rules=None, **config):
    clock = Clock()
    session = LiveDashboardSession(Settings(source="mavlink", **config), clock=clock,
        utc_clock=lambda: UTC, session_id="SITL", rules=[VOLTAGE] if rules is None else rules)
    return clock, session


def test_incident_stable_through_severity_unknown_and_acknowledgment():
    evaluator = IncrementalIncidentEvaluator([VOLTAGE], session_id="test")
    evaluator.update(voltage(0, 22))
    first = evaluator.incidents()[0]
    incident_id = first.incident.id
    acknowledged = evaluator.acknowledge(incident_id)
    acknowledged.incident.acknowledged = False  # Detached from evaluator.
    evaluator.update(voltage(1, 21))
    critical = evaluator.incidents()[0]
    assert critical.incident.id == incident_id
    assert critical.incident.severity == "critical" and critical.incident.acknowledged
    assert first.incident.severity == "warning" and not first.incident.acknowledged
    evaluator.update(voltage(2, 22))
    evaluator.update(voltage(3, None))
    evaluator.update(voltage(4, math.nan))
    unknown = evaluator.incidents()[0]
    assert unknown.incident.ended_s is None and unknown.incident.acknowledged
    assert unknown.data_state == "unknown" and unknown.last_value is None
    assert unknown.unknown_since_s == 3 and unknown.last_valid_s == 2
    assert unknown.incident.peak_value == 21 and unknown.peak_severity == "critical"
    evaluator.update(voltage(5, 24))
    closed = evaluator.incidents()[0]
    assert closed.incident.id == incident_id and closed.incident.acknowledged
    assert closed.end_reason == "recovered" and closed.incident.ended_s == 5
    assert closed.incident.duration_s == 5 and closed.has_unknown_gap
    assert closed.data_state == "known" and closed.last_value == 24
    assert evaluator.incidents(active_only=True) == ()
    assert evaluator.counters().recovered_total == 1


@pytest.mark.parametrize("missing", [None, math.nan, math.inf, -math.inf, "invalid", True])
def test_unknown_numeric_values_neither_open_nor_recover(missing):
    evaluator = IncrementalIncidentEvaluator([VOLTAGE], session_id="test")
    evaluator.update(voltage(0, missing))
    assert evaluator.incidents() == ()
    evaluator.update(voltage(1, 0))  # A real zero is critical, never missing.
    evaluator.update(voltage(2, missing))
    active = evaluator.incidents(active_only=True)[0]
    assert active.incident.peak_value == 0 and active.data_state == "unknown"
    assert evaluator.counters().recovered_total == 0


def test_boolean_rule_requires_an_explicit_recovery():
    evaluator = IncrementalIncidentEvaluator([SAFE], session_id="test")
    evaluator.update(frame(**{"power.safe_return_available": None}))
    assert evaluator.incidents() == ()
    evaluator.update(frame(1, **{"power.safe_return_available": False}))
    evaluator.update(frame(2, **{"power.safe_return_available": None}))
    assert evaluator.counters().active_unknown == 1
    evaluator.update(frame(3, **{"power.safe_return_available": True}))
    assert evaluator.incidents()[0].end_reason == "recovered"


def test_bounded_archives_and_warnings_never_evict_active_incidents():
    evaluator = IncrementalIncidentEvaluator([VOLTAGE, SAFE], session_id="test",
                                             closed_limit=2, warning_limit=2)
    evaluator.update(frame(**{"power.safe_return_available": False}))
    persistent = evaluator.incidents()[0].incident.id
    evaluator.acknowledge(persistent)
    closed_ids = []
    for index in range(20):
        evaluator.update(voltage(index * 2 + 1, 20))
        closed_ids.append(next(r.incident.id for r in evaluator.incidents(active_only=True)
                               if r.incident.rule_id == "voltage"))
        evaluator.update(voltage(index * 2 + 2, 24))
        evaluator.note_warning(f"warning-{index}", "x" * 1000, index * 2 + 2)
    counts = evaluator.counters()
    assert len(set(closed_ids)) == 20
    assert counts.opened_total == 21 and counts.recovered_total == 20
    assert counts.closed_retained == 2 and counts.closed_evicted_total == 18
    assert counts.active_total == counts.active_unknown == 1
    assert counts.warnings_retained == 2 and counts.warnings_evicted_total > 0
    assert all(len(w.message) <= 512 for w in evaluator.warnings())
    active = evaluator.incidents(active_only=True)[0]
    assert active.incident.id == persistent and active.incident.acknowledged
    assert active.incident.ended_s is None
    with pytest.raises(KeyError):
        evaluator.acknowledge(closed_ids[0])
    evaluator.note_warning("warning-19", "updated", 41)
    assert len(evaluator.warnings()) == 2


def test_epoch_interrupts_instead_of_claiming_recovery_and_ids_are_not_reused():
    evaluator = IncrementalIncidentEvaluator([VOLTAGE], session_id="test")
    evaluator.update(voltage(10, 20))
    old_id = evaluator.incidents()[0].incident.id
    evaluator.acknowledge(old_id)
    evaluator.start_epoch("test-r1", ended_s=12)
    old = evaluator.incidents()[0]
    assert old.session_id == "test" and old.end_reason == "session_reset"
    assert old.incident.ended_s == 12 and old.incident.acknowledged
    assert evaluator.counters().recovered_total == 0
    assert evaluator.counters().interrupted_total == 1
    evaluator.update(frame(0, session="test-r1", **{"power.battery_voltage_v": 20}))
    new = evaluator.incidents(active_only=True)[0]
    assert new.incident.id != old_id and not new.incident.acknowledged
    assert new.session_id == "test-r1"


RULES = load_rules(Settings().thresholds_path)


@pytest.mark.parametrize("rule", RULES, ids=lambda r: r["id"])
def test_live_rule_decisions_match_playback_at_boundaries(rule):
    if rule["comparison"] == "is_false":
        values = [False, True]
    else:
        values = [0, -100, 100]
        for level in ("warning", "critical"):
            value = rule[level]
            values.extend([value - 0.01, value, value + 0.01, -value])
    for value in values:
        sample = frame(**{rule["path"]: value})
        evaluator = IncrementalIncidentEvaluator([rule], session_id="test")
        evaluator.update(sample)
        expected = evaluate_incidents([sample], [rule])
        actual = evaluator.incidents(active_only=True)
        assert len(actual) == len(expected)
        if actual:
            assert actual[0].incident.severity == expected[0].severity
            assert actual[0].incident.threshold_text == expected[0].threshold_text
            assert actual[0].incident.peak_value == expected[0].peak_value


def test_live_intervals_match_playback_for_known_constant_severity():
    frames = [voltage(i, value) for i, value in enumerate([24, 22, 22, 24, 21, 21, 24])]
    evaluator = IncrementalIncidentEvaluator([VOLTAGE], session_id="test")
    for sample in frames:
        evaluator.update(sample)
    expected = evaluate_incidents(frames, [VOLTAGE])
    actual = evaluator.incidents()
    assert [(r.incident.started_s, r.incident.ended_s, r.incident.severity) for r in actual] == [
        (r.started_s, r.ended_s, r.severity) for r in expected]


@pytest.mark.parametrize("capacity", [1, 2, 7])
def test_incremental_metrics_match_playback_over_retained_window(capacity):
    rng = random.Random(21)
    metrics = RollingWindowMetrics(capacity)
    history = []
    for i in range(80):
        values = {path: rng.choice([None, 0, -3.5, 2, 11.25]) for path in METRIC_PATHS.values()}
        values["power.energy_consumed_wh"] = rng.choice([None, 0, float(i)])
        sample = frame(i, **values)
        metrics.append(sample)
        history = (history + [sample])[-capacity:]
        expected = calculate_metrics(history)
        current = metrics.snapshot()
        assert current.scope == "retained_window" and current.frame_count == len(history)
        assert current.start_elapsed_s == history[0].elapsed_s and current.end_elapsed_s == i
        assert current.reported_energy_consumed_wh == expected.pop("energy_consumed_wh")
        for name in expected:
            for stat, value in expected[name].items():
                assert current.statistics[name][stat] == (pytest.approx(value) if value is not None else None)
    current.statistics["battery_voltage_v"]["min"] = 999
    current.valid_counts.clear()
    assert metrics.snapshot().statistics["battery_voltage_v"]["min"] != 999
    assert len(metrics.snapshot().valid_counts) == len(METRIC_PATHS)


def test_metrics_preserve_zero_expire_extremes_and_ignore_nonfinite_values():
    metrics = RollingWindowMetrics(2)
    metrics.append(voltage(0, 100))
    metrics.append(voltage(1, 0))
    assert metrics.snapshot().statistics["battery_voltage_v"] == dict(min=0, mean=50, max=100)
    metrics.append(voltage(2, math.nan))
    current = metrics.snapshot()
    assert current.statistics["battery_voltage_v"] == dict(min=0, mean=0, max=0)
    assert current.valid_counts["battery_voltage_v"] == 1
    metrics.append(voltage(3, math.inf))
    assert metrics.snapshot().statistics["battery_voltage_v"] == dict(min=None, mean=None, max=None)
    metrics.clear()
    assert metrics.snapshot().frame_count == 0
    metrics.append(voltage(0, 1))  # New epoch may restart elapsed time.
    with pytest.raises(ValueError):
        metrics.append(voltage(-1, 1))


def test_metric_sum_handles_cancellation_when_the_oldest_sample_is_removed():
    metrics = RollingWindowMetrics(3)
    for i, value in enumerate([1e16, 1, -1e16]):
        metrics.append(voltage(i, value))
    assert metrics.snapshot().statistics["battery_voltage_v"]["mean"] == pytest.approx(1 / 3)
    metrics.append(voltage(3, 0))
    assert metrics.snapshot().statistics["battery_voltage_v"]["mean"] == pytest.approx((-1e16 + 1) / 3)


def test_live_observes_excursions_between_publications_and_keeps_acknowledgment():
    assert LiveDashboardSession is LiveMavlinkSession
    clock, session = live()
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "SYS_STATUS", voltage_battery=24000)
    session.publish_due()
    clock.advance(0.05)
    feed(session, clock, "SYS_STATUS", voltage_battery=22000)
    opened = session.incidents(active_only=True)[0]
    session.acknowledge_incident(opened.incident.id)
    clock.advance(0.05)
    feed(session, clock, "SYS_STATUS", voltage_battery=21000)
    assert session.incidents()[0].incident.id == opened.incident.id
    clock.advance(0.05)
    feed(session, clock, "SYS_STATUS", voltage_battery=24000)
    closed = session.incidents()[0]
    assert closed.end_reason == "recovered" and closed.incident.acknowledged
    assert closed.incident.ended_s == pytest.approx(0.15)
    assert session.counters.frames_published == 1
    assert session.metrics().statistics["battery_voltage_v"]["min"] == 24


def test_expiration_fallback_and_reconnection_never_invent_recovery():
    clock, session = live(mavlink_battery_timeout_s=0.5, mavlink_system_timeout_s=0.2,
                           mavlink_heartbeat_timeout_s=1)
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "BATTERY_STATUS", voltages=[21000] + [65535] * 9)
    incident_id = session.incidents()[0].incident.id
    session.acknowledge_incident(incident_id)
    clock.advance(0.2)
    feed(session, clock, "SYS_STATUS", voltage_battery=24000)
    clock.advance(0.3)
    unknown = session.snapshot().incidents[0]
    assert unknown.data_state == "unknown" and unknown.incident.ended_s is None
    clock.advance(0.5)
    assert session.snapshot().state == "disconnected"
    feed(session, clock, "HEARTBEAT")
    assert session.incidents()[0].data_state == "unknown"
    assert session.incidents()[0].incident.id == incident_id
    feed(session, clock, "SYS_STATUS", voltage_battery=24000)
    closed = session.incidents()[0]
    assert closed.end_reason == "recovered" and closed.has_unknown_gap
    assert closed.incident.acknowledged and session.counters.reconnections == 1


def test_fresh_alternative_can_confirm_recovery_after_preferred_message_expires():
    clock, session = live(mavlink_battery_timeout_s=0.5, mavlink_system_timeout_s=1)
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "BATTERY_STATUS", voltages=[21000] + [65535] * 9)
    clock.advance(0.25)
    feed(session, clock, "SYS_STATUS", voltage_battery=24000)
    assert len(session.incidents(active_only=True)) == 1
    clock.advance(0.25)
    closed = session.snapshot().incidents[0]
    assert closed.end_reason == "recovered" and closed.last_value == 24


def test_reconnection_without_intermediate_poll_records_unknown_gap():
    clock, session = live(mavlink_heartbeat_timeout_s=1, mavlink_system_timeout_s=10)
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "SYS_STATUS", voltage_battery=21000)
    clock.advance(2)
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "SYS_STATUS", voltage_battery=24000)
    assert session.incidents()[0].has_unknown_gap
    assert session.incident_counters().recovered_total == 1


def test_live_metrics_retention_snapshots_and_lifetime_counters_are_separate():
    clock, session = live(mavlink_history_limit=2, mavlink_incident_limit=2)
    assert session.snapshot().incidents == ()
    assert session.metrics().frame_count == 0
    for index, millivolts in enumerate([20000, 24000, 22000, 24000, 21000, 24000]):
        clock.now = index * 0.25
        feed(session, clock, "HEARTBEAT")
        feed(session, clock, "SYS_STATUS", voltage_battery=millivolts)
        view = session.publish_due()
        assert view.metrics.frame_count == min(index + 1, 2)
    assert session.metrics().statistics["battery_voltage_v"] == dict(min=21, mean=22.5, max=24)
    assert view.counters.frames_published == 6 and view.counters.frames_retained == 2
    assert view.counters.messages_received == 12
    assert view.incident_counters.opened_total == view.incident_counters.recovered_total == 3
    assert view.incident_counters.closed_retained == 2
    assert view.incident_counters.closed_evicted_total == 1
    assert len(session.warnings()) <= 2
    view.incidents[0].incident.acknowledged = True
    view.metrics.statistics.clear()
    view.incident_counters.active_by_severity.clear()
    assert not session.incidents()[0].incident.acknowledged
    assert session.metrics().frame_count == len(session.history()) == 2
    assert len(session.metrics().statistics) == 10
    assert len(session.snapshot().incident_counters.active_by_severity) == 3


def test_confirmed_restart_interrupts_incidents_clears_window_and_preserves_totals():
    clock, session = live(mavlink_gps_timeout_s=30, mavlink_system_timeout_s=30)
    core(session, clock, boot=120000)  # 12V triggers existing voltage rule.
    old_id = session.incidents()[0].incident.id
    session.acknowledge_incident(old_id)
    session.publish_due()
    reset_evidence(session, clock)
    clock.advance(0.1)
    feed(session, clock, "HEARTBEAT")
    view = session.snapshot()
    assert view.session_id == "SITL-r1" and view.metrics.frame_count == 0
    assert view.incident_counters.interrupted_total == 1
    assert view.incident_counters.recovered_total == 0
    old = view.incidents[0]
    assert old.incident.id == old_id and old.incident.acknowledged
    assert old.session_id == "SITL" and old.end_reason == "session_reset"
    assert old.incident.ended_s > 0 and view.frame.elapsed_s == 0
    feed(session, clock, "SYS_STATUS", voltage_battery=12000)
    new = session.incidents(active_only=True)[0]
    assert new.session_id == "SITL-r1" and new.incident.id != old_id
    assert not new.incident.acknowledged
    assert session.incident_counters().opened_total == 2
    publication = session.publish_due()
    assert publication.metrics.frame_count == 1 and publication.counters.frames_published == 2


@pytest.mark.parametrize("action", ["fail", "close"])
def test_error_and_close_preserve_unresolved_incidents_as_unknown(action):
    clock, session = live()
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "SYS_STATUS", voltage_battery=21000)
    if action == "fail":
        session.fail("socket failure")
    else:
        session.close()
    record = session.incidents()[0]
    assert record.data_state == "unknown" and record.incident.ended_s is None
    assert session.incident_counters().recovered_total == 0


def test_default_session_loads_existing_thresholds_without_optional_mavlink():
    clock = Clock()
    session = LiveDashboardSession(Settings(source="mavlink"), clock=clock, utc_clock=lambda: UTC)
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "GPS_RAW_INT", satellites_visible=0, fix_type=0)
    rules = {r.incident.rule_id: r.incident.severity for r in session.incidents()}
    assert rules == {"gps_satellites_low": "critical", "gps_fix_degraded": "critical"}


def test_evaluator_owns_rules_and_rejects_ambiguous_configuration():
    rules = [dict(VOLTAGE)]
    evaluator = IncrementalIncidentEvaluator(rules, session_id="test")
    rules[0]["critical"] = -100
    evaluator.update(voltage(0, 20))
    assert evaluator.incidents()[0].incident.severity == "critical"
    for invalid in ([VOLTAGE, VOLTAGE], [dict(VOLTAGE, comparison="invalid")],
                    [dict(VOLTAGE, critical=math.nan)]):
        with pytest.raises(ValueError):
            IncrementalIncidentEvaluator(invalid, session_id="test")

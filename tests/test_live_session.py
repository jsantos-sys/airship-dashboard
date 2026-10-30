"""Deterministic session tests: simulated clocks/envelopes, no sockets or SITL."""

import asyncio
from datetime import datetime, timezone
import math
from pathlib import Path
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from airship_dashboard.config import Settings
from airship_dashboard.live_session import LiveMavlinkSession
from airship_dashboard.mavlink_adapter import MavlinkAdapter
from airship_dashboard.mavlink_receiver import ReceivedMavlinkMessage, ReceiverClosed, ReceiverError, ReceiverStats


UTC = datetime(2026, 10, 29, 12, tzinfo=timezone.utc)
PEER = ("127.0.0.1", 14551)


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Message(SimpleNamespace):
    def get_type(self):
        return self.kind

    def get_srcSystem(self):
        return self.system

    def get_srcComponent(self):
        return self.component


DEFAULTS = {
    "HEARTBEAT": dict(base_mode=1, custom_mode=0, type=2, autopilot=3, system_status=4),
    "ATTITUDE": dict(roll=0, pitch=0, yaw=0, rollspeed=0, pitchspeed=0, yawspeed=0),
    "GLOBAL_POSITION_INT": dict(lat=0, lon=0, alt=0, relative_alt=0, vx=0, vy=0, vz=0, hdg=0),
    "GPS_RAW_INT": dict(fix_type=3, satellites_visible=10, eph=90, lat=0, lon=0, alt=0, vel=0),
    "SYS_STATUS": dict(load=0, voltage_battery=12000, current_battery=0, battery_remaining=80,
                       onboard_control_sensors_present=0, onboard_control_sensors_enabled=0,
                       onboard_control_sensors_health=0, errors_comm=0),
    "BATTERY_STATUS": dict(id=0, voltages=[24000] + [65535] * 9, current_battery=100,
                           battery_remaining=70, temperature=2000, energy_consumed=3600),
    "VFR_HUD": dict(airspeed=99, groundspeed=7, heading=90, alt=50, climb=0, throttle=0),
}


def envelope(clock, kind, *, received=None, system=1, component=1, **fields):
    values = {**DEFAULTS.get(kind, {}), **fields}
    return ReceivedMavlinkMessage(Message(kind=kind, system=system, component=component, **values),
                                  clock() if received is None else received, PEER)


def make_session(**config):
    clock = Clock()
    session = LiveMavlinkSession(Settings(source="mavlink", **config), clock=clock,
                                 utc_clock=lambda: UTC, session_id="SITL")
    return clock, session


def feed(session, clock, kind, **fields):
    return session.ingest(envelope(clock, kind, **fields))


def core(session, clock, *, boot=None, lat=0):
    assert feed(session, clock, "HEARTBEAT")
    assert feed(session, clock, "ATTITUDE", **({"time_boot_ms": boot} if boot is not None else {}))
    assert feed(session, clock, "GPS_RAW_INT", lat=lat)
    assert feed(session, clock, "GLOBAL_POSITION_INT", lat=lat,
                **({"time_boot_ms": boot} if boot is not None else {}))
    assert feed(session, clock, "SYS_STATUS")


def test_waiting_has_no_fictitious_frames_or_unbounded_history():
    clock, session = make_session()
    view = session.snapshot()
    assert view.state == "waiting" and view.frame is None
    assert all(item.status == "never" and item.age_s is None for item in view.validity.values())
    assert session.publish_due().frame is None
    assert session.publish_due() is None
    clock.advance(100)
    assert session.publish_due().state == "waiting"
    assert session.counters.publications == 2
    assert session.counters.frames_published == session.counters.frames_retained == 0
    assert session.history() == session.trajectory() == ()


def test_heartbeat_establishes_link_without_inventing_measurements():
    clock, session = make_session()
    assert feed(session, clock, "HEARTBEAT")
    view = session.snapshot()
    assert view.state == "degraded"
    assert view.frame.state.connected is True
    assert view.frame.state.armed is False
    assert view.frame.navigation.latitude is view.frame.power.battery_voltage_v is None
    assert view.frame.attitude.angular_velocity_dps == [None, None, None]
    assert view.heartbeat_age_s == 0
    assert view.frame.timestamp_utc == UTC.isoformat()
    assert session.counters.frames_published == 0


def test_connected_core_preserves_zero_values_and_separates_counters():
    clock, session = make_session()
    core(session, clock)
    view = session.publish_due()
    assert view.state == "connected"
    frame = view.frame
    assert frame.navigation.latitude == frame.navigation.longitude == frame.navigation.altitude_msl_m == 0
    assert frame.navigation.groundspeed_mps == frame.power.battery_current_a == frame.system.data_age_ms == 0
    assert frame.attitude.roll_deg == frame.attitude.pitch_deg == 0
    assert frame.attitude.yaw_deg == 90
    assert frame.navigation.airspeed_mps is None
    assert view.counters.messages_received == 5
    assert view.counters.frames_published == view.counters.frames_retained == 1
    assert session.trajectory()[0].point.altitude_m == 0
    assert session.snapshot().counters == view.counters


def test_partial_expiration_uses_recent_gps_before_applying_priorities():
    clock, session = make_session(mavlink_position_timeout_s=1)
    core(session, clock)
    feed(session, clock, "GPS_RAW_INT", lat=380000000, lon=-90000000, alt=12000)
    assert session.snapshot().frame.navigation.latitude == 0  # Valid primary zero.
    clock.advance(1)
    view = session.snapshot()
    assert view.validity["GLOBAL_POSITION_INT"].status == "stale"
    assert view.validity["GPS_RAW_INT"].status == "fresh"
    assert (view.frame.navigation.latitude, view.frame.navigation.longitude) == (38, -9)
    assert view.frame.navigation.altitude_msl_m == 12
    assert view.frame.navigation.heading_deg is None
    assert view.state == "connected"  # Alternative position still satisfies the data contract.
    clock.advance(1)
    assert session.snapshot().state == "degraded"  # Attitude expired, heartbeat did not.


def test_altitude_fallback_chain_never_reuses_expired_values():
    clock, session = make_session(mavlink_position_timeout_s=1)
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "GPS_RAW_INT", alt=100000)
    feed(session, clock, "VFR_HUD", alt=50)
    feed(session, clock, "GLOBAL_POSITION_INT", alt=0)
    assert session.snapshot().frame.navigation.altitude_msl_m == 0
    clock.advance(1)
    assert session.snapshot().frame.navigation.altitude_msl_m == 50
    clock.advance(1)
    assert session.snapshot().frame.navigation.altitude_msl_m == 100
    clock.advance(2)
    feed(session, clock, "HEARTBEAT")
    clock.advance(1)
    assert session.snapshot().frame.navigation.altitude_msl_m is None


def test_battery_and_sys_status_fallback_expire_together_with_their_evidence():
    clock, session = make_session(mavlink_battery_timeout_s=1, mavlink_system_timeout_s=3)
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "SYS_STATUS", current_battery=200)
    feed(session, clock, "BATTERY_STATUS", current_battery=300)
    assert session.snapshot().frame.power.battery_voltage_v == 24
    clock.advance(1)
    power = session.snapshot().frame.power
    assert (power.battery_voltage_v, power.battery_current_a, power.battery_remaining_pct) == (12, 2, 80)
    assert power.battery_power_w == 24
    clock.advance(2)
    power = session.snapshot().frame.power
    assert all(value is None for value in power.model_dump().values())


def test_airspeed_loses_health_evidence_when_sys_status_expires_before_hud():
    clock = Clock()
    session = LiveMavlinkSession(Settings(source="mavlink", mavlink_system_timeout_s=0.5),
        clock=clock, utc_clock=lambda: UTC, airspeed_sensor_confirmed=True)
    feed(session, clock, "HEARTBEAT")
    feed(session, clock, "SYS_STATUS", onboard_control_sensors_present=16,
         onboard_control_sensors_enabled=16, onboard_control_sensors_health=16)
    feed(session, clock, "VFR_HUD", airspeed=0, groundspeed=7)
    assert session.snapshot().frame.navigation.airspeed_mps == 0
    clock.advance(0.5)
    nav = session.snapshot().frame.navigation
    assert nav.airspeed_mps is None
    assert nav.groundspeed_mps == 7


def test_session_copies_configuration_and_uses_selected_vehicle_and_battery():
    clock = Clock()
    settings = Settings(source="mavlink", mavlink_system_id=42, mavlink_component_id=191,
                        mavlink_battery_id=2, mavlink_history_limit=1)
    session = LiveMavlinkSession(settings, clock=clock, utc_clock=lambda: UTC)
    settings.mavlink_system_id = 1
    settings.mavlink_heartbeat_timeout_s = 0
    settings.mavlink_history_limit = 100
    assert not feed(session, clock, "HEARTBEAT")
    assert feed(session, clock, "HEARTBEAT", system=42, component=191)
    assert feed(session, clock, "BATTERY_STATUS", system=42, component=191, id=2)
    session.publish_due()
    clock.advance(0.25)
    view = session.publish_due()
    assert view.frame.power.battery_voltage_v == 24
    assert view.frame.state.connected
    assert view.counters.frames_retained == 1


@pytest.mark.parametrize("kind,group", [("HEARTBEAT", "heartbeat"), ("ATTITUDE", "attitude"),
    ("GLOBAL_POSITION_INT", "position"), ("GPS_RAW_INT", "gps"), ("BATTERY_STATUS", "battery"),
    ("SYS_STATUS", "system"), ("VFR_HUD", "hud")])
def test_every_configured_timeout_is_used_at_its_exact_boundary(kind, group):
    clock, session = make_session(**{f"mavlink_{group}_timeout_s": 0.5})
    core(session, clock)
    feed(session, clock, "BATTERY_STATUS")
    feed(session, clock, "VFR_HUD")
    assert session.snapshot().validity[kind].status == "fresh"
    clock.advance(0.5)
    assert session.snapshot().validity[kind].status != "fresh"


def test_heartbeat_does_not_refresh_sensor_timestamps():
    clock, session = make_session()
    core(session, clock)
    clock.advance(2)
    feed(session, clock, "HEARTBEAT")
    view = session.snapshot()
    assert view.state == "degraded"
    assert view.frame.attitude.roll_deg is None
    assert view.frame.system.data_age_ms == 2000
    assert view.validity["ATTITUDE"].age_s == 2
    assert view.heartbeat_age_s == 0


def test_processing_old_backlog_does_not_make_it_fresh_and_future_times_are_rejected():
    clock, session = make_session()
    core(session, clock)
    clock.advance(2)
    assert not feed(session, clock, "ATTITUDE", received=0, roll=1)
    assert not feed(session, clock, "ATTITUDE", received=3, roll=1)
    view = session.snapshot()
    assert view.frame.attitude.roll_deg is None
    assert view.validity["ATTITUDE"].age_s == 2
    assert view.counters.messages_ignored == 2


def test_older_arrival_for_one_type_cannot_overwrite_newer_observation():
    clock, session = make_session()
    core(session, clock)
    clock.advance(1)
    feed(session, clock, "ATTITUDE", roll=0.5)
    clock.advance(0.5)
    assert not feed(session, clock, "ATTITUDE", received=0.5, roll=1)
    view = session.snapshot()
    assert view.frame.attitude.roll_deg == pytest.approx(math.degrees(0.5))
    assert view.validity["ATTITUDE"].age_s == 0.5


def test_loss_invalidates_all_data_and_reconnect_cannot_resurrect_long_lived_cache():
    clock, session = make_session(mavlink_gps_timeout_s=30, mavlink_battery_timeout_s=30,
                                  mavlink_system_timeout_s=30)
    core(session, clock)
    feed(session, clock, "BATTERY_STATUS")
    session.publish_due()
    clock.advance(5)
    view = session.snapshot()
    assert view.state == "disconnected"
    assert view.frame.state.connected is False
    assert view.frame.state.armed is None
    assert view.frame.navigation.latitude is view.frame.power.battery_voltage_v is None
    assert view.validity["BATTERY_STATUS"].status == "invalidated"
    clock.advance(1)
    assert not feed(session, clock, "GPS_RAW_INT")  # No fresh heartbeat yet.
    assert feed(session, clock, "HEARTBEAT")
    view = session.snapshot()
    assert view.state == "degraded"
    assert view.frame.power.battery_voltage_v is view.frame.navigation.latitude is None
    assert view.frame.system.data_age_ms is None
    assert view.counters.reconnections == 1
    assert len(session.history()) == 1
    assert not feed(session, clock, "GPS_RAW_INT", received=5.9)  # Queued before reconnect.
    core(session, clock)
    assert session.publish_due().state == "connected"
    assert session.trajectory()[-1].segment > session.trajectory()[0].segment


def test_reconnect_detects_loss_even_if_no_snapshot_was_requested_in_between():
    clock, session = make_session(mavlink_gps_timeout_s=30)
    core(session, clock)
    clock.advance(6)
    feed(session, clock, "HEARTBEAT")
    view = session.snapshot()
    assert view.counters.reconnections == 1
    assert view.frame.navigation.latitude is None
    assert view.session_id == "SITL"


def test_measurements_before_first_heartbeat_and_other_sources_are_ignored():
    clock, session = make_session()
    assert not feed(session, clock, "GPS_RAW_INT")
    assert not feed(session, clock, "HEARTBEAT", autopilot=8)
    assert not feed(session, clock, "HEARTBEAT", system=2)
    assert not feed(session, clock, "HEARTBEAT", component=2)
    assert session.snapshot().state == "waiting"
    assert feed(session, clock, "HEARTBEAT")
    assert not feed(session, clock, "BATTERY_STATUS", id=1)
    assert not feed(session, clock, "UNSUPPORTED")
    assert session.snapshot().validity["BATTERY_STATUS"].status == "never"
    assert session.snapshot().frame.navigation.latitude is None


def test_rate_limits_publications_and_skips_missed_slots_instead_of_bursting():
    clock, session = make_session()
    core(session, clock)
    assert session.publish_due().frame.sequence == 0
    assert session.publish_due() is None
    clock.advance(0.249)
    assert session.publish_due() is None
    clock.advance(0.001)
    assert session.publish_due().frame.sequence == 1
    clock.advance(0.75)
    assert session.publish_due().frame.sequence == 2
    assert session.publish_due() is None
    assert session.counters.frames_published == 3
    assert session.counters.messages_received == 5


@pytest.mark.parametrize("hz", [2, 4, 10])
def test_configured_publication_frequency(hz):
    clock, session = make_session(mavlink_publish_hz=hz)
    feed(session, clock, "HEARTBEAT")
    for index in range(5):
        view = session.publish_due()
        assert view.frame.sequence == index
        assert session.publish_due() is None
        clock.advance(1 / hz)


def test_history_trajectory_and_snapshot_copies_are_bounded_and_independent():
    clock, session = make_session(mavlink_history_limit=3, mavlink_route_limit=2)
    for index in range(20):
        core(session, clock, lat=index * 10000)
        view = session.publish_due()
        view.frame.navigation.latitude = 99
        clock.advance(0.25)
    assert session.counters.frames_published == 20
    assert session.counters.frames_retained == 3
    assert session.counters.messages_received == 100
    assert [frame.sequence for frame in session.history()] == [17, 18, 19]
    assert len(session.trajectory()) == 2
    history = session.history()
    history[-1].navigation.latitude = 99
    trajectory = session.trajectory()
    trajectory[-1].point.latitude = 99
    assert session.history()[-1].navigation.latitude == pytest.approx(0.019)
    assert session.trajectory()[-1].point.latitude == pytest.approx(0.019)


def test_stationary_route_is_not_duplicated_and_partial_positions_never_make_a_route():
    clock, session = make_session()
    core(session, clock)
    for _ in range(3):
        session.publish_due()
        clock.advance(0.25)
    assert len(session.trajectory()) == 1
    feed(session, clock, "GLOBAL_POSITION_INT", lat=None, lon=20000000)
    feed(session, clock, "GPS_RAW_INT", lat=10000000, lon=None)
    view = session.publish_due()
    assert view.frame.navigation.latitude is view.frame.navigation.longitude is None
    assert view.frame.route_point is None
    assert len(session.trajectory()) == 1
    clock.advance(0.25)
    feed(session, clock, "GPS_RAW_INT", lat=0, lon=0, alt=0)
    session.publish_due()
    assert len(session.trajectory()) == 2
    assert session.trajectory()[0].segment != session.trajectory()[1].segment


def test_out_of_order_boot_sample_is_ignored_without_refreshing_age_or_restarting():
    clock, session = make_session()
    core(session, clock, boot=120000)
    clock.advance(1)
    assert not feed(session, clock, "ATTITUDE", time_boot_ms=119900, roll=1)
    view = session.snapshot()
    assert view.frame.attitude.roll_deg == 0
    assert view.validity["ATTITUDE"].age_s == 1
    assert view.counters.out_of_order == 1
    assert view.counters.restarts == 0
    clock.advance(1)
    assert not feed(session, clock, "ATTITUDE", time_boot_ms=120000, roll=1)
    assert session.snapshot().frame.attitude.roll_deg is None


def test_32_bit_boot_counter_wrap_is_forward_progress_not_a_restart():
    clock, session = make_session()
    core(session, clock, boot=2**32 - 500)
    clock.advance(1)
    assert feed(session, clock, "ATTITUDE", time_boot_ms=500, roll=0.5)
    assert feed(session, clock, "GLOBAL_POSITION_INT", time_boot_ms=500)
    assert session.snapshot().frame.attitude.roll_deg == pytest.approx(math.degrees(0.5))
    assert session.counters.restarts == 0


def reset_evidence(session, clock, *, global_boot=1000):
    clock.advance(0.5)
    assert not feed(session, clock, "ATTITUDE", time_boot_ms=1000, roll=0.5)
    assert not feed(session, clock, "GLOBAL_POSITION_INT", time_boot_ms=global_boot, lat=10000000)
    clock.advance(0.1)
    assert not feed(session, clock, "ATTITUDE", time_boot_ms=1100, roll=0.5)
    assert not feed(session, clock, "GLOBAL_POSITION_INT", time_boot_ms=global_boot + 100, lat=10000000)


def test_confirmed_restart_requires_two_progressing_streams_and_new_heartbeat():
    clock, session = make_session(mavlink_gps_timeout_s=30, mavlink_system_timeout_s=30)
    core(session, clock, boot=120000)
    session.publish_due()
    reset_evidence(session, clock)
    assert session.counters.restarts == 0
    assert session.snapshot().validity["ATTITUDE"].status == "quarantined"
    clock.advance(0.1)
    assert feed(session, clock, "HEARTBEAT")
    view = session.snapshot()
    assert view.session_id == "SITL-r1"
    assert view.counters.restarts == 1
    assert view.counters.frames_published == 1
    assert view.counters.frames_retained == 0
    assert session.trajectory() == ()
    assert view.frame.elapsed_s == 0
    assert view.frame.navigation.latitude == 1
    assert view.frame.attitude.roll_deg == pytest.approx(math.degrees(0.5))
    assert view.frame.power.battery_voltage_v is view.frame.navigation.satellites is None
    assert view.state == "degraded"
    publication = session.publish_due()
    assert publication.frame.sequence == 0
    assert publication.counters.frames_published == 2
    assert session.history()[0].session_id == "SITL-r1"


def test_repeated_single_stream_reset_samples_do_not_confirm_restart():
    clock, session = make_session()
    core(session, clock, boot=120000)
    clock.advance(0.1)
    for value in (1000, 1100, 1200):
        assert not feed(session, clock, "ATTITUDE", time_boot_ms=value)
        clock.advance(0.1)
    feed(session, clock, "HEARTBEAT")
    assert session.counters.restarts == 0
    assert session.snapshot().frame.attitude.roll_deg is None


def test_duplicate_reset_packets_do_not_count_as_progress():
    clock, session = make_session()
    core(session, clock, boot=120000)
    clock.advance(0.1)
    for _ in range(3):
        feed(session, clock, "ATTITUDE", time_boot_ms=1000)
        feed(session, clock, "GLOBAL_POSITION_INT", time_boot_ms=1000)
        clock.advance(0.1)
    feed(session, clock, "HEARTBEAT")
    assert session.counters.restarts == 0


def test_inconsistent_new_boot_timelines_do_not_confirm_restart():
    clock, session = make_session()
    core(session, clock, boot=120000)
    reset_evidence(session, clock, global_boot=10000)
    clock.advance(0.1)
    feed(session, clock, "HEARTBEAT")
    assert session.counters.restarts == 0


def test_normal_timeline_progress_cancels_suspect_reset_evidence():
    clock, session = make_session()
    core(session, clock, boot=120000)
    reset_evidence(session, clock)
    clock.advance(0.1)
    assert feed(session, clock, "ATTITUDE", time_boot_ms=121000)
    feed(session, clock, "HEARTBEAT")
    assert session.counters.restarts == 0
    assert session.snapshot().validity["ATTITUDE"].status == "fresh"


def test_expired_reset_evidence_does_not_resurrect_old_long_timeout_values():
    clock, session = make_session(mavlink_attitude_timeout_s=10)
    core(session, clock, boot=120000)
    clock.advance(0.1)
    feed(session, clock, "ATTITUDE", time_boot_ms=1000)
    clock.advance(3.9)
    feed(session, clock, "HEARTBEAT")
    clock.advance(1.2)
    view = session.snapshot()
    assert view.validity["ATTITUDE"].status == "invalidated"
    assert view.frame.attitude.roll_deg is None
    assert view.counters.restarts == 0


def test_restart_rejects_queued_old_envelopes_and_immediately_delayed_old_boot_packets():
    clock, session = make_session()
    core(session, clock, boot=120000)
    reset_evidence(session, clock)
    clock.advance(0.1)
    feed(session, clock, "HEARTBEAT")
    clock.advance(0.1)
    assert not feed(session, clock, "GLOBAL_POSITION_INT", time_boot_ms=120000, lat=99000000)
    assert not feed(session, clock, "GLOBAL_POSITION_INT", time_boot_ms=1200, received=0.6, lat=99000000)
    assert session.snapshot().frame.navigation.latitude == 1
    assert feed(session, clock, "ATTITUDE", time_boot_ms=1200)


def test_error_is_explicit_sticky_and_distinct_from_connection_loss():
    clock, session = make_session()
    core(session, clock)
    session.fail(ReceiverError("socket failed"))
    view = session.snapshot()
    assert view.state == "error" and view.error == "ReceiverError: socket failed"
    assert view.frame.state.connected is False
    assert view.frame.navigation.latitude is None
    assert not feed(session, clock, "HEARTBEAT")
    session.close()
    assert session.snapshot().closed
    assert session.publish_due() is None
    with pytest.raises(RuntimeError, match="closed"):
        feed(session, clock, "HEARTBEAT")


@pytest.mark.parametrize("time_value", [math.nan, math.inf, -math.inf, True, None])
def test_invalid_monotonic_clocks_are_rejected(time_value):
    with pytest.raises(ValueError, match="monotonic"):
        LiveMavlinkSession(Settings(), clock=lambda: time_value)


def test_backwards_clock_is_rejected_and_utc_is_anchored_independently():
    clock, session = make_session()
    feed(session, clock, "HEARTBEAT")
    clock.advance(1)
    assert session.snapshot().frame.timestamp_utc == "2026-10-29T12:00:01+00:00"
    clock.now = 0
    with pytest.raises(ValueError, match="backwards"):
        session.snapshot()
    with pytest.raises(ValueError, match="timezone-aware"):
        LiveMavlinkSession(Settings(), utc_clock=lambda: datetime(2026, 10, 29))


def test_adapter_availability_filter_is_pure_and_expiration_precedes_derivation():
    clock = Clock()
    adapter = MavlinkAdapter(airspeed_sensor_confirmed=True)
    for kind in ("HEARTBEAT", "SYS_STATUS", "BATTERY_STATUS", "VFR_HUD"):
        observation = envelope(clock, kind)
        if kind == "SYS_STATUS":
            observation.message.onboard_control_sensors_present = 16
            observation.message.onboard_control_sensors_enabled = 16
            observation.message.onboard_control_sensors_health = 16
        adapter.apply_message(observation.message)
    def view(types=None):
        return adapter.snapshot(timestamp_utc=UTC.isoformat(), available_message_types=types)
    assert view().navigation.airspeed_mps == 99
    assert view().power.battery_voltage_v == 24
    assert view({"SYS_STATUS"}).power.battery_voltage_v == 12
    assert view({"VFR_HUD"}).navigation.airspeed_mps is None
    assert view(set()).power.battery_voltage_v is None
    assert view(set()).state.armed is None
    assert view().power.battery_voltage_v == 24  # Filtering did not mutate offline state.
    adapter.reset()
    assert view().power.battery_voltage_v is None


class FakeReceiver:
    """Receiver interface only: start/close would be a session ownership bug."""

    def __init__(self, drops=0):
        self.running = True
        self.error = None
        self.stats = ReceiverStats(messages_dropped=drops)
        self.queue = asyncio.Queue()
        self.cancelled_reads = 0

    async def start(self):
        raise AssertionError("Session must not start the receiver")

    async def close(self):
        raise AssertionError("Session must not close the receiver")

    async def receive(self):
        try:
            item = await self.queue.get()
        except asyncio.CancelledError:
            self.cancelled_reads += 1
            raise
        if isinstance(item, Exception):
            self.running = False
            raise item
        return item


async def wait_received(session, count):
    async with asyncio.timeout(1):
        while session.counters.messages_received < count:
            await asyncio.sleep(0)


def test_receiver_consumption_is_explicit_counts_drops_once_and_stops_without_closing_receiver():
    async def scenario():
        clock, session = make_session()
        receiver = FakeReceiver(drops=2)
        receiver.queue.put_nowait(envelope(clock, "HEARTBEAT"))
        receiver.queue.put_nowait(envelope(clock, "GPS_RAW_INT"))
        consumer = asyncio.create_task(session.consume(receiver))
        await wait_received(session, 2)
        assert session.counters.receiver_drops == session.counters.receiver_drops == 2
        receiver.stats.messages_dropped = 5
        assert session.counters.receiver_drops == 5
        assert session.publish_due().counters.frames_published == 1
        await asyncio.sleep(0)
        session.close()
        await asyncio.wait_for(consumer, 1)
        assert receiver.running
        assert session.counters.frames_retained == 1
        assert session.counters.receiver_drops == 5
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [ReceiverClosed("closed"), ReceiverError("read failed")])
def test_receiver_termination_propagates_disconnected_or_error_state(failure):
    async def scenario():
        clock, session = make_session()
        receiver = FakeReceiver()
        receiver.queue.put_nowait(envelope(clock, "HEARTBEAT"))
        receiver.queue.put_nowait(failure)
        await asyncio.wait_for(session.consume(receiver), 1)
        view = session.snapshot()
        assert view.state == ("disconnected" if isinstance(failure, ReceiverClosed) else "error")
        assert view.frame.state.connected is False
    asyncio.run(scenario())


def test_consumer_cancellation_is_clean_and_does_not_close_external_receiver():
    async def scenario():
        clock, session = make_session()
        receiver = FakeReceiver()
        receiver.queue.put_nowait(envelope(clock, "HEARTBEAT"))
        consumer = asyncio.create_task(session.consume(receiver))
        await wait_received(session, 1)
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert receiver.running
        assert session.snapshot().state == "disconnected"
    asyncio.run(scenario())


def test_new_receiver_adds_its_drops_without_resetting_session_totals():
    async def scenario():
        clock, session = make_session()
        for drops in (2, 3):
            receiver = FakeReceiver(drops=drops)
            receiver.queue.put_nowait(envelope(clock, "HEARTBEAT"))
            receiver.queue.put_nowait(ReceiverClosed("closed"))
            await session.consume(receiver)
            clock.advance(0.1)
        assert session.counters.receiver_drops == 5
        assert session.counters.receiver_drops == 5
        assert session.counters.messages_received == 2
        assert session.counters.reconnections == 1
    asyncio.run(scenario())


def test_unexpected_consumer_exception_sets_error_and_still_reaches_caller():
    async def scenario():
        _, session = make_session()
        receiver = FakeReceiver()
        receiver.queue.put_nowait(RuntimeError("unexpected receive failure"))
        with pytest.raises(RuntimeError, match="unexpected receive failure"):
            await session.consume(receiver)
        assert session.snapshot().state == "error"
        assert session.snapshot().error == "RuntimeError: unexpected receive failure"
    asyncio.run(scenario())


def test_unstarted_receiver_is_rejected_without_trying_to_open_it():
    async def scenario():
        _, session = make_session()
        receiver = FakeReceiver()
        receiver.running = False
        with pytest.raises(RuntimeError, match="already be started"):
            await session.consume(receiver)
    asyncio.run(scenario())


def test_paced_publication_iterator_uses_injected_sleep_without_any_real_time_wait():
    async def scenario():
        clock, session = make_session(mavlink_history_limit=2)
        core(session, clock)
        delays = []
        async def advance_clock(delay):
            delays.append(delay)
            clock.advance(delay)
        stream = session.publications(sleep=advance_clock)
        outputs = [await anext(stream) for _ in range(5)]
        assert [item.frame.elapsed_s for item in outputs] == [0, 0.25, 0.5, 0.75, 1]
        assert delays == [0.25] * 4
        assert session.counters.frames_published == 5
        assert session.counters.frames_retained == 2
        await stream.aclose()
    asyncio.run(scenario())


def test_slow_publication_consumer_does_not_accumulate_a_backlog():
    async def scenario():
        clock, session = make_session()
        core(session, clock)
        async def advance_clock(delay):
            clock.advance(delay)
        stream = session.publications(sleep=advance_clock)
        await anext(stream)
        clock.advance(2)
        second = await anext(stream)
        assert second.frame.sequence == 1
        assert second.frame.elapsed_s == 2
        assert session.counters.frames_published == 2
        await stream.aclose()
    asyncio.run(scenario())


def test_closing_wakes_a_long_sleeping_publisher_promptly():
    async def scenario():
        _, session = make_session(mavlink_publish_hz=0.001)
        stream = session.publications()
        await anext(stream)
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        session.close()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 1)
    asyncio.run(scenario())


def test_only_one_paced_publisher_may_own_a_session():
    async def scenario():
        _, session = make_session()
        first = session.publications()
        await anext(first)
        second = session.publications()
        with pytest.raises(RuntimeError, match="Only one"):
            await anext(second)
        await first.aclose()
    asyncio.run(scenario())


def test_import_and_construction_start_no_socket_task_or_optional_dependency():
    code = textwrap.dedent("""
        import asyncio
        import builtins
        import socket
        original_import = builtins.__import__
        def guarded_import(name, *args, **kwargs):
            if name == 'pymavlink' or name.startswith('pymavlink.'):
                raise AssertionError('Session must not import pymavlink')
            return original_import(name, *args, **kwargs)
        def forbidden(*args, **kwargs):
            raise AssertionError('Implicit I/O or task creation')
        builtins.__import__ = guarded_import
        socket.socket = forbidden
        asyncio.create_task = forbidden
        from airship_dashboard.config import Settings
        from airship_dashboard.live_session import LiveMavlinkSession
        session = LiveMavlinkSession(Settings(source='mavlink'))
        assert session.snapshot().state == 'waiting'
    """)
    result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr

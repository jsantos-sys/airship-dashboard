"""MAVLink contract tests using decoded-message doubles, without transport."""

import builtins
from itertools import permutations
import math
import socket
from types import SimpleNamespace

import pytest

from airship_dashboard.mavlink_adapter import MavlinkAdapter
from airship_dashboard.models import TelemetryFrame
from airship_dashboard.rosbag_adapter import _apply_message, _new_frame


TIMESTAMP = "2026-10-29T12:00:00+00:00"


def message(kind, **fields):
    return SimpleNamespace(get_type=lambda: kind, **fields)


def snapshot(adapter):
    return adapter.snapshot(timestamp_utc=TIMESTAMP, elapsed_s=2.5,
                            session_id="SITL-TEST", sequence=10)


def test_empty_adapter_has_no_invented_observations_and_serialises():
    frame = snapshot(MavlinkAdapter())
    assert (frame.source, frame.timestamp_utc, frame.session_id, frame.sequence, frame.elapsed_s) == (
        "mavlink", TIMESTAMP, "SITL-TEST", 10, 2.5)
    assert frame.state.connected is False
    for field in ("armed", "guided", "manual_input", "throttle_pct"):
        assert getattr(frame.state, field) is None
    assert frame.state.mode == frame.state.system_status == "UNKNOWN"
    assert all(value is None for key, value in frame.navigation.model_dump().items() if key != "fix_label")
    assert frame.navigation.fix_label == "UNKNOWN"
    assert all(value is None for value in frame.power.model_dump().values())
    assert all(value is None for value in frame.system.model_dump().values())
    assert frame.attitude.angular_velocity_dps == [None, None, None]
    assert frame.attitude.linear_acceleration_mps2 == [None, None, None]
    assert frame.attitude.vibration_mps2 == [None, None, None]
    assert frame.attitude.max_vibration_mps2 is None
    assert frame.attitude.roll_deg is frame.attitude.pitch_deg is frame.attitude.yaw_deg is None
    assert frame.supervisory.fault_status == frame.supervisory.emergency_status == "UNKNOWN"
    assert frame.propulsion.esc == []
    assert frame.route_point is None
    assert TelemetryFrame.model_validate_json(frame.model_dump_json()) == frame


@pytest.mark.parametrize("source", ["demo", "rosbag"])
def test_existing_model_defaults_remain_unchanged(source):
    frame = TelemetryFrame(timestamp_utc=TIMESTAMP, elapsed_s=0, source=source,
                           session_id="LEGACY", sequence=0)
    assert frame.state.armed is frame.state.guided is frame.state.manual_input is False
    assert frame.state.throttle_pct == frame.power.energy_consumed_wh == 0
    assert frame.attitude.angular_velocity_dps == [0, 0, 0]
    assert frame.attitude.linear_acceleration_mps2 == [0, 0, 0]
    assert frame.attitude.vibration_mps2 == [0, 0, 0]
    assert frame.attitude.max_vibration_mps2 == frame.system.data_age_ms == 0
    assert frame.system.diagnostic_ok == frame.system.diagnostic_warning == 0
    assert frame.system.diagnostic_error == frame.system.diagnostic_stale == 0
    assert frame.supervisory.fault_status == "CLEAR"
    assert frame.supervisory.emergency_status == "NORMAL"


@pytest.mark.parametrize("base,armed,guided,manual,mode", [
    (1 | 128 | 8 | 64, True, True, True, "GUIDED"),
    (1, False, False, False, "GUIDED"),
    (0, False, False, False, "UNKNOWN"),
])
def test_heartbeat_flags_and_copter_mode(base, armed, guided, manual, mode):
    adapter = MavlinkAdapter()
    adapter.apply_message(message("HEARTBEAT", base_mode=base, custom_mode=4,
                                  autopilot=3, type=2, system_status=4))
    frame = snapshot(adapter)
    assert frame.state.connected is True
    assert (frame.state.armed, frame.state.guided, frame.state.manual_input) == (armed, guided, manual)
    assert frame.state.mode == mode
    assert frame.state.system_status == "ACTIVE"
    assert frame.state.throttle_pct is None
    assert frame.navigation.latitude is None


@pytest.mark.parametrize("fields,mode", [
    ({"base_mode": 1, "custom_mode": 0, "autopilot": 3, "type": 2}, "STABILIZE"),
    ({"base_mode": 1, "custom_mode": 6, "autopilot": 3, "type": 2}, "RTL"),
    ({"base_mode": 1, "custom_mode": 255, "autopilot": 3, "type": 2}, "CUSTOM(255)"),
    ({"base_mode": 1, "custom_mode": 4, "autopilot": 12, "type": 2}, "UNKNOWN"),
    ({"base_mode": 1, "custom_mode": 4, "autopilot": 3, "type": 1}, "UNKNOWN"),
    ({}, "UNKNOWN"),
])
def test_mode_requires_known_vehicle_firmware_and_fields(fields, mode):
    adapter = MavlinkAdapter()
    adapter.apply_message(message("HEARTBEAT", **fields))
    assert snapshot(adapter).state.mode == mode


@pytest.mark.parametrize("fields", [{"autopilot": 8}, {"type": 6}])
def test_non_vehicle_heartbeats_are_ignored(fields):
    adapter = MavlinkAdapter()
    assert adapter.apply_message(message("HEARTBEAT", **fields)) is False
    assert snapshot(adapter).state.connected is False


def test_gps_fix_quality_raw_position_and_course_is_not_heading():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("GPS_RAW_INT", fix_type=3, satellites_visible=12,
                                  eph=85, lat=387220000, lon=-91390000,
                                  alt=123400, vel=1234, cog=9000))
    nav = snapshot(adapter).navigation
    assert (nav.latitude, nav.longitude, nav.altitude_msl_m) == pytest.approx((38.722, -9.139, 123.4))
    assert (nav.fix_type, nav.fix_label, nav.satellites) == (3, "3D FIX", 12)
    assert nav.hdop == 0.85
    assert nav.groundspeed_mps == 12.34
    assert nav.heading_deg is None


@pytest.mark.parametrize("fix,coordinates,altitude", [(0, False, False), (1, False, False),
                                                     (2, True, False), (3, True, True),
                                                     (None, False, False)])
def test_raw_gps_without_fix_does_not_invent_position(fix, coordinates, altitude):
    adapter = MavlinkAdapter()
    adapter.apply_message(message("GPS_RAW_INT", fix_type=fix, lat=0, lon=0, alt=0, vel=0))
    nav = snapshot(adapter).navigation
    assert nav.latitude == (0 if coordinates else None)
    assert nav.longitude == (0 if coordinates else None)
    assert nav.groundspeed_mps == (0 if coordinates else None)
    assert nav.altitude_msl_m == (0 if altitude else None)
    assert nav.fix_type == fix


def test_gps_sentinels_and_reported_zeros():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("GPS_RAW_INT", fix_type=3, satellites_visible=0, eph=0, vel=0))
    nav = snapshot(adapter).navigation
    assert nav.satellites == nav.hdop == nav.groundspeed_mps == 0
    adapter.apply_message(message("GPS_RAW_INT", fix_type=3, satellites_visible=255, eph=65535, vel=65535))
    nav = snapshot(adapter).navigation
    assert nav.satellites is nav.hdop is nav.groundspeed_mps is None


def test_global_position_scaling_signs_and_route():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("GLOBAL_POSITION_INT", lat=-350000000, lon=1510000000,
                                  alt=-12000, relative_alt=2300, vx=-300, vy=400, vz=-250, hdg=12345))
    frame = snapshot(adapter)
    nav = frame.navigation
    assert (nav.latitude, nav.longitude, nav.altitude_msl_m, nav.relative_altitude_m) == (-35, 151, -12, 2.3)
    assert nav.groundspeed_mps == nav.horizontal_speed_mps == 5
    assert nav.vertical_speed_mps == nav.climb_rate_mps == 2.5
    assert nav.heading_deg == 123.45
    assert frame.route_point.altitude_m == -12
    assert frame.route_point.elapsed_s == 2.5


def test_global_position_zero_is_valid_including_sea_level():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("GLOBAL_POSITION_INT", lat=0, lon=0, alt=0,
                                  relative_alt=15000, vx=0, vy=0, vz=0, hdg=0))
    frame = snapshot(adapter)
    nav = frame.navigation
    assert nav.latitude == nav.longitude == nav.altitude_msl_m == nav.heading_deg == 0
    assert nav.groundspeed_mps == nav.vertical_speed_mps == nav.climb_rate_mps == 0
    assert frame.route_point.altitude_m == 0


def test_partial_global_message_does_not_infer_missing_velocity_or_altitude():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("GLOBAL_POSITION_INT", lat=0, lon=0, vx=300, hdg=65535))
    frame = snapshot(adapter)
    assert frame.navigation.groundspeed_mps is None
    assert frame.navigation.heading_deg is None
    assert frame.navigation.altitude_msl_m is None
    assert frame.route_point is None


def test_attitude_radians_and_angular_rates():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("ATTITUDE", roll=math.pi / 2, pitch=-math.pi / 4,
                                  yaw=-math.pi / 2, rollspeed=0, pitchspeed=math.pi, yawspeed=-math.pi / 2))
    attitude = snapshot(adapter).attitude
    assert (attitude.roll_deg, attitude.pitch_deg, attitude.yaw_deg) == pytest.approx((90, 45, 180))
    assert attitude.angular_velocity_dps == pytest.approx([0, -180, 90])
    assert attitude.linear_acceleration_mps2 == [None, None, None]


@pytest.mark.parametrize("bad", [None, math.nan, math.inf, -math.inf, "invalid", False])
def test_unknown_attitude_replaces_old_values_and_preserves_zero(bad):
    adapter = MavlinkAdapter()
    adapter.apply_message(message("ATTITUDE", roll=1, pitch=1, yaw=1, rollspeed=1))
    adapter.apply_message(message("ATTITUDE", roll=bad, pitch=0, yaw=0, pitchspeed=0))
    attitude = snapshot(adapter).attitude
    assert attitude.roll_deg is attitude.pitch_deg is attitude.yaw_deg is None
    assert attitude.angular_velocity_dps == [None, 0, None]


@pytest.mark.parametrize("voltages,extended,expected", [
    ([4200, 4190] + [65535] * 8, (), 8.39),
    ([24000] + [65535] * 9, (), 24),
    ([65534, 4466] + [65535] * 8, (), 70),
    ([4100] * 10, [4100, 4000, 0, 0], 49.1),
    ([0] + [65535] * 9, [0, 0, 0, 0], 0),
    ([65535] * 10, (), None),
    ([], (), None),
    ([4200, None], (), None),
])
def test_battery_voltage_pack_cells_and_extension_sentinels(voltages, extended, expected):
    adapter = MavlinkAdapter()
    adapter.apply_message(message("BATTERY_STATUS", id=0, voltages=voltages, voltages_ext=extended))
    value = snapshot(adapter).power.battery_voltage_v
    assert value == pytest.approx(expected) if expected is not None else value is None


def test_battery_scaling_and_reported_energy():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("BATTERY_STATUS", id=0, voltages=[12000] + [65535] * 9,
                                  current_battery=1234, battery_remaining=42, temperature=2534,
                                  energy_consumed=3600))
    power = snapshot(adapter).power
    assert power.battery_voltage_v == 12
    assert power.battery_current_a == 12.34
    assert power.battery_power_w == pytest.approx(148.08)
    assert power.battery_remaining_pct == 42
    assert power.battery_temperature_c == 25.34
    assert power.energy_consumed_wh == 100
    assert power.estimated_endurance_min is power.safe_return_available is None


def test_battery_sentinels_clear_previous_data():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("BATTERY_STATUS", id=0, voltages=[12000], current_battery=100,
                                  battery_remaining=50, temperature=2000, energy_consumed=3600))
    adapter.apply_message(message("BATTERY_STATUS", id=0, voltages=[65535] * 10,
                                  current_battery=-1, battery_remaining=-1,
                                  temperature=32767, energy_consumed=-1))
    assert all(value is None for value in snapshot(adapter).power.model_dump().values())


def test_battery_all_reported_zeros_are_valid():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("BATTERY_STATUS", id=0, voltages=[0] + [65535] * 9,
                                  current_battery=0, battery_remaining=0, temperature=0, energy_consumed=0))
    power = snapshot(adapter).power
    for name in ("battery_voltage_v", "battery_current_a", "battery_power_w",
                 "battery_remaining_pct", "battery_temperature_c", "energy_consumed_wh"):
        assert getattr(power, name) == 0


def test_battery_charging_current_is_not_confused_with_unknown_sentinel():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("BATTERY_STATUS", id=0, voltages=[12000], current_battery=-100))
    power = snapshot(adapter).power
    assert power.battery_current_a == -1
    assert power.battery_power_w == -12


def test_selected_battery_isolated_and_missing_fields_stay_unknown():
    adapter = MavlinkAdapter(battery_id=2)
    assert adapter.apply_message(message("BATTERY_STATUS", id=0, voltages=[24000])) is False
    assert adapter.apply_message(message("BATTERY_STATUS", voltages=[24000])) is False
    adapter.apply_message(message("SYS_STATUS", voltage_battery=24000, current_battery=100))
    assert snapshot(adapter).power.battery_voltage_v is None
    assert adapter.apply_message(message("BATTERY_STATUS", id=2, current_battery=0)) is True
    power = snapshot(adapter).power
    assert power.battery_current_a == 0
    assert power.battery_voltage_v is power.battery_power_w is power.energy_consumed_wh is None


def test_sys_status_scales_small_values_without_heuristics():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("SYS_STATUS", load=50, drop_rate_comm=50, errors_comm=0,
                                  onboard_control_sensors_present=63, onboard_control_sensors_enabled=31,
                                  onboard_control_sensors_health=0, voltage_battery=24000,
                                  current_battery=100, battery_remaining=0))
    frame = snapshot(adapter)
    assert frame.system.autopilot_load_pct == 5
    assert frame.system.communication_drop_pct == 0.5
    assert frame.system.communication_errors == 0
    assert (frame.system.sensors_present_mask, frame.system.sensors_enabled_mask,
            frame.system.sensors_health_mask) == (63, 31, 0)
    assert frame.system.diagnostic_ok is None
    assert frame.system.data_age_ms is None
    assert frame.state.connected is False
    assert frame.power.battery_voltage_v == 24
    assert frame.power.battery_current_a == 1
    assert frame.power.battery_remaining_pct == 0
    assert frame.power.battery_power_w == 24
    assert frame.power.energy_consumed_wh is None


@pytest.mark.parametrize("value,expected", [(0, 0), (65535, None)])
def test_sys_status_voltage_sentinel_and_zero(value, expected):
    adapter = MavlinkAdapter()
    adapter.apply_message(message("SYS_STATUS", voltage_battery=value,
                                  current_battery=-1, battery_remaining=-1))
    power = snapshot(adapter).power
    assert power.battery_voltage_v == expected
    assert power.battery_current_a is power.battery_remaining_pct is power.battery_power_w is None


@pytest.mark.parametrize("reverse", [False, True])
def test_primary_battery_has_order_independent_precedence_without_mixing(reverse):
    adapter = MavlinkAdapter()
    messages = [message("SYS_STATUS", voltage_battery=24000, current_battery=100, battery_remaining=80),
                message("BATTERY_STATUS", id=0, voltages=[12000], current_battery=-1)]
    for item in reversed(messages) if reverse else messages:
        adapter.apply_message(item)
    power = snapshot(adapter).power
    assert power.battery_voltage_v == 12
    assert power.battery_current_a is power.battery_power_w is power.battery_remaining_pct is None


def test_vfr_hud_units_and_zero_heading():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("VFR_HUD", airspeed=12.3, groundspeed=10.1, heading=360,
                                  throttle=42, alt=-3.2, climb=-1.5))
    frame = snapshot(adapter)
    nav = frame.navigation
    assert nav.airspeed_mps is None
    assert nav.groundspeed_mps == 10.1
    assert nav.heading_deg == 0
    assert nav.altitude_msl_m == -3.2
    assert nav.climb_rate_mps == -1.5
    assert frame.state.throttle_pct == 42
    assert nav.latitude is nav.relative_altitude_m is None


def test_vfr_hud_all_zeros_are_valid():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("VFR_HUD", airspeed=0, groundspeed=0, heading=0, throttle=0, alt=0, climb=0))
    frame = snapshot(adapter)
    for name in ("groundspeed_mps", "heading_deg", "altitude_msl_m", "climb_rate_mps"):
        assert getattr(frame.navigation, name) == 0
    assert frame.state.throttle_pct == 0
    assert frame.navigation.airspeed_mps is None


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_navigation_precedence_is_independent_of_arrival_order_and_keeps_zero(order):
    messages = [
        message("GPS_RAW_INT", fix_type=3, lat=10000000, lon=10000000, alt=100000, vel=100),
        message("VFR_HUD", alt=50, heading=90, groundspeed=2, climb=3),
        message("GLOBAL_POSITION_INT", lat=0, lon=0, alt=0, vx=0, vy=0, vz=0, hdg=0),
    ]
    adapter = MavlinkAdapter()
    for index in order:
        adapter.apply_message(messages[index])
    nav = snapshot(adapter).navigation
    assert nav.latitude == nav.longitude == nav.altitude_msl_m == 0
    assert nav.groundspeed_mps == nav.climb_rate_mps == nav.heading_deg == 0
    assert nav.fix_type == 3


def test_unknown_primary_fields_can_use_explicit_alternative_observations():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("GLOBAL_POSITION_INT", hdg=65535))
    adapter.apply_message(message("VFR_HUD", heading=90, alt=0))
    nav = snapshot(adapter).navigation
    assert nav.heading_deg == 90
    assert nav.altitude_msl_m == 0
    assert nav.latitude is nav.groundspeed_mps is None


def test_partial_messages_clear_their_previous_observations():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("HEARTBEAT", base_mode=128, system_status=4))
    adapter.apply_message(message("HEARTBEAT"))
    adapter.apply_message(message("VFR_HUD", alt=42, throttle=80))
    adapter.apply_message(message("VFR_HUD"))
    frame = snapshot(adapter)
    assert frame.state.armed is frame.state.guided is frame.state.manual_input is None
    assert frame.state.system_status == "UNKNOWN"
    assert frame.navigation.altitude_msl_m is frame.state.throttle_pct is None


def test_input_objects_and_returned_snapshots_cannot_mutate_adapter_state():
    adapter = MavlinkAdapter()
    battery = message("BATTERY_STATUS", id=0, voltages=[12000])
    adapter.apply_message(battery)
    battery.voltages[0] = 1000
    adapter.apply_message(message("ATTITUDE", rollspeed=0, pitchspeed=0, yawspeed=0))
    first = snapshot(adapter)
    first.attitude.angular_velocity_dps[0] = 99
    first.power.battery_voltage_v = 99
    second = snapshot(adapter)
    assert second.attitude.angular_velocity_dps == [0, 0, 0]
    assert second.power.battery_voltage_v == 12


@pytest.mark.parametrize("battery_id", [-1, 256, 0.5, True, None])
def test_invalid_battery_selection_is_rejected(battery_id):
    with pytest.raises(ValueError):
        MavlinkAdapter(battery_id=battery_id)


def test_unsupported_messages_do_not_change_frame():
    adapter = MavlinkAdapter()
    before = snapshot(adapter)
    assert adapter.apply_message(message("BAD_DATA")) is False
    assert adapter.apply_message(message("COMMAND_ACK", result=0)) is False
    assert snapshot(adapter) == before


def test_normalisation_needs_neither_pymavlink_nor_sockets(monkeypatch):
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "pymavlink" or name.startswith("pymavlink."):
            raise AssertionError("Normalisation must not import pymavlink")
        return original_import(name, *args, **kwargs)

    def forbidden_socket(*args, **kwargs):
        raise AssertionError("Normalisation must not open sockets")

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(socket, "socket", forbidden_socket)
    # Re-execute the module to check imports as well as object construction.
    import importlib
    import airship_dashboard.mavlink_adapter as module
    adapter = importlib.reload(module).MavlinkAdapter()
    for kind in ("HEARTBEAT", "GPS_RAW_INT", "GLOBAL_POSITION_INT", "ATTITUDE",
                 "BATTERY_STATUS", "SYS_STATUS", "VFR_HUD"):
        adapter.apply_message(message(kind, id=0))
    assert snapshot(adapter).source == "mavlink"


@pytest.mark.parametrize("ned,enu", [
    ((0, 0, 0), (0, 0, 90)),       # level, north
    ((0, 0, 90), (0, 0, 0)),       # level, east
    ((0, 0, 180), (0, 0, 270)),    # level, south
    ((0, 0, -90), (0, 0, 180)),    # level, west
    ((30, 0, 0), (30, 0, 90)),
    ((0, 30, 0), (0, -30, 90)),    # nose up is negative FLU pitch
    ((20, -15, 60), (20, 15, 30)),
    ((10, 120, 20), (-170, -60, 250)),  # equivalent principal Euler triple
])
def test_known_attitudes_use_enu_world_and_flu_body(ned, enu):
    adapter = MavlinkAdapter()
    adapter.apply_message(message("ATTITUDE", **dict(zip(
        ("roll", "pitch", "yaw"), map(math.radians, ned)))))
    attitude = snapshot(adapter).attitude
    assert (attitude.roll_deg, attitude.pitch_deg, attitude.yaw_deg) == pytest.approx(enu, abs=1e-10)


def _quaternion_from_rpy_degrees(angles):
    """Independent quaternion path for synthetic MAVROS IMU observations (wxyz)."""
    roll, pitch, yaw = (math.radians(value) / 2 for value in angles)
    cr, sr = math.cos(roll), math.sin(roll)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cy, sy = math.cos(yaw), math.sin(yaw)
    return (cr * cp * cy + sr * sp * sy, sr * cp * cy - cr * sp * sy,
            cr * sp * cy + sr * cp * sy, cr * cp * sy - sr * sp * cy)


def _quaternion_product(a, b):
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (aw * bw - ax * bx - ay * by - az * bz,
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw)


def _rotation_from_quaternion(q):
    w, x, y, z = q
    return (1 - 2 * (y*y + z*z), 2 * (x*y - z*w), 2 * (x*z + y*w),
            2 * (x*y + z*w), 1 - 2 * (x*x + z*z), 2 * (y*z - x*w),
            2 * (x*z - y*w), 2 * (y*z + x*w), 1 - 2 * (x*x + y*y))


def _mavros_quaternion(ned_angles):
    # MAVROS: q_enu_flu = q_ned_to_enu * q_ned_frd * q_flu_to_frd.
    # These fixed quaternions rotate physical axes, independently of Euler
    # extraction in either adapter (see MAVROS ftf_frame_conversions.cpp).
    h = math.sqrt(0.5)
    return _quaternion_product(_quaternion_product(
        (0, h, h, 0), _quaternion_from_rpy_degrees(ned_angles)), (0, 1, 0, 0))


@pytest.mark.parametrize("ned_angles", [
    (0, 0, 0), (0, 0, 90), (0, 0, 180), (0, 0, -90),
    (25, 20, 70), (-135, -40, -170), (10, 120, 20),
    (25, 89.9, 70), (-35, -89.9, -110),
])
def test_mavlink_and_rosbag_normalise_the_same_physical_attitude(ned_angles):
    adapter = MavlinkAdapter()
    adapter.apply_message(message("ATTITUDE", **dict(zip(
        ("roll", "pitch", "yaw"), map(math.radians, ned_angles))),
        rollspeed=0.2, pitchspeed=-0.3, yawspeed=0.4))
    mav = snapshot(adapter).attitude

    # Exercise the actual RosBag normalisation path with a simulated decoded
    # sensor_msgs/Imu payload in the frames published by MAVROS. No ROS runtime.
    w, x, y, z = _mavros_quaternion(ned_angles)
    ros_frame = _new_frame(1_000_000_000, "ROS-COMPARISON", 4)
    _apply_message(ros_frame, "/mavros/imu/data", SimpleNamespace(
        orientation=SimpleNamespace(w=w, x=x, y=y, z=z),
        angular_velocity=SimpleNamespace(x=0.2, y=0.3, z=-0.4)), {})
    ros = ros_frame.attitude
    assert (mav.roll_deg, mav.pitch_deg, mav.yaw_deg) == pytest.approx(
        (ros.roll_deg, ros.pitch_deg, ros.yaw_deg), abs=1e-8)
    assert mav.angular_velocity_dps == pytest.approx(ros.angular_velocity_dps)
    assert mav.angular_velocity_dps == pytest.approx(list(map(math.degrees, (0.2, 0.3, -0.4))))


@pytest.mark.parametrize("pitch", [-90, 90])
def test_vertical_attitude_preserves_rotation_despite_euler_singularity(pitch):
    ned = (35, pitch, -70)
    adapter = MavlinkAdapter()
    adapter.apply_message(message("ATTITUDE", **dict(zip(
        ("roll", "pitch", "yaw"), map(math.radians, ned)))))
    att = snapshot(adapter).attitude
    actual = _rotation_from_quaternion(_quaternion_from_rpy_degrees(
        (att.roll_deg, att.pitch_deg, att.yaw_deg)))
    expected = _rotation_from_quaternion(_mavros_quaternion(ned))
    assert actual == pytest.approx(expected, abs=1e-12)


def test_partial_attitude_does_not_assume_missing_angles_are_zero():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("ATTITUDE", yaw=0, rollspeed=0))
    att = snapshot(adapter).attitude
    assert att.roll_deg is att.pitch_deg is att.yaw_deg is None
    assert att.angular_velocity_dps == [0, None, None]


@pytest.mark.parametrize("kind", ["GLOBAL_POSITION_INT", "GPS_RAW_INT"])
@pytest.mark.parametrize("fields", [
    {}, {"lat": 100000000}, {"lon": -90000000},
    {"lat": None, "lon": -90000000}, {"lat": 100000000, "lon": None},
    {"lat": 900000001, "lon": -90000000},
    {"lat": 100000000, "lon": -1800000001},
    {"lat": math.nan, "lon": -90000000},
    {"lat": 100000000, "lon": math.inf},
])
def test_incomplete_or_invalid_coordinate_pair_is_never_published(kind, fields):
    adapter = MavlinkAdapter()
    adapter.apply_message(message(kind, fix_type=3, alt=0, **fields))
    frame = snapshot(adapter)
    assert frame.navigation.latitude is frame.navigation.longitude is None
    assert frame.route_point is None


@pytest.mark.parametrize("fields", [
    {"lat": 100000000}, {"lon": 200000000},
    {"lat": 100000000, "lon": 2147483647},
    {"lat": -900000001, "lon": 200000000},
])
@pytest.mark.parametrize("reverse", [False, True])
def test_partial_global_position_falls_back_to_the_whole_gps_pair(fields, reverse):
    adapter = MavlinkAdapter()
    observations = [message("GPS_RAW_INT", fix_type=3, lat=380000000, lon=-90000000, alt=0),
                    message("GLOBAL_POSITION_INT", alt=0, **fields)]
    for item in reversed(observations) if reverse else observations:
        adapter.apply_message(item)
    frame = snapshot(adapter)
    assert (frame.navigation.latitude, frame.navigation.longitude) == (38, -9)
    assert (frame.route_point.latitude, frame.route_point.longitude) == (38, -9)


def test_complementary_partial_messages_cannot_make_a_position_or_route():
    adapter = MavlinkAdapter()
    adapter.apply_message(message("GPS_RAW_INT", fix_type=3, lat=380000000, alt=0))
    adapter.apply_message(message("GLOBAL_POSITION_INT", lon=-90000000, alt=0))
    frame = snapshot(adapter)
    assert frame.navigation.latitude is frame.navigation.longitude is None
    assert frame.route_point is None


@pytest.mark.parametrize("with_gps", [False, True])
def test_new_partial_message_does_not_retain_half_of_previous_position(with_gps):
    adapter = MavlinkAdapter()
    if with_gps:
        adapter.apply_message(message("GPS_RAW_INT", fix_type=3, lat=380000000, lon=-90000000, alt=0))
    adapter.apply_message(message("GLOBAL_POSITION_INT", lat=100000000, lon=200000000, alt=0))
    adapter.apply_message(message("GLOBAL_POSITION_INT", lat=110000000, alt=0))
    frame = snapshot(adapter)
    expected = (38, -9) if with_gps else (None, None)
    assert (frame.navigation.latitude, frame.navigation.longitude) == expected
    assert (frame.route_point is not None) == with_gps


def _sensor_status(adapter, *, present=16, enabled=16, health=16):
    adapter.apply_message(message("SYS_STATUS", onboard_control_sensors_present=present,
                                  onboard_control_sensors_enabled=enabled,
                                  onboard_control_sensors_health=health))


@pytest.mark.parametrize("reported", [0, 12.3])
def test_sitl_hud_airspeed_without_confirmed_origin_remains_unknown(reported):
    adapter = MavlinkAdapter()
    adapter.apply_message(message("HEARTBEAT", autopilot=3, type=2, base_mode=1))
    adapter.apply_message(message("VFR_HUD", airspeed=reported, groundspeed=reported))
    assert snapshot(adapter).navigation.airspeed_mps is None
    _sensor_status(adapter)  # A sensor bit alone still cannot confirm field origin.
    nav = snapshot(adapter).navigation
    assert nav.airspeed_mps is None
    assert nav.groundspeed_mps == reported


@pytest.mark.parametrize("reported", [0, 12.3])
def test_confirmed_healthy_sensor_preserves_actual_airspeed_including_zero(reported):
    adapter = MavlinkAdapter(airspeed_sensor_confirmed=True)
    _sensor_status(adapter)
    adapter.apply_message(message("VFR_HUD", airspeed=reported, groundspeed=7))
    nav = snapshot(adapter).navigation
    assert nav.airspeed_mps == reported
    assert nav.groundspeed_mps == 7


@pytest.mark.parametrize("status", [None, {"present": 0}, {"enabled": 0}, {"health": 0},
                                   {"present": None}, {"enabled": None}, {"health": None}])
def test_confirmation_alone_or_incomplete_sensor_health_cannot_publish_airspeed(status):
    adapter = MavlinkAdapter(airspeed_sensor_confirmed=True)
    if status is not None:
        _sensor_status(adapter, **status)
    adapter.apply_message(message("VFR_HUD", airspeed=12, groundspeed=7))
    nav = snapshot(adapter).navigation
    assert nav.airspeed_mps is None
    assert nav.groundspeed_mps == 7


@pytest.mark.parametrize("reported", [None, math.nan, math.inf, -1])
def test_unknown_sensor_airspeed_is_never_replaced_by_groundspeed(reported):
    adapter = MavlinkAdapter(airspeed_sensor_confirmed=True)
    _sensor_status(adapter)
    adapter.apply_message(message("VFR_HUD", airspeed=reported, groundspeed=7))
    nav = snapshot(adapter).navigation
    assert nav.airspeed_mps is None
    assert nav.groundspeed_mps == 7


def test_unhealthy_sensor_revokes_airspeed_without_needing_new_hud_message():
    adapter = MavlinkAdapter(airspeed_sensor_confirmed=True)
    _sensor_status(adapter)
    adapter.apply_message(message("VFR_HUD", airspeed=12, groundspeed=7))
    assert snapshot(adapter).navigation.airspeed_mps == 12
    _sensor_status(adapter, health=0)
    assert snapshot(adapter).navigation.airspeed_mps is None


@pytest.mark.parametrize("confirmation", [1, "true", "false", None])
def test_airspeed_confirmation_must_be_an_explicit_boolean(confirmation):
    with pytest.raises(ValueError):
        MavlinkAdapter(airspeed_sensor_confirmed=confirmation)

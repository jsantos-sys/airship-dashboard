"""ROS 2 bag playback adapter based on the pure-Python ``rosbags`` package.

The import is deliberately lazy: demo mode works without ROS or ``rosbags`` installed.
For a real bag, point the server at the directory containing both ``metadata.yaml`` and
the SQLite ``.db3`` file.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import copy
import json
import math
from pathlib import Path
from typing import Any

from .models import EscTelemetry, RoutePoint, TelemetryFrame


MAPPED_TOPICS = {
    "/mavros/state",
    "/mavros/vfr_hud",
    "/mavros/global_position/global",
    "/mavros/global_position/raw/fix",
    "/mavros/global_position/rel_alt",
    "/mavros/global_position/compass_hdg",
    "/mavros/global_position/raw/satellites",
    "/mavros/gpsstatus/gps1/raw",
    "/mavros/global_position/raw/gps_vel",
    "/mavros/local_position/velocity_local",
    "/mavros/imu/data",
    "/mavros/imu/data_raw",
    "/mavros/battery",
    "/mavros/sys_status",
    "/mavros/esc_telemetry/telemetry",
    "/mavros/nav_controller_output/output",
    "/mavros/wind_estimation",
    "/mavros/vibration/raw/vibration",
    "/mavros/home_position/home",
    "/diagnostics",
    "/supervisory/active_faults",
    "/supervisory/emergency_status",
    "/supervisory/emergency_alert",
    "/supervisory/telemetry",
    "/supervisory/power_status",
    "/supervisory/energy_status",
    "/supervisory/fault_status",
    "/supervisory/mission_status",
    "/supervisory/safe_return_available",
}


SYSTEM_STATUS_LABELS = {
    0: "UNINIT",
    1: "BOOT",
    2: "CALIBRATING",
    3: "STANDBY",
    4: "ACTIVE",
    5: "CRITICAL",
    6: "EMERGENCY",
    7: "POWEROFF",
    8: "FLIGHT TERMINATION",
}

FIX_LABELS = {
    0: "NO GPS",
    1: "NO FIX",
    2: "2D FIX",
    3: "3D FIX",
    4: "DGPS",
    5: "RTK FLOAT",
    6: "RTK FIXED",
    8: "PPP",
}


@dataclass(slots=True)
class RosbagLoadResult:
    frames: list[TelemetryFrame]
    warnings: list[str]


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _nested(obj: Any, *names: str) -> Any:
    current = obj
    for name in names:
        if current is None or not hasattr(current, name):
            return None
        current = getattr(current, name)
    return current


def _vector_xyz(obj: Any) -> list[float] | None:
    if obj is None:
        return None
    values = [_finite(_attr(obj, axis)) for axis in ("x", "y", "z")]
    if any(value is None for value in values):
        return None
    return [float(value) for value in values if value is not None]


def _quaternion_to_euler_deg(quaternion: Any) -> tuple[float, float, float] | None:
    if quaternion is None:
        return None
    values = [_finite(_attr(quaternion, axis)) for axis in ("x", "y", "z", "w")]
    if any(value is None for value in values):
        return None
    x, y, z, w = [float(value) for value in values if value is not None]

    sinr_cosp = 2.0 * (w * x + y * z)
    cosr_cosp = 1.0 - 2.0 * (x * x + y * y)
    roll = math.atan2(sinr_cosp, cosr_cosp)

    sinp = 2.0 * (w * y - z * x)
    pitch = math.copysign(math.pi / 2.0, sinp) if abs(sinp) >= 1.0 else math.asin(sinp)

    siny_cosp = 2.0 * (w * z + x * y)
    cosy_cosp = 1.0 - 2.0 * (y * y + z * z)
    yaw = math.atan2(siny_cosp, cosy_cosp)

    return math.degrees(roll), math.degrees(pitch), (math.degrees(yaw) + 360.0) % 360.0


def _parse_text_payload(value: Any) -> dict[str, Any] | str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, (dict, list)) else text
    except json.JSONDecodeError:
        return text


def _distance_metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius_m = 6_371_000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    return earth_radius_m * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _new_frame(timestamp_ns: int, session_id: str, sample_hz: float) -> TelemetryFrame:
    return TelemetryFrame(
        timestamp_utc=datetime.fromtimestamp(timestamp_ns / 1_000_000_000, tz=timezone.utc).isoformat(),
        elapsed_s=0.0,
        source="rosbag",
        session_id=session_id,
        sequence=0,
        system={"source_rate_hz": sample_hz},
    )


def _apply_message(frame: TelemetryFrame, topic: str, message: Any, context: dict[str, Any]) -> None:
    """Apply one deserialised ROS message to the canonical state."""

    if topic == "/mavros/state":
        frame.state.connected = bool(_attr(message, "connected", default=frame.state.connected))
        frame.state.armed = bool(_attr(message, "armed", default=frame.state.armed))
        frame.state.guided = bool(_attr(message, "guided", default=frame.state.guided))
        frame.state.manual_input = bool(_attr(message, "manual_input", default=frame.state.manual_input))
        frame.state.mode = str(_attr(message, "mode", default=frame.state.mode)) or "UNKNOWN"
        status = _attr(message, "system_status", default=None)
        frame.state.system_status = SYSTEM_STATUS_LABELS.get(status, str(status) if status is not None else "UNKNOWN")

    elif topic == "/mavros/vfr_hud":
        frame.navigation.airspeed_mps = _finite(_attr(message, "airspeed"))
        frame.navigation.groundspeed_mps = _finite(_attr(message, "groundspeed"))
        frame.navigation.heading_deg = _finite(_attr(message, "heading"))
        frame.state.throttle_pct = _finite(_attr(message, "throttle")) or 0.0
        frame.navigation.altitude_msl_m = _finite(_attr(message, "altitude"))
        frame.navigation.climb_rate_mps = _finite(_attr(message, "climb"))

    elif topic in {"/mavros/global_position/global", "/mavros/global_position/raw/fix"}:
        latitude = _finite(_attr(message, "latitude"))
        longitude = _finite(_attr(message, "longitude"))
        altitude = _finite(_attr(message, "altitude"))
        if latitude is not None and longitude is not None:
            frame.navigation.latitude = latitude
            frame.navigation.longitude = longitude
            if altitude is not None:
                frame.navigation.altitude_msl_m = altitude
            if context.get("home") is None:
                context["home"] = (latitude, longitude)
            home = context.get("home")
            if home:
                frame.navigation.distance_home_m = _distance_metres(home[0], home[1], latitude, longitude)

    elif topic == "/mavros/global_position/rel_alt":
        frame.navigation.relative_altitude_m = _finite(_attr(message, "data"))

    elif topic == "/mavros/global_position/compass_hdg":
        frame.navigation.heading_deg = _finite(_attr(message, "data"))

    elif topic == "/mavros/global_position/raw/satellites":
        satellites = _attr(message, "data", default=None)
        frame.navigation.satellites = int(satellites) if satellites is not None else None

    elif topic == "/mavros/gpsstatus/gps1/raw":
        fix_type = _attr(message, "fix_type", default=None)
        if fix_type is not None:
            frame.navigation.fix_type = int(fix_type)
            frame.navigation.fix_label = FIX_LABELS.get(int(fix_type), f"FIX {fix_type}")
        satellites = _attr(message, "satellites_visible", "satellites", default=None)
        if satellites is not None:
            frame.navigation.satellites = int(satellites)
        eph = _finite(_attr(message, "eph"))
        if eph is not None:
            frame.navigation.hdop = eph / 100.0 if eph > 50.0 else eph

    elif topic in {"/mavros/global_position/raw/gps_vel", "/mavros/local_position/velocity_local"}:
        linear = _nested(message, "twist", "linear") or _nested(message, "twist", "twist", "linear")
        vector = _vector_xyz(linear)
        if vector:
            frame.navigation.horizontal_speed_mps = math.hypot(vector[0], vector[1])
            frame.navigation.vertical_speed_mps = vector[2]
            if frame.navigation.groundspeed_mps is None:
                frame.navigation.groundspeed_mps = frame.navigation.horizontal_speed_mps

    elif topic in {"/mavros/imu/data", "/mavros/imu/data_raw"}:
        euler = _quaternion_to_euler_deg(_attr(message, "orientation", default=None))
        if euler:
            frame.attitude.roll_deg, frame.attitude.pitch_deg, frame.attitude.yaw_deg = euler
        angular_velocity = _vector_xyz(_attr(message, "angular_velocity", default=None))
        if angular_velocity:
            frame.attitude.angular_velocity_dps = [math.degrees(value) for value in angular_velocity]
        acceleration = _vector_xyz(_attr(message, "linear_acceleration", default=None))
        if acceleration:
            frame.attitude.linear_acceleration_mps2 = acceleration

    elif topic == "/mavros/battery":
        voltage = _finite(_attr(message, "voltage"))
        current = _finite(_attr(message, "current"))
        percentage = _finite(_attr(message, "percentage"))
        temperature = _finite(_attr(message, "temperature"))
        frame.power.battery_voltage_v = voltage
        frame.power.battery_current_a = current
        if percentage is not None:
            frame.power.battery_remaining_pct = percentage * 100.0 if 0.0 <= percentage <= 1.0 else percentage
        if temperature is not None and temperature > -200.0:
            frame.power.battery_temperature_c = temperature

    elif topic == "/mavros/sys_status":
        load = _finite(_attr(message, "load"))
        if load is not None:
            frame.system.autopilot_load_pct = load / 10.0 if load > 100.0 else load
        drop = _finite(_attr(message, "drop_rate_comm"))
        if drop is not None:
            frame.system.communication_drop_pct = drop / 100.0 if drop > 100.0 else drop
        errors = _attr(message, "errors_comm", default=None)
        frame.system.communication_errors = int(errors) if errors is not None else frame.system.communication_errors
        for field_name in ("sensors_present", "sensors_enabled", "sensors_health"):
            value = _attr(message, f"onboard_control_{field_name}", field_name, default=None)
            if value is not None:
                setattr(frame.system, f"{field_name}_mask", int(value))

    elif topic == "/mavros/esc_telemetry/telemetry":
        items = _attr(message, "esc_telemetry", "telemetry", "esc", default=[]) or []
        esc: list[EscTelemetry] = []
        for index, item in enumerate(items):
            voltage = _finite(_attr(item, "voltage"))
            current = _finite(_attr(item, "current"))
            temperature = _finite(_attr(item, "temperature"))
            rpm = _finite(_attr(item, "rpm"))
            status = "unknown"
            if temperature is not None:
                status = "critical" if temperature >= 85.0 else "warning" if temperature >= 70.0 else "normal"
            esc.append(
                EscTelemetry(
                    index=index + 1,
                    rpm=rpm,
                    voltage_v=voltage,
                    current_a=current,
                    power_w=(voltage * current) if voltage is not None and current is not None else None,
                    temperature_c=temperature,
                    status=status,  # type: ignore[arg-type]
                )
            )
        frame.propulsion.esc = esc

    elif topic == "/mavros/nav_controller_output/output":
        frame.navigation.target_heading_deg = _finite(_attr(message, "target_bearing", "nav_bearing"))
        frame.navigation.waypoint_distance_m = _finite(_attr(message, "wp_dist"))
        frame.navigation.altitude_error_m = _finite(_attr(message, "alt_error"))
        frame.navigation.airspeed_error_mps = _finite(_attr(message, "aspd_error"))
        frame.navigation.cross_track_error_m = _finite(_attr(message, "xtrack_error"))

    elif topic == "/mavros/wind_estimation":
        linear = _nested(message, "twist", "twist", "linear") or _nested(message, "twist", "linear")
        vector = _vector_xyz(linear)
        if vector:
            frame.navigation.wind_speed_mps = math.hypot(vector[0], vector[1])
            frame.navigation.wind_direction_deg = (math.degrees(math.atan2(vector[0], vector[1])) + 360.0) % 360.0

    elif topic == "/mavros/vibration/raw/vibration":
        vector = _vector_xyz(_attr(message, "vibration", default=None))
        if vector:
            frame.attitude.vibration_mps2 = vector
            frame.attitude.max_vibration_mps2 = max(abs(value) for value in vector)

    elif topic == "/mavros/home_position/home":
        latitude = _finite(_nested(message, "geo", "latitude"))
        longitude = _finite(_nested(message, "geo", "longitude"))
        if latitude is not None and longitude is not None:
            context["home"] = (latitude, longitude)

    elif topic == "/diagnostics":
        levels = [int(_attr(status, "level", default=3)) for status in (_attr(message, "status", default=[]) or [])]
        frame.system.diagnostic_ok = levels.count(0)
        frame.system.diagnostic_warning = levels.count(1)
        frame.system.diagnostic_error = levels.count(2)
        frame.system.diagnostic_stale = levels.count(3)

    elif topic.startswith("/supervisory/"):
        payload = _parse_text_payload(_attr(message, "data", default=None))
        text = payload if isinstance(payload, str) else json.dumps(payload) if payload is not None else ""
        suffix = topic.rsplit("/", 1)[-1]
        if suffix == "active_faults":
            if isinstance(payload, list):
                frame.supervisory.active_faults = [str(item) for item in payload]
            elif isinstance(payload, dict):
                faults = payload.get("faults", payload.get("active_faults", []))
                frame.supervisory.active_faults = [str(item) for item in faults] if isinstance(faults, list) else [str(faults)]
            elif text:
                frame.supervisory.active_faults = [part.strip() for part in text.split(",") if part.strip()]
        elif suffix == "emergency_status":
            frame.supervisory.emergency_status = text or "UNKNOWN"
        elif suffix == "emergency_alert":
            frame.supervisory.emergency_alert = text or None
        elif suffix == "telemetry":
            frame.supervisory.telemetry_payload = payload
        elif suffix == "power_status":
            frame.supervisory.power_status = text or "UNKNOWN"
        elif suffix == "energy_status":
            frame.supervisory.energy_status = text or "UNKNOWN"
        elif suffix == "fault_status":
            frame.supervisory.fault_status = text or "UNKNOWN"
        elif suffix == "mission_status":
            frame.supervisory.mission_status = text or "UNKNOWN"
        elif suffix == "safe_return_available":
            frame.power.safe_return_available = bool(_attr(message, "data", default=False))


def _finalise_frame(
    frame: TelemetryFrame,
    timestamp_ns: int,
    start_ns: int,
    sequence: int,
    context: dict[str, Any],
    battery_capacity_wh: float,
) -> TelemetryFrame:
    result = copy.deepcopy(frame)
    result.timestamp_utc = datetime.fromtimestamp(timestamp_ns / 1_000_000_000, tz=timezone.utc).isoformat()
    result.elapsed_s = (timestamp_ns - start_ns) / 1_000_000_000
    result.sequence = sequence

    if result.navigation.latitude is not None and result.navigation.longitude is not None:
        result.route_point = RoutePoint(
            latitude=result.navigation.latitude,
            longitude=result.navigation.longitude,
            altitude_m=result.navigation.altitude_msl_m or result.navigation.relative_altitude_m or 0.0,
            elapsed_s=result.elapsed_s,
        )

    esc = result.propulsion.esc
    if esc:
        rpms = [item.rpm for item in esc if item.rpm is not None]
        temperatures = [item.temperature_c for item in esc if item.temperature_c is not None]
        currents = [item.current_a for item in esc if item.current_a is not None]
        powers = [item.power_w for item in esc if item.power_w is not None]
        if rpms:
            result.propulsion.mean_rpm = sum(rpms) / len(rpms)
            result.propulsion.rpm_spread_pct = (
                (max(rpms) - min(rpms)) / max(result.propulsion.mean_rpm, 1.0) * 100.0
            )
        if temperatures:
            result.propulsion.maximum_temperature_c = max(temperatures)
        if currents:
            result.propulsion.total_current_a = sum(currents)
        if powers:
            result.propulsion.total_power_w = sum(powers)

    voltage = result.power.battery_voltage_v
    current = result.power.battery_current_a
    if voltage is not None and current is not None:
        result.power.battery_power_w = max(0.0, voltage * current)
        previous_timestamp_ns = context.get("energy_timestamp_ns")
        if previous_timestamp_ns is not None:
            delta_hours = max(0.0, timestamp_ns - previous_timestamp_ns) / 3_600_000_000_000
            context["energy_consumed_wh"] = context.get("energy_consumed_wh", 0.0) + result.power.battery_power_w * delta_hours
        context["energy_timestamp_ns"] = timestamp_ns
        result.power.energy_consumed_wh = context.get("energy_consumed_wh", 0.0)
        power_window = context.setdefault("power_window", [])
        power_window.append(result.power.battery_power_w)
        if len(power_window) > 120:
            power_window.pop(0)

    remaining = result.power.battery_remaining_pct
    if remaining is not None:
        result.power.energy_remaining_wh = battery_capacity_wh * remaining / 100.0
        power_window = context.get("power_window", [])
        if power_window:
            mean_power = sum(power_window) / len(power_window)
            result.power.estimated_endurance_min = result.power.energy_remaining_wh / max(mean_power, 1.0) * 60.0
            speed = result.navigation.groundspeed_mps or 0.0
            result.power.estimated_range_km = result.power.estimated_endurance_min / 60.0 * speed * 3.6
            if result.navigation.distance_home_m is not None and result.power.estimated_range_km is not None:
                available = result.power.estimated_range_km * 1000.0
                result.power.return_energy_margin_pct = (available - result.navigation.distance_home_m) / max(available, 1.0) * 100.0

    return result


def load_rosbag_frames(
    bag_dir: Path,
    sample_hz: float = 4.0,
    battery_capacity_wh: float = 480.0,
    ros_store: str = "latest",
) -> RosbagLoadResult:
    """Read and down-sample a ROS 2 bag into canonical telemetry frames."""

    try:
        from rosbags.highlevel import AnyReader
        from rosbags.typesys import Stores, get_typestore
    except ImportError as exc:
        raise RuntimeError(
            "RosBag mode requires the 'rosbags' package. From the Dashboard checkout, run "
            "python -m pip install -e . in this Python environment."
        ) from exc

    bag_path = bag_dir.expanduser().resolve()
    if bag_path.is_file() and bag_path.suffix.lower() == ".db3":
        bag_path = bag_path.parent
    if not bag_path.exists():
        raise FileNotFoundError(f"RosBag directory does not exist: {bag_path}")
    if not (bag_path / "metadata.yaml").exists():
        raise FileNotFoundError(f"metadata.yaml was not found in: {bag_path}")

    warnings: list[str] = []
    frames: list[TelemetryFrame] = []
    sample_period_ns = int(1_000_000_000 / max(sample_hz, 0.1))
    session_id = f"ROSBAG-{bag_path.name}"

    try:
        store_name = Stores(ros_store)
    except ValueError as exc:
        valid = ", ".join(store.value for store in Stores)
        raise ValueError(f"Unsupported ROS type store '{ros_store}'. Choose one of: {valid}") from exc
    typestore = get_typestore(store_name)

    # Bags produced by recent rosbag2 versions can carry message definitions. The fallback
    # type store covers standard ROS messages when definitions are absent. MAVROS/custom
    # messages still require definitions in the bag or a compatible registered type store.
    with AnyReader([bag_path], default_typestore=typestore) as reader:
        connections = [connection for connection in reader.connections if connection.topic in MAPPED_TOPICS]
        available_topics = {connection.topic for connection in reader.connections}
        missing = sorted(topic for topic in MAPPED_TOPICS if topic not in available_topics)
        if missing:
            warnings.append(f"{len(missing)} mapped topics were not present in the bag; missing fields remain unknown.")
        if not connections:
            raise RuntimeError("No supported telemetry topics were found in the RosBag.")

        state: TelemetryFrame | None = None
        context: dict[str, Any] = {}
        start_ns: int | None = None
        last_emit_ns: int | None = None

        for connection, timestamp_ns, raw_data in reader.messages(connections=connections):
            if start_ns is None:
                start_ns = timestamp_ns
                state = _new_frame(timestamp_ns, session_id, sample_hz)
                last_emit_ns = timestamp_ns - sample_period_ns
            assert state is not None and start_ns is not None and last_emit_ns is not None

            try:
                message = reader.deserialize(raw_data, connection.msgtype)
                _apply_message(state, connection.topic, message, context)
            except Exception as exc:  # noqa: BLE001 - continue loading other topics.
                key = f"decode:{connection.topic}"
                seen = context.setdefault("warning_keys", set())
                if key not in seen:
                    warnings.append(f"Unable to decode {connection.topic}: {exc}")
                    seen.add(key)
                continue

            if timestamp_ns - last_emit_ns >= sample_period_ns:
                frame = _finalise_frame(
                    state,
                    timestamp_ns,
                    start_ns,
                    len(frames),
                    context,
                    battery_capacity_wh,
                )
                frames.append(frame)
                last_emit_ns = timestamp_ns

    if not frames:
        raise RuntimeError("The RosBag was opened, but no telemetry frames could be produced.")
    return RosbagLoadResult(frames=frames, warnings=warnings)

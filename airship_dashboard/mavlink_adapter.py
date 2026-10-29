"""Offline MAVLink normalisation; no transport or pymavlink dependency.

``apply_message`` accepts decoded pymavlink messages, or test doubles exposing
``get_type()`` and message fields as attributes. ``snapshot`` returns a detached
TelemetryFrame; its timestamps, sequence and session identity belong to the caller.

Only the latest observation of each supported message type is retained. Missing
fields and MAVLink sentinels become None, including when replacing an earlier
valid observation. Freshness, source filtering, transport and live sessions are
deliberately outside this module's phase-one contract.

Position/velocity precedence is GLOBAL_POSITION_INT, VFR_HUD, then GPS_RAW_INT
where applicable. GPS coordinates require a reported fix (2D for lat/lon and
speed, 3D for altitude); course over ground is never used as vehicle heading.
Latitude/longitude are selected together from one complete position observation.
Attitude uses the model's ENU world / FLU body convention, matching MAVROS IMU.
VFR_HUD airspeed is exposed only with explicit sensor-origin confirmation and
SYS_STATUS evidence that the differential-pressure sensor is present/enabled/healthy.
BATTERY_STATUS takes precedence as a whole battery observation over SYS_STATUS.
SYS_STATUS is only a fallback for battery ID 0, as it has no battery identity.

References:
https://mavlink.io/en/messages/common.html
https://mavlink.io/en/messages/minimal.html
https://github.com/ArduPilot/pymavlink/blob/master/mavutil.py (Copter mode names)
"""

from __future__ import annotations

import math
from collections.abc import Collection
from typing import Any, Protocol

from .models import RoutePoint, TelemetryFrame


class DecodedMessage(Protocol):
    def get_type(self) -> str: ...


UINT8_MAX = 255
UINT16_MAX = 65535
INT16_MAX = 32767
MAV_AUTOPILOT_ARDUPILOTMEGA = 3
MAV_AUTOPILOT_INVALID = 8
MAV_TYPE_GCS = 6  # MAV_TYPE enum, distinct from MAV_AUTOPILOT enum.
MAV_MODE_FLAG_CUSTOM_MODE_ENABLED = 1
MAV_MODE_FLAG_GUIDED_ENABLED = 8
MAV_MODE_FLAG_MANUAL_INPUT_ENABLED = 64
MAV_MODE_FLAG_SAFETY_ARMED = 128
MAV_SYS_STATUS_SENSOR_DIFFERENTIAL_PRESSURE = 16
COPTER_TYPES = {2, 3, 4, 13, 14, 15, 29, 35}
COPTER_MODES = {
    0: "STABILIZE", 1: "ACRO", 2: "ALT_HOLD", 3: "AUTO", 4: "GUIDED",
    5: "LOITER", 6: "RTL", 7: "CIRCLE", 8: "POSITION", 9: "LAND",
    10: "OF_LOITER", 11: "DRIFT", 13: "SPORT", 14: "FLIP", 15: "AUTOTUNE",
    16: "POSHOLD", 17: "BRAKE", 18: "THROW", 19: "AVOID_ADSB",
    20: "GUIDED_NOGPS", 21: "SMART_RTL", 22: "FLOWHOLD", 23: "FOLLOW",
    24: "ZIGZAG", 25: "SYSTEMID", 26: "AUTOROTATE", 27: "AUTO_RTL",
    28: "TURTLE",
}
SYSTEM_STATUS_LABELS = {
    0: "UNINIT", 1: "BOOT", 2: "CALIBRATING", 3: "STANDBY", 4: "ACTIVE",
    5: "CRITICAL", 6: "EMERGENCY", 7: "POWEROFF", 8: "FLIGHT TERMINATION",
}
FIX_LABELS = {
    0: "NO GPS", 1: "NO FIX", 2: "2D FIX", 3: "3D FIX", 4: "DGPS",
    5: "RTK FLOAT", 6: "RTK FIXED", 7: "STATIC", 8: "PPP",
}


def _number(value: Any, *, invalid: tuple[int, ...] = (),
            minimum: float = -math.inf, maximum: float = math.inf) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(result) or result in invalid or not minimum <= result <= maximum:
        return None
    return result


def _integer(value: Any, **limits: Any) -> int | None:
    number = _number(value, **limits)
    return int(number) if number is not None and number.is_integer() else None


def _scaled(message: DecodedMessage, field: str, divisor: float = 1.0,
            **limits: Any) -> float | None:
    number = _number(getattr(message, field, None), **limits)
    return number / divisor if number is not None else None


def _first_known(*values: Any) -> Any:
    return next((value for value in values if value is not None), None)


def _coordinates(message: DecodedMessage) -> dict[str, float | None]:
    latitude = _scaled(message, "lat", 1e7, minimum=-900000000, maximum=900000000)
    longitude = _scaled(message, "lon", 1e7, minimum=-1800000000, maximum=1800000000)
    if latitude is None or longitude is None:
        latitude = longitude = None
    return {"latitude": latitude, "longitude": longitude}


def _heartbeat(message: DecodedMessage) -> dict[str, Any]:
    base = _integer(getattr(message, "base_mode", None), minimum=0, maximum=255)
    custom = _integer(getattr(message, "custom_mode", None), minimum=0)
    autopilot = getattr(message, "autopilot", None)
    vehicle = getattr(message, "type", None)
    mode = "UNKNOWN"
    if (base is not None and base & MAV_MODE_FLAG_CUSTOM_MODE_ENABLED and custom is not None
            and autopilot == MAV_AUTOPILOT_ARDUPILOTMEGA and vehicle in COPTER_TYPES):
        mode = COPTER_MODES.get(custom, f"CUSTOM({custom})")
    return {
        "armed": bool(base & MAV_MODE_FLAG_SAFETY_ARMED) if base is not None else None,
        "guided": bool(base & MAV_MODE_FLAG_GUIDED_ENABLED) if base is not None else None,
        "manual_input": bool(base & MAV_MODE_FLAG_MANUAL_INPUT_ENABLED) if base is not None else None,
        "mode": mode,
        "system_status": SYSTEM_STATUS_LABELS.get(getattr(message, "system_status", None), "UNKNOWN"),
    }


def _gps(message: DecodedMessage) -> dict[str, Any]:
    fix = _integer(getattr(message, "fix_type", None), minimum=0, maximum=8)
    position = fix is not None and fix >= 2
    return {
        "fix_type": fix,
        "fix_label": FIX_LABELS.get(fix, "UNKNOWN"),
        "satellites": _integer(getattr(message, "satellites_visible", None),
                               minimum=0, maximum=254),
        "hdop": _scaled(message, "eph", 100, invalid=(UINT16_MAX,), minimum=0, maximum=UINT16_MAX),
        **(_coordinates(message) if position else {"latitude": None, "longitude": None}),
        "altitude_msl_m": _scaled(message, "alt", 1000) if fix is not None and fix >= 3 else None,
        "groundspeed_mps": _scaled(message, "vel", 100, invalid=(UINT16_MAX,),
                                   minimum=0, maximum=UINT16_MAX) if position else None,
    }


def _global_position(message: DecodedMessage) -> dict[str, Any]:
    vx = _scaled(message, "vx", 100)
    vy = _scaled(message, "vy", 100)
    vz = _scaled(message, "vz", 100)
    horizontal = math.hypot(vx, vy) if vx is not None and vy is not None else None
    # MAVLink vz is positive down; the canonical ROS/MAVROS vertical axis is up.
    vertical = -vz if vz is not None else None
    return {
        **_coordinates(message),
        "altitude_msl_m": _scaled(message, "alt", 1000),
        "relative_altitude_m": _scaled(message, "relative_alt", 1000),
        "heading_deg": _scaled(message, "hdg", 100, minimum=0, maximum=35999),
        "groundspeed_mps": horizontal,
        "horizontal_speed_mps": horizontal,
        "vertical_speed_mps": vertical,
        "climb_rate_mps": vertical,
    }


def _attitude(message: DecodedMessage) -> dict[str, Any]:
    # MAVLink R rotates FRD body into NED world. The canonical rotation is
    # S @ R @ D, where S swaps north/east and reverses down, and
    # D = diag(1, -1, -1) converts FLU body coordinates into FRD.
    # Extract ZYX Euler angles from that matrix, rather than assuming Euler
    # triples stay in their principal ranges (MAVLink permits pitch up to pi).
    roll, pitch, yaw = (_scaled(message, axis) for axis in ("roll", "pitch", "yaw"))
    canonical_roll = canonical_pitch = canonical_yaw = None
    if roll is not None and pitch is not None and yaw is not None:
        cp = math.cos(pitch)
        r00, r10 = math.sin(yaw) * cp, math.cos(yaw) * cp
        r20 = math.sin(pitch)
        r21, r22 = cp * math.sin(roll), cp * math.cos(roll)
        canonical_roll = math.degrees(math.atan2(r21, r22))
        canonical_pitch = math.degrees(math.asin(max(-1.0, min(1.0, -r20))))
        canonical_yaw = math.degrees(math.atan2(r10, r00)) % 360

    # Body rates are vector components, not Euler-angle derivatives. FRD->FLU
    # leaves x unchanged and reverses y/z, independently of vehicle orientation.
    rates = []
    for field, sign in (("rollspeed", 1), ("pitchspeed", -1), ("yawspeed", -1)):
        value = _scaled(message, field)
        rates.append(sign * math.degrees(value) if value is not None else None)
    return {
        "roll_deg": canonical_roll, "pitch_deg": canonical_pitch,
        "yaw_deg": canonical_yaw, "angular_velocity_dps": rates,
    }


def _battery_voltage(message: DecodedMessage) -> float | None:
    cells = getattr(message, "voltages", None)
    if cells is None:
        return None
    try:
        # Unused base cells are UINT16_MAX; zero is a valid reported voltage.
        values = [_number(cell, minimum=0, maximum=UINT16_MAX) for cell in cells]
        if any(value is None for value in values):
            return None
        measured = [value for value in values if value != UINT16_MAX]
        if not measured:
            return None
        # Extension cells use zero for unsupported, unlike the base array.
        extended = [_number(cell, minimum=0, maximum=UINT16_MAX)
                    for cell in getattr(message, "voltages_ext", ())]
        if any(value is None for value in extended):
            return None
        return (sum(measured) + sum(extended)) / 1000
    except TypeError:
        return None


def _battery(message: DecodedMessage) -> dict[str, Any]:
    return {
        "battery_voltage_v": _battery_voltage(message),
        "battery_current_a": _scaled(message, "current_battery", 100, invalid=(-1,)),
        "battery_remaining_pct": _scaled(message, "battery_remaining", minimum=0, maximum=100),
        "battery_temperature_c": _scaled(message, "temperature", 100, invalid=(INT16_MAX,)),
        # MAVLink reports hectojoules: 100 J / 3600 J per Wh = 1/36 Wh.
        "energy_consumed_wh": _scaled(message, "energy_consumed", 36, minimum=0),
    }


def _system(message: DecodedMessage) -> dict[str, Any]:
    result = {
        "autopilot_load_pct": _scaled(message, "load", 10, minimum=0, maximum=1000),
        # This is the autopilot's communication statistic, not local UDP loss.
        "communication_drop_pct": _scaled(message, "drop_rate_comm", 100, minimum=0, maximum=10000),
        "communication_errors": _integer(getattr(message, "errors_comm", None), minimum=0),
    }
    for name in ("present", "enabled", "health"):
        result[f"sensors_{name}_mask"] = _integer(
            getattr(message, f"onboard_control_sensors_{name}", None), minimum=0, maximum=2**32 - 1)
    return result


def _system_battery(message: DecodedMessage) -> dict[str, Any]:
    return {
        "battery_voltage_v": _scaled(message, "voltage_battery", 1000,
                                     invalid=(UINT16_MAX,), minimum=0, maximum=UINT16_MAX),
        "battery_current_a": _scaled(message, "current_battery", 100, invalid=(-1,)),
        "battery_remaining_pct": _scaled(message, "battery_remaining", minimum=0, maximum=100),
    }


def _hud(message: DecodedMessage) -> dict[str, Any]:
    heading = _scaled(message, "heading", minimum=0, maximum=360)
    return {
        "airspeed_mps": _scaled(message, "airspeed", minimum=0),
        "groundspeed_mps": _scaled(message, "groundspeed", minimum=0),
        "heading_deg": heading % 360 if heading is not None else None,
        "altitude_msl_m": _scaled(message, "alt"),
        "climb_rate_mps": _scaled(message, "climb"),
        "throttle_pct": _scaled(message, "throttle", minimum=0, maximum=100),
    }


class MavlinkAdapter:
    """Accumulate decoded observations without I/O, timers or background tasks.

    Example (``message`` may be a pymavlink object or a simulated message)::

        adapter = MavlinkAdapter(battery_id=0)
        adapter.apply_message(message)
        frame = adapter.snapshot(timestamp_utc="2026-10-29T12:00:00+00:00")

    Snapshots contain last-received values, not a claim of current freshness.
    The caller must supply a single vehicle's messages. No connection is opened,
    and the adapter never sends messages or imports a MAVLink transport library.

    ``airspeed_sensor_confirmed`` defaults to False. Set it only after verifying
    the origin of VFR_HUD.airspeed outside this adapter. Even with confirmation,
    the latest SYS_STATUS must report a present, enabled and healthy differential
    pressure sensor. Neither HEARTBEAT nor a VFR_HUD value alone confirms origin.
    """

    def __init__(self, *, battery_id: int = 0, airspeed_sensor_confirmed: bool = False) -> None:
        if not isinstance(battery_id, int) or isinstance(battery_id, bool) or not 0 <= battery_id <= UINT8_MAX:
            raise ValueError("battery_id must be an integer in 0..255")
        if not isinstance(airspeed_sensor_confirmed, bool):
            raise ValueError("airspeed_sensor_confirmed must be a boolean")
        self.battery_id = battery_id
        # The caller must independently verify that VFR_HUD carries sensor
        # airspeed for this vehicle/configuration. The field name is not proof:
        # ArduCopter may put GPS groundspeed or an EKF estimate in this field.
        self.airspeed_sensor_confirmed = airspeed_sensor_confirmed
        self._messages: dict[str, dict[str, Any]] = {}

    def apply_message(self, message: DecodedMessage) -> bool:
        """Return whether a supported observation was accepted.

        A new observation replaces all fields for its message type, so missing
        or explicitly unknown values do not silently retain an earlier reading.
        """
        kind = message.get_type()
        decoders = {
            "HEARTBEAT": _heartbeat, "GPS_RAW_INT": _gps,
            "GLOBAL_POSITION_INT": _global_position, "ATTITUDE": _attitude,
            "BATTERY_STATUS": _battery, "SYS_STATUS": _system, "VFR_HUD": _hud,
        }
        if kind not in decoders:
            return False
        if kind == "HEARTBEAT" and (getattr(message, "autopilot", None) == MAV_AUTOPILOT_INVALID
                                    or getattr(message, "type", None) == MAV_TYPE_GCS):
            return False
        if kind == "BATTERY_STATUS" and _integer(getattr(message, "id", None)) != self.battery_id:
            return False
        self._messages[kind] = decoders[kind](message)
        if kind == "SYS_STATUS":
            self._messages["SYS_STATUS_BATTERY"] = _system_battery(message)
        return True

    def reset(self) -> None:
        """Invalidate cached observations without changing normalisation options."""
        self._messages.clear()

    def snapshot(self, *, timestamp_utc: str, elapsed_s: float = 0.0,
                 session_id: str = "MAVLINK", sequence: int = 0,
                 available_message_types: Collection[str] | None = None) -> TelemetryFrame:
        """Build a detached frame, optionally excluding unavailable observations.

        Filtering precedes ALL priority and derived-value calculations. The
        caller owns age policy; omitting the filter preserves offline behaviour.
        SYS_STATUS's battery fallback has the same availability as SYS_STATUS.
        """
        messages = self._messages
        if available_message_types is not None:
            messages = {kind: value for kind, value in messages.items()
                        if ("SYS_STATUS" if kind == "SYS_STATUS_BATTERY" else kind)
                        in available_message_types}
        heartbeat = messages.get("HEARTBEAT", {})
        gps = messages.get("GPS_RAW_INT", {})
        position = messages.get("GLOBAL_POSITION_INT", {})
        hud = messages.get("VFR_HUD", {})
        navigation = {
            name: _first_known(position.get(name), hud.get(name), gps.get(name))
            for name in ("altitude_msl_m", "relative_altitude_m",
                         "heading_deg", "groundspeed_mps", "climb_rate_mps",
                         "horizontal_speed_mps", "vertical_speed_mps", "airspeed_mps",
                         "satellites", "fix_type", "hdop")
        }
        selected_position = next((observation for observation in (position, gps)
                                  if observation.get("latitude") is not None
                                  and observation.get("longitude") is not None), {})
        navigation["latitude"] = selected_position.get("latitude")
        navigation["longitude"] = selected_position.get("longitude")
        navigation["fix_label"] = gps.get("fix_label", "UNKNOWN")
        system = messages.get("SYS_STATUS", {})
        sensor_healthy = all(
            system.get(f"sensors_{name}_mask") is not None
            and system[f"sensors_{name}_mask"] & MAV_SYS_STATUS_SENSOR_DIFFERENTIAL_PRESSURE
            for name in ("present", "enabled", "health")
        )
        if not (self.airspeed_sensor_confirmed and sensor_healthy):
            navigation["airspeed_mps"] = None
        power: dict[str, Any] = {"energy_consumed_wh": None}
        if "BATTERY_STATUS" in messages:
            power.update(messages["BATTERY_STATUS"])
        elif self.battery_id == 0:
            power.update(messages.get("SYS_STATUS_BATTERY", {}))
        voltage, current = power.get("battery_voltage_v"), power.get("battery_current_a")
        if voltage is not None and current is not None:
            power["battery_power_w"] = voltage * current
        frame = TelemetryFrame(
            timestamp_utc=timestamp_utc, elapsed_s=elapsed_s, source="mavlink",
            session_id=session_id, sequence=sequence,
            state={"connected": "HEARTBEAT" in messages,
                   "armed": None, "guided": None, "manual_input": None,
                   **heartbeat, "throttle_pct": hud.get("throttle_pct")},
            navigation=navigation,
            attitude={"angular_velocity_dps": [None, None, None],
                      "linear_acceleration_mps2": [None, None, None],
                      "vibration_mps2": [None, None, None], "max_vibration_mps2": None,
                      **messages.get("ATTITUDE", {})},
            power=power,
            system={"diagnostic_ok": None, "diagnostic_warning": None,
                    "diagnostic_error": None, "diagnostic_stale": None, "data_age_ms": None,
                    **messages.get("SYS_STATUS", {})},
            supervisory={"fault_status": "UNKNOWN", "emergency_status": "UNKNOWN"},
        )
        nav = frame.navigation
        if nav.latitude is not None and nav.longitude is not None and nav.altitude_msl_m is not None:
            frame.route_point = RoutePoint(latitude=nav.latitude, longitude=nav.longitude,
                                           altitude_m=nav.altitude_msl_m, elapsed_s=elapsed_s)
        return frame

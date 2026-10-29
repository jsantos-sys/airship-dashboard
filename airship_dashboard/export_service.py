"""CSV and JSON export helpers."""

from __future__ import annotations

import csv
from io import StringIO
import json

from .models import Incident, SessionSummary, TelemetryFrame


CSV_FIELDS = [
    "timestamp_utc", "elapsed_s", "flight_mode", "armed", "latitude", "longitude",
    "altitude_msl_m", "relative_altitude_m", "heading_deg", "airspeed_mps", "groundspeed_mps",
    "climb_rate_mps", "satellites", "fix_type", "wind_speed_mps", "wind_direction_deg",
    "battery_voltage_v", "battery_current_a", "battery_power_w", "battery_remaining_pct",
    "energy_consumed_wh", "estimated_endurance_min", "estimated_range_km", "safe_return_available",
    "roll_deg", "pitch_deg", "yaw_deg", "max_vibration_mps2", "communication_drop_pct",
    "communication_errors", "esc_telemetry", "active_faults",
]


def frames_to_csv(frames: list[TelemetryFrame]) -> str:
    stream = StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
    writer.writeheader()
    for frame in frames:
        writer.writerow({
            "timestamp_utc": frame.timestamp_utc,
            "elapsed_s": round(frame.elapsed_s, 3),
            "flight_mode": frame.state.mode,
            "armed": frame.state.armed,
            "latitude": frame.navigation.latitude,
            "longitude": frame.navigation.longitude,
            "altitude_msl_m": frame.navigation.altitude_msl_m,
            "relative_altitude_m": frame.navigation.relative_altitude_m,
            "heading_deg": frame.navigation.heading_deg,
            "airspeed_mps": frame.navigation.airspeed_mps,
            "groundspeed_mps": frame.navigation.groundspeed_mps,
            "climb_rate_mps": frame.navigation.climb_rate_mps,
            "satellites": frame.navigation.satellites,
            "fix_type": frame.navigation.fix_type,
            "wind_speed_mps": frame.navigation.wind_speed_mps,
            "wind_direction_deg": frame.navigation.wind_direction_deg,
            "battery_voltage_v": frame.power.battery_voltage_v,
            "battery_current_a": frame.power.battery_current_a,
            "battery_power_w": frame.power.battery_power_w,
            "battery_remaining_pct": frame.power.battery_remaining_pct,
            "energy_consumed_wh": frame.power.energy_consumed_wh,
            "estimated_endurance_min": frame.power.estimated_endurance_min,
            "estimated_range_km": frame.power.estimated_range_km,
            "safe_return_available": frame.power.safe_return_available,
            "roll_deg": frame.attitude.roll_deg,
            "pitch_deg": frame.attitude.pitch_deg,
            "yaw_deg": frame.attitude.yaw_deg,
            "max_vibration_mps2": frame.attitude.max_vibration_mps2,
            "communication_drop_pct": frame.system.communication_drop_pct,
            "communication_errors": frame.system.communication_errors,
            "esc_telemetry": json.dumps([item.model_dump(mode="json") for item in frame.propulsion.esc], separators=(",", ":")),
            "active_faults": json.dumps(frame.supervisory.active_faults, separators=(",", ":")),
        })
    return stream.getvalue()


def session_to_json(frames: list[TelemetryFrame], incidents: list[Incident], summary: SessionSummary) -> str:
    payload = {
        "summary": summary.model_dump(mode="json"),
        "incidents": [incident.model_dump(mode="json") for incident in incidents],
        "frames": [frame.model_dump(mode="json") for frame in frames],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)

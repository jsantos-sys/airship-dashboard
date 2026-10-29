"""Deterministic synthetic flight data for UI and API validation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math

from .models import EscTelemetry, RoutePoint, TelemetryFrame


def _esc(index: int, t: float, thermal_event: bool) -> EscTelemetry:
    rpm = 2280 + index * 28 + 85 * math.sin(t / 9 + index)
    current = 5.2 + 0.55 * math.sin(t / 11 + index * 0.7)
    voltage = 24.6 - 0.004 * t
    temp = 43 + index * 1.7 + 4.0 * math.sin(t / 22 + index)
    if thermal_event and index == 3:
        temp += 32
        current += 1.2
        rpm -= 240
    status = "critical" if temp >= 85 else "warning" if temp >= 70 else "normal"
    return EscTelemetry(
        index=index,
        rpm=rpm,
        voltage_v=voltage,
        current_a=current,
        power_w=voltage * current,
        temperature_c=temp,
        status=status,
    )


def generate_demo_frames(sample_hz: float = 4.0, duration_s: float = 180.0) -> list[TelemetryFrame]:
    """Generate a repeatable near-real-time flight-test session with deliberate events."""

    sample_hz = max(sample_hz, 0.5)
    count = max(2, int(duration_s * sample_hz))
    dt = 1.0 / sample_hz
    started = datetime(2026, 1, 16, 22, 8, 20, tzinfo=timezone.utc)
    frames: list[TelemetryFrame] = []
    energy_wh = 0.0
    base_lat = 41.1450
    base_lon = -8.6100

    for i in range(count):
        t = i * dt
        progress = t / duration_s
        lat = base_lat + 0.0053 * progress + 0.00065 * math.sin(t / 34)
        lon = base_lon + 0.0090 * progress + 0.00075 * math.sin(t / 27)
        altitude = 38 + 2.8 * math.sin(t / 19) + 0.035 * t
        rel_alt = altitude - 32.0
        heading = (62 + 23 * math.sin(t / 41) + 0.15 * t) % 360
        groundspeed = 11.2 + 1.1 * math.sin(t / 16)
        airspeed = 12.0 + 0.9 * math.sin(t / 15 + 0.6)
        satellites = 14
        if 42 <= t <= 49:
            satellites = 6
        if 45 <= t <= 47:
            satellites = 4
        fix_type = 3 if satellites >= 6 else 2
        cross_track = 4.2 * math.sin(t / 18)
        if 108 <= t <= 118:
            cross_track += 28 * math.sin((t - 108) / 10 * math.pi)
        comm_drop = 0.35 + 0.22 * abs(math.sin(t / 22))
        if 132 <= t <= 138:
            comm_drop = 3.5 + 2.4 * math.sin((t - 132) / 6 * math.pi)
        vibration = [
            4.0 + 1.8 * math.sin(t / 5),
            3.4 + 1.4 * math.sin(t / 6 + 1.1),
            5.1 + 1.7 * math.sin(t / 4 + 0.4),
        ]
        if 118 <= t <= 124:
            vibration[2] += 14.5 * math.sin((t - 118) / 6 * math.pi)
        thermal_event = 80 <= t <= 96
        esc = [_esc(index, t, thermal_event) for index in range(1, 5)]
        rpms = [item.rpm or 0.0 for item in esc]
        temps = [item.temperature_c or 0.0 for item in esc]
        total_current = sum(item.current_a or 0.0 for item in esc)
        total_power = sum(item.power_w or 0.0 for item in esc)

        battery_current = 19.5 + 2.2 * math.sin(t / 17) + (2.0 if thermal_event else 0.0)
        battery_voltage = 25.1 - 0.018 * t - 0.22 * math.sin(t / 10)
        if 145 <= t <= 151:
            battery_voltage -= 1.4 * math.sin((t - 145) / 6 * math.pi)
        battery_power = max(0.0, battery_voltage * battery_current)
        energy_wh += battery_power * dt / 3600.0
        remaining_pct = max(18.0, 96.0 - 0.24 * t)
        energy_remaining_wh = 480.0 * remaining_pct / 100.0
        mean_power_for_estimate = max(1.0, battery_power)
        endurance_min = energy_remaining_wh / mean_power_for_estimate * 60.0
        estimated_range_km = endurance_min / 60.0 * groundspeed * 3.6
        distance_home = 100 + progress * 1150
        return_margin = (estimated_range_km * 1000 - distance_home) / max(estimated_range_km * 1000, 1.0) * 100
        safe_return = not (156 <= t <= 165)

        mission_status = "TRANSIT" if t < 150 else "RETURN PREPARATION"
        emergency_status = "NORMAL" if safe_return else "ATTENTION"
        active_faults = [] if safe_return else ["RETURN_ENERGY_MARGIN"]
        timestamp = started + timedelta(seconds=t)
        frame = TelemetryFrame(
            timestamp_utc=timestamp.isoformat(),
            elapsed_s=t,
            source="demo",
            session_id="AIRSHIP-DEMO-001",
            sequence=i,
            state={
                "connected": True,
                "armed": t > 2,
                "guided": True,
                "manual_input": False,
                "mode": "AUTO" if t < 150 else "GUIDED",
                "system_status": "ACTIVE",
                "throttle_pct": 43 + 8 * math.sin(t / 13),
            },
            navigation={
                "latitude": lat,
                "longitude": lon,
                "altitude_msl_m": altitude,
                "relative_altitude_m": rel_alt,
                "heading_deg": heading,
                "groundspeed_mps": groundspeed,
                "airspeed_mps": airspeed,
                "climb_rate_mps": 0.15 * math.cos(t / 19),
                "horizontal_speed_mps": groundspeed,
                "vertical_speed_mps": 0.15 * math.cos(t / 19),
                "target_heading_deg": (heading + 4.5 * math.sin(t / 12)) % 360,
                "target_altitude_m": altitude + 2.0,
                "waypoint_distance_m": max(0.0, 900 - 4.4 * t),
                "cross_track_error_m": cross_track,
                "altitude_error_m": 2.0 - 1.4 * math.sin(t / 16),
                "airspeed_error_mps": 0.6 * math.sin(t / 12),
                "satellites": satellites,
                "fix_type": fix_type,
                "fix_label": "3D FIX" if fix_type == 3 else "2D FIX",
                "hdop": 0.85 if satellites >= 8 else 2.4,
                "wind_speed_mps": 4.4 + 0.8 * math.sin(t / 35),
                "wind_direction_deg": 235 + 12 * math.sin(t / 28),
                "distance_home_m": distance_home,
            },
            attitude={
                "roll_deg": 3.2 * math.sin(t / 4.4),
                "pitch_deg": 2.1 * math.sin(t / 5.2 + 0.4),
                # Synthetic body attitude uses ENU/FLU; heading remains a
                # clockwise-from-north compass bearing in NavigationData.
                "yaw_deg": (90.0 - heading) % 360.0,
                "angular_velocity_dps": [1.3 * math.sin(t / 2), 0.9 * math.sin(t / 2.6), 2.2 * math.sin(t / 3.4)],
                "linear_acceleration_mps2": [0.4 * math.sin(t / 3), 0.3 * math.sin(t / 4), 9.81 + 0.25 * math.sin(t / 2.2)],
                "vibration_mps2": vibration,
                "max_vibration_mps2": max(abs(value) for value in vibration),
            },
            power={
                "battery_voltage_v": battery_voltage,
                "battery_current_a": battery_current,
                "battery_power_w": battery_power,
                "battery_remaining_pct": remaining_pct,
                "battery_temperature_c": 34 + 4 * progress,
                "energy_consumed_wh": energy_wh,
                "energy_remaining_wh": energy_remaining_wh,
                "estimated_endurance_min": endurance_min,
                "estimated_range_km": estimated_range_km,
                "return_energy_margin_pct": return_margin,
                "safe_return_available": safe_return,
            },
            propulsion={
                "esc": esc,
                "mean_rpm": sum(rpms) / len(rpms),
                "rpm_spread_pct": (max(rpms) - min(rpms)) / max(sum(rpms) / len(rpms), 1.0) * 100,
                "maximum_temperature_c": max(temps),
                "total_current_a": total_current,
                "total_power_w": total_power,
            },
            system={
                "autopilot_load_pct": 31 + 7 * math.sin(t / 31),
                "communication_drop_pct": comm_drop,
                "communication_errors": int(max(0, (t - 130) // 2)) if t >= 130 else 0,
                "sensors_present_mask": 0x1F,
                "sensors_enabled_mask": 0x1F,
                "sensors_health_mask": 0x1F,
                "diagnostic_ok": 11,
                "diagnostic_warning": 1 if comm_drop >= 2 else 0,
                "diagnostic_error": 0,
                "diagnostic_stale": 0,
                "data_age_ms": 34 + 9 * abs(math.sin(t / 17)),
                "source_rate_hz": sample_hz,
            },
            supervisory={
                "mission_status": mission_status,
                "power_status": "NOMINAL" if battery_voltage >= 22.5 else "ATTENTION",
                "energy_status": "NOMINAL" if remaining_pct >= 30 else "LOW",
                "fault_status": "CLEAR" if not active_faults else "ACTIVE",
                "emergency_status": emergency_status,
                "active_faults": active_faults,
                "emergency_alert": "Safe return unavailable" if not safe_return else None,
                "telemetry_payload": {"source": "synthetic", "quality": "validation-only"},
            },
            route_point=RoutePoint(latitude=lat, longitude=lon, altitude_m=altitude, elapsed_s=t),
        )
        frames.append(frame)
    return frames

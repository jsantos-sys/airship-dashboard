"""Canonical telemetry and reporting models.

The browser never depends directly on ROS or MAVLink message types. Every source adapter
normalises incoming data into these models. This keeps the UI stable while the acquisition
layer changes from RosBag playback to live UAV telemetry.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


Severity = Literal["normal", "advisory", "warning", "critical", "unknown"]


class RoutePoint(BaseModel):
    """One geodetic trajectory point."""

    latitude: float
    longitude: float
    altitude_m: float
    elapsed_s: float


class FlightState(BaseModel):
    connected: bool = False
    # Nullable observations let live adapters distinguish unknown from false.
    # Defaults remain unchanged for existing demo and RosBag callers.
    armed: bool | None = False
    guided: bool | None = False
    manual_input: bool | None = False
    mode: str = "UNKNOWN"
    system_status: str = "UNKNOWN"
    throttle_pct: float | None = 0.0


class NavigationData(BaseModel):
    """Geodetic navigation; compass heading is clockwise from north, in degrees.

    Vertical speed/climb are positive up. Heading is distinct from ENU yaw.
    """

    latitude: float | None = None
    longitude: float | None = None
    altitude_msl_m: float | None = None
    relative_altitude_m: float | None = None
    heading_deg: float | None = None
    groundspeed_mps: float | None = None
    airspeed_mps: float | None = None
    climb_rate_mps: float | None = None
    horizontal_speed_mps: float | None = None
    vertical_speed_mps: float | None = None
    target_heading_deg: float | None = None
    target_altitude_m: float | None = None
    waypoint_distance_m: float | None = None
    cross_track_error_m: float | None = None
    altitude_error_m: float | None = None
    airspeed_error_mps: float | None = None
    satellites: int | None = None
    fix_type: int | None = None
    fix_label: str = "UNKNOWN"
    hdop: float | None = None
    wind_speed_mps: float | None = None
    wind_direction_deg: float | None = None
    distance_home_m: float | None = None


class AttitudeData(BaseModel):
    """Body FLU (forward/left/up) orientation in world ENU (east/north/up).

    Rotation is Rz(yaw) @ Ry(pitch) @ Rx(roll), mapping body to world.
    Euler angles are in degrees: roll [-180, 180], pitch [-90, 90], yaw [0, 360).
    Yaw is counterclockwise from east, so level north corresponds to 90 degrees.
    Body angular velocity is [x, y, z] in deg/s, not Euler-angle derivatives;
    acceleration is expressed in the same FLU body axes. Vibration is a per-axis
    magnitude. Sources must normalise before constructing this model. See
    docs/ARCHITECTURE.md for conversion and singularity details.
    """

    roll_deg: float | None = None
    pitch_deg: float | None = None
    yaw_deg: float | None = None
    angular_velocity_dps: list[float | None] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    linear_acceleration_mps2: list[float | None] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    vibration_mps2: list[float | None] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    max_vibration_mps2: float | None = 0.0


class PowerData(BaseModel):
    battery_voltage_v: float | None = None
    battery_current_a: float | None = None
    battery_power_w: float | None = None
    battery_remaining_pct: float | None = None
    battery_temperature_c: float | None = None
    energy_consumed_wh: float | None = 0.0
    energy_remaining_wh: float | None = None
    estimated_endurance_min: float | None = None
    estimated_range_km: float | None = None
    return_energy_margin_pct: float | None = None
    safe_return_available: bool | None = None


class EscTelemetry(BaseModel):
    index: int
    rpm: float | None = None
    voltage_v: float | None = None
    current_a: float | None = None
    power_w: float | None = None
    temperature_c: float | None = None
    status: Severity = "unknown"


class PropulsionData(BaseModel):
    esc: list[EscTelemetry] = Field(default_factory=list)
    mean_rpm: float | None = None
    rpm_spread_pct: float | None = None
    maximum_temperature_c: float | None = None
    total_current_a: float | None = None
    total_power_w: float | None = None


class SystemData(BaseModel):
    autopilot_load_pct: float | None = None
    communication_drop_pct: float | None = None
    communication_errors: int | None = None
    sensors_present_mask: int | None = None
    sensors_enabled_mask: int | None = None
    sensors_health_mask: int | None = None
    diagnostic_ok: int | None = 0
    diagnostic_warning: int | None = 0
    diagnostic_error: int | None = 0
    diagnostic_stale: int | None = 0
    data_age_ms: float | None = 0.0
    source_rate_hz: float | None = None


class SupervisoryData(BaseModel):
    mission_status: str = "UNKNOWN"
    power_status: str = "UNKNOWN"
    energy_status: str = "UNKNOWN"
    fault_status: str = "CLEAR"
    emergency_status: str = "NORMAL"
    active_faults: list[str] = Field(default_factory=list)
    emergency_alert: str | None = None
    telemetry_payload: dict[str, Any] | str | None = None


class TelemetryFrame(BaseModel):
    """Normalised telemetry state at a specific point in time."""

    timestamp_utc: str
    elapsed_s: float
    source: str
    session_id: str
    sequence: int
    state: FlightState = Field(default_factory=FlightState)
    navigation: NavigationData = Field(default_factory=NavigationData)
    attitude: AttitudeData = Field(default_factory=AttitudeData)
    power: PowerData = Field(default_factory=PowerData)
    propulsion: PropulsionData = Field(default_factory=PropulsionData)
    system: SystemData = Field(default_factory=SystemData)
    supervisory: SupervisoryData = Field(default_factory=SupervisoryData)
    route_point: RoutePoint | None = None


class Incident(BaseModel):
    id: str
    rule_id: str
    subsystem: str
    title: str
    severity: Literal["advisory", "warning", "critical"]
    started_s: float
    ended_s: float | None = None
    duration_s: float | None = None
    peak_value: float | int | str | bool | None = None
    threshold_text: str
    unit: str = ""
    recommendation: str
    acknowledged: bool = False


class TopicInventoryItem(BaseModel):
    name: str
    message_type: str
    message_count: int
    average_rate_hz: float
    active: bool


class MetadataSummary(BaseModel):
    available: bool = False
    storage_identifier: str | None = None
    version: int | None = None
    duration_s: float | None = None
    starting_time_utc: str | None = None
    message_count: int | None = None
    topic_count: int = 0
    active_topic_count: int = 0
    inactive_topic_count: int = 0
    topics: list[TopicInventoryItem] = Field(default_factory=list)
    source_path: str | None = None
    warning: str | None = None


class SessionSummary(BaseModel):
    session_id: str
    source: str
    label: str
    duration_s: float
    sample_count: int
    nominal_rate_hz: float
    started_utc: str
    ended_utc: str
    metadata: MetadataSummary
    metrics: dict[str, Any]
    incident_counts: dict[str, int]
    disclaimer: str | None = None


class PlaybackStatus(BaseModel):
    playing: bool
    speed: float
    index: int
    frame_count: int
    elapsed_s: float
    progress_pct: float
    loop: bool


class PlaybackCommand(BaseModel):
    action: Literal["play", "pause", "toggle", "reset", "seek", "speed", "loop"]
    value: float | bool | None = None

"""Runtime configuration for the AIRSHIP telemetry dashboard."""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import ip_address
import math
import os
from pathlib import Path
from typing import overload


PROJECT_ROOT = Path(__file__).resolve().parents[1]

MAVLINK_TIMEOUT_FIELDS = (
    "mavlink_heartbeat_timeout_s", "mavlink_attitude_timeout_s",
    "mavlink_position_timeout_s", "mavlink_gps_timeout_s",
    "mavlink_battery_timeout_s", "mavlink_system_timeout_s", "mavlink_hud_timeout_s",
)
# Caps are configuration limits, not preallocated buffers or RAM guarantees.
MAVLINK_RETENTION_CAPS = {
    "mavlink_history_limit": 10_000,
    "mavlink_route_limit": 10_000,
    "mavlink_incident_limit": 10_000,
    "mavlink_receive_queue_limit": 4096,
}


@overload
def _env_number(name: str, default: int) -> int: ...


@overload
def _env_number(name: str, default: float) -> float: ...


def _env_number(name: str, default: int | float) -> int | float:
    value = os.getenv(name)
    if value is None:
        return default
    converter = int if isinstance(default, int) else float
    try:
        return converter(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid {converter.__name__}") from exc


def _validate_integer(name: str, value: object, minimum: int, maximum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in {minimum}..{maximum}")


def _optional_path(value: str | None) -> Path | None:
    if not value:
        return None
    return Path(value).expanduser().resolve()


@dataclass(slots=True)
class Settings:
    """Application settings; construction and from_env validate without I/O.

    MAVLink fields only describe future acquisition; they do not start it.
    Settings remain mutable for legacy CLI overrides. Call validate() after
    programmatic overrides; assignment itself deliberately retains old behaviour.
    """

    source: str = "demo"
    bag_dir: Path | None = None
    metadata_path: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8000
    sample_hz: float = 4.0
    playback_speed: float = 1.0
    battery_capacity_wh: float = 480.0
    ros_store: str = "latest"
    project_root: Path = PROJECT_ROOT
    web_dir: Path = PROJECT_ROOT / "web"
    thresholds_path: Path = PROJECT_ROOT / "config" / "thresholds.yaml"
    # UDP bind configuration is independent of the existing HTTP host/port.
    mavlink_udp_address: str = "127.0.0.1"
    mavlink_udp_port: int = 14550
    mavlink_system_id: int = 1
    mavlink_component_id: int = 1
    mavlink_battery_id: int = 0
    mavlink_heartbeat_timeout_s: float = 5.0
    mavlink_attitude_timeout_s: float = 2.0
    mavlink_position_timeout_s: float = 2.0
    mavlink_gps_timeout_s: float = 5.0
    mavlink_battery_timeout_s: float = 5.0
    mavlink_system_timeout_s: float = 5.0
    mavlink_hud_timeout_s: float = 2.0
    mavlink_publish_hz: float = 4.0
    mavlink_history_limit: int = 2400
    mavlink_route_limit: int = 2000
    mavlink_incident_limit: int = 1000
    mavlink_receive_queue_limit: int = 256

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Reject invalid acquisition configuration, with no dependency imports."""
        if not isinstance(self.source, str) or self.source not in {"demo", "rosbag", "mavlink"}:
            raise ValueError("source must be one of: demo, rosbag, mavlink")
        _validate_integer("port", self.port, 1, 65535)
        _validate_integer("mavlink_udp_port", self.mavlink_udp_port, 1, 65535)
        if not isinstance(self.mavlink_udp_address, str):
            raise ValueError("mavlink_udp_address must be a numeric IPv4 or IPv6 address")
        try:
            ip_address(self.mavlink_udp_address)
        except ValueError as exc:
            raise ValueError("mavlink_udp_address must be a numeric IPv4 or IPv6 address") from exc
        _validate_integer("mavlink_system_id", self.mavlink_system_id, 1, 255)
        _validate_integer("mavlink_component_id", self.mavlink_component_id, 1, 255)
        _validate_integer("mavlink_battery_id", self.mavlink_battery_id, 0, 255)
        for name in (*MAVLINK_TIMEOUT_FIELDS, "mavlink_publish_hz"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a finite positive number")
            try:
                valid = math.isfinite(value) and value > 0
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(f"{name} must be a finite positive number")
        if self.mavlink_publish_hz > 100:
            raise ValueError("mavlink_publish_hz must not exceed 100 Hz")
        for name, maximum in MAVLINK_RETENTION_CAPS.items():
            _validate_integer(name, getattr(self, name), 1, maximum)

    @classmethod
    def from_env(cls) -> "Settings":
        """Build settings from environment variables using safe local defaults."""

        return cls(
            source=os.getenv("AIRSHIP_SOURCE", "demo").strip().lower(),
            bag_dir=_optional_path(os.getenv("AIRSHIP_BAG_DIR")),
            metadata_path=_optional_path(os.getenv("AIRSHIP_METADATA_PATH")),
            host=os.getenv("AIRSHIP_HOST", "127.0.0.1"),
            port=_env_number("AIRSHIP_PORT", 8000),
            sample_hz=float(os.getenv("AIRSHIP_SAMPLE_HZ", "4.0")),
            playback_speed=float(os.getenv("AIRSHIP_PLAYBACK_SPEED", "1.0")),
            battery_capacity_wh=float(os.getenv("AIRSHIP_BATTERY_CAPACITY_WH", "480.0")),
            ros_store=os.getenv("AIRSHIP_ROS_STORE", "latest"),
            mavlink_udp_address=os.getenv("AIRSHIP_MAVLINK_UDP_ADDRESS", "127.0.0.1").strip(),
            mavlink_udp_port=_env_number("AIRSHIP_MAVLINK_UDP_PORT", 14550),
            mavlink_system_id=_env_number("AIRSHIP_MAVLINK_SYSTEM_ID", 1),
            mavlink_component_id=_env_number("AIRSHIP_MAVLINK_COMPONENT_ID", 1),
            mavlink_battery_id=_env_number("AIRSHIP_MAVLINK_BATTERY_ID", 0),
            mavlink_heartbeat_timeout_s=_env_number("AIRSHIP_MAVLINK_HEARTBEAT_TIMEOUT_S", 5.0),
            mavlink_attitude_timeout_s=_env_number("AIRSHIP_MAVLINK_ATTITUDE_TIMEOUT_S", 2.0),
            mavlink_position_timeout_s=_env_number("AIRSHIP_MAVLINK_POSITION_TIMEOUT_S", 2.0),
            mavlink_gps_timeout_s=_env_number("AIRSHIP_MAVLINK_GPS_TIMEOUT_S", 5.0),
            mavlink_battery_timeout_s=_env_number("AIRSHIP_MAVLINK_BATTERY_TIMEOUT_S", 5.0),
            mavlink_system_timeout_s=_env_number("AIRSHIP_MAVLINK_SYSTEM_TIMEOUT_S", 5.0),
            mavlink_hud_timeout_s=_env_number("AIRSHIP_MAVLINK_HUD_TIMEOUT_S", 2.0),
            mavlink_publish_hz=_env_number("AIRSHIP_MAVLINK_PUBLISH_HZ", 4.0),
            mavlink_history_limit=_env_number("AIRSHIP_MAVLINK_HISTORY_LIMIT", 2400),
            mavlink_route_limit=_env_number("AIRSHIP_MAVLINK_ROUTE_LIMIT", 2000),
            mavlink_incident_limit=_env_number("AIRSHIP_MAVLINK_INCIDENT_LIMIT", 1000),
            mavlink_receive_queue_limit=_env_number("AIRSHIP_MAVLINK_RECEIVE_QUEUE_LIMIT", 256),
        )

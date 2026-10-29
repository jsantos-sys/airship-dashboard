"""Runtime configuration for the AIRSHIP telemetry dashboard."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _optional_path(value: str | None) -> Path | None:
    if not value:
        return None
    return Path(value).expanduser().resolve()


@dataclass(slots=True)
class Settings:
    """Application settings shared by CLI, tests and the ASGI app."""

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

    @classmethod
    def from_env(cls) -> "Settings":
        """Build settings from environment variables using safe local defaults."""

        return cls(
            source=os.getenv("AIRSHIP_SOURCE", "demo").strip().lower(),
            bag_dir=_optional_path(os.getenv("AIRSHIP_BAG_DIR")),
            metadata_path=_optional_path(os.getenv("AIRSHIP_METADATA_PATH")),
            host=os.getenv("AIRSHIP_HOST", "127.0.0.1"),
            port=int(os.getenv("AIRSHIP_PORT", "8000")),
            sample_hz=float(os.getenv("AIRSHIP_SAMPLE_HZ", "4.0")),
            playback_speed=float(os.getenv("AIRSHIP_PLAYBACK_SPEED", "1.0")),
            battery_capacity_wh=float(os.getenv("AIRSHIP_BATTERY_CAPACITY_WH", "480.0")),
            ros_store=os.getenv("AIRSHIP_ROS_STORE", "latest"),
        )

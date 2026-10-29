"""Session loading, metrics and playback control."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Settings
from .demo_data import generate_demo_frames
from .metadata import parse_metadata
from .models import Incident, PlaybackStatus, SessionSummary, TelemetryFrame
from .rosbag_adapter import load_rosbag_frames
from .thresholds import evaluate_incidents, load_rules


def _values(frames: list[TelemetryFrame], getter) -> list[float]:
    result: list[float] = []
    for frame in frames:
        value = getter(frame)
        if value is not None:
            result.append(float(value))
    return result


def _metric_stats(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"min": None, "mean": None, "max": None}
    return {"min": min(values), "mean": sum(values) / len(values), "max": max(values)}


def calculate_metrics(frames: list[TelemetryFrame]) -> dict[str, Any]:
    return {
        "altitude_msl_m": _metric_stats(_values(frames, lambda f: f.navigation.altitude_msl_m)),
        "groundspeed_mps": _metric_stats(_values(frames, lambda f: f.navigation.groundspeed_mps)),
        "airspeed_mps": _metric_stats(_values(frames, lambda f: f.navigation.airspeed_mps)),
        "battery_voltage_v": _metric_stats(_values(frames, lambda f: f.power.battery_voltage_v)),
        "battery_current_a": _metric_stats(_values(frames, lambda f: f.power.battery_current_a)),
        "battery_remaining_pct": _metric_stats(_values(frames, lambda f: f.power.battery_remaining_pct)),
        "esc_temperature_c": _metric_stats(_values(frames, lambda f: f.propulsion.maximum_temperature_c)),
        "max_vibration_mps2": _metric_stats(_values(frames, lambda f: f.attitude.max_vibration_mps2)),
        "cross_track_error_m": _metric_stats(_values(frames, lambda f: abs(f.navigation.cross_track_error_m) if f.navigation.cross_track_error_m is not None else None)),
        "communication_drop_pct": _metric_stats(_values(frames, lambda f: f.system.communication_drop_pct)),
        "energy_consumed_wh": frames[-1].power.energy_consumed_wh if frames else None,
    }


class DashboardSession:
    """All normalised frames, metadata, alerts and summary data for one session."""

    def __init__(self, frames: list[TelemetryFrame], incidents: list[Incident], summary: SessionSummary, rules: list[dict[str, Any]], warnings: list[str]):
        self.frames = frames
        self.incidents = incidents
        self.summary = summary
        self.rules = rules
        self.warnings = warnings

    @classmethod
    def load(cls, settings: Settings) -> "DashboardSession":
        if settings.source not in {"demo", "rosbag"}:
            raise ValueError(
                "DashboardSession.load supports demo and rosbag playback only. "
                "MAVLink configuration is supported, but live acquisition is not implemented yet."
            )
        rules = load_rules(settings.thresholds_path)
        warnings: list[str] = []
        if settings.source == "rosbag":
            if settings.bag_dir is None:
                raise ValueError("RosBag source requires --bag-dir or AIRSHIP_BAG_DIR.")
            result = load_rosbag_frames(
                settings.bag_dir,
                sample_hz=settings.sample_hz,
                battery_capacity_wh=settings.battery_capacity_wh,
                ros_store=settings.ros_store,
            )
            frames = result.frames
            warnings.extend(result.warnings)
            metadata_path = settings.bag_dir / "metadata.yaml" if settings.bag_dir.is_dir() else settings.bag_dir.parent / "metadata.yaml"
            metadata = parse_metadata(metadata_path)
            label = f"RosBag playback - {settings.bag_dir.name}"
            disclaimer = "ROSBAG PLAYBACK: verify message definitions, clock alignment and engineering thresholds before analysis conclusions."
        else:
            frames = generate_demo_frames(settings.sample_hz)
            metadata_path = settings.metadata_path
            metadata = parse_metadata(metadata_path) if metadata_path else parse_metadata(None)
            label = "Synthetic validation session"
            disclaimer = "DEMO DATA: all displayed measurements and incidents are synthetic and must not be interpreted as flight-test results."

        incidents = evaluate_incidents(frames, rules)
        counts = {"advisory": 0, "warning": 0, "critical": 0}
        for incident in incidents:
            counts[incident.severity] += 1
        started = frames[0].timestamp_utc if frames else datetime.now().astimezone().isoformat()
        ended = frames[-1].timestamp_utc if frames else started
        duration = frames[-1].elapsed_s if frames else 0.0
        summary = SessionSummary(
            session_id=frames[0].session_id if frames else "AIRSHIP-EMPTY",
            source=settings.source,
            label=label,
            duration_s=duration,
            sample_count=len(frames),
            nominal_rate_hz=settings.sample_hz,
            started_utc=started,
            ended_utc=ended,
            metadata=metadata,
            metrics=calculate_metrics(frames),
            incident_counts=counts,
            disclaimer=disclaimer,
        )
        return cls(frames, incidents, summary, rules, warnings)


class PlaybackController:
    """Concurrency-safe state machine used by the REST and WebSocket playback controls."""

    def __init__(self, frame_count: int, speed: float = 1.0) -> None:
        self.frame_count = max(0, frame_count)
        self.index = 0
        self.playing = True
        self.speed = max(0.25, min(float(speed), 8.0))
        self.loop = True
        self._lock = asyncio.Lock()

    async def current_frame(self, frames: list[TelemetryFrame]) -> TelemetryFrame | None:
        async with self._lock:
            if not frames:
                return None
            self.index = min(max(self.index, 0), len(frames) - 1)
            return frames[self.index]

    async def advance(self) -> None:
        async with self._lock:
            if self.frame_count <= 1:
                return
            if self.index >= self.frame_count - 1:
                if self.loop:
                    self.index = 0
                else:
                    self.playing = False
            else:
                self.index += 1

    async def snapshot(self, frames: list[TelemetryFrame]) -> PlaybackStatus:
        async with self._lock:
            frame_count = len(frames)
            index = min(self.index, frame_count - 1) if frame_count else 0
            elapsed = frames[index].elapsed_s if frame_count else 0.0
            progress = (index / max(frame_count - 1, 1)) * 100.0 if frame_count else 0.0
            return PlaybackStatus(
                playing=self.playing,
                speed=self.speed,
                index=index,
                frame_count=frame_count,
                elapsed_s=elapsed,
                progress_pct=progress,
                loop=self.loop,
            )

    async def command(self, action: str, value: float | bool | None = None) -> None:
        async with self._lock:
            if action == "play":
                self.playing = True
            elif action == "pause":
                self.playing = False
            elif action == "toggle":
                self.playing = not self.playing
            elif action == "reset":
                self.index = 0
            elif action == "seek":
                numeric = float(value or 0.0)
                # Browser sends percentage in the range 0..100.
                numeric = max(0.0, min(numeric, 100.0))
                self.index = int(round((numeric / 100.0) * max(self.frame_count - 1, 0)))
            elif action == "speed":
                self.speed = max(0.25, min(float(value or 1.0), 8.0))
            elif action == "loop":
                self.loop = bool(value)
            else:
                raise ValueError(f"Unsupported playback action: {action}")

    async def history_slice(self, frames: list[TelemetryFrame], limit: int) -> list[TelemetryFrame]:
        async with self._lock:
            if not frames:
                return []
            end = min(self.index + 1, len(frames))
            start = max(0, end - limit)
            return frames[start:end]

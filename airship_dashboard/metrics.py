"""Incremental min/mean/max over the live session's retained publication window.

The series match session.calculate_metrics; playback is deliberately unchanged.
One bounded contribution row is stored per frame. Monotone min/max queues and a
compensated running sum support eviction without rescanning telemetry history.
Unknown/nonfinite readings are excluded, while real numeric zero is retained.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Any, Literal

from .models import TelemetryFrame


METRIC_PATHS = {
    "altitude_msl_m": "navigation.altitude_msl_m",
    "groundspeed_mps": "navigation.groundspeed_mps",
    "airspeed_mps": "navigation.airspeed_mps",
    "battery_voltage_v": "power.battery_voltage_v",
    "battery_current_a": "power.battery_current_a",
    "battery_remaining_pct": "power.battery_remaining_pct",
    "esc_temperature_c": "propulsion.maximum_temperature_c",
    "max_vibration_mps2": "attitude.max_vibration_mps2",
    "cross_track_error_m": "navigation.cross_track_error_m",
    "communication_drop_pct": "system.communication_drop_pct",
}


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


class _Series:
    def __init__(self):
        self.count = 0
        self.total = self.correction = 0.0
        self.minimum: deque[tuple[int, float]] = deque()
        self.maximum: deque[tuple[int, float]] = deque()

    def _sum(self, value: float) -> None:
        result = self.total + value
        self.correction += ((self.total - result) + value if abs(self.total) >= abs(value)
                            else (value - result) + self.total)
        self.total = result

    def append(self, index: int, value: float | None) -> None:
        if value is None:
            return
        self.count += 1
        self._sum(value)
        while self.minimum and self.minimum[-1][1] >= value:
            self.minimum.pop()
        while self.maximum and self.maximum[-1][1] <= value:
            self.maximum.pop()
        self.minimum.append((index, value))
        self.maximum.append((index, value))

    def remove(self, index: int, value: float | None) -> None:
        if value is not None:
            self.count -= 1
            self._sum(-value)
            if not self.count:
                self.total = self.correction = 0.0
        while self.minimum and self.minimum[0][0] <= index:
            self.minimum.popleft()
        while self.maximum and self.maximum[0][0] <= index:
            self.maximum.popleft()

    def snapshot(self) -> dict[str, float | None]:
        return {"min": self.minimum[0][1] if self.minimum else None,
                "mean": (self.total + self.correction) / self.count if self.count else None,
                "max": self.maximum[0][1] if self.maximum else None}


@dataclass(frozen=True, slots=True)
class WindowMetricsSnapshot:
    scope: Literal["retained_window"]
    frame_count: int
    start_elapsed_s: float | None
    end_elapsed_s: float | None
    statistics: dict[str, dict[str, float | None]]
    valid_counts: dict[str, int]
    reported_energy_consumed_wh: float | None


@dataclass(frozen=True, slots=True)
class _Contribution:
    index: int
    elapsed_s: float
    values: dict[str, float | None]
    energy: float | None


class RollingWindowMetrics:
    """Publication-weighted statistics, not counts of new sensor observations.

    reported_energy_consumed_wh is the latest frame's source cumulative value;
    it is NOT an estimate of energy consumed inside the retained window.
    """

    def __init__(self, capacity: int):
        if isinstance(capacity, bool) or not isinstance(capacity, int) or not 1 <= capacity <= 10000:
            raise ValueError("Metric capacity must be an integer in 1..10000")
        self._capacity = capacity
        self.clear()

    def clear(self) -> None:
        self._rows: deque[_Contribution] = deque(maxlen=self._capacity)
        self._series = {name: _Series() for name in METRIC_PATHS}
        self._next_index = 0

    def append(self, frame: TelemetryFrame) -> None:
        if not math.isfinite(frame.elapsed_s) or (self._rows and frame.elapsed_s < self._rows[-1].elapsed_s):
            raise ValueError("Metrics require finite nondecreasing elapsed time; clear on epoch change")
        values = {}
        for name, path in METRIC_PATHS.items():
            section, field = path.split(".")
            value = _finite(getattr(getattr(frame, section), field))
            values[name] = abs(value) if value is not None and name == "cross_track_error_m" else value
        if len(self._rows) == self._capacity:
            expired = self._rows.popleft()
            for name, series in self._series.items():
                series.remove(expired.index, expired.values[name])
        index = self._next_index
        self._next_index += 1
        self._rows.append(_Contribution(index, frame.elapsed_s, values, _finite(frame.power.energy_consumed_wh)))
        for name, value in values.items():
            self._series[name].append(index, value)

    def snapshot(self) -> WindowMetricsSnapshot:
        return WindowMetricsSnapshot("retained_window", len(self._rows),
            self._rows[0].elapsed_s if self._rows else None, self._rows[-1].elapsed_s if self._rows else None,
            {name: series.snapshot() for name, series in self._series.items()},
            {name: series.count for name, series in self._series.items()},
            self._rows[-1].energy if self._rows else None)

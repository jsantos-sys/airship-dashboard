"""Threshold loading and incident extraction."""

from __future__ import annotations

from collections import OrderedDict, deque
import copy
from dataclasses import dataclass, replace
import math
from pathlib import Path
from typing import Any, Literal

import yaml

from .models import Incident, TelemetryFrame


def load_rules(path: Path) -> list[dict[str, Any]]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return list(payload.get("rules") or [])


def _value_at(frame: TelemetryFrame, path: str) -> Any:
    current: Any = frame
    for part in path.split("."):
        current = getattr(current, part, None)
        if current is None:
            return None
    return current


def _severity(rule: dict[str, Any], value: Any) -> str | None:
    if value is None:
        return None
    comparison = rule.get("comparison")
    warning = rule.get("warning")
    critical = rule.get("critical")
    try:
        if comparison == "below":
            number = float(value)
            if critical is not None and number < float(critical):
                return "critical"
            if warning is not None and number < float(warning):
                return "warning"
        elif comparison == "above":
            number = float(value)
            if critical is not None and number > float(critical):
                return "critical"
            if warning is not None and number > float(warning):
                return "warning"
        elif comparison == "absolute_above":
            number = abs(float(value))
            if critical is not None and number > float(critical):
                return "critical"
            if warning is not None and number > float(warning):
                return "warning"
        elif comparison == "is_false" and value is False:
            return "critical"
    except (TypeError, ValueError):
        return None
    return None


def _threshold_text(rule: dict[str, Any], severity: str) -> str:
    comparison = str(rule.get("comparison", ""))
    threshold = rule.get(severity)
    if comparison == "is_false":
        return "Expected safe/available state"
    operator = {"below": "<", "above": ">", "absolute_above": "|x| >"}.get(comparison, comparison)
    return f"{operator} {threshold}"


def evaluate_incidents(frames: list[TelemetryFrame], rules: list[dict[str, Any]]) -> list[Incident]:
    """Convert contiguous threshold excursions into reviewable incident windows."""

    incidents: list[Incident] = []
    active: dict[tuple[str, str], Incident] = {}
    for frame in frames:
        present_keys: set[tuple[str, str]] = set()
        for rule in rules:
            value = _value_at(frame, str(rule.get("path", "")))
            severity = _severity(rule, value)
            if severity is None:
                continue
            key = (str(rule.get("id")), severity)
            present_keys.add(key)
            incident = active.get(key)
            if incident is None:
                incident = Incident(
                    id=f"{rule.get('id')}-{len(incidents)+len(active)+1:03d}",
                    rule_id=str(rule.get("id")),
                    subsystem=str(rule.get("subsystem", "General")),
                    title=str(rule.get("title", rule.get("id", "Threshold event"))),
                    severity=severity,  # type: ignore[arg-type]
                    started_s=frame.elapsed_s,
                    peak_value=value if isinstance(value, (float, int, str, bool)) else None,
                    threshold_text=_threshold_text(rule, severity),
                    unit=str(rule.get("unit", "")),
                    recommendation=str(rule.get("recommendation", "Review the associated telemetry.")),
                )
                active[key] = incident
            else:
                incident.peak_value = value if isinstance(value, (float, int, str, bool)) else incident.peak_value

        for key in list(active):
            if key not in present_keys:
                incident = active.pop(key)
                incident.ended_s = frame.elapsed_s
                incident.duration_s = max(0.0, incident.ended_s - incident.started_s)
                incidents.append(incident)

    end_s = frames[-1].elapsed_s if frames else 0.0
    for incident in active.values():
        incident.ended_s = end_s
        incident.duration_s = max(0.0, end_s - incident.started_s)
        incidents.append(incident)
    incidents.sort(key=lambda item: (item.started_s, item.severity))
    return incidents


@dataclass(frozen=True, slots=True)
class IncidentRecord:
    """Detached live incident with explicit data availability and ending reason.

    last_valid_s is the last evaluation with an available value, not sensor UTC.
    Duration includes unknown gaps; it does not certify continuous exceedance.
    """

    incident: Incident
    session_id: str
    data_state: Literal["known", "unknown"]
    last_value: float | int | str | bool | None
    last_valid_s: float | None
    unknown_since_s: float | None = None
    has_unknown_gap: bool = False
    peak_severity: str = "warning"
    end_reason: Literal["recovered", "session_reset"] | None = None


@dataclass(frozen=True, slots=True)
class WarningRecord:
    code: str
    message: str
    session_id: str
    elapsed_s: float


@dataclass(frozen=True, slots=True)
class IncidentCounters:
    active_total: int
    active_unknown: int
    active_by_severity: dict[str, int]
    closed_retained: int
    opened_total: int
    recovered_total: int
    interrupted_total: int
    closed_evicted_total: int
    warnings_retained: int
    warnings_evicted_total: int


class IncrementalIncidentEvaluator:
    """One persistent incident per rule until a valid reading confirms recovery.

    Comparisons/threshold text are shared with playback. Live lifecycle differs:
    severity changes keep the same ID and acknowledgment, and missing/invalid
    readings never close an incident. Only closed records are age/order-evicted.
    Rules are fixed/copy-owned, bounding active records by the rule count.
    """

    def __init__(self, rules: list[dict[str, Any]], *, session_id: str,
                 closed_limit: int = 1000, warning_limit: int = 128):
        self._validate_session_id(session_id)
        for name, value in (("closed_limit", closed_limit), ("warning_limit", warning_limit)):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10000:
                raise ValueError(f"{name} must be an integer in 1..10000")
        self._rules = copy.deepcopy(rules)
        seen = set()
        for rule in self._rules:
            rule_id = rule.get("id")
            if not isinstance(rule_id, str) or not rule_id.strip() or rule_id in seen:
                raise ValueError("Live rules require unique nonempty string IDs")
            seen.add(rule_id)
            if not isinstance(rule.get("path"), str) or not rule["path"]:
                raise ValueError(f"Rule {rule_id} requires a field path")
            if rule.get("comparison") not in {"above", "below", "absolute_above", "is_false"}:
                raise ValueError(f"Unsupported comparison in rule {rule_id}")
            if rule["comparison"] != "is_false":
                for level in ("warning", "critical"):
                    if rule.get(level) is not None:
                        try:
                            finite = math.isfinite(float(rule[level]))
                        except (ValueError, TypeError, OverflowError):
                            finite = False
                        if not finite:
                            raise ValueError(f"Invalid {level} threshold in rule {rule_id}")
        self._session_id = self._id_prefix = session_id
        self._active: dict[str, IncidentRecord] = {}
        self._closed: deque[IncidentRecord] = deque(maxlen=closed_limit)
        self._warnings: OrderedDict[str, WarningRecord] = OrderedDict()
        self._warning_limit = warning_limit
        self._known: dict[str, bool] = {}
        self._serial = 0
        self._last_elapsed = 0.0
        self._recovered = self._interrupted = self._evicted = self._warnings_evicted = 0

    @staticmethod
    def _validate_session_id(session_id: str) -> None:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be nonempty")

    @staticmethod
    def _reading(rule: dict[str, Any], value: Any) -> tuple[bool, Any]:
        if rule["comparison"] == "is_false":
            return isinstance(value, bool), value
        if value is None or isinstance(value, bool):
            return False, None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return False, None
        if not math.isfinite(number):
            return False, None
        return True, value if isinstance(value, (float, int, str)) else number

    @staticmethod
    def _copy(record: IncidentRecord) -> IncidentRecord:
        return replace(record, incident=record.incident.model_copy(deep=True))

    def note_warning(self, code: str, message: str, elapsed_s: float) -> None:
        """Bounded LRU by warning code, without an unbounded deduplication set."""
        code = code[:128]
        self._warnings.pop(code, None)
        if len(self._warnings) == self._warning_limit:
            self._warnings.popitem(last=False)
            self._warnings_evicted += 1
        self._warnings[code] = WarningRecord(code, message[:512], self._session_id, elapsed_s)

    def _archive(self, record: IncidentRecord) -> None:
        if len(self._closed) == self._closed.maxlen:
            self._evicted += 1
        self._closed.append(record)

    @staticmethod
    def _peak(rule: dict[str, Any], previous: Any, value: Any) -> Any:
        if previous is None:
            return value
        comparison = rule["comparison"]
        if comparison == "below":
            return value if float(value) < float(previous) else previous
        if comparison == "above":
            return value if float(value) > float(previous) else previous
        if comparison == "absolute_above":
            return value if abs(float(value)) > abs(float(previous)) else previous
        return value

    def update(self, frame: TelemetryFrame) -> None:
        if frame.session_id != self._session_id:
            raise ValueError("Call start_epoch() before processing a different session ID")
        elapsed = frame.elapsed_s
        if not math.isfinite(elapsed) or elapsed < self._last_elapsed:
            raise ValueError("Incident evaluation requires finite nondecreasing elapsed time")
        self._last_elapsed = elapsed
        for rule in self._rules:
            rule_id = rule["id"]
            known, value = self._reading(rule, _value_at(frame, rule["path"]))
            active = self._active.get(rule_id)
            if not known:
                if self._known.get(rule_id) is not False:
                    self.note_warning(f"rule:{rule_id}:unknown",
                        f"{rule['path']} is unavailable; recovery cannot be confirmed.", elapsed)
                self._known[rule_id] = False
                if active is not None:
                    active.incident.duration_s = elapsed - active.incident.started_s
                    self._active[rule_id] = replace(active, data_state="unknown", last_value=None,
                        unknown_since_s=(elapsed if active.data_state == "known" else active.unknown_since_s),
                        has_unknown_gap=True)
                continue
            self._known[rule_id] = True
            severity = _severity(rule, value)
            if severity is None:
                if active is not None:
                    incident = active.incident
                    incident.ended_s = elapsed
                    incident.duration_s = elapsed - incident.started_s
                    del self._active[rule_id]
                    self._recovered += 1
                    self._archive(replace(active, data_state="known", last_value=value,
                        last_valid_s=elapsed, unknown_since_s=None, end_reason="recovered"))
                continue
            if active is None:
                self._serial += 1
                incident = Incident(
                    id=f"{self._id_prefix}:{rule_id}:{self._serial:06d}", rule_id=rule_id,
                    subsystem=str(rule.get("subsystem", "General")),
                    title=str(rule.get("title", rule_id)), severity=severity,  # type: ignore[arg-type]
                    started_s=elapsed, duration_s=0, peak_value=value,
                    threshold_text=_threshold_text(rule, severity), unit=str(rule.get("unit", "")),
                    recommendation=str(rule.get("recommendation", "Review the associated telemetry.")))
                active = IncidentRecord(incident, self._session_id, "known", value, elapsed,
                                        peak_severity=severity)
            else:
                incident = active.incident
                incident.severity = severity
                incident.threshold_text = _threshold_text(rule, severity)
                incident.duration_s = elapsed - incident.started_s
                incident.peak_value = self._peak(rule, incident.peak_value, value)
                active = replace(active, data_state="known", last_value=value, last_valid_s=elapsed,
                                 unknown_since_s=None,
                                 peak_severity="critical" if "critical" in (active.peak_severity, severity) else severity)
            self._active[rule_id] = active

    def start_epoch(self, session_id: str, *, ended_s: float) -> None:
        """Interrupt old active incidents explicitly; never label a reboot recovery."""
        self._validate_session_id(session_id)
        if not math.isfinite(ended_s) or ended_s < 0:
            raise ValueError("Epoch ending time must be finite and nonnegative")
        if session_id == self._session_id:
            return
        for record in self._active.values():
            record.incident.ended_s = max(ended_s, self._last_elapsed)
            record.incident.duration_s = record.incident.ended_s - record.incident.started_s
            self._archive(replace(record, end_reason="session_reset"))
            self._interrupted += 1
        self._active.clear()
        self._known.clear()
        self._session_id = session_id
        self._last_elapsed = 0.0

    def incidents(self, *, active_only: bool = False) -> tuple[IncidentRecord, ...]:
        records = list(self._active.values())
        if not active_only:
            records.extend(self._closed)
        return tuple(self._copy(record) for record in records)

    def acknowledge(self, incident_id: str) -> IncidentRecord:
        for record in (*self._active.values(), *self._closed):
            if record.incident.id == incident_id:
                record.incident.acknowledged = True
                return self._copy(record)
        raise KeyError(incident_id)

    def warnings(self) -> tuple[WarningRecord, ...]:
        return tuple(self._warnings.values())

    def counters(self) -> IncidentCounters:
        severity = {"advisory": 0, "warning": 0, "critical": 0}
        for record in self._active.values():
            severity[record.incident.severity] += 1
        return IncidentCounters(len(self._active), sum(record.data_state == "unknown"
            for record in self._active.values()), severity, len(self._closed), self._serial,
            self._recovered, self._interrupted, self._evicted, len(self._warnings), self._warnings_evicted)

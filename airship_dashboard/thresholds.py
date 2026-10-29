"""Threshold loading and incident extraction."""

from __future__ import annotations

from pathlib import Path
from typing import Any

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

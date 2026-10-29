"""RosBag2 metadata parsing helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .models import MetadataSummary, TopicInventoryItem


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_metadata(path: Path | None) -> MetadataSummary:
    """Parse a rosbag2 ``metadata.yaml`` file into a UI-friendly inventory."""

    if path is None:
        return MetadataSummary(available=False, warning="No metadata.yaml path was supplied.")
    path = path.expanduser().resolve()
    if not path.exists():
        return MetadataSummary(available=False, source_path=str(path), warning="metadata.yaml was not found.")

    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        info = payload.get("rosbag2_bagfile_information", payload)
        duration_ns = _as_int((info.get("duration") or {}).get("nanoseconds"))
        start_ns = _as_int((info.get("starting_time") or {}).get("nanoseconds_since_epoch"))
        duration_s = duration_ns / 1_000_000_000 if duration_ns else None
        started = (
            datetime.fromtimestamp(start_ns / 1_000_000_000, tz=timezone.utc).isoformat()
            if start_ns
            else None
        )
        topics: list[TopicInventoryItem] = []
        for entry in info.get("topics_with_message_count", []) or []:
            topic_metadata = entry.get("topic_metadata") or {}
            count = _as_int(entry.get("message_count"))
            rate = count / duration_s if duration_s and duration_s > 0 else 0.0
            topics.append(
                TopicInventoryItem(
                    name=str(topic_metadata.get("name", "UNKNOWN")),
                    message_type=str(topic_metadata.get("type", "UNKNOWN")),
                    message_count=count,
                    average_rate_hz=rate,
                    active=count > 0,
                )
            )
        topics.sort(key=lambda item: (-item.message_count, item.name))
        active = sum(1 for topic in topics if topic.active)
        return MetadataSummary(
            available=True,
            storage_identifier=str(info.get("storage_identifier") or "unknown"),
            version=_as_int(info.get("version")) or None,
            duration_s=duration_s,
            starting_time_utc=started,
            message_count=_as_int(info.get("message_count")) or None,
            topic_count=len(topics),
            active_topic_count=active,
            inactive_topic_count=len(topics) - active,
            topics=topics,
            source_path=str(path),
            warning=None,
        )
    except Exception as exc:  # noqa: BLE001 - surfaced in the dashboard instead of crashing demo mode.
        return MetadataSummary(
            available=False,
            source_path=str(path),
            warning=f"Unable to parse metadata.yaml: {exc}",
        )

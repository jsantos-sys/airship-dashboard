"""Bounded MAVLink session, independent of sockets, FastAPI and playback.

Construction starts nothing. Feed receiver envelopes with ingest(), call
publish_due() explicitly, or iterate publications() for paced output. consume()
may drain a receiver that the caller has ALREADY started; it never opens or
closes that receiver. All operations belong to one event loop/thread and use
the same monotonic time domain as ReceivedMavlinkMessage.received_monotonic.

See docs/REAL_TIME_INTEGRATION.md for freshness, reconnect and conservative
restart-confirmation policies. Alarms follow observations; metrics follow the
bounded publication window. There are no export or application services here.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
import copy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import math
import time
from typing import Any, Literal
from uuid import uuid4

from .config import Settings
from .mavlink_adapter import MavlinkAdapter
from .mavlink_receiver import (MavlinkUdpReceiver, ReceivedMavlinkMessage, ReceiverClosed,
                               ReceiverError, error_summary)
from .models import RoutePoint, TelemetryFrame
from .metrics import RollingWindowMetrics, WindowMetricsSnapshot
from .thresholds import (IncrementalIncidentEvaluator, IncidentCounters, IncidentRecord,
                         WarningRecord, load_rules)


SessionState = Literal["waiting", "connected", "degraded", "disconnected", "error"]
Validity = Literal["never", "fresh", "stale", "invalidated", "quarantined"]
BOOT_TYPES = frozenset({"ATTITUDE", "GLOBAL_POSITION_INT"})
BOOT_MODULUS = 2**32
RESET_REGRESSION_MS = 5000
RESET_EARLY_UPTIME_MS = 30000


@dataclass(frozen=True, slots=True)
class MessageValidity:
    status: Validity
    age_s: float | None
    timeout_s: float


@dataclass(frozen=True, slots=True)
class SessionCounters:
    messages_received: int
    messages_ignored: int
    out_of_order: int
    publications: int
    frames_published: int
    frames_retained: int
    receiver_drops: int
    reconnections: int
    restarts: int


@dataclass(frozen=True, slots=True)
class LiveSnapshot:
    session_id: str
    state: SessionState
    frame: TelemetryFrame | None
    validity: dict[str, MessageValidity]
    counters: SessionCounters
    heartbeat_age_s: float | None
    error: str | None
    closed: bool
    incidents: tuple[IncidentRecord, ...]
    incident_counters: IncidentCounters
    metrics: WindowMetricsSnapshot
    warnings: tuple[WarningRecord, ...]


@dataclass(frozen=True, slots=True)
class TrajectorySample:
    segment: int
    point: RoutePoint


@dataclass(slots=True)
class _ResetEvidence:
    first_received: float
    boot_ms: int
    updates: int
    observation: ReceivedMavlinkMessage


class LiveMavlinkSession:
    """Freshness/state machine with bounded publication history and trajectory.

    A valid HEARTBEAT is required before accepting measurements. Waiting emits
    status snapshots with frame=None. Degraded means an essential observation
    is unavailable, not a claim about the aircraft's operational safety.
    Fatal receiver errors remain sticky; create a new session to recover them.
    """

    def __init__(self, settings: Settings, *, clock: Callable[[], float] = time.monotonic,
                 utc_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 session_id: str | None = None, airspeed_sensor_confirmed: bool = False,
                 rules: list[dict[str, Any]] | None = None):
        self._settings = replace(settings)
        self._clock = clock
        self._created = self._last_now = self._read_number(clock())
        self._utc_anchor = utc_clock()
        if self._utc_anchor.tzinfo is None or self._utc_anchor.utcoffset() is None:
            raise ValueError("utc_clock must return a timezone-aware datetime")
        self._utc_anchor = self._utc_anchor.astimezone(timezone.utc)
        if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
            raise ValueError("session_id must be nonempty")
        self._base_id = session_id or f"MAVLINK-{uuid4().hex[:12]}"
        self._session_id = self._base_id
        self._epoch_start = self._created
        self._adapter = MavlinkAdapter(battery_id=settings.mavlink_battery_id,
                                       airspeed_sensor_confirmed=airspeed_sensor_confirmed)
        self._timeouts = {
            kind: getattr(self._settings, f"mavlink_{group}_timeout_s")
            for kind, group in (("HEARTBEAT", "heartbeat"), ("ATTITUDE", "attitude"),
                                ("GLOBAL_POSITION_INT", "position"), ("GPS_RAW_INT", "gps"),
                                ("BATTERY_STATUS", "battery"), ("SYS_STATUS", "system"),
                                ("VFR_HUD", "hud"))
        }
        self._received_at: dict[str, float] = {}
        self._invalidated_at: dict[str, float] = {}
        self._heartbeat: ReceivedMavlinkMessage | None = None
        self._last_measurement: float | None = None
        self._ever_connected = self._link_up = False
        self._invalid_before = self._created
        self._boot_highwater: dict[str, tuple[int, float]] = {}
        self._reset_evidence: dict[str, _ResetEvidence] = {}
        self._old_boot_guard: dict[str, tuple[int, float]] = {}
        self._period = 1.0 / self._settings.mavlink_publish_hz
        self._next_due = self._created
        self._sequence = 0
        self._segment = 0
        self._last_route_key: tuple[float, float, float] | None = None
        self._history: deque[TelemetryFrame] = deque(maxlen=self._settings.mavlink_history_limit)
        self._trajectory: deque[TrajectorySample] = deque(maxlen=self._settings.mavlink_route_limit)
        self._metrics = RollingWindowMetrics(self._settings.mavlink_history_limit)
        self._incidents = IncrementalIncidentEvaluator(
            load_rules(self._settings.thresholds_path) if rules is None else rules,
            session_id=self._session_id, closed_limit=self._settings.mavlink_incident_limit,
            warning_limit=min(128, self._settings.mavlink_incident_limit))
        self._last_analysis_state: SessionState | None = None
        self._counts = dict.fromkeys(("messages_received", "messages_ignored", "out_of_order",
                                     "publications", "frames_published", "receiver_drops",
                                     "reconnections", "restarts"), 0)
        self._error: str | None = None
        self._closed = False
        self._stop = asyncio.Event()
        self._publishing = False
        self._receiver: MavlinkUdpReceiver | None = None
        self._drop_source: MavlinkUdpReceiver | None = None
        self._last_receiver_drops = 0

    @staticmethod
    def _read_number(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("monotonic time must be a finite number")
        try:
            result = float(value)
        except OverflowError as exc:
            raise ValueError("monotonic time must be finite") from exc
        if not math.isfinite(result):
            raise ValueError("monotonic time must be finite")
        return result

    def _now(self) -> float:
        now = self._read_number(self._clock())
        if now < self._last_now:
            raise ValueError("monotonic clock moved backwards")
        self._last_now = now
        return now

    def _invalidate(self) -> None:
        self._invalidated_at.update(self._received_at)
        self._received_at.clear()
        self._adapter.reset()
        self._reset_evidence.clear()

    def _lose_link(self, cutoff: float) -> None:
        if self._link_up:
            self._invalidate()
            self._segment += 1
            self._last_route_key = None
        self._link_up = False
        self._invalid_before = max(self._invalid_before, cutoff)

    def _advance(self, now: float) -> None:
        if self._link_up and self._heartbeat is not None:
            deadline = self._heartbeat.received_monotonic + self._timeouts["HEARTBEAT"]
            if now >= deadline:
                self._lose_link(deadline)
        window = self._timeouts["HEARTBEAT"]
        for kind in list(self._reset_evidence):
            if now - self._reset_evidence[kind].first_received >= window:
                del self._reset_evidence[kind]
        for kind in list(self._old_boot_guard):
            if now >= self._old_boot_guard[kind][1]:
                del self._old_boot_guard[kind]

    def _apply(self, observation: ReceivedMavlinkMessage) -> bool:
        kind = observation.message.get_type()
        if not self._adapter.apply_message(observation.message):
            return False
        self._received_at[kind] = observation.received_monotonic
        self._invalidated_at.pop(kind, None)
        if kind != "HEARTBEAT":
            previous = self._last_measurement
            self._last_measurement = (observation.received_monotonic if previous is None
                                     else max(previous, observation.received_monotonic))
        return True

    def _check_boot(self, observation: ReceivedMavlinkMessage, now: float) -> bool:
        kind = observation.message.get_type()
        boot = getattr(observation.message, "time_boot_ms", None)
        if kind not in BOOT_TYPES or boot is None:
            return True
        if isinstance(boot, bool) or not isinstance(boot, int) or not 0 <= boot < BOOT_MODULUS:
            return False
        previous = self._boot_highwater.get(kind)
        guard = self._old_boot_guard.get(kind)
        if guard is not None and observation.received_monotonic < guard[1] and boot >= guard[0]:
            self._counts["out_of_order"] += 1
            return False
        if previous is None or 0 < (boot - previous[0]) % BOOT_MODULUS < BOOT_MODULUS // 2:
            self._reset_evidence.pop(kind, None)
            return True
        regression = previous[0] - boot
        if boot != previous[0] and regression >= RESET_REGRESSION_MS and boot <= RESET_EARLY_UPTIME_MS:
            evidence = self._reset_evidence.get(kind)
            if evidence is None:
                previous_received = self._received_at.pop(kind, None)
                if previous_received is not None:
                    self._invalidated_at[kind] = previous_received
                self._reset_evidence[kind] = _ResetEvidence(
                    observation.received_monotonic, boot, 1, copy.deepcopy(observation))
            elif boot > evidence.boot_ms:
                evidence.boot_ms = boot
                evidence.updates = min(2, evidence.updates + 1)
                evidence.observation = copy.deepcopy(observation)
            else:
                self._counts["out_of_order"] += 1
            return False
        self._counts["out_of_order"] += 1
        return False

    def _confirm_restart(self, now: float) -> bool:
        if set(self._reset_evidence) != BOOT_TYPES or self._heartbeat is None:
            return False
        candidates = list(self._reset_evidence.values())
        if any(item.updates < 2 for item in candidates):
            return False
        first = min(item.first_received for item in candidates)
        if self._heartbeat.received_monotonic <= first:
            return False
        if any(now - item.observation.received_monotonic >= self._timeouts[kind]
               for kind, item in self._reset_evidence.items()):
            return False
        if abs(candidates[0].boot_ms - candidates[1].boot_ms) > 2000:
            return False
        evidence = dict(self._reset_evidence)
        heartbeat = self._heartbeat
        old_boot = dict(self._boot_highwater)
        self._invalidate()
        self._invalidated_at.clear()
        self._boot_highwater.clear()
        self._old_boot_guard.clear()
        self._counts["restarts"] += 1
        self._session_id = f"{self._base_id}-r{self._counts['restarts']}"
        self._incidents.start_epoch(self._session_id, ended_s=now - self._epoch_start)
        self._epoch_start = now
        self._invalid_before = now
        self._sequence = 0
        self._segment += 1
        self._history.clear()
        self._metrics.clear()
        self._trajectory.clear()
        self._last_route_key = None
        self._last_measurement = None
        self._apply(heartbeat)
        for kind, item in evidence.items():
            self._apply(item.observation)
            self._boot_highwater[kind] = (item.boot_ms, item.observation.received_monotonic)
            # Briefly fence delayed samples from the old boot timeline. Never
            # extend the fence past when a normal-rate new clock could reach it.
            floor = old_boot[kind][0] - RESET_REGRESSION_MS
            duration = min(self._timeouts["HEARTBEAT"], max(0.0, (floor - item.boot_ms) / 1000))
            self._old_boot_guard[kind] = (floor, now + duration)
        return True

    def ingest(self, observation: ReceivedMavlinkMessage) -> bool:
        """Evaluate accepted observations, including excursions between publications."""
        accepted = self._ingest(observation)
        self._current(self._last_now)
        return accepted

    def _ingest(self, observation: ReceivedMavlinkMessage) -> bool:
        """Accept one receiver envelope; do not refresh ages for rejected data.

        False includes quarantined reboot evidence, which may be used later
        only after confirmation. messages_received counts every submitted
        envelope, including wrong IDs, stale backlog and unsupported types.
        """
        if self._closed:
            raise RuntimeError("Session is closed")
        now = self._now()
        self._advance(now)
        # Observe expiration before a replacement can hide an unknown interval,
        # including when a reconnect arrives without an intervening publication.
        self._current(now)
        self._counts["messages_received"] += 1
        message = observation.message
        kind = message.get_type()
        try:
            received = self._read_number(observation.received_monotonic)
        except ValueError:
            received = math.inf
        if (self._error is not None or kind not in self._timeouts
                or message.get_srcSystem() != self._settings.mavlink_system_id
                or message.get_srcComponent() != self._settings.mavlink_component_id
                or received > now or received < self._invalid_before
                or now - received >= self._timeouts.get(kind, 0)
                or received < max(self._received_at.get(kind, -math.inf),
                                  self._invalidated_at.get(kind, -math.inf))):
            self._counts["messages_ignored"] += 1
            return False
        if kind == "HEARTBEAT":
            if not self._apply(observation):
                self._counts["messages_ignored"] += 1
                return False
            if not self._link_up:
                # A new heartbeat only establishes the link; measurements from
                # before it, including already queued packets, cannot return.
                self._invalidate()
                self._last_measurement = None
                if self._ever_connected:
                    self._counts["reconnections"] += 1
                else:
                    self._epoch_start = received
                self._invalid_before = max(self._invalid_before, received)
                self._apply(observation)
                self._link_up = self._ever_connected = True
            self._heartbeat = copy.deepcopy(observation)
            self._confirm_restart(now)
            return True
        if not self._link_up or not self._check_boot(observation, now):
            self._counts["messages_ignored"] += 1
            return self._confirm_restart(now) if self._link_up else False
        if not self._apply(observation):
            self._counts["messages_ignored"] += 1
            return False
        if kind in BOOT_TYPES:
            boot = getattr(message, "time_boot_ms", None)
            if boot is not None:
                self._boot_highwater[kind] = (boot, received)
        return True

    def _sync_receiver_drops(self, receiver: MavlinkUdpReceiver | None = None) -> None:
        receiver = receiver if receiver is not None else self._receiver
        if receiver is None:
            return
        if receiver is not self._drop_source:
            self._drop_source = receiver
            self._last_receiver_drops = 0
        current = receiver.stats.messages_dropped
        self._counts["receiver_drops"] += max(0, current - self._last_receiver_drops)
        self._last_receiver_drops = current

    @property
    def counters(self) -> SessionCounters:
        self._sync_receiver_drops()
        return SessionCounters(**self._counts, frames_retained=len(self._history))

    def history(self) -> tuple[TelemetryFrame, ...]:
        return tuple(frame.model_copy(deep=True) for frame in self._history)

    def latest_frame(self) -> TelemetryFrame | None:
        """Latest retained publication, without copying the complete history."""
        return self._history[-1].model_copy(deep=True) if self._history else None

    def trajectory(self) -> tuple[TrajectorySample, ...]:
        return tuple(TrajectorySample(item.segment, item.point.model_copy(deep=True))
                     for item in self._trajectory)

    def trajectory_tail(self) -> tuple[int, TrajectorySample | None]:
        """Retained count/latest point for WS deltas, without copying the route."""
        last = self._trajectory[-1] if self._trajectory else None
        return len(self._trajectory), (TrajectorySample(last.segment, last.point.model_copy(deep=True))
                                      if last is not None else None)

    def incidents(self, *, active_only: bool = False) -> tuple[IncidentRecord, ...]:
        self._current(self._now())
        return self._incidents.incidents(active_only=active_only)

    def acknowledge_incident(self, incident_id: str) -> IncidentRecord:
        self._current(self._now())
        return self._incidents.acknowledge(incident_id)

    def incident_counters(self) -> IncidentCounters:
        self._current(self._now())
        return self._incidents.counters()

    def metrics(self) -> WindowMetricsSnapshot:
        """Statistics of published/retained frames; inspection adds no samples."""
        return self._metrics.snapshot()

    def warnings(self) -> tuple[WarningRecord, ...]:
        self._current(self._now())
        return self._incidents.warnings()

    def _current(self, now: float, sequence: int | None = None
                 ) -> tuple[SessionState, TelemetryFrame | None, dict[str, MessageValidity]]:
        self._advance(now)
        validity: dict[str, MessageValidity] = {}
        available = set()
        for kind, timeout in self._timeouts.items():
            received = self._received_at.get(kind)
            age = now - received if received is not None else None
            if kind in self._reset_evidence:
                status = "quarantined"
            elif received is not None:
                status = "fresh" if age < timeout else "stale"
            elif kind in self._invalidated_at:
                status, age = "invalidated", now - self._invalidated_at[kind]
            else:
                status = "never"
            validity[kind] = MessageValidity(status, age, timeout)
            if status == "fresh":
                available.add(kind)
        state: SessionState = "waiting"
        frame = None
        if self._ever_connected:
            if not self._link_up or self._error is not None or self._closed:
                available.clear()
            frame = self._adapter.snapshot(
                timestamp_utc=(self._utc_anchor + timedelta(seconds=now - self._created)).isoformat(),
                elapsed_s=max(0.0, now - self._epoch_start), session_id=self._session_id,
                sequence=max(0, self._sequence - 1) if sequence is None else sequence,
                available_message_types=available)
            if self._last_measurement is not None:
                frame.system.data_age_ms = (now - self._last_measurement) * 1000
            essential = {"ATTITUDE", "GPS_RAW_INT", "SYS_STATUS"} <= available
            attitude = frame.attitude
            complete = (all(value is not None for value in (attitude.roll_deg, attitude.pitch_deg,
                        attitude.yaw_deg, frame.navigation.latitude, frame.navigation.longitude,
                        frame.navigation.altitude_msl_m, frame.power.battery_voltage_v)))
            state = "connected" if essential and complete and not self._reset_evidence else "degraded"
            if not self._link_up or self._closed:
                state = "disconnected"
        if self._error is not None:
            state = "error"
        if frame is not None:
            self._incidents.update(frame)
        if state != self._last_analysis_state:
            if state != "connected":
                self._incidents.note_warning(f"session:{state}",
                    f"Telemetry session is {state}.", max(0.0, now - self._epoch_start))
            self._last_analysis_state = state
        return state, frame, validity

    def _view(self, now: float, sequence: int | None = None) -> LiveSnapshot:
        state, frame, validity = self._current(now, sequence)
        return LiveSnapshot(self._session_id, state, frame, validity, self.counters,
            None if self._heartbeat is None else now - self._heartbeat.received_monotonic,
            self._error, self._closed, self._incidents.incidents(), self._incidents.counters(),
            self._metrics.snapshot(), self._incidents.warnings())

    def snapshot(self) -> LiveSnapshot:
        """Inspect current validity without publishing or appending history."""
        return self._view(self._now())

    def publish_due(self) -> LiveSnapshot | None:
        """Publish at most once per deadline; skip missed slots without a burst."""
        now = self._now()
        self._advance(now)
        if self._closed or now < self._next_due:
            return None
        skipped = math.floor((now - self._next_due) / self._period)
        self._next_due += (skipped + 1) * self._period
        view = self._view(now, sequence=self._sequence)
        self._counts["publications"] += 1
        if view.frame is not None:
            self._counts["frames_published"] += 1
            self._sequence += 1
            self._history.append(view.frame.model_copy(deep=True))
            self._metrics.append(view.frame)
            point = view.frame.route_point
            if point is not None:
                key = (point.latitude, point.longitude, point.altitude_m)
                if key != self._last_route_key:
                    self._trajectory.append(TrajectorySample(self._segment, point.model_copy(deep=True)))
                    self._last_route_key = key
            elif self._last_route_key is not None:
                self._segment += 1
                self._last_route_key = None
        return replace(view, counters=self.counters, metrics=self._metrics.snapshot())

    def fail(self, error: Exception | str) -> None:
        """Invalidate observations and retain an explicit, sticky receiver error."""
        self._lose_link(self._now())
        self._error = error_summary(error) if isinstance(error, Exception) else error
        self._current(self._last_now)

    def close(self) -> None:
        """Stop session operations only; the caller retains receiver ownership."""
        if not self._closed:
            self._lose_link(self._now())
            self._closed = True
            self._stop.set()
            self._current(self._last_now)

    async def publications(self, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
                           ) -> AsyncIterator[LiveSnapshot]:
        """Explicit paced iterator, with no output queue or socket side effects."""
        if self._publishing:
            raise RuntimeError("Only one publication iterator is allowed")
        self._publishing = True
        try:
            while not self._closed:
                view = self.publish_due()
                if view is not None:
                    yield view
                if self._closed:
                    break
                sleeper = asyncio.ensure_future(sleep(max(0.0, self._next_due - self._now())))
                stopped = asyncio.create_task(self._stop.wait())
                try:
                    done, _ = await asyncio.wait((sleeper, stopped), return_when=asyncio.FIRST_COMPLETED)
                    if sleeper in done:
                        sleeper.result()
                finally:
                    for task in (sleeper, stopped):
                        task.cancel()
                    await asyncio.gather(sleeper, stopped, return_exceptions=True)
        finally:
            self._publishing = False

    async def consume(self, receiver: MavlinkUdpReceiver) -> None:
        """Drain an already-running receiver; never start/close its sockets."""
        if self._closed or self._error is not None or self._receiver is not None:
            raise RuntimeError("Session cannot attach this receiver")
        if not receiver.running:
            # start() may have succeeded before its UDP task failed at the first
            # receive. Preserve that failure instead of blaming ownership.
            if receiver.error is not None:
                raise receiver.error
            raise RuntimeError("Receiver must already be started by its owner")
        self._receiver = receiver
        self._sync_receiver_drops()
        stopped = asyncio.create_task(self._stop.wait())
        reader = None
        try:
            while not self._closed:
                reader = asyncio.create_task(receiver.receive())
                done, _ = await asyncio.wait((reader, stopped), return_when=asyncio.FIRST_COMPLETED)
                if stopped in done:
                    break
                self.ingest(reader.result())
        except ReceiverClosed:
            self._lose_link(self._now())
        except ReceiverError as exc:
            self.fail(exc)
        except Exception as exc:
            self.fail(exc)
            raise
        finally:
            for task in (reader, stopped):
                if task is not None:
                    task.cancel()
            await asyncio.gather(*(task for task in (reader, stopped) if task is not None),
                                 return_exceptions=True)
            self._sync_receiver_drops(receiver)
            self._receiver = None
            self._lose_link(self._now())


# Source-independent name for the future application integration; preserve the
# public name introduced with the standalone MAVLink session in Phase 2, step 3.
LiveDashboardSession = LiveMavlinkSession

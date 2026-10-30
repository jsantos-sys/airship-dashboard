# Real-time MAVLink integration

## Recommended principle

Keep the dashboard read-only and source-independent. The MAVLink backend publishes
canonical `TelemetryFrame` objects, preserving the existing playback contracts.

## Implemented standalone MAVLink session (Phase 2, steps 3–4)

`live_session.LiveMavlinkSession` (also named `LiveDashboardSession`) connects the decoded receiver-envelope contract
to `MavlinkAdapter`. It does not use the playback loader, start sockets, import
`pymavlink`, send messages, export data or integrate with FastAPI.
The application integration below owns these standalone session resources.

Construction reads the local configured thresholds YAML (or accepts copy-owned
injected `rules`), but starts no tasks or I/O services. The caller explicitly
chooses one or both operations:

- `ingest(ReceivedMavlinkMessage)` accepts one decoded observation, and
  `publish_due()` emits a snapshot only when the configured deadline is due.
- `consume(receiver)` asynchronously drains an **already started**, caller-owned
  receiver; `publications()` is an explicitly iterated, paced async generator.
  The caller owns the consumer task, receiver startup and receiver shutdown.

`close()` stops the session and wakes sleeping publishers/consumers. It never
closes the external receiver. Await the consumer task and close/aclose the
publication iterator during application teardown. Receiver failures produce a
sticky `error` state; use a new session after a fatal receiver error. Ordinary
HEARTBEAT loss/recovery remains within the same session.

### Clocks and freshness

The injected monotonic clock must use the same time domain as the receiver's
`received_monotonic`. Ages use **reception time**, not processing time, so queued
old packets cannot become fresh when drained. Future timestamps, data from before
session creation, stale backlog, wrong IDs and older arrivals of the same message
type are rejected. A timezone-aware UTC clock is sampled once to anchor displayed
timestamps; elapsed time and validity never depend on later wall-clock changes.
Frame timestamps describe the current published view, not sensor acquisition UTC.

Each of the seven supported message types uses its corresponding configured
timeout. Age equal to the timeout is expired. Message status is `never`, `fresh`,
`stale`, `invalidated` or `quarantined`. A newly received message may itself contain
unknown/sentinel fields; message freshness does not make those fields available.

The adapter's optional `available_message_types` filter applies **before** priority
selection and derived calculations. Expired global position can fall back to a
recent complete GPS pair, and expired BATTERY_STATUS can fall back to recent
SYS_STATUS for battery 0. SYS_STATUS battery data expires with SYS_STATUS, including
its role as evidence for confirmed sensor airspeed. This filter does not change
the adapter's original offline behaviour when omitted. `reset()` clears its cache.

`system.data_age_ms` is the age of the latest accepted non-HEARTBEAT measurement;
per-message validity remains authoritative. It is not a universal freshness flag.
`source_rate_hz` stays unknown: publication frequency is not acquisition frequency.

### Connection state and reconnect barriers

- `waiting`: no valid target-autopilot HEARTBEAT has been accepted. Other
  measurements are ignored. Publications carry `frame=None`, never demo data.
- `connected`: HEARTBEAT is fresh, ATTITUDE/GPS_RAW_INT/SYS_STATUS are fresh,
  a complete orientation and geodetic position/altitude are available, and a
  battery voltage is known. Position and battery may come from valid alternatives.
- `degraded`: HEARTBEAT is fresh, but this essential data set is incomplete or
  restart evidence is being quarantined. HUD, ESC and airspeed are optional.
- `disconnected`: HEARTBEAT expired, the attached receiver ended normally, or an
  established session was closed. This is distinct from sensor-only expiry.
- `error`: a receiver failure was reported. This takes precedence over other states.

These states describe availability, not flight safety: zero current, zero position
coordinates and reported fault values remain valid observations. On disconnect,
all adapter observations are invalidated, including those with long timeouts.
Measurements are then ignored until a new valid HEARTBEAT. Reconnection rejects
packets received before that HEARTBEAT and requires new measurements, preserves
the session ID/history, and starts a new trajectory segment. Loss is detected
also when there was no publication between the old and new HEARTBEAT.

### Conservative reboot confirmation

ATTITUDE and GLOBAL_POSITION_INT expose the autopilot's uint32 `time_boot_ms`.
Forward modular progression includes natural 32-bit wrap; duplicates and older
samples do not overwrite values or refresh freshness. See the
[MAVLink message definitions](https://mavlink.io/en/messages/common.html#ATTITUDE).

A single backwards sample never confirms a reboot. A candidate needs a regression
of at least 5000 ms and a new uptime no greater than 30000 ms. Its message type's
old observation is invalidated immediately and its replacement quarantined.
Confirmation requires both message types, at least two increasing new boot samples
per type, latest boot times within 2000 ms, still-fresh samples, and a HEARTBEAT
received after the first candidate. All evidence must fit within one configured
HEARTBEAT timeout. Normal old-timeline progress cancels that type's candidate;
expired evidence cannot restore its invalidated data.

A confirmed reboot changes the session ID suffix, resets elapsed time/sequence,
clears retained history/trajectory, and preserves lifetime counters. Only the
confirming HEARTBEAT and the two latest proven boot observations seed the new
epoch. Earlier queued packets are rejected. A brief guard, at most one HEARTBEAT
timeout and shortened by the remaining boot-time gap, rejects packets near the
old uptime immediately after confirmation.

This is passive evidence, not an authoritative boot identity. Very early reboots,
late observation of a restarted vehicle, missing either boot-bearing stream, or
coherent replay cannot always be distinguished automatically. No restart is
inferred solely from disconnection. The short old-uptime guard is conservative
for normal-rate SITL; unusually accelerated simulation may temporarily suppress
samples near the previous uptime. These policies are constants, not flight-control
commands or changes to ArduPilot parameters.

### Publication, retention and counters

`mavlink_publish_hz` controls publication (default 4 Hz), independently of message
arrival. `snapshot()` refreshes validity and alarms without publishing telemetry
or adding metric samples. `publish_due()` emits at most
one view when called, skips missed deadlines and never generates a catch-up burst.
The async publication iterator supports injected sleep for deterministic tests;
only one such iterator may run per session. Slow consumers get no accumulating
output queue. Waiting/status-only views are distinct from published telemetry frames.

History retains at most `mavlink_history_limit` frame copies. Trajectory retains
at most `mavlink_route_limit` samples, each with a segment and a RoutePoint.
Consecutive identical positions are not duplicated. Missing position or link loss
breaks the segment. Inspection results are detached copies; modifying a returned
frame cannot change the adapter or retained history. Internal timestamps and reboot
evidence are bounded by the seven message types and two boot-bearing types.
Closed incident retention uses `mavlink_incident_limit`; see the lifecycle below.

Counters distinguish envelopes submitted (`messages_received`, including rejected
ones), rejected submissions (`messages_ignored`, including initial quarantine),
out-of-order boot samples, publication views, published frames, currently retained
frames, reconnections and confirmed restarts. Receiver queue drops are copied as
counter deltas, not added again on every read. Session counters are lifetime totals,
except `frames_retained`, which describes the current epoch's bounded buffer.
They do not estimate packets lost in transit or count sensor measurements from
repeated publication of the same fresh observation.

### Incremental alarms and acknowledgments

`thresholds.IncrementalIncidentEvaluator` shares `_severity()` and
`_threshold_text()` with playback, using exactly the same configured rules and
strict threshold boundaries. `evaluate_incidents()` and the demo/RosBag paths
are unchanged. Live rules are fixed for a session and must have unique IDs.

The evaluator runs on the current normalised view before and after ingestion,
and when inspecting/publishing current state. This captures excursions between
publication ticks and observes expiry before accepting replacements. Expiration
still precedes message priorities: a fresh alternative may confirm recovery;
an expired alternative cannot. No background alarm task is created.

There is one active incident per violated rule. Its ID and acknowledgment survive
severity changes, expiry and ordinary reconnection. Unlike playback's separate
severity windows, a live warning escalating to critical stays the same incident.
`incident.severity` is the latest confirmed severity; `peak_severity` and
`incident.peak_value` preserve the most severe/worst reading. Recovery requires
an available, finite, valid normal reading. Zero is a reading; boolean safety
rules require an actual boolean. Missing, invalid or expired values never mean
recovery. They mark `data_state="unknown"`, clear `last_value`, and keep the
incident open with its last confirmed severity and acknowledgment.

`last_valid_s` is the last evaluation with an available value, not the original
sensor timestamp; use snapshot validity for reception ages. `unknown_since_s`
is the time unavailability was detected. Duration spans any unknown gaps and
does not prove continuous exceedance; `has_unknown_gap` records this distinction.
All these times are elapsed seconds within the record's `session_id` epoch.

On confirmed reboot, previous active incidents are archived with
`end_reason="session_reset"`, preserving acknowledgment. This is an interruption,
not a recovery. A new violation in the new epoch gets a new ID. On disconnect,
fatal error or explicit session closure, unresolved incidents remain open and
unknown; these events cannot establish aircraft recovery.

Only closed incidents are evicted, oldest first, after
`mavlink_incident_limit`. Active incident count is bounded by the fixed rule count;
active incidents are never removed for age or to fit the closed-history limit.
Warnings are a bounded history of the latest event per code (LRU), not a list of
currently active faults. Their capacity is `min(128, mavlink_incident_limit)`;
codes/messages are capped at 128/512 characters. No unbounded deduplication set
or incident index is retained.

### Incremental window metrics and internal APIs

`metrics.RollingWindowMetrics` adds one scalar contribution per published frame
and evicts it with the oldest retained history frame. Compensated running sums
and monotone min/max queues avoid rescanning the frame history. Capacity is
`mavlink_history_limit`; the metric window resets with history on a confirmed
reboot. Unknown and nonfinite values are excluded separately for each series;
valid zero is included. Each metric exposes its valid sample count.

These are publication-weighted min/mean/max statistics of **retained historical
frames**, not statistics of all received observations or of the entire flight.
Repeated publication of a still-fresh value contributes repeatedly, consistent
with playback frame metrics. Old known samples remain historical samples even
after current telemetry expires. Waiting snapshots add no frames; disconnected
frames carry unknown measurements and evict history normally when published.
`reported_energy_consumed_wh` is the latest frame's source-reported cumulative
energy (possibly unknown), not energy consumed within the retained window.

The following APIs are synchronous, local, and belong to the owning event loop:

- `snapshot()` returns state, frame, validity, incident records, incident counters,
  window metrics, warning history and existing receiver/session counters.
- `incidents(active_only=False)` and `incident_counters()` refresh validity and
  return detached current analysis; incident records wrap the existing `Incident`
  model with availability, epoch and ending-reason metadata.
- `acknowledge_incident(id)` acknowledges an active or retained closed incident,
  returning a detached record; unknown/evicted IDs raise `KeyError`.
- `metrics()` reads the current retained window without adding samples;
  `warnings()` returns the bounded warning history.

`IncidentCounters` distinguishes current active counts (including unknown active
incidents) and retained closed count from lifetime totals: opened, recovered,
interrupted and evicted incidents, plus evicted warnings. Lifetime counters and
the bounded closed/warning archives survive reboot; window metrics do not.
All returned nested models/dictionaries are detached from internal state.
The session itself owns no REST/WebSocket routes or exporters.

## FastAPI integration (Phase 2, step 5)

`main.create_app()` branches on the validated source. Demo and RosBag still use
`DashboardSession` and `PlaybackController`, with their existing frames, metrics,
exports and WebSocket envelope. MAVLink uses `live_runtime.LiveRuntime` instead.
Importing modules or constructing an app starts no live receiver, socket or task.

In MAVLink mode the FastAPI lifespan creates a fresh session, receive-only UDP
receiver and bounded WebSocket manager. It starts the receiver, a session consumer
and a publication task. Shutdown closes the session, cancels and awaits those
tasks (including their child readers/sleepers), closes the receiver and closes
client senders. Every lifespan entry creates new resources; single-use receiver
instances and closed sessions are never restarted.

Receiver startup errors (including missing `pymavlink`, unavailable address or
occupied UDP port) keep the HTTP diagnostic service and status publisher running
in `error`. Runtime socket failures or an unexpected receiver stop also become
visible errors. There is no demo fallback or automatic retry after a fatal error.
Ordinary HEARTBEAT loss/reconnection uses the session's existing freshness policy
and does not recreate the socket. The receiver module remains unchanged and has
no UDP write operation; the backend sends only HTTP/WebSocket responses to clients.

### Starting the backend

With the existing environment and optional `mavlink` extra already available:

```sh
AIRSHIP_SOURCE=mavlink \
AIRSHIP_MAVLINK_UDP_ADDRESS=127.0.0.1 \
AIRSHIP_MAVLINK_UDP_PORT=14550 \
.venv/bin/python -m airship_dashboard.main --host 127.0.0.1 --port 8000
```

For the confirmed SITL battery configuration, select its independent YAML file:

```sh
.venv/bin/python -m airship_dashboard.main --source mavlink --port 8001 \
  --thresholds config/thresholds_sitl.yaml
```

`--thresholds` sets the existing `Settings.thresholds_path`. It expands `~` and
resolves relative paths from the working directory. Omitting it preserves
`config/thresholds.yaml` and its global 22.5/21.5 V voltage thresholds. There is no
automatic profile selection by source, vehicle ID or incoming MAVLink data.
Programmatic app factories can instead pass `Settings(thresholds_path=Path(...))`.
The option is for the dashboard CLI and cannot be passed to Uvicorn directly.

The SITL file contains all existing rules unchanged except
`battery_voltage_low.warning=10.5` and `critical=null`. This uses the confirmed
`BATT_LOW_VOLT=10.5`; an unconfigured `BATT_CRT_VOLT=0` does not become a critical
zero-volt limit or trigger an inferred replacement. The strict comparison gives
no voltage alarm at 12.6 or 10.5 V and warning below 10.5 V. Missing voltage remains
unknown. The threshold table displays "critical not configured" for null levels.

Other rules, including battery remaining percentage, are still Dashboard
engineering policies, not confirmed autopilot parameters. Capacity/monitor values
do not imply voltage limits and do not select a profile. The profile changes
monitoring only; it neither reads nor writes ArduPilot parameters or reproduces
the autopilot's complete failsafe logic. Profiles are independent full rule lists,
not patches merged into global rules. Rules are loaded once per session; restart
the Dashboard after selecting/editing a profile and verify `/api/config`.

Alternatively set exported environment variables and use
`AIRSHIP_SOURCE=mavlink .venv/bin/python -m uvicorn airship_dashboard.main:app --loop asyncio`.
MAVLink requires this explicit loop for direct Uvicorn launches: uvloop's raw
UDP `sock_recvfrom()` is unimplemented in the installed version and raises an
empty-message `NotImplementedError`. The dashboard CLI selects `loop="asyncio"`
only for MAVLink; demo/RosBag keep `loop="auto"`. App construction/lifespan does
not replace a running event loop or change its policy.

Receiver failures log their traceback on the backend. API error strings include
the exception class and message, without traceback or local-variable dumps. If
the UDP task fails immediately after startup, the consumer propagates the stored
receiver exception and its cause, rather than reporting an ownership violation.
The runtime remains the socket owner; the session never starts a receiver itself.

`.env.example` is documentation; this app
does not automatically load it. CLI values override environment values only when
explicitly provided, including `--source mavlink`. HTTP host/port and MAVLink UDP
bind address/port are independent; selecting a source never changes aircraft
stream rates or sends a HEARTBEAT. Use one application worker per UDP bind address
and port; a second listener reports an occupied-port error rather than sharing it.

The browser adaptation in step 6 consumes these contracts, including null frames
during initial waiting. No new live exports are implemented.

### Live HTTP contract

| Endpoint | MAVLink behavior |
|---|---|
| `GET /api/health` | HTTP 200 diagnostics: overall `status`, service/publisher status, receiver status/counters, current MAVLink state/validity/analysis and client delivery counters. `waiting` can have a healthy service; degraded/disconnected telemetry gives `status=degraded`; failures give `status=error`. Outside a running lifespan the live service returns 503. |
| `GET /api/config` | `capabilities.live=true`, `playback=false`, export capabilities false, configured UDP target and existing thresholds. |
| `GET /api/latest` | Latest retained **published** frame; 404 before the first telemetry publication or after a reboot clears history until the next publication. It is historical until the next tick; consult health/WebSocket validity for current link state. |
| `GET /api/history` | Newest retained publications up to `limit`, including unknown frames published during loss. |
| `GET /api/route` | Newest retained trajectory points up to `limit`; adds `segment` so a future client can break lines across missing position or reconnection. |
| `GET /api/session` | Current state/error, retained frame interval/sequences, window metrics and separate lifetime counters. `started_utc`/`ended_utc` describe the retained interval and may be null. |
| `GET /api/incidents` | Existing flat incident fields plus live availability/epoch/ending metadata. |
| `POST /api/incidents/{id}/acknowledge` | Local acknowledgment only, preserving the live incident's ID; unknown/evicted IDs give 404. |
| `GET /api/topics` | Empty list: live MAVLink has no RosBag topic inventory. |
| `GET/POST /api/playback` | 409: playback operations do not apply to live telemetry. |
| Existing CSV/JSON/PDF endpoints | 409 in live mode; unchanged in playback modes. |

### WebSocket contract and slow clients

Live `/ws/telemetry` keeps the existing `type`, `frame`, `playback` keys:

```json
{
  "type": "telemetry",
  "frame": null,
  "playback": null,
  "live": {
    "state": "waiting",
    "session_id": "MAVLINK-...",
    "error": null
  }
}
```

The example abbreviates `live`: actual messages also include per-message validity,
HEARTBEAT age, receiver/session/incident counters, incidents, window metrics and
warning history. Step 6 adds optional `live.route` metadata: `retained_count`,
`limit`, and `latest` (a retained RoutePoint with its `segment`, or null). This
additive field leaves the existing envelope/TelemetryFrame fields unchanged. The
session copies only its retained tail/count for each publication, not its full
trajectory. `frame` is a canonical `TelemetryFrame` after the first accepted
HEARTBEAT; before it there are status-only envelopes. An initial current view is
sent on subscription; further views continue at `mavlink_publish_hz`, including
loss/error states. `playback` is always null. Incoming ping yields pong; other
messages have no command dispatch or aircraft-control behavior.

Each live client has two pending envelopes and at most one in-flight send. New
updates replace the oldest pending envelope on overflow and increment
`dropped_updates`. Each client has its own sender task; acquisition/publication
only enqueue without awaiting network writes. A send exceeding one second
disconnects that client (1013), increments `send_timeouts`, and leaves other
clients and acquisition running. Socket-close operations also have a timeout;
application shutdown uses close code 1001. Pong goes through the same sender to
avoid concurrent writes. These delivery limits are internal defaults, independent
of the configured receiver queue capacity.

### Consistent retained snapshots and validation limits

`LiveRuntime.capture()` returns a detached `RetainedLiveSnapshot` containing the
current view, published history, segmented trajectory, receiver counters and
service state. Its capture is synchronous with no awaits on the owning event
loop, so an ingest, publication, acknowledgment or reboot cannot interleave its
parts. The view describes capture-time validity; its metrics describe the retained
published frames, which may precede that view. The snapshot prepares future
export work and is not a new export endpoint.

Automated API tests drive HTTP, WebSocket and lifespan ASGI calls directly, using
a simulated monotonic clock and decoded-envelope receiver, without `httpx`, UDP
traffic or SITL. They cover waiting, canonical frames, loss/reconnection, errors,
retention/acknowledgment, repeated shutdown, slow clients and demo/RosBag playback.
The receiver's real MAVLink v1/v2/CRC tests still require the optional `pymavlink`
dependency and report explicit skips when unavailable. A manual SITL/browser
validation remains separate from these automated backend tests.

## Browser live mode (Phase 2, step 6)

`web/app.js` reads `/api/config` **before** requesting mode-specific endpoints.
`capabilities.live === true` selects live behavior, regardless of the source name.
Playback still loads `/api/latest`, playback state, topics, incidents and the
recorded route as before. Live current instruments use the WebSocket's canonical
view rather than treating the last historical `/api/latest` publication as fresh.
Initial 404/no-frame conditions never activate synthetic data. If the source cannot
be discovered because the backend is unavailable, the UI stays unavailable and
retries. The existing browser demo remains available for static `file:` previews
or a previously confirmed playback mode; it is never a live-mode fallback.

The visible LIVE strip separates HTTP/backend service availability, UDP listener
state, aircraft/HEARTBEAT state, and WebSocket transport state. Opening a WebSocket
only changes the transport indicator. Waiting, degraded data, confirmed HEARTBEAT
expiry, receiver errors and transport disconnection have distinct labels. A
watchdog blanks current instruments after a stalled stream (at least two seconds,
adjusted for slow configured publication). Outdated HEARTBEAT evidence is shown
as unknown, not as a newly confirmed aircraft disconnection. Local elapsed time
cannot establish that the receiver stopped receiving HEARTBEATs.

Live play/pause, speed, timeline seeking and looping are hidden and disabled;
their handlers also refuse playback requests. Export links respect their
individual capability flags, lose their href/focus target when disabled, and
explain unavailability. The normal playback controls, export links, layout
customisation and tab navigation remain available for demo/RosBag.

Numeric rendering rejects null, undefined, booleans, strings and nonfinite
numbers. Actual numeric zero is retained. Unavailable attitude hides the horizon
and labels it N/A; compass/wind arrows and current map markers require their
corresponding measurements. Unknown battery state has a neutral gauge. Live
sensor readiness uses reported status masks/measurements; it does not assume
that absent sensors are healthy. MAVLink does not provide the supervisory fault
inventory, so an empty inventory is not labelled a confirmed fault-free state.
Charts keep missing samples as gaps, use elapsed time for their x axis, and clear
obsolete graphics when buffers reset. Unknown readings do not become zero lines.

WebSocket live metadata replaces the incident collection and updates the retained
window metrics and lifetime counters. Active alarms use `ended_s === null`,
including those whose data became unknown. Unknown-data incidents remain visible
and explicitly unresolved; severity changes/acknowledgments preserve the server
ID. Confirmed reboot interruptions are labelled separately from recovery.
The Data & Export table exposes min/mean/max and valid sample counts for all
existing metric series, with a retained-window interval distinct from lifetime
received/published counters. Historical window statistics can remain available
while current instrument readings are N/A.

Browser chart history keeps at most 240 frames and never more than the server's
reported retained-frame count. Frames are deduplicated by session ID and sequence;
a new session epoch clears old frame/route buffers. The browser periodically
refreshes health, summary, retained history and segmented route (two seconds after
each completed request cycle, with five-second request timeouts). This heals
missed WebSocket updates and respects backend retention without reconstructing
trajectory segments from incomplete client observations. The current vehicle
marker uses live coordinates. Each publication's optional `live.route` tail extends
the drawn route immediately, with the server's segment/count/capacity; duplicate
tails do not add points. HTTP supplies the full retained route to heal missed
points, merging newer deltas if a response is delayed. Older backend envelopes
without the optional route tail remain supported through HTTP synchronization.
Live maps show no fabricated HOME/TARGET markers. Route projection caches are
invalidated even when a rolling buffer keeps the same length. Client route
capacity is 10,000 points; incident storage follows bounded server snapshots and
the incident table renders at most 1,000 rows at a time.

An HTTP refresh cannot roll back a newer WebSocket view or restore an older
epoch. A single socket generation owns its ping/reconnect timers; obsolete socket
callbacks are ignored. Page teardown stops polling, reconnects and timers, and a
back/forward-cache restoration reloads to establish fresh state.

### Dependency-free browser tests

Generate fixture JSON using the actual FastAPI routes and live runtime with a
simulated receiver/clock (no sockets, SITL, httpx or new packages), then use an
existing Node.js runtime:

```sh
.venv/bin/python tests/web_contract_fixture.py > /tmp/airship-web-contracts.json
AIRSHIP_UI_CONTRACT_FIXTURE=/tmp/airship-web-contracts.json node --test tests/test_web.cjs
```

The same suite can run in the Node runtime bundled with this VSCodium Flatpak:

```sh
AIRSHIP_UI_CONTRACT_FIXTURE=/tmp/airship-web-contracts.json \
ELECTRON_RUN_AS_NODE=1 /app/share/codium/com.vscodium.codium --test tests/test_web.cjs
```

These tests execute the real client JavaScript against generated API/WebSocket
payloads with a small DOM, canvas and transport harness. They cover capabilities,
empty startup, separate connection indicators, zeros/N/A, unresolved/acknowledged
alarms, bounded history, reconnection, stale streams, delayed HTTP responses,
segmented routes and playback compatibility. They are functional tests, not
full-browser layout/screenshot validation. A manual browser/SITL check remains
pending; no frontend test sends MAVLink data.

## Option A - ROS 2 / MAVROS

Create a `LiveRos2Adapter` using `rclpy` subscriptions for the same topics currently mapped in `rosbag_adapter.py`. Maintain the latest state per topic, normalise at a configurable UI rate (for example 4-10 Hz), and send frames to the existing WebSocket broadcaster.

## Option B - MAVLink companion service

A companion-computer process can decode MAVLink, perform validation and expose a local telemetry stream to this application. This can reduce direct coupling between the browser server and the flight stack.

## Safety boundary

Do not add command endpoints to the same service merely for convenience. Any future command path should be separately designed, authenticated, tested and approved. Mission Planner / ArduPilot remain the flight-control authority unless the project formally approves another architecture.

## Time synchronisation

For real flight tests, record:

- UTC source and timezone;
- autopilot boot time;
- companion-computer clock;
- RosBag clock source;
- camera or external instrumentation timebases.

The supplied example metadata and filename showed a one-hour offset, which is exactly the kind of issue that should be resolved before cross-system incident correlation.

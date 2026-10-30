# AIRSHIP Telemetry Dashboard

A fast, minimal and large-screen-oriented engineering dashboard for AIRSHIP UWV flight tests. It is designed as a **read-only auxiliary tool to Mission Planner**, not as a replacement ground control station.

The current build supports:

- deterministic synthetic telemetry for UI validation;
- ROS 2 RosBag playback from a folder containing `metadata.yaml` and a SQLite `.db3` file;
- near-real-time browser updates over WebSockets;
- UK English technical terminology;
- customisable panel visibility and order, saved locally in the browser;
- 2D route tracking and a lightweight 3D trajectory view without external map services;
- configurable warning and critical thresholds;
- incident timeline and acknowledgement workflow;
- CSV and JSON export;
- branded PDF flight-test report;
- a source-independent canonical telemetry schema for a later live UAV adapter.

> **Operational boundary**  
> Mission planning, vehicle command, arming, mode changes, failsafe configuration and pilot authority remain in Mission Planner and the approved ground-control workflow. This dashboard is for engineering awareness and post-test analysis only.

## Project basis

The interface prioritises the areas most relevant to the supplied RosBag metadata: MAVROS flight state, GNSS, VFR HUD, IMU, battery, ESC telemetry, system health, wind, vibration, navigation-controller output, diagnostics and supervisory status.

AIRSHIP is developing technologies for a fully electrical autonomous Unmanned WIG Vehicle, including electrical propulsion and power management, guidance/navigation/control, artificial intelligence, resilience and situational awareness. The dashboard groups telemetry accordingly into Navigation, Energy & Propulsion, Flight Dynamics, and Safety & Diagnostics.

Project website: https://airshipproject.eu/

## Quick start on Windows 11

### 1. Install Python

Install 64-bit Python 3.11 or 3.12 and enable **Add Python to PATH** during installation.

### 2. Create an isolated environment

Open PowerShell in the project folder:

```powershell
py -3.12 -m venv .venv
Set-ExecutionPolicy -Scope Process Bypass
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### 3. Start the synthetic demonstration

```powershell
python -m airship_dashboard.main --source demo --host 127.0.0.1 --port 8000
```

Then open:

```text
http://127.0.0.1:8000
```

A convenience script is also provided:

```powershell
.\scripts\run_demo.ps1
```

The synthetic session deliberately injects GNSS, ESC temperature, guidance, vibration, voltage, communications and safe-return events. **None of its values are measurements from the supplied flight.**

## Run with the RosBag

Keep the RosBag database and metadata together:

```text
C:\FlightData\airship_test_001\
├── metadata.yaml
└── airship_data_2026-01-16_21-08-20_0.db3
```

Start the dashboard:

```powershell
python -m airship_dashboard.main `
  --source rosbag `
  --bag-dir "C:\FlightData\airship_test_001" `
  --ros-store latest `
  --sample-hz 4 `
  --battery-capacity-wh 480 `
  --host 127.0.0.1 `
  --port 8000
```

Or use:

```powershell
.\scripts\run_rosbag.ps1 -BagDirectory "C:\FlightData\airship_test_001"
```

`--ros-store latest` uses the newest ROS 2 LTS type definitions supplied by `rosbags`. For a bag recorded with a known distribution, use a more specific value such as:

```text
ros2_humble
ros2_iron
ros2_jazzy
```

Recent RosBag2 files can include message definitions. If MAVROS or project-specific definitions are absent from the bag and do not exist in the selected type store, those topics cannot be deserialised automatically. The server reports the first decoding problem for each affected topic and continues with the remaining data.

## Dashboard sections

### Overview

A wall-display summary with flight mode, arming state, GNSS solution, mission phase, data age, 2D route, heading, airspeed, groundspeed, relative altitude, climb rate, battery state, ESC status and current incidents.

### Navigation

- full route and recorded progress;
- latitude, longitude, MSL and relative altitude;
- home distance and waypoint distance;
- heading, target bearing, cross-track error and altitude error;
- GNSS fix, satellites and HDOP;
- wind vector;
- lightweight 3D trajectory.

### Energy & Propulsion

- battery voltage, current, power, state of charge and temperature;
- integrated energy consumption;
- estimated endurance and range;
- return-energy margin and supervisory safe-return state;
- per-ESC RPM, current, voltage, power and temperature;
- RPM spread and thermal alerting.

### Flight Dynamics

- artificial horizon;
- roll, pitch and yaw;
- angular velocity and linear acceleration;
- vibration channels and maximum vibration;
- wind and guidance performance trends.

### Safety & Diagnostics

- incident timeline with acknowledgement;
- active supervisory faults;
- emergency, mission, power and energy status;
- autopilot load, telemetry drop and communication errors;
- diagnostic counts and decoded sensor-health indicators.

### Data & Export

- metadata summary;
- searchable topic inventory including inactive topics;
- threshold inventory;
- CSV, JSON and PDF outputs.

## Customise the large-screen workspace

Select **Customise** in the header to:

- show or hide individual panels;
- drag panels within the same section to change their order;
- enable a denser engineering layout;
- enable higher contrast;
- control playback looping.

The layout is stored in browser `localStorage`; it does not change the server or the RosBag.

## Exports

### CSV

`GET /api/export/csv`

One row per normalised telemetry frame. Complex ESC and fault collections are serialised as JSON within their columns.

### JSON

`GET /api/export/json`

Contains session metadata, calculated metrics, incidents and all canonical frames.

### PDF

`GET /api/report/pdf`

Generates a three-page engineering report with:

- data-source notice and session overview;
- executive metrics and priority findings;
- trend charts;
- engineering results;
- incident table;
- equations and operational boundary.

## Thresholds and colours

Thresholds are configured in `config/thresholds.yaml`. Defaults are **engineering placeholders**, not certified operational limits. Validate them against the vehicle configuration, approved test card, ArduPilot failsafes and flight-test risk assessment.

For the validated ArduPilot SITL setup, explicitly select the independent profile:

```sh
.venv/bin/python -m airship_dashboard.main --source mavlink --port 8001 \
  --thresholds config/thresholds_sitl.yaml
```

This profile changes only `battery_voltage_low`: warning below **10.5 V** and
`critical: null`, reflecting the confirmed `BATT_LOW_VOLT=10.5` and unconfigured
`BATT_CRT_VOLT=0`. At 12.6 V it produces no voltage alert; below 10.5 V it produces
a warning, without inventing a critical voltage. The frontend labels that level
"critical not configured". All other limits, including battery-percentage limits,
remain **Dashboard policies, not confirmed ArduPilot parameters**.

Without `--thresholds`, the existing global 22.5/21.5 V limits and default behavior
are unchanged for all sources. Relative paths are resolved from the working
directory; `~` is expanded. Profiles are complete rule lists, with no automatic
vehicle detection, inheritance or merging. Restart the Dashboard to load a changed
profile and inspect `/api/config` to confirm the selected rules. `--thresholds`
belongs to the Dashboard CLI, not to Uvicorn's CLI. No ArduPilot parameters are
read or changed by selecting this profile.

The severity palette is:

| State | Use |
|---|---|
| Green | nominal / available / healthy |
| Blue | informational / selected / live data |
| Amber | attention / engineering warning |
| Red | critical condition requiring immediate review |
| Grey | unavailable / unknown / inactive |

## Core calculations

The implementation and assumptions are documented in `docs/ANALYTICS_AND_EQUATIONS.md`. Main calculations include:

```text
Electrical power:       P = V × I
Consumed energy:        E = ∫ P dt
Horizontal speed:       v_h = √(v_x² + v_y²)
Wind speed:             |v_w| = √(w_x² + w_y²)
RPM spread:             (RPM_max − RPM_min) / RPM_mean × 100
Estimated endurance:    remaining nominal energy / recent mean electrical power
Estimated range:        endurance × groundspeed
```

Endurance, range and return margin are engineering estimates. They are not certified reserves or return-to-home guarantees.

## Architecture

```text
RosBag2 / future live source
            │
            ▼
     Source adapter
   ROS messages / MAVLink
            │
            ▼
 Canonical TelemetryFrame
            │
      ┌─────┴───────────┐
      ▼                 ▼
Threshold engine     Analytics
      │                 │
      └─────┬───────────┘
            ▼
      FastAPI service
 REST exports + WebSocket
            │
            ▼
 Dependency-free browser UI
```

The browser does not depend on ROS or MAVLink field names. Source adapters convert incoming data to `TelemetryFrame`, allowing the same UI to be reused for RosBag playback, a ROS 2 subscriber, a MAVLink bridge or another approved telemetry service.

See:

- `docs/ARCHITECTURE.md`
- `docs/TELEMETRY_MAPPING.md`
- `docs/LIVE_UAV_INTEGRATION.md`
- `docs/ANALYTICS_AND_EQUATIONS.md`
- `docs/TESTING_AND_LIMITATIONS.md`

## MAVLink live backend

The backend supports passive MAVLink monitoring with `AIRSHIP_SOURCE=mavlink`.
With the existing Python environment and optional `mavlink` dependency available:

```sh
AIRSHIP_SOURCE=mavlink .venv/bin/python -m airship_dashboard.main --port 8000
```

The CLI selects Uvicorn's `asyncio` loop for MAVLink. For a direct Uvicorn launch,
use `AIRSHIP_SOURCE=mavlink .venv/bin/python -m uvicorn airship_dashboard.main:app --loop asyncio`.
The installed uvloop does not implement the receiver's raw UDP `sock_recvfrom()`.
Demo/RosBag retain automatic event-loop selection.

UDP reception defaults to `127.0.0.1:14550`, independently of HTTP port 8000.
Configure it with `AIRSHIP_MAVLINK_UDP_ADDRESS` and `AIRSHIP_MAVLINK_UDP_PORT`.
Reception starts only in the FastAPI lifespan and never transmits MAVLink data.
`/api/health` reports receiver and aircraft-link state; `/ws/telemetry` uses
`playback: null` and adds live validity, alarms and metrics. No fallback to demo
occurs on errors. Playback and export endpoints return 409 in live mode.

The browser selects live behavior from backend capabilities. A LIVE status strip
separates backend, UDP receiver, aircraft/HEARTBEAT and WebSocket availability.
Playback controls and unavailable exports are disabled in live mode; missing
measurements display N/A and historical data stays bounded. Live window metrics
are available in Data & Export. Initial waiting or loss never starts demo data.
See
[real-time integration](docs/REAL_TIME_INTEGRATION.md) for endpoint contracts,
resource ownership, retention, slow-client handling and current limitations.

## API summary

| Endpoint | Purpose |
|---|---|
| `GET /api/health` | Server/source health |
| `GET /api/session` | Session and derived metrics |
| `GET /api/latest` | Current frame |
| `GET /api/history` | Current rolling playback history |
| `GET /api/route` | Down-sampled trajectory |
| `GET /api/incidents` | Detected incidents |
| `GET /api/topics` | Metadata topic inventory |
| `POST /api/playback` | Play, pause, seek, speed, reset or loop |
| `GET /api/export/csv` | Telemetry CSV |
| `GET /api/export/json` | Full JSON package |
| `GET /api/report/pdf` | PDF report |
| `WS /ws/telemetry` | Near-real-time frame broadcast |

FastAPI also exposes interactive API documentation at `/docs` while the server is running.

## Test and validation

```powershell
pip install -r requirements-dev.txt
pytest
python scripts\validate_project.py
```

Generate fresh synthetic deliverables:

```powershell
python scripts\generate_sample_outputs.py
```

## Important limitations of this delivery

- Only `metadata.yaml` and the AIRSHIP logo were available during development; the `.db3` flight database was not supplied in this conversation.
- The RosBag adapter and mappings are implemented, but they have not been validated against the actual recorded message payloads.
- The values in `output/AIRSHIP_demo_*` are synthetic examples.
- Project-specific `/supervisory/*` strings are parsed as JSON when possible and otherwise retained as text; their definitive contract must be confirmed from the producer implementation.
- This code has no command/arming/control endpoint by design.

## Open-source references

- AIRSHIP project: https://airshipproject.eu/
- Mission Planner telemetry logs: https://ardupilot.org/planner/docs/mission-planner-telemetry-logs.html
- Rosbags: https://ternaris.gitlab.io/rosbags/
- FastAPI WebSockets: https://fastapi.tiangolo.com/advanced/websockets/
- ReportLab documentation: https://docs.reportlab.com/

## Licence

Software code is supplied under the MIT licence. The AIRSHIP project logo and identity remain their owners' assets; they are not relicensed by the software licence.

## Repository layout

```text
airship-dashboard/
├── .env.example
├── .gitattributes
├── .gitignore
├── pyproject.toml
├── requirements.txt
├── README.md
├── SECURITY.md
├── airship_dashboard/
│   ├── __init__.py
│   ├── config.py
│   ├── demo_data.py
│   ├── export_service.py
│   ├── main.py
│   ├── metadata.py
│   ├── models.py
│   ├── reporting.py
│   ├── rosbag_adapter.py
│   ├── session.py
│   └── thresholds.py
├── config/
│   └── thresholds.yaml
├── docs/
│   ├── ANALYTICS_AND_EQUATIONS.md
│   ├── ARCHITECTURE.md
│   └── REAL_TIME_INTEGRATION.md
├── flight_data/
│   └── README.md
├── output/
│   └── .gitkeep
├── scripts/
│   ├── run_demo.ps1
│   └── run_rosbag.ps1
├── tests/
│   └── test_demo.py
└── web/
    ├── app.js
    ├── index.html
    ├── styles.css
    └── assets/
        └── airship-logo.jpg
```

The transfer archive may also contain local ignored demonstration outputs and the supplied `metadata.yaml`. They are intentionally excluded by `.gitignore` from a future public repository.

## Create a GitHub repository

The transfer package intentionally does **not** include a `.git/` history. This makes it safe to initialise as a new repository:

```powershell
git init
git add .
git status
git commit -m "Initial AIRSHIP telemetry dashboard"
git branch -M main
git remote add origin https://github.com/YOUR-ORG/YOUR-REPOSITORY.git
git push -u origin main
```

Before `git add .`, review `.gitignore` and `SECURITY.md`. Raw RosBag and ArduPilot logs are excluded by default.

## Development validation

Basic syntax and demo-session validation:

```powershell
python -m compileall airship_dashboard
python -m pytest
```

A live smoke test can be performed with:

```powershell
python -m airship_dashboard.main --source demo --host 127.0.0.1 --port 8000
```

Then check:

```text
http://127.0.0.1:8000/api/health
http://127.0.0.1:8000/api/session
http://127.0.0.1:8000/
```

## Licensing note

All runtime dependencies in `requirements.txt` are open-source packages. This repository does not impose a licence on the AIRSHIP/Trisolaris application code; select and add the appropriate project licence before publishing the source publicly.

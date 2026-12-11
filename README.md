# AIRSHIP Telemetry Dashboard

The AIRSHIP Telemetry Dashboard is a read-only engineering companion to Mission
Planner for Unmanned Wing-in-Ground Effect Vehicle flight tests. It displays
navigation, energy and propulsion, flight dynamics, and safety and diagnostics
on a large-screen browser interface. It supports synthetic demonstration data,
ROS 2 RosBag playback and passive live MAVLink monitoring. Playback sessions
include threshold alerts, an incident timeline, CSV and JSON exports, and a PDF
flight-test report.

Mission planning, arming, flight commands and failsafe configuration remain with
the approved ground-control workflow. [AIRSHIP project](https://airshipproject.eu/)

## Install on Linux

Use Git, a web browser and Python 3.11 or later. Python 3.12 is the recommended
starting point. Linux is the primary platform. Windows 11 can run the Dashboard
directly and can use WSL 2 for the Linux SITL workflow.

On Ubuntu or Debian with Python 3.11 or later available as `python3`, install the
system prerequisites and create an isolated environment from the repository root.

```bash
sudo apt install git python3 python3-venv
git clone https://github.com/jsantos-sys/airship-dashboard.git
cd airship-dashboard
python3 --version
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

On distributions where `python3` is older, install a supported interpreter and
use it to create the environment, for example `python3.12 -m venv .venv`.
Activate the environment again in each new Dashboard terminal. The
[`requirements.txt`](requirements.txt) entry point installs the same editable
project when run from the repository root with `python -m pip install -r requirements.txt`.
The editable install lets the Dashboard use the frontend assets and configuration
files directly from the checkout.

| Installation | What it provides |
| --- | --- |
| `python -m pip install -e .` | Dashboard, synthetic demo, RosBag playback and playback exports |
| `python -m pip install -e ".[mavlink]"` | Adds `pymavlink` for live MAVLink and the separate SITL square-flight script |
| `python -m pip install -e ".[dev]"` | Adds pytest |
| `python -m pip install -e ".[dev,mavlink]"` | Installs both extras for the full Python test suite |

ArduPilot and MAVProxy are separate tools needed for the SITL workflow. Node.js
is needed only for the browser tests. Configuration can be set using exported
variables from [`.env.example`](.env.example). The Dashboard does not load a
`.env` file automatically. CLI arguments take precedence where available.

## Run the synthetic demonstration

From the checkout with the environment activated, run:

```bash
python -m airship_dashboard.main --source demo --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. The Dashboard generates synthetic telemetry and
injects events such as GNSS and voltage warnings for inspection. This mode needs
only the base Python installation above.

## Play a ROS 2 RosBag recording

Keep `metadata.yaml` and every recording file listed in it together in the
original bag directory. Place the directory at `flight_data/test_001` or use its
absolute path. For example, for a SQLite bag recorded on ROS 2 Humble:

```bash
python -m airship_dashboard.main --source rosbag --bag-dir flight_data/test_001 \
  --ros-store ros2_humble --sample-hz 4 --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. The base installation includes `rosbags`, which
reads the files without a local ROS 2 installation. Set `--ros-store` to match
the recording distribution, for example `ros2_humble`, `ros2_iron` or
`ros2_jazzy`. The default, `latest`, follows the installed `rosbags` release.
Set `--battery-capacity-wh` to the nominal energy capacity for the recording
when interpreting energy estimates. The default is 480 Wh.
[Rosbags documentation](https://ternaris.gitlab.io/rosbags/)

## Monitor ArduPilot SITL over MAVLink

Install the extra in the Dashboard environment:

```bash
python -m pip install -e ".[mavlink]"
```

In a separate terminal, use the [ArduPilot and MAVProxy setup guide](scripts/README_SITL_DEMO.md)
to start ArduCopter SITL. The launcher forwards to `127.0.0.1:14550` for the
Dashboard and reserves `127.0.0.1:14551` for the separate demo script.

Back in the Dashboard environment, run:

```bash
python -m airship_dashboard.main --source mavlink --host 127.0.0.1 --port 8001 \
  --thresholds config/thresholds_sitl.yaml
```

Open <http://127.0.0.1:8001> and check for the LIVE strip and aircraft connection
status. Use `AIRSHIP_MAVLINK_UDP_ADDRESS` and `AIRSHIP_MAVLINK_UDP_PORT` to
match another local receiver address or port. The Dashboard's HTTP port is
independent of its MAVLink UDP port. The Dashboard CLI selects Uvicorn's
`asyncio` loop for live reception. Pass `--loop asyncio` when starting
Uvicorn directly with `AIRSHIP_SOURCE=mavlink`.

### Automatic square-flight demonstration

Follow the [SITL square-flight procedure](scripts/README_SITL_DEMO.md#run-the-automatic-square-flight)
after SITL and the Dashboard are running. The procedure uses a separate script
and UDP port. It is for local ArduCopter SITL only.

## Use the Dashboard

Select **Customise** to show, hide and reorder panels, change layout density or
contrast, and set playback looping. Preferences are stored in the browser. The
**Data & Export** section shows available topics and thresholds, and offers CSV,
JSON and PDF downloads for playback sessions. The server exposes interactive
API documentation at `/docs` and source health at `/api/health`.

## Windows 11

Install Git and 64-bit Python 3.12 with the Windows Python launcher. In
PowerShell:

```powershell
git clone https://github.com/jsantos-sys/airship-dashboard.git
Set-Location airship-dashboard
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m airship_dashboard.main --source demo --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. For RosBag playback use
`.\.venv\Scripts\python.exe -m airship_dashboard.main --source rosbag --bag-dir ".\flight_data\test_001"`.
If PowerShell permits script activation, run `.\.venv\Scripts\Activate.ps1`
and use `.\scripts\run_demo.ps1` or
`.\scripts\run_rosbag.ps1 -BagDirectory ".\flight_data\test_001"`.
The same Python extras install on Windows with the environment's Python
executable. For the supplied SITL launcher, create the Linux environment and run
the Dashboard, SITL and square-flight script inside the same WSL 2 distribution
so all three share a UDP loopback interface.

## Run automated tests

From the repository root in an activated environment:

```bash
python -m pip install -e ".[dev,mavlink]"
python -m pytest
python -m compileall -q airship_dashboard scripts tests
bash -n scripts/start_sitl_demo.sh
git diff --check
```

The Python tests use synthetic data, simulated receivers and local test sockets.
Tests for real MAVLink packet decoding skip if the MAVLink extra is absent.
On Windows, run Python commands using the virtual environment's Python and use
Bash under WSL or Git Bash for the shell syntax check.

To run the browser contract tests with Node.js 22 or later, generate fixtures
from the actual backend and then run the test harness:

```bash
fixture=$(mktemp)
python tests/web_contract_fixture.py > "$fixture" &&
  AIRSHIP_UI_CONTRACT_FIXTURE="$fixture" node --test tests/test_web.cjs
rm -f -- "$fixture"
```

In PowerShell:

```powershell
$fixture = New-TemporaryFile
.\.venv\Scripts\python.exe tests/web_contract_fixture.py | Set-Content -Encoding ascii $fixture.FullName
if ($LASTEXITCODE -eq 0) {
    $env:AIRSHIP_UI_CONTRACT_FIXTURE = $fixture.FullName
    node --test tests/test_web.cjs
    Remove-Item Env:AIRSHIP_UI_CONTRACT_FIXTURE
}
Remove-Item $fixture.FullName
```

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `python3 -m venv` fails on Ubuntu or Debian | Install the `venv` package for the selected Python interpreter. |
| An import fails or the browser cannot find frontend assets | Activate the Dashboard environment and run `python -m pip install -e .` from the repository root. Start the server from the checkout. |
| `pymavlink` cannot be imported | Install the MAVLink extra using the same Python executable that runs the Dashboard or demo script. |
| The HTTP port is already in use | Select a free port with `--port` and use the matching browser URL. |
| `metadata.yaml` or a recording file cannot be found | Pass the bag directory to `--bag-dir` and check that all files listed in its metadata are present. |
| A RosBag topic cannot be deserialised | Match `--ros-store` to the recording distribution. Custom and MAVROS topics may need embedded message definitions. |
| Live UDP receiver is listening but no aircraft appears | Check the MAVProxy output, loopback interface and heartbeat. The default vehicle system and component IDs are both 1. See [SITL troubleshooting](scripts/README_SITL_DEMO.md#troubleshooting). |

## Thresholds and known limitations

- The default thresholds in `config/thresholds.yaml` are engineering limits for
  display. The optional SITL profile uses a low-voltage warning below 10.5 V
  with no critical voltage configured. Its other limits follow the default
  profile. Selecting a profile leaves ArduPilot parameters untouched.
- The checkout does not include raw flight-test recordings. Playback depends on
  supported topics and decodable message definitions. Undecodable topics leave
  affected measurements unavailable. Project-specific supervisory strings are
  decoded as JSON where possible.
- Live monitoring supports one configured MAVLink system and component over
  UDP, with bounded history and no live exports or playback controls. Missing
  measurements display as N/A.
- Endurance, range and return margins are engineering estimates. The Dashboard
  has no aircraft-control endpoints.
- The documented installation runs from a checkout. A standalone wheel does not
  include the frontend assets and threshold configuration files.

## Further documentation

- [SITL and automatic flight demonstration](scripts/README_SITL_DEMO.md)
- [Architecture and telemetry reference frames](docs/ARCHITECTURE.md)
- [Real-time integration and API contracts](docs/REAL_TIME_INTEGRATION.md)
- [Analytics and equations](docs/ANALYTICS_AND_EQUATIONS.md)
- [Local flight data](flight_data/README.md)
- [Security and data handling](SECURITY.md)

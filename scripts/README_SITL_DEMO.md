# ArduCopter SITL demonstration

The Dashboard receives telemetry passively. The separate square-flight script
sends commands and is for **local ArduCopter SITL only**.

## Prerequisites

- On Linux, prepare an ArduPilot checkout, initialise its submodules and install
  its build and Python prerequisites. Use a checkout whose `sim_vehicle.py`
  supports `--no-extra-ports`. Follow the
  [upstream ArduPilot Linux setup guide](https://ardupilot.org/dev/docs/setting-up-sitl-on-linux.html).
- Install MAVProxy and make `mavproxy.py` available in your SITL terminal. The
  default launcher uses the console and map, which require a graphical session
  and MAVProxy's GUI dependencies. Use `--headless` for the terminal console
  without the graphical map and console windows.
  [MAVProxy installation guide](https://ardupilot.org/mavproxy/docs/getting_started/download_and_installation.html)
- Set up the [Dashboard Python environment](../README.md#install-on-linux),
  then install its MAVLink extra with `python -m pip install -e ".[mavlink]"`.
  Keep the Dashboard environment separate from ArduPilot's tools environment.
- On Windows, use the same WSL 2 distribution for SITL, the Dashboard and the
  flight script so that they share the Linux loopback interface.

| Address | Purpose |
| --- | --- |
| UDP `127.0.0.1:14550` | MAVProxy to Dashboard |
| UDP `127.0.0.1:14551` | MAVProxy and the separate square-flight script |
| HTTP `127.0.0.1:8001` | Dashboard in the browser |

## Start SITL and MAVProxy

In the first terminal, activate the environment prescribed by your ArduPilot
setup, if it uses one. From the Dashboard checkout, run:

```bash
ARDUPILOT_DIR="/path/to/ardupilot" bash scripts/start_sitl_demo.sh
```

Replace `/path/to/ardupilot` with the checkout root. If `ARDUPILOT_DIR` is
unset, the launcher looks for `sim_vehicle.py` on `PATH` and resolves it to
its checkout. Set `MAVPROXY_CMD` to a MAVProxy executable path or name if you
need to select a different installation. To run without GUI windows, append
`--headless`.

The launcher configures both loopback outputs explicitly. Keep the terminal
open and wait for a flight-mode prompt and an autopilot heartbeat. Enter
`output` in MAVProxy to confirm that both addresses are listed.

## Start the Dashboard

In a second terminal, from the Dashboard checkout:

```bash
source .venv/bin/activate
python -m airship_dashboard.main --source mavlink --host 127.0.0.1 --port 8001 \
  --thresholds config/thresholds_sitl.yaml
```

Open <http://127.0.0.1:8001> and look for LIVE, BACKEND RUNNING, UDP RECEIVER
LISTENING, AIRCRAFT CONNECTED and WEBSOCKET OPEN. The SITL threshold profile
applies a Dashboard voltage warning below 10.5 V. It leaves autopilot parameters
and failsafe settings untouched.

## Run the automatic square flight

Confirm the simulator is landed, stationary and disarmed. Keep MAVProxy and
the Dashboard visible while the script runs. Use only the local SITL instance.

In a third terminal, from the Dashboard checkout:

```bash
source .venv/bin/activate
python scripts/sitl_square_demo.py --execute
```

The script selects GUIDED, arms and takes off to 15 m, then turns 360° in four
90° steps. It flies a 100 m square in local NED coordinates, reaching 23 m at
the north corner, 25 m at the east corner and 20 m at the south corner before
returning to the starting coordinates at 15 m. It selects LAND and waits for
disarm. Completion depends on the simulator accepting the commands and reaching
the requested positions. Validate the demonstration against the SITL build in
use.

Wait for DISARMED in MAVProxy and the Dashboard before stopping SITL. If the
script aborts whilst armed, it attempts to request LAND. Check the simulator's
actual state immediately in MAVProxy. Use `mode LAND` in MAVProxy if manual
recovery is needed in SITL. Stop the Dashboard with Ctrl+C.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| ArduPilot or build tools are missing | Set `ARDUPILOT_DIR` to the checkout root, initialise its submodules and follow the upstream prerequisites. |
| MAVProxy is missing or fails its startup check | Put `mavproxy.py` on `PATH` or set `MAVPROXY_CMD`. Check the reported error in the interpreter used by MAVProxy. |
| Map or graphical console fails to open | Install MAVProxy's GUI dependencies or use `--headless`. |
| The Dashboard or script cannot import `pymavlink` | Activate the Dashboard environment and run `python -m pip install -e ".[mavlink]"` from the checkout. |
| The Dashboard waits for an aircraft or the script times out waiting for a heartbeat | Run `output` in MAVProxy. Confirm `14550` for the Dashboard and `14551` for the script. Keep the applications on the same loopback interface and check for other programs using the ports. |
| SITL will not arm or disarms before take-off | Check the pre-arm messages in MAVProxy and the simulator's readiness. Keep the arming checks enabled. |
| The ground track is unavailable | Check that SITL publishes `GLOBAL_POSITION_INT` and that the Dashboard shows fresh navigation data. The flight script also requires `LOCAL_POSITION_NED`. |

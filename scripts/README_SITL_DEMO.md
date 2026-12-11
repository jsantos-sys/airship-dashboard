# Airship Dashboard — SITL demonstration setup

This guide describes the tested local development layout on Pop!_OS and the commands required to start ArduCopter SITL, MAVProxy, the Airship Dashboard and an automated square-flight demonstration. The dashboard is a **passive telemetry viewer**, whilst the separate Python script sends flight commands **for SITL use only**.

## Local paths and UDP ports

- Dashboard project: `~/Projects/work/airship-dashboard`
- ArduPilot checkout: `~/Projects/work/simulation/ardupilot`
- Dashboard Python environment: `<dashboard>/.venv`
- Existing pymavlink environment: `~/venv-ardupilot/lib/python3.12/site-packages`
- UDP `127.0.0.1:14550`: MAVProxy → Dashboard (passive receiver)
- UDP `127.0.0.1:14551`: MAVProxy ↔ automated demonstration script
- HTTP `127.0.0.1:8001`: Dashboard web interface

**Important:** The additional MAVProxy output is configured by `scripts/start_sitl_demo.sh` at startup. You no longer have to type `output add 127.0.0.1:14551` in MAVProxy when using the launcher.

## 1. Start SITL and MAVProxy — Terminal 1

From the Dashboard project directory:

```bash
bash scripts/start_sitl_demo.sh
```

The launcher changes to the ArduPilot checkout and starts ArduCopter with MAVProxy's console and map. Keep this terminal and the MAVProxy windows open. Wait for a `STABILIZE>` or similar flight-mode prompt and the vehicle heartbeat.

To verify both UDP routes in the MAVProxy console:

```text
output
```

Expected output includes `127.0.0.1:14550` and `127.0.0.1:14551`. If SITL was launched manually without this script, add the missing route with `output add 127.0.0.1:14551`.

## 2. Start the Airship Dashboard — Terminal 2

```bash
cd ~/Projects/work/airship-dashboard
source .venv/bin/activate
PYTHONPATH="$HOME/venv-ardupilot/lib/python3.12/site-packages" \
python -m airship_dashboard.main --source mavlink --host 127.0.0.1 --port 8001 --thresholds config/thresholds_sitl.yaml
```

Open <http://127.0.0.1:8001> in your browser. Look for `LIVE`, `BACKEND RUNNING`, `UDP RECEIVER LISTENING`, `AIRCRAFT CONNECTED` and `WEBSOCKET OPEN`.

If you see `ModuleNotFoundError: No module named 'pymavlink'`, make sure the entire `PYTHONPATH=... python ...` command was entered as shown. The local Python version used in this setup is 3.12.

## 3. Run the automatic flight — Terminal 3

**Before running:** Verify that the SITL aircraft is landed, `DISARMED`, and stationary. Keep the map and the Dashboard visible. Use this script **only** against the local SITL simulator, never a real aircraft.

```bash
cd ~/Projects/work/airship-dashboard
PYTHONPATH="$HOME/venv-ardupilot/lib/python3.12/site-packages" \
.venv/bin/python scripts/sitl_square_demo.py --execute
```

Planned mission:

1. Change to `GUIDED`, arm and take off to 15 m.
2. Turn 360° on the spot in four 90° steps.
3. Fly 100 m north whilst climbing progressively to 23 m.
4. Fly 100 m east whilst climbing to 25 m.
5. Fly 100 m south, descending to 20 m.
6. Fly 100 m west, returning to the starting coordinates at 15 m.
7. Switch to `LAND`, touch down and disarm.

The mission uses local NED positions; the nominal ground track is a 100 m × 100 m square. Its completion depends on the autopilot accepting each command and reaching the requested positions. This script has **not yet been flight-validated on this particular SITL build**; supervise its first execution.

**Landing behaviour:** The script uses `LAND` at the final starting coordinates, rather than `AUTO RTL`, which previously failed because no mission landing sequence was configured.

## 4. Stop and recover

- Normal completion: wait for `DISARMED` on MAVProxy and the Dashboard.
- If the demonstration reports an error, it attempts to request `LAND`; **check MAVProxy immediately** because an attempted command is not proof of successful landing.
- To land manually whilst airborne, enter `mode LAND` in the MAVProxy console.
- Stop the Dashboard with `Ctrl+C` in Terminal 2; stop SITL only after the aircraft is on the ground.

## 5. Suggested visual checks and report evidence

Capture the Dashboard and MAVProxy during take-off, the 360° turn, each square side, landing, and final `DISARMED` state. Compare flight mode, relative altitude, horizontal speed, roll, pitch, yaw, GPS track and battery percentage. Record any widget that remains blank, stale or incorrect. The purpose is a demonstrable UI, not validation of flight safety.

## 6. Battery alerts and safety demonstrations (separate tests)

Keep battery alerts, critical-battery behaviour, link loss, and failsafe response as **separate SITL scenarios**, after the standard flight succeeds. The Dashboard's `config/thresholds_sitl.yaml` alert limits are monitoring rules and do **not** change ArduPilot's battery failsafe settings. Do not disable arming checks or real autopilot protections to make a visual demonstration work.

## 7. Troubleshooting

| Symptom | Check |
| --- | --- |
| `No autopilot HEARTBEAT received` | In MAVProxy run `output`; confirm the `14551` route; start SITL with `scripts/start_sitl_demo.sh`. |
| Dashboard shows `UDP RECEIVER LISTENING` but no aircraft | Check the MAVProxy `14550` output and that SITL is sending HEARTBEAT. |
| `pymavlink` import error | Use the documented Python 3.12 `PYTHONPATH` prefix. |
| `ARMED`, then immediately `DISARMED` | Investigate MAVProxy pre-arm messages and the interval before take-off. |
| `AUTO RTL failed: No landing sequence found` | The demo deliberately uses `LAND`, not `AUTO RTL`. |
| No visible ground track | Inspect `LOCAL_POSITION_NED` and `GLOBAL_POSITION_INT` in MAVProxy, then compare against the Dashboard trajectory. |

## 8. Project files

- `scripts/start_sitl_demo.sh` — starts SITL with the extra MAVProxy UDP output.
- `scripts/sitl_square_demo.py` — autonomous SITL-only flight script (British English console messages).
- `README_SITL_DEMO.md` — this guide.

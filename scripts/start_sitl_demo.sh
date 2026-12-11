#!/usr/bin/env bash
# Start ArduCopter SITL and MAVProxy for the Airship Dashboard demonstration.
# MAVProxy forwards telemetry to the dashboard (14550) and flight script (14551).
set -euo pipefail

ARDUPILOT_DIR="${ARDUPILOT_DIR:-$HOME/Projects/work/simulation/ardupilot}"
if [[ ! -f "$ARDUPILOT_DIR/Tools/autotest/sim_vehicle.py" ]]; then
    printf 'ERROR: ArduPilot not found at %s\n' "$ARDUPILOT_DIR" >&2
    printf 'Set ARDUPILOT_DIR to your ArduPilot checkout and retry.\n' >&2
    exit 1
fi

cd "$ARDUPILOT_DIR"
printf 'Starting ArduCopter SITL with MAVProxy outputs on UDP 14550 and 14551...\n'
# sim_vehicle.py supplies the standard 14550 output. The extra --out adds 14551.
exec Tools/autotest/sim_vehicle.py -v ArduCopter --console --map --out 127.0.0.1:14551

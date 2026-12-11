#!/usr/bin/env bash
# Start ArduCopter SITL and MAVProxy for the Airship Dashboard demonstration.
# MAVProxy forwards telemetry to the dashboard (14550) and flight script (14551).
set -euo pipefail

fail() {
    printf 'Error: %s\n' "$1" >&2
    exit 1
}

gui_options=(--console --map)
case "${1:-}" in
    --help|-h)
        printf 'Usage: %s [--headless]\n' "${0##*/}"
        printf '%s\n' 'Set ARDUPILOT_DIR to your ArduPilot checkout or put sim_vehicle.py on PATH.'
        printf '%s\n' 'Set MAVPROXY_CMD to select a MAVProxy executable. The default is mavproxy.py on PATH.'
        exit 0
        ;;
    --headless) gui_options=(); shift ;;
esac
[[ $# -eq 0 ]] || fail "Unexpected argument '$1'. Use --help for usage."

ardupilot_dir="${ARDUPILOT_DIR:-}"
if [[ -z "$ardupilot_dir" ]]; then
    sim_path=$(type -P sim_vehicle.py) ||
        fail 'ArduPilot was not found. Set ARDUPILOT_DIR to its checkout or put sim_vehicle.py on PATH.'
    sim_path=$(realpath -e -- "$sim_path") || fail 'Could not resolve sim_vehicle.py from PATH.'
    [[ "$sim_path" == */Tools/autotest/sim_vehicle.py ]] ||
        fail 'The sim_vehicle.py on PATH does not resolve to an ArduPilot checkout. Set ARDUPILOT_DIR explicitly.'
    ardupilot_dir=${sim_path%/Tools/autotest/sim_vehicle.py}
fi

[[ -x "$ardupilot_dir/Tools/autotest/sim_vehicle.py" ]] ||
    fail "ArduPilot's Tools/autotest/sim_vehicle.py is missing or cannot be executed in '$ardupilot_dir'. Check ARDUPILOT_DIR."
[[ -x "$ardupilot_dir/waf" && -f "$ardupilot_dir/modules/waf/waf-light" ]] ||
    fail "ArduPilot's build tools are missing in '$ardupilot_dir'. Initialise its Git submodules and follow the upstream Linux setup guide."
type -P python3 >/dev/null || fail 'Python 3 is missing from PATH. Activate your ArduPilot tools environment.'

mavproxy_cmd=${MAVPROXY_CMD:-mavproxy.py}
mavproxy_path=$(type -P -- "$mavproxy_cmd") ||
    fail "MAVProxy executable '$mavproxy_cmd' was not found. Install MAVProxy and add it to PATH, or set MAVPROXY_CMD."
mavproxy_path=$(realpath -es -- "$mavproxy_path") || fail "Could not resolve '$mavproxy_cmd'."
if ! "$mavproxy_path" --version >/dev/null; then
    fail 'MAVProxy could not start. Check the error above and install its dependencies in the MAVProxy environment.'
fi

CDPATH= cd -- "$ardupilot_dir" || fail "Could not open the ArduPilot checkout at '$ardupilot_dir'."
sim_vehicle=./Tools/autotest/sim_vehicle.py
sim_help=$("$sim_vehicle" --help) ||
    fail 'sim_vehicle.py could not start. Check the error above and follow the upstream ArduPilot Linux setup guide.'
[[ "$sim_help" == *--no-extra-ports* ]] ||
    fail 'This ArduPilot version lacks --no-extra-ports. Use a checkout that supports explicit MAVProxy outputs.'

printf 'Starting ArduCopter SITL with MAVProxy outputs on 127.0.0.1 UDP ports 14550 and 14551…\n'
# Suppress the upstream default outputs so that each loopback port is configured once.
export MAVPROXY_CMD="$mavproxy_path"
exec "$sim_vehicle" -v ArduCopter "${gui_options[@]}" --no-extra-ports \
    --out 127.0.0.1:14550 --out 127.0.0.1:14551

#!/usr/bin/env python3
"""SITL-ONLY square-flight demonstration via a separate MAVProxy UDP output.

Start ArduCopter SITL using scripts/start_sitl_demo.sh; it configures
UDP 14550 for the dashboard and UDP 14551 for this script.
Install the project's MAVLink extra in the Dashboard environment.
It sends flight commands; never connect it to a physical vehicle.
"""

import argparse
import math
import sys
import time
from dataclasses import dataclass

try:
    from pymavlink import mavutil
except ImportError as exc:
    mavutil = None
    mavlink_import_error = exc

HOST = "127.0.0.1"
PORT = 14551
POSITION_MASK = 0x0DF8  # position x/y/z; ignore velocity, acceleration, yaw, yaw rate


@dataclass
class State:
    armed: bool = False
    mode: int = -1
    x: float | None = None
    y: float | None = None
    z: float | None = None  # NED, downward positive
    heading_deg: float | None = None
    last_heartbeat: float = 0.0
    last_position: float = 0.0


class Flight:
    def __init__(self):
        self.link = mavutil.mavlink_connection(
            f"udpin:{HOST}:{PORT}", source_system=251, source_component=190,
            autoreconnect=False,
        )
        self.state = State()
        self.system = None
        self.component = None
        self.guided = None
        self.land_mode = None
        self.home = None
        self.airborne = False

    def poll(self, seconds=0.3):
        msg = self.link.recv_match(blocking=True, timeout=seconds)
        if msg is None:
            return None
        if self.system is not None and msg.get_srcSystem() != self.system:
            return None
        kind = msg.get_type()
        now = time.monotonic()
        if kind == "HEARTBEAT" and msg.get_srcComponent() == self.component:
            self.state.armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
            self.state.mode = msg.custom_mode
            self.state.last_heartbeat = now
        elif kind == "LOCAL_POSITION_NED":
            self.state.x = msg.x
            self.state.y = msg.y
            self.state.z = msg.z
            self.state.last_position = now
        elif kind == "ATTITUDE":
            self.state.heading_deg = math.degrees(msg.yaw) % 360
        elif kind == "STATUSTEXT":
            print(f"  AP: {msg.text}")
        return msg

    def wait_for(self, condition, timeout, what):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.poll()
            if condition():
                return
        raise TimeoutError(f"Timed out whilst waiting for {what}")

    def fresh(self):
        now = time.monotonic()
        if now - self.state.last_heartbeat > 5 or now - self.state.last_position > 3:
            raise RuntimeError("Telemetry lost or stale")

    def connect(self):
        print(f"Listening for MAVProxy on {HOST}:{PORT}...")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            msg = self.link.recv_match(type="HEARTBEAT", blocking=True, timeout=1)
            if msg and msg.get_srcSystem() != 255 and msg.get_srcComponent() == 1:
                self.system, self.component = msg.get_srcSystem(), msg.get_srcComponent()
                self.state.last_heartbeat = time.monotonic()
                self.state.armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                self.state.mode = msg.custom_mode
                break
        else:
            raise RuntimeError("No autopilot HEARTBEAT received on UDP port 14551. Start SITL using scripts/start_sitl_demo.sh (or configure MAVProxy to forward to 127.0.0.1:14551).")
        modes = self.link.mode_mapping() or {}
        for required in ("GUIDED", "LAND"):
            if required not in modes:
                raise RuntimeError(f"Flight mode {required} is unavailable")
        self.guided, self.land_mode = modes["GUIDED"], modes["LAND"]
        self.wait_for(lambda: self.state.x is not None and self.state.heading_deg is not None, 12, "position and attitude")
        self.fresh()
        if self.state.armed or abs(self.state.z) > 1.5:
            raise RuntimeError("Start with the aircraft landed and DISARMED")
        self.home = (self.state.x, self.state.y)
        print(f"Connected to system {self.system}; local NED origin: {self.home}")

    def change_mode(self, name, timeout=10):
        modes = self.link.mode_mapping()
        target = modes[name]
        print(f"Flight mode: {name}")
        self.link.mav.set_mode_send(
            self.system, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, target
        )
        self.wait_for(lambda: self.state.mode == target, timeout, f"flight mode {name}")

    def command(self, cmd, *params, timeout=10):
        values = list(params) + [0] * (7 - len(params))
        self.link.mav.command_long_send(self.system, self.component, cmd, 0, *values)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.poll()
            if msg and msg.get_type() == "COMMAND_ACK" and msg.command == cmd:
                if msg.result in (mavutil.mavlink.MAV_RESULT_ACCEPTED, mavutil.mavlink.MAV_RESULT_IN_PROGRESS):
                    return
                raise RuntimeError(f"MAVLink command {cmd} rejected (ACK={msg.result})")
        raise TimeoutError(f"No acknowledgement received for command {cmd}")

    def arm_and_takeoff(self, meters):
        self.change_mode("GUIDED")
        print("Arming motors...")
        self.command(mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1)
        self.wait_for(lambda: self.state.armed, 8, "arming")
        print(f"Taking off to {meters:.0f} m")
        self.command(mavutil.mavlink.MAV_CMD_NAV_TAKEOFF, 0, 0, 0, 0, 0, 0, meters)
        self.airborne = True
        self.wait_for(lambda: self.altitude() >= meters - 1, 55, "take-off")
        self.wait_for(lambda: self.altitude() >= meters - 0.5, 15, "initial hover stabilisation")

    def altitude(self):
        return -self.state.z if self.state.z is not None else float("-inf")

    def yaw_turn(self):
        print("Turning 360° on the spot (four 90° steps)")
        for i in range(4):
            self.fresh()
            start = self.state.heading_deg
            # Relative, clockwise yaw; use four steps to avoid 360° == 0° ambiguity.
            self.command(mavutil.mavlink.MAV_CMD_CONDITION_YAW, 90, 25, 1, 1)
            self.wait_for(
                lambda: self.state.heading_deg is not None and
                (self.state.heading_deg - start) % 360 >= 85,
                20,
                f"yaw turn {i+1}/4",
            )
            print(f"  Yaw step {i+1}/4 complete")
            time.sleep(0.8)

    def go(self, north, east, altitude, label, timeout=105):
        # Fixed local NED origin means each target is absolute, not relative to last point.
        x = self.home[0] + north
        y = self.home[1] + east
        print(f"{label}: N={north:.0f} m E={east:.0f} m alt={altitude:.0f} m")
        self.fresh()
        self.link.mav.set_position_target_local_ned_send(
            0, self.system, self.component,
            mavutil.mavlink.MAV_FRAME_LOCAL_NED,
            POSITION_MASK, x, y, -altitude,
            0, 0, 0, 0, 0, 0, 0, 0,
        )
        deadline = time.monotonic() + timeout
        last_print = 0
        while time.monotonic() < deadline:
            self.poll()
            self.fresh()
            if not self.state.armed or self.state.mode != self.guided:
                raise RuntimeError("The autopilot left GUIDED mode or disarmed")
            dist = math.hypot(self.state.x - x, self.state.y - y)
            height_error = abs(self.altitude() - altitude)
            if dist < 2.5 and height_error < 1.5:
                print(f"  Waypoint reached (horizontal error {dist:.1f} m)")
                return
            if time.monotonic() - last_print > 5:
                print(f"  Distance remaining: {dist:.1f} m; altitude: {self.altitude():.1f} m")
                last_print = time.monotonic()
        raise TimeoutError(f"Did not reach waypoint '{label}'")

    def land(self):
        if not self.state.armed:
            return
        print("Landing at the current position in LAND mode…")
        self.change_mode("LAND")
        self.wait_for(lambda: not self.state.armed, 120, "landing and disarming")
        print("Landing complete. DISARMED.")

    def emergency_land(self):
        if not self.state.armed:
            return
        print("WARNING: demonstration aborted; requesting LAND. Check MAVProxy.", file=sys.stderr)
        try:
            self.link.mav.set_mode_send(
                self.system, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, self.land_mode
            )
        except Exception as exc:
            print(f"Could not request LAND: {exc}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="SITL demo: 360° turn, 100 m square, return and land")
    parser.add_argument("--execute", action="store_true", help="Confirm execution in ArduCopter SITL only")
    args = parser.parse_args()
    if not args.execute:
        parser.error("For safety, use --execute only with SITL (never with a real aircraft)")
    if mavutil is None:
        parser.error(
            'MAVLink support could not be loaded. From the Dashboard checkout, run '
            f'python -m pip install -e ".[mavlink]" in this Python environment. ({mavlink_import_error})'
        )
    flight = Flight()
    try:
        flight.connect()
        flight.arm_and_takeoff(15)
        flight.yaw_turn()
        # Four 100 m sides, rising gradually along the first two sides.
        flight.go(25, 0, 17, "Gradual climb 1/4")
        flight.go(50, 0, 19, "Gradual climb 2/4")
        flight.go(75, 0, 21, "Gradual climb 3/4")
        flight.go(100, 0, 23, "Corner 1")
        flight.go(100, 25, 24, "Second side, 1/4")
        flight.go(100, 50, 25, "Second side, 2/4")
        flight.go(100, 75, 25, "Second side, 3/4")
        flight.go(100, 100, 25, "Corner 2")
        flight.go(0, 100, 20, "Corner 3")
        flight.go(0, 0, 15, "Return to base / Corner 4")
        flight.land()
        print("DEMONSTRATION COMPLETE: square flight, yaw turn and landing")
    except (Exception, KeyboardInterrupt) as exc:
        print(f"DEMONSTRATION ABORTED: {exc}", file=sys.stderr)
        flight.emergency_land()
        raise SystemExit(1)
    finally:
        flight.link.close()


if __name__ == "__main__":
    main()

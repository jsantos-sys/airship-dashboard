# Architecture

## Design objective

The dashboard is a read-only engineering companion to Mission Planner. It must never become the authoritative interface for arming, flight-mode changes, mission upload, failsafe configuration or pilot command.

## Data flow

```text
RosBag2 / future live ROS 2 or MAVLink source
                  |
             source adapter
                  |
          canonical TelemetryFrame
                  |
       +----------+-----------+
       |                      |
  engineering analytics   threshold rules
       |                      |
       +----------+-----------+
                  |
           DashboardSession
                  |
       FastAPI REST + WebSocket
                  |
              web browser
```

## Why a canonical schema

The browser consumes one stable schema regardless of whether telemetry comes from RosBag playback or a future live source. This prevents UI code from being coupled to MAVROS message definitions and simplifies later integration with `rclpy`, MAVLink or a companion-computer service.

## Canonical reference frames

`TelemetryFrame.attitude` uses a right-handed **ENU world** (east, north, up) and
**FLU body** (forward, left, up). Its intrinsic ZYX Euler rotation is
`Rz(yaw) @ Ry(pitch) @ Rx(roll)`, mapping body coordinates into world coordinates.
Angles are degrees: roll in [-180, 180], pitch in [-90, 90], yaw in [0, 360).
Body angular velocity is [x, y, z] in degrees/second, not Euler-angle derivatives.
Body acceleration uses FLU axes; this does not imply gravity was removed from IMU
measurements. Vibration fields are magnitudes along the corresponding axes.

`navigation.heading_deg` remains a compass bearing, clockwise from north. ENU yaw
is counterclockwise from east: for a level vehicle, north is heading 0 / yaw 90,
east is heading 90 / yaw 0. Vertical navigation speed and climb are positive up.

The existing RosBag adapter converts the quaternion and body rates published on
`/mavros/imu/data` directly to degrees. MAVROS already publishes ENU/FLU on that
topic, so the RosBag adapter must not apply the conversion again. This was checked
against the [MAVROS IMU plugin](https://github.com/mavlink/mavros/blob/ros2/mavros/src/plugins/imu.cpp)
and its [frame transformations](https://github.com/mavlink/mavros/blob/ros2/mavros/src/lib/ftf_frame_conversions.cpp).
The bag producer must follow the standard MAVROS topic conventions; custom
producers publishing other frames require their own explicit normalisation.

MAVLink `ATTITUDE` supplies FRD body (forward, right, down) in NED world
(north, east, down). If `R` is its body-to-world rotation, the canonical rotation is
`S @ R @ D`, with:

```text
S = [[0, 1,  0],     D = [[1,  0,  0],
     [1, 0,  0],          [0, -1,  0],
     [0, 0, -1]]          [0,  0, -1]]
```

The MAVLink adapter extracts principal Euler angles from that rotation. Away from
the pitch singularity and within the principal input range, this gives
`(roll, -pitch, (90 - yaw) % 360)` in degrees. Body rates transform as `(p, -q, -r)`.
All three input angles must be finite to publish an orientation; incomplete triples
produce three unknown angles, while individual valid body-rate components remain
available. At pitch +/-90 degrees the Euler representation is not unique; compare
the represented rotation rather than individual roll/yaw values.

The Python demo generates its synthetic roll, pitch and body vectors directly in
the canonical axes. Its former `yaw = heading` assignment was inconsistent with
ENU and is corrected to `(90 - heading) % 360`. This is the only numerical change
to that source: navigation, synthetic events, power and the remaining attitude
signals retain their previous values. The RosBag processing is unchanged.

## Offline MAVLink normalisation

`MavlinkAdapter.apply_message()` consumes decoded message objects; `snapshot()`
returns a detached canonical frame. There is no transport, sending, freshness
tracking or session management in this phase.

Latitude and longitude form an indivisible observation. A complete
`GLOBAL_POSITION_INT` pair takes priority over a complete `GPS_RAW_INT` pair with
a suitable fix. An incomplete or invalid pair contributes neither coordinate;
coordinates from different messages are never combined. Route points require
both coordinates and a known MSL altitude. Zero coordinates remain valid.

`VFR_HUD.airspeed` alone does not establish its origin: ArduCopter can substitute
GPS groundspeed when neither sensor airspeed nor an EKF estimate is available.
See [ArduCopter's VFR_HUD implementation](https://github.com/ArduPilot/ardupilot/blob/master/ArduCopter/GCS_MAVLink_Copter.cpp).
The MAVLink adapter therefore defaults `airspeed_mps` to None, including for SITL.
Publishing that field requires both `airspeed_sensor_confirmed=True` (the caller
has independently verified that this vehicle/configuration reports sensor
airspeed in VFR_HUD) and the differential-pressure bit in all three latest
SYS_STATUS sensor masks: present, enabled and healthy. A healthy sensor mask alone
does not prove the VFR_HUD field's origin. Confirmed zero airspeed is valid;
groundspeed is never copied into airspeed. These checks do not assert freshness,
which is reserved for the later live-reception phase. Demo and RosBag airspeed
handling is unchanged.

## Main modules

- `main.py`: FastAPI application, API routes and WebSocket stream.
- `models.py`: canonical telemetry models.
- `rosbag_adapter.py`: RosBag2 message decoding and normalisation.
- `mavlink_adapter.py`: offline normalisation of decoded MAVLink observations.
- `demo_data.py`: deterministic synthetic validation data.
- `metadata.py`: `metadata.yaml` topic inventory parser.
- `thresholds.py`: threshold evaluation and incident windows.
- `session.py`: session assembly, metrics and playback state.
- `export_service.py`: CSV and JSON output.
- `reporting.py`: PDF engineering report.
- `web/`: no-framework HTML/CSS/JavaScript large-screen interface.

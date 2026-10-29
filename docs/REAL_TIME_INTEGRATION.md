# Future real-time integration

## Recommended principle

Keep the dashboard read-only and source-independent. The future live adapter should publish canonical `TelemetryFrame` objects to the same session/WebSocket layer used by RosBag playback.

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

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

## Main modules

- `main.py`: FastAPI application, API routes and WebSocket stream.
- `models.py`: canonical telemetry models.
- `rosbag_adapter.py`: RosBag2 message decoding and normalisation.
- `demo_data.py`: deterministic synthetic validation data.
- `metadata.py`: `metadata.yaml` topic inventory parser.
- `thresholds.py`: threshold evaluation and incident windows.
- `session.py`: session assembly, metrics and playback state.
- `export_service.py`: CSV and JSON output.
- `reporting.py`: PDF engineering report.
- `web/`: no-framework HTML/CSS/JavaScript large-screen interface.

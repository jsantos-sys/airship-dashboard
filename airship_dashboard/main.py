"""FastAPI server for the AIRSHIP telemetry dashboard."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
import uvicorn

from .config import Settings
from .export_service import frames_to_csv, session_to_json
from .models import PlaybackCommand, TelemetryFrame
from .live_runtime import (LiveConnectionManager, LiveRuntime, incident_payload, live_status,
                           retained_interval)
from .live_session import LiveDashboardSession
from .mavlink_receiver import MavlinkUdpReceiver, error_summary
from .reporting import build_pdf_report
from .session import DashboardSession, PlaybackController


logger = logging.getLogger(__name__)


class ConnectionManager(LiveConnectionManager):
    """Reuse bounded, ordered per-client senders for playback.

    Keep playback's async broadcast interface, but only enqueue here. Each
    client retains at most two pending messages and one in-flight send by
    default; old pending updates are dropped and a blocked send times out.
    """

    async def broadcast(self, payload: dict[str, Any]) -> None:
        super().broadcast(payload)


def create_app(settings: Settings | None = None, *, receiver_factory=MavlinkUdpReceiver,
               session_factory=LiveDashboardSession) -> FastAPI:
    """Create a configured dashboard application."""

    settings = replace(settings or Settings.from_env())
    is_live = settings.source == "mavlink"
    session = None if is_live else DashboardSession.load(settings)
    controller = None if is_live else PlaybackController(len(session.frames), settings.playback_speed)
    manager = ConnectionManager()

    async def playback_loop() -> None:
        while True:
            frame = await controller.current_frame(session.frames)
            status = await controller.snapshot(session.frames)
            if frame is not None:
                await manager.broadcast(
                    {
                        "type": "telemetry",
                        "frame": frame.model_dump(mode="json"),
                        "playback": status.model_dump(mode="json"),
                    }
                )
            if status.playing:
                await controller.advance()
                delay = 1.0 / max(settings.sample_hz * status.speed, 0.1)
            else:
                delay = 0.25
            await asyncio.sleep(delay)

    async def supervised_playback() -> None:
        try:
            await playback_loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            app.state.playback_error = f"Playback failed: {error_summary(exc)}"
            logger.exception("%s", app.state.playback_error)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal manager
        if is_live:
            live_manager = LiveConnectionManager()
            runtime = LiveRuntime(settings, live_manager, receiver_factory=receiver_factory,
                                  session_factory=session_factory)
            app.state.runtime = runtime
            app.state.manager = live_manager
            try:
                await runtime.start()
                app.state.session = runtime.session
                yield
            finally:
                await runtime.close()
            return
        # A closed manager is single-use; repeated lifespans need fresh senders.
        manager = ConnectionManager()
        app.state.manager = manager
        app.state.playback_error = None
        task = asyncio.create_task(supervised_playback(), name="airship-playback")
        app.state.playback_task = task
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                await manager.close()

    app = FastAPI(
        title="AIRSHIP Telemetry Dashboard API",
        version="0.1.0",
        description=(
            "Read-only engineering telemetry companion for Mission Planner. "
            "Supports synthetic data, ROS 2 bag playback and passive MAVLink monitoring."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.session = session
    app.state.controller = controller
    app.state.manager = manager
    app.state.runtime = None
    app.state.playback_error = None
    app.state.playback_task = None

    def live_runtime() -> LiveRuntime:
        runtime = app.state.runtime
        if runtime is None or not runtime.running:
            raise HTTPException(status_code=503, detail="Live telemetry service is not running.")
        return runtime

    def require_playback() -> None:
        if is_live:
            raise HTTPException(status_code=409, detail="Playback is unavailable in live mode.")

    def require_export() -> None:
        if is_live:
            raise HTTPException(status_code=409, detail="Exports are not available for live sessions yet.")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        if is_live:
            runtime = live_runtime()
            view = runtime.session.snapshot()
            receiver = runtime.receiver_status()
            error = view.error or receiver["error"]
            status = "error" if error else (
                "degraded" if view.state in {"degraded", "disconnected"} else "ok")
            return {
                "status": status, "source": settings.source, "frames": view.counters.frames_retained,
                "clients": len(runtime.manager.connections),
                "service": {"running": runtime.running,
                            "publishing": runtime.publisher is not None and not runtime.publisher.done()},
                "receiver": receiver, "mavlink": live_status(view),
                "websocket": {"dropped_updates": runtime.manager.dropped_updates,
                              "send_timeouts": runtime.manager.send_timeouts},
            }
        result = {
            "status": "error" if app.state.playback_error is not None else "ok",
            "source": settings.source,
            "frames": len(session.frames),
            "clients": len(manager.connections),
        }
        if app.state.playback_error is not None:
            result["error"] = app.state.playback_error
        return result

    @app.get("/api/config")
    async def configuration() -> dict[str, Any]:
        if is_live:
            runtime = live_runtime()
            view = runtime.session.snapshot()
            return {
                "source": settings.source, "sample_hz": settings.mavlink_publish_hz,
                "battery_capacity_wh": settings.battery_capacity_wh, "ros_store": settings.ros_store,
                "rules": runtime.rules, "warnings": [item.message for item in view.warnings],
                "mavlink": {"udp_address": settings.mavlink_udp_address,
                    "udp_port": settings.mavlink_udp_port, "system_id": settings.mavlink_system_id,
                    "component_id": settings.mavlink_component_id, "battery_id": settings.mavlink_battery_id},
                "capabilities": {"live": True, "playback": False, "websocket": True,
                    "rosbag_playback": False, "csv_export": False, "json_export": False,
                    "pdf_report": False, "custom_layout": True, "read_only": True},
            }
        return {
            "source": settings.source,
            "sample_hz": settings.sample_hz,
            "battery_capacity_wh": settings.battery_capacity_wh,
            "ros_store": settings.ros_store,
            "rules": session.rules,
            "warnings": session.warnings,
            "capabilities": {
                "live": False,
                "playback": True,
                "websocket": True,
                "rosbag_playback": True,
                "csv_export": True,
                "json_export": True,
                "pdf_report": True,
                "custom_layout": True,
                "read_only": True,
            },
        }

    @app.get("/api/session")
    async def session_summary() -> dict[str, Any]:
        if is_live:
            runtime = live_runtime()
            capture = runtime.capture()
            interval = retained_interval(capture)
            view = capture.view
            return {
                "session_id": view.session_id, "source": "mavlink", "label": "MAVLink live telemetry",
                "duration_s": view.frame.elapsed_s if view.frame is not None else 0.0,
                "sample_count": interval["frame_count"], "nominal_rate_hz": settings.mavlink_publish_hz,
                "started_utc": interval["start_utc"], "ended_utc": interval["end_utc"],
                "retained": interval, "state": view.state, "error": view.error,
                "metrics": asdict(view.metrics), "counters": asdict(view.counters),
                "incident_counters": asdict(view.incident_counters),
                "incident_counts": view.incident_counters.active_by_severity,
                "metadata": {"available": False, "topics": []},
            }
        return session.summary.model_dump(mode="json")

    @app.get("/api/schema")
    async def telemetry_schema() -> dict[str, Any]:
        return TelemetryFrame.model_json_schema()

    @app.get("/api/latest")
    async def latest() -> dict[str, Any]:
        if is_live:
            frame = live_runtime().session.latest_frame()
        else:
            frame = await controller.current_frame(session.frames)
        if frame is None:
            raise HTTPException(status_code=404, detail="No telemetry frame is available.")
        return frame.model_dump(mode="json")

    @app.get("/api/history")
    async def history(limit: int = Query(default=240, ge=1, le=5000)) -> list[dict[str, Any]]:
        frames = (live_runtime().session.history()[-limit:] if is_live else
                  await controller.history_slice(session.frames, limit=limit))
        return [frame.model_dump(mode="json") for frame in frames]

    @app.get("/api/route")
    async def route(limit: int = Query(default=2000, ge=10, le=10000)) -> list[dict[str, Any]]:
        if is_live:
            return [{**sample.point.model_dump(mode="json"), "segment": sample.segment}
                    for sample in live_runtime().session.trajectory()[-limit:]]
        points = [frame.route_point for frame in session.frames if frame.route_point is not None]
        if len(points) > limit:
            stride = max(1, len(points) // limit)
            points = points[::stride][:limit]
        return [point.model_dump(mode="json") for point in points]

    @app.get("/api/incidents")
    async def incidents() -> list[dict[str, Any]]:
        if is_live:
            return [incident_payload(record) for record in live_runtime().session.incidents()]
        return [incident.model_dump(mode="json") for incident in session.incidents]

    @app.post("/api/incidents/{incident_id}/acknowledge")
    async def acknowledge_incident(incident_id: str) -> dict[str, Any]:
        if is_live:
            try:
                return incident_payload(live_runtime().session.acknowledge_incident(incident_id))
            except KeyError:
                raise HTTPException(status_code=404, detail="Incident not found.") from None
        for incident in session.incidents:
            if incident.id == incident_id:
                incident.acknowledged = True
                return incident.model_dump(mode="json")
        raise HTTPException(status_code=404, detail="Incident not found.")

    @app.get("/api/topics")
    async def topic_inventory(active_only: bool = True) -> list[dict[str, Any]]:
        if is_live:
            live_runtime()
            return []
        topics = session.summary.metadata.topics
        if active_only:
            topics = [topic for topic in topics if topic.active]
        return [topic.model_dump(mode="json") for topic in topics]

    @app.get("/api/playback")
    async def playback_status() -> dict[str, Any]:
        require_playback()
        return (await controller.snapshot(session.frames)).model_dump(mode="json")

    @app.post("/api/playback")
    async def playback_command(command: PlaybackCommand) -> dict[str, Any]:
        require_playback()
        await controller.command(command.action, command.value)
        return (await controller.snapshot(session.frames)).model_dump(mode="json")

    @app.get("/api/export/csv")
    async def export_csv() -> Response:
        require_export()
        content = frames_to_csv(session.frames)
        filename = f"{session.summary.session_id}_telemetry.csv"
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/export/json")
    async def export_json() -> Response:
        require_export()
        content = session_to_json(session.frames, session.incidents, session.summary)
        filename = f"{session.summary.session_id}_telemetry.json"
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/report/pdf")
    async def report_pdf() -> FileResponse:
        require_export()
        output_path = settings.web_dir.parent / "output" / f"{session.summary.session_id}_report.pdf"
        logo_path = settings.web_dir / "assets" / "airship-logo-cropped.png"
        if not logo_path.exists():
            logo_path = settings.web_dir / "assets" / "airship-logo.jpg"
        try:
            build_pdf_report(session.frames, session.incidents, session.summary, output_path, logo_path)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Unable to generate PDF report: {exc}") from exc
        return FileResponse(
            str(output_path),
            media_type="application/pdf",
            filename=output_path.name,
        )

    @app.websocket("/ws/telemetry")
    async def telemetry_socket(websocket: WebSocket) -> None:
        if is_live:
            runtime = app.state.runtime
            if runtime is None or not runtime.running:
                await websocket.close(code=1013)
                return
            live_manager = runtime.manager
            try:
                await live_manager.connect(websocket)
                live_manager.offer(websocket, runtime.envelope(runtime.session.snapshot()))
                while True:
                    message = await websocket.receive_json()
                    if isinstance(message, dict) and message.get("type") == "ping":
                        live_manager.offer(websocket, {"type": "pong"})
            except WebSocketDisconnect:
                pass
            except Exception:
                pass
            finally:
                await live_manager.disconnect(websocket)
            return
        try:
            await manager.connect(websocket)
            frame = await controller.current_frame(session.frames)
            status = await controller.snapshot(session.frames)
            if frame is not None:
                manager.offer(websocket,
                    {
                        "type": "telemetry",
                        "frame": frame.model_dump(mode="json"),
                        "playback": status.model_dump(mode="json"),
                    }
                )
            while True:
                # The browser normally sends no data. Receiving keeps disconnect detection
                # immediate and leaves room for future per-client control messages.
                message = await websocket.receive_json()
                if message.get("type") == "ping":
                    manager.offer(websocket, {"type": "pong"})
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            await manager.disconnect(websocket)

    assets_dir = settings.web_dir / "assets"
    app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(str(settings.web_dir / "index.html"))

    @app.get("/styles.css")
    async def styles() -> FileResponse:
        return FileResponse(str(settings.web_dir / "styles.css"), media_type="text/css")

    @app.get("/app.js")
    async def javascript() -> FileResponse:
        return FileResponse(str(settings.web_dir / "app.js"), media_type="application/javascript")

    @app.get("/{path:path}", response_model=None)
    async def spa_fallback(path: str) -> Response:
        if path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "API endpoint not found."})
        candidate = settings.web_dir / path
        if candidate.exists() and candidate.is_file():
            return FileResponse(str(candidate))
        return FileResponse(str(settings.web_dir / "index.html"))

    return app


# Uvicorn imports this module and expects an application object. When the module is
# executed as a CLI, avoid loading the default demo session before argument parsing.
app = create_app() if __name__ != "__main__" else None


def _parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the AIRSHIP telemetry dashboard.")
    parser.add_argument("--source", choices=["demo", "rosbag", "mavlink"])
    parser.add_argument("--bag-dir", type=Path, help="Directory containing metadata.yaml and the .db3 file.")
    parser.add_argument("--metadata", type=Path, help="Optional metadata.yaml path for demo inventory.")
    parser.add_argument("--thresholds", type=Path,
                        help="Threshold YAML file (default: config/thresholds.yaml).")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--sample-hz", type=float)
    parser.add_argument("--playback-speed", type=float)
    parser.add_argument("--battery-capacity-wh", type=float)
    parser.add_argument(
        "--ros-store",
        help="Rosbags type store, for example latest, ros2_humble, ros2_iron or ros2_jazzy.",
    )
    return parser.parse_args()


def run() -> None:
    args = _parse_arguments()
    settings = Settings.from_env()
    if args.bag_dir:
        settings.bag_dir = args.bag_dir.resolve()
    if args.metadata:
        settings.metadata_path = args.metadata.resolve()
    if args.thresholds is not None:
        settings.thresholds_path = args.thresholds.expanduser().resolve()
    for name in ("source", "host", "port", "sample_hz", "playback_speed", "battery_capacity_wh", "ros_store"):
        if getattr(args, name) is not None:
            setattr(settings, name, getattr(args, name))
    settings.validate()
    # uvloop's raw UDP sock_recvfrom() is not implemented. Preserve automatic
    # loop selection for playback, but select the supported loop for MAVLink.
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="info",
                loop="asyncio" if settings.source == "mavlink" else "auto")


if __name__ == "__main__":
    run()

"""FastAPI server for the AIRSHIP telemetry dashboard."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
import uvicorn

from .config import Settings
from .export_service import frames_to_csv, session_to_json
from .models import PlaybackCommand, TelemetryFrame
from .reporting import build_pdf_report
from .session import DashboardSession, PlaybackController


class ConnectionManager:
    """Maintain connected dashboard clients and broadcast telemetry updates."""

    def __init__(self) -> None:
        self.connections: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self.connections.add(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self.connections.discard(websocket)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        async with self._lock:
            targets = list(self.connections)
        stale: list[WebSocket] = []
        for websocket in targets:
            try:
                await websocket.send_json(payload)
            except Exception:  # noqa: BLE001 - failed clients are removed below.
                stale.append(websocket)
        if stale:
            async with self._lock:
                for websocket in stale:
                    self.connections.discard(websocket)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create a configured dashboard application."""

    settings = settings or Settings.from_env()
    session = DashboardSession.load(settings)
    controller = PlaybackController(len(session.frames), settings.playback_speed)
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

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        task = asyncio.create_task(playback_loop(), name="airship-playback")
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app = FastAPI(
        title="AIRSHIP Telemetry Dashboard API",
        version="0.1.0",
        description=(
            "Read-only engineering telemetry companion for Mission Planner. "
            "Supports synthetic validation data and ROS 2 bag playback."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.session = session
    app.state.controller = controller
    app.state.manager = manager

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "source": settings.source,
            "frames": len(session.frames),
            "clients": len(manager.connections),
        }

    @app.get("/api/config")
    async def configuration() -> dict[str, Any]:
        return {
            "source": settings.source,
            "sample_hz": settings.sample_hz,
            "battery_capacity_wh": settings.battery_capacity_wh,
            "ros_store": settings.ros_store,
            "rules": session.rules,
            "warnings": session.warnings,
            "capabilities": {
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
        return session.summary.model_dump(mode="json")

    @app.get("/api/schema")
    async def telemetry_schema() -> dict[str, Any]:
        return TelemetryFrame.model_json_schema()

    @app.get("/api/latest")
    async def latest() -> dict[str, Any]:
        frame = await controller.current_frame(session.frames)
        if frame is None:
            raise HTTPException(status_code=404, detail="No telemetry frame is available.")
        return frame.model_dump(mode="json")

    @app.get("/api/history")
    async def history(limit: int = Query(default=240, ge=1, le=5000)) -> list[dict[str, Any]]:
        frames = await controller.history_slice(session.frames, limit=limit)
        return [frame.model_dump(mode="json") for frame in frames]

    @app.get("/api/route")
    async def route(limit: int = Query(default=2000, ge=10, le=10000)) -> list[dict[str, Any]]:
        points = [frame.route_point for frame in session.frames if frame.route_point is not None]
        if len(points) > limit:
            stride = max(1, len(points) // limit)
            points = points[::stride][:limit]
        return [point.model_dump(mode="json") for point in points]

    @app.get("/api/incidents")
    async def incidents() -> list[dict[str, Any]]:
        return [incident.model_dump(mode="json") for incident in session.incidents]

    @app.post("/api/incidents/{incident_id}/acknowledge")
    async def acknowledge_incident(incident_id: str) -> dict[str, Any]:
        for incident in session.incidents:
            if incident.id == incident_id:
                incident.acknowledged = True
                return incident.model_dump(mode="json")
        raise HTTPException(status_code=404, detail="Incident not found.")

    @app.get("/api/topics")
    async def topic_inventory(active_only: bool = True) -> list[dict[str, Any]]:
        topics = session.summary.metadata.topics
        if active_only:
            topics = [topic for topic in topics if topic.active]
        return [topic.model_dump(mode="json") for topic in topics]

    @app.get("/api/playback")
    async def playback_status() -> dict[str, Any]:
        return (await controller.snapshot(session.frames)).model_dump(mode="json")

    @app.post("/api/playback")
    async def playback_command(command: PlaybackCommand) -> dict[str, Any]:
        await controller.command(command.action, command.value)
        return (await controller.snapshot(session.frames)).model_dump(mode="json")

    @app.get("/api/export/csv")
    async def export_csv() -> Response:
        content = frames_to_csv(session.frames)
        filename = f"{session.summary.session_id}_telemetry.csv"
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/export/json")
    async def export_json() -> Response:
        content = session_to_json(session.frames, session.incidents, session.summary)
        filename = f"{session.summary.session_id}_telemetry.json"
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/report/pdf")
    async def report_pdf() -> FileResponse:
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
        await manager.connect(websocket)
        try:
            frame = await controller.current_frame(session.frames)
            status = await controller.snapshot(session.frames)
            if frame is not None:
                await websocket.send_json(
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
                    await websocket.send_json({"type": "pong"})
        except WebSocketDisconnect:
            await manager.disconnect(websocket)
        except Exception:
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
    parser.add_argument("--source", choices=["demo", "rosbag"], default="demo")
    parser.add_argument("--bag-dir", type=Path, help="Directory containing metadata.yaml and the .db3 file.")
    parser.add_argument("--metadata", type=Path, help="Optional metadata.yaml path for demo inventory.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--sample-hz", type=float, default=4.0)
    parser.add_argument("--playback-speed", type=float, default=1.0)
    parser.add_argument("--battery-capacity-wh", type=float, default=480.0)
    parser.add_argument(
        "--ros-store",
        default="latest",
        help="Rosbags type store, for example latest, ros2_humble, ros2_iron or ros2_jazzy.",
    )
    return parser.parse_args()


def run() -> None:
    args = _parse_arguments()
    settings = Settings.from_env()
    settings.source = args.source
    settings.bag_dir = args.bag_dir.resolve() if args.bag_dir else None
    if args.metadata:
        settings.metadata_path = args.metadata.resolve()
    settings.host = args.host
    settings.port = args.port
    settings.sample_hz = args.sample_hz
    settings.playback_speed = args.playback_speed
    settings.battery_capacity_wh = args.battery_capacity_wh
    settings.ros_store = args.ros_store
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    run()

"""FastAPI server for the Roast me / Toast me demo."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from roastmate.assets import detector_urls
from roastmate.camera import CameraRelay

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
TARGET_STALE_SECONDS = 1.0


class Box(BaseModel):
    x: float
    y: float
    w: float
    h: float


class Target(BaseModel):
    """The person the browser is locked on, in normalised image coordinates."""

    id: int
    box: Box
    lost: bool = False
    pinned: bool = False


class ActionRequest(BaseModel):
    mode: Literal["roast", "toast"]
    target: Target | None = None
    people: int = Field(default=0, ge=0)


@dataclass
class DemoState:
    relay: CameraRelay | None = None
    target: Target | None = None
    target_at: float = 0.0
    people: int = 0
    actions: list[dict[str, Any]] = field(default_factory=list)

    def current_target(self) -> Target | None:
        if self.target is None or time.monotonic() - self.target_at > TARGET_STALE_SECONDS:
            return None
        return self.target


def look_direction(box: Box) -> dict[str, float]:
    """Where the person's face roughly is, as offsets from the image centre in [-1, 1].

    x: negative = left of centre. y: negative = above centre. The face is taken
    to be in the top fifth of the body box. This is the value the next step
    (turning Reachy's head to the target) will consume.
    """

    return {
        "x": round((box.x + box.w / 2 - 0.5) * 2, 4),
        "y": round((box.y + box.h * 0.2 - 0.5) * 2, 4),
    }


def create_app(relay: CameraRelay | None = None) -> FastAPI:
    app = FastAPI(title="Roastmate", docs_url=None, redoc_url=None)
    state = DemoState(relay=relay)
    app.state.demo = state

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/config")
    async def config() -> dict[str, Any]:
        return {
            "detector": detector_urls(),
            "serverCamera": (
                None
                if state.relay is None
                else {"label": state.relay.label, "url": "/stream.mjpg", "error": state.relay.error}
            ),
        }

    @app.get("/stream.mjpg")
    async def stream() -> StreamingResponse:
        if state.relay is None:
            raise HTTPException(status_code=404, detail="No server camera configured")
        camera = state.relay

        async def frames():
            sequence = 0
            while True:
                sequence, jpeg = await asyncio.to_thread(camera.wait_for_frame, sequence)
                if jpeg is None:
                    continue
                yield (
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(jpeg)).encode()
                    + b"\r\n\r\n"
                    + jpeg
                    + b"\r\n"
                )

        return StreamingResponse(
            frames(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/target")
    async def target() -> dict[str, Any]:
        current = state.current_target()
        return {
            "people": state.people if current else 0,
            "target": None
            if current is None
            else {**current.model_dump(), "look": look_direction(current.box)},
        }

    @app.websocket("/ws/tracking")
    async def tracking(socket: WebSocket) -> None:
        """The browser pushes its tracking state here about 15 times a second."""

        await socket.accept()
        try:
            while True:
                message = await socket.receive_json()
                state.people = int(message.get("people", 0))
                raw = message.get("target")
                state.target = None if raw is None else Target.model_validate(raw)
                state.target_at = time.monotonic()
        except (WebSocketDisconnect, ValueError):
            pass
        finally:
            state.target = None

    @app.post("/api/action")
    async def action(request: ActionRequest) -> dict[str, Any]:
        """Roast me / Toast me button. Stub: records the request and echoes the target."""

        chosen = request.target or state.current_target()
        if chosen is None:
            return {"ok": False, "mode": request.mode, "message": "Nobody in view to " + request.mode}
        record = {
            "mode": request.mode,
            "target": chosen.model_dump(),
            "look": look_direction(chosen.box),
            "people": request.people,
            "at": time.time(),
        }
        state.actions.append(record)
        del state.actions[:-50]
        logger.info("%s requested for person #%s, look offset %s", request.mode, chosen.id, record["look"])
        # TODO(next step): turn Reachy's head to record["look"], grab a frame of the
        # target and start the roast / toast conversation.
        return {
            "ok": True,
            "mode": request.mode,
            "stub": True,
            "target": record["target"],
            "look": record["look"],
            "message": f"{request.mode.capitalize()} locked on person #{chosen.id}",
        }

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app

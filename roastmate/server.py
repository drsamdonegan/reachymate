"""FastAPI server for the Roast me / Toast me demo."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from roastmate.assets import detector_urls
from roastmate.brain import BrainClient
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
    image: str | None = None  # base64 JPEG crop of the target


class FrameRequest(BaseModel):
    image: str
    label: str | None = None


class ListeningRequest(BaseModel):
    mode: Literal["name", "push", "off"]
    talking: bool | None = None


BRAIN_ERRORS = {
    0: "Reachy is offline. Check the voice app is running.",
    409: "Reachy is busy. One at a time!",
    429: "Give Reachy a second to recover.",
    503: "Reachy's voice is still connecting.",
}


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


def people_for_gaze(tracks: list[dict[str, Any]]) -> list[dict[str, float]]:
    """Visible people as look offsets plus a size weight, for idle glances."""
    people = []
    for track in tracks:
        if track.get("lost"):
            continue
        box = Box.model_validate(track["box"])
        people.append({**look_direction(box), "size": round((box.w * box.h) ** 0.5, 4)})
    return people


def create_app(relay: CameraRelay | None = None, brain_url: str | None = None) -> FastAPI:
    brain = BrainClient(brain_url) if brain_url else None

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        if brain is not None:
            brain.start()
        try:
            yield
        finally:
            if brain is not None:
                await brain.close()

    app = FastAPI(title="Roastmate", docs_url=None, redoc_url=None, lifespan=lifespan)
    state = DemoState(relay=relay)
    app.state.demo = state
    app.state.brain = brain

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/config")
    async def config() -> dict[str, Any]:
        return {
            "brain": None if brain is None else {"url": brain.base_url, "online": brain.online},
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
                if brain is not None:
                    target = None
                    if state.target is not None and not state.target.lost:
                        target = look_direction(state.target.box)
                    brain.gaze(people_for_gaze(message.get("tracks") or []), target)
        except (WebSocketDisconnect, ValueError):
            pass
        finally:
            state.target = None

    @app.post("/api/action")
    async def action(request: ActionRequest) -> Any:
        """Roast me / Toast me button: hand the target and their photo to the brain."""

        chosen = request.target or state.current_target()
        if chosen is None:
            return {"ok": False, "mode": request.mode, "message": "Nobody in view to " + request.mode}
        if brain is not None:
            if not request.image:
                return JSONResponse({"ok": False, "message": "No photo of the target"}, status_code=422)
            look = look_direction(chosen.box)
            status, body = await brain.perform(request.mode, request.image, look)
            if status == 202:
                logger.info("%s #%s sent to brain (performance %s)", request.mode, chosen.id, body.get("id"))
                return {
                    "ok": True,
                    "mode": request.mode,
                    "id": body.get("id"),
                    "target": chosen.model_dump(),
                    "look": look,
                }
            message = BRAIN_ERRORS.get(status) or body.get("error") or f"Reachy said {status}"
            return JSONResponse({"ok": False, "mode": request.mode, "message": message}, status_code=200)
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

    @app.post("/api/frame")
    async def frame(request: FrameRequest) -> Any:
        """A camera frame for the brain's own camera tool ("Reachy, what do you see?")."""
        if brain is not None:
            await brain.frame(request.image, request.label)
        return Response(status_code=204)

    @app.post("/api/listening")
    async def listening(request: ListeningRequest) -> Any:
        if brain is None:
            return {"ok": False, "message": "No brain connected"}
        status, body = await brain.listening(request.mode, request.talking)
        return {"ok": status == 200, **body}

    @app.post("/api/cancel")
    async def cancel() -> Any:
        if brain is None:
            return {"ok": True}
        status, body = await brain.cancel()
        return {"ok": status == 200, **body}

    @app.websocket("/ws/state")
    async def brain_state(socket: WebSocket) -> None:
        """Brain state and caption events, relayed to the page."""
        await socket.accept()
        if brain is None:
            await socket.send_json({"type": "state", "state": "standalone"})
            with contextlib.suppress(WebSocketDisconnect):
                while True:
                    await socket.receive_text()
            return
        queue = brain.subscribe()
        try:
            while True:
                await socket.send_json(await queue.get())
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            brain.unsubscribe(queue)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app

"""A stand-in for the conversation app in --demo mode, for testing without a robot.

It serves the same /demo/* and /camera/browser-frame endpoints using the real
DemoController with a scripted performer instead of OpenAI and the robot.

    PYTHONPATH=src python -m roastmate.tests.fake_brain --port 7860
"""


import argparse
import asyncio
import base64
import logging
from typing import Any, Dict, List, Optional

import uvicorn
from fastapi import FastAPI, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from reachy_mini_conversation_app.demo import DemoController

LINES = {
    "roast": "That lanyard is doing more networking than you are. Bold of you to wear a hoodie to a keynote. "
    "Honestly though, you pull it off.",
    "toast": "That jacket says you plan ahead and still leave room for fun. "
    "People like working with you, and I can see why.",
}


class ScriptedPerformer:
    connection = object()

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def perform(self, *, mode, image_b64, angle, avoid, on_caption) -> str:
        self.calls.append({"mode": mode, "angle": angle, "image_bytes": len(base64.b64decode(image_b64))})
        text = LINES[mode]
        for word in text.split(" "):
            on_caption(word + " ")
            await asyncio.sleep(0.08)
        return text

    async def cancel_performance(self) -> None:
        return None


def create_app() -> FastAPI:
    controller = DemoController()
    controller.LOCK_SETTLE_S = 0.6
    controller.COOLDOWN_S = 1.0
    controller.MIN_INTERVAL_S = 0.5
    performer = ScriptedPerformer()
    app = FastAPI()
    app.state.controller = controller
    app.state.performer = performer
    app.state.frames = 0
    app.state.gazes = 0

    @app.on_event("startup")
    async def _startup() -> None:
        controller.attach(performer=performer, loop=asyncio.get_running_loop())

        async def ticker() -> None:
            while True:
                controller.tick()
                await asyncio.sleep(0.1)

        asyncio.create_task(ticker())

    class PerformPayload(BaseModel):
        mode: str
        image_b64: str
        look: Optional[Dict[str, float]] = None

    class GazePayload(BaseModel):
        people: List[Dict[str, float]] = []
        target: Optional[Dict[str, float]] = None

    class ListeningPayload(BaseModel):
        mode: str = "name"
        talking: Optional[bool] = None

    class FramePayload(BaseModel):
        image_b64: str
        source_id: Optional[str] = None
        source_label: Optional[str] = None

    @app.post("/demo/perform")
    def perform(payload: PerformPayload) -> JSONResponse:
        result = controller.request_perform(payload.mode, payload.image_b64, payload.look)
        return JSONResponse(
            {"ok": result.ok, "id": result.id, "error": result.error}, status_code=result.status
        )

    @app.post("/demo/gaze")
    def gaze(payload: GazePayload) -> Response:
        app.state.gazes += 1
        controller.update_gaze(payload.people, payload.target)
        return Response(status_code=204)

    @app.post("/demo/listening")
    def listening(payload: ListeningPayload) -> JSONResponse:
        controller.set_listening(payload.mode, payload.talking)  # type: ignore[arg-type]
        return JSONResponse({"ok": True, **controller.snapshot()})

    @app.post("/demo/cancel")
    def cancel() -> JSONResponse:
        controller.cancel()
        return JSONResponse({"ok": True, **controller.snapshot()})

    @app.post("/camera/browser-frame")
    def frame(payload: FramePayload) -> JSONResponse:
        app.state.frames += 1
        return JSONResponse({"ok": True, "accepted": True})

    @app.get("/debug")
    def debug() -> JSONResponse:
        return JSONResponse(
            {
                "frames": app.state.frames,
                "gazes": app.state.gazes,
                "calls": performer.calls,
                "aim_deg": [round(v * 57.2958, 1) for v in (controller.aimer.yaw, controller.aimer.pitch)],
                **controller.snapshot(),
            }
        )

    @app.websocket("/demo/events")
    async def events(socket: WebSocket) -> None:
        await socket.accept()
        queue = controller.subscribe(asyncio.get_running_loop())
        try:
            await socket.send_json({"type": "hello", **controller.snapshot()})
            while True:
                await socket.send_json(await queue.get())
        except WebSocketDisconnect:
            pass
        finally:
            controller.unsubscribe(queue)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=7860)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(), host="127.0.0.1", port=args.port, log_level="warning")

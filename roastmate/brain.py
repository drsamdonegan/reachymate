"""Client for the conversation app running in show mode (``--demo``).

The conversation app ("brain") owns the microphone, the speaker, the realtime
voice session and every motor command. Roastmate tells it who to look at,
forwards the button presses with a photo of the target, feeds it camera frames
for its own camera tool, and relays its state events back to the page.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

OFFLINE = {
    "type": "state",
    "state": "offline",
    "mode": None,
    "caption": "",
    "listening": "name",
    "connected": False,
}


class BrainClient:
    def __init__(self, base_url: str, *, timeout: float = 3.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(base_url=self.base_url, timeout=timeout)
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._last: dict[str, Any] = dict(OFFLINE)
        self._events_task: asyncio.Task[None] | None = None
        self._gaze_task: asyncio.Task[None] | None = None
        self._gaze_pending: dict[str, Any] | None = None
        self._gaze_sent_at = 0.0
        self._frame_busy = False
        self.online = False

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._events_task is None:
            self._events_task = asyncio.create_task(self._follow_events(), name="brain-events")

    async def close(self) -> None:
        for task in (self._events_task, self._gaze_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        await self._http.aclose()

    # ------------------------------------------------------------------ commands
    async def perform(
        self, mode: str, image_b64: str, look: dict[str, float] | None
    ) -> tuple[int, dict[str, Any]]:
        return await self._post(
            "/demo/perform", {"mode": mode, "image_b64": image_b64, "look": look}, timeout=8.0
        )

    async def listening(self, mode: str, talking: bool | None = None) -> tuple[int, dict[str, Any]]:
        return await self._post("/demo/listening", {"mode": mode, "talking": talking})

    async def cancel(self) -> tuple[int, dict[str, Any]]:
        return await self._post("/demo/cancel", {})

    async def frame(self, image_b64: str, label: str | None) -> None:
        """Forward a camera frame; drops frames while the previous one is in flight."""
        if self._frame_busy or not self.online:
            return
        self._frame_busy = True
        try:
            await self._post(
                "/camera/browser-frame",
                {
                    "image_b64": image_b64,
                    "source_id": "roastmate",
                    "source_label": label or "Reachy Mini Camera",
                },
            )
        finally:
            self._frame_busy = False

    def gaze(
        self, people: list[dict[str, float]], target: dict[str, float] | None, max_hz: float = 10.0
    ) -> None:
        """Queue the latest gaze; at most ``max_hz`` posts per second, newest wins."""
        self._gaze_pending = {"people": people, "target": target}
        if self._gaze_task is None or self._gaze_task.done():
            self._gaze_task = asyncio.create_task(self._flush_gaze(1.0 / max_hz))

    async def _flush_gaze(self, interval: float) -> None:
        while self._gaze_pending is not None:
            wait = self._gaze_sent_at + interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            payload, self._gaze_pending = self._gaze_pending, None
            self._gaze_sent_at = time.monotonic()
            if self.online and payload is not None:
                await self._post("/demo/gaze", payload, quiet=True)

    async def _post(
        self, path: str, body: dict[str, Any], *, timeout: float | None = None, quiet: bool = False
    ) -> tuple[int, dict[str, Any]]:
        try:
            response = await self._http.post(path, json=body, timeout=timeout or self._http.timeout)
        except httpx.HTTPError as exc:
            if not quiet:
                logger.warning("Brain %s failed: %s", path, exc)
            return 0, {"ok": False, "error": "offline"}
        if response.status_code == 204 or not response.content:
            return response.status_code, {}
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, {"ok": False, "error": response.text[:200]}

    # ------------------------------------------------------------------ events
    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        queue.put_nowait(dict(self._last))
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    @property
    def last(self) -> dict[str, Any]:
        return dict(self._last)

    def _publish(self, event: dict[str, Any]) -> None:
        if event.get("type") != "caption" or "state" in event:
            self._last = {k: v for k, v in event.items() if k not in ("delta", "seq")}
        for queue in list(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(event)

    async def _follow_events(self) -> None:
        import websockets

        url = "ws" + self.base_url[len("http") :] + "/demo/events"
        delay = 1.0
        while True:
            try:
                async with websockets.connect(url, open_timeout=3, ping_interval=10) as socket:
                    self.online = True
                    delay = 1.0
                    logger.info("Connected to brain at %s", self.base_url)
                    async for raw in socket:
                        try:
                            event = json.loads(raw)
                        except ValueError:
                            continue
                        if event.get("type") == "ping" and event == self._last:
                            continue
                        self._publish(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self.online:
                    logger.warning("Lost brain connection: %s", exc)
            self.online = False
            self._publish(dict(OFFLINE))
            await asyncio.sleep(delay)
            delay = min(5.0, delay * 1.5)

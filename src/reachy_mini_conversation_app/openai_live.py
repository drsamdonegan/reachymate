"""GPT-Live voice for Reachy (OpenAI Live API, ``wss://api.openai.com/v1/live/sessions``).

Drop-in alternative to :class:`OpenaiRealtimeHandler` with the same surface used by
``console.LocalStream`` and the roast/toast show (``receive``, ``emit``, ``start_up``,
``shutdown``, ``perform``, ``cancel_performance``).

How GPT-Live differs from the Realtime API, and what this handler does about it:

* It is full duplex and decides on its own when to speak. There is no
  ``create_response: false``. In show mode the handler therefore owns playback:
  model audio is only played while Reachy is performing, or for a short window
  after someone said "Reachy". Everything else is dropped before the speaker.
* It cannot see images. Roasts and toasts are written from the photo by a
  Responses model (``LIVE_BACKEND_MODEL``), then handed to GPT-Live with
  ``session.instructions.append`` ("say exactly and in full"), which is the
  documented way to get close-to-verbatim delivery.
* Tools run through delegation: GPT-Live hands tasks to a Responses backend
  that calls the robot's function tools; results go back with
  ``response.item.create`` + ``response.create``.
* Input audio should keep flowing, so silence is sent while the mic is closed.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import time
from typing import Any, Final, Literal, Optional, Tuple

import numpy as np
from fastrtc import AdditionalOutputs, AsyncStreamHandler, audio_to_int16, wait_for_item
from numpy.typing import NDArray
from openai import AsyncOpenAI
from scipy.signal import resample

from reachy_mini_conversation_app.config import config
from reachy_mini_conversation_app.prompts import (
    PROMPTS_LIBRARY_DIRECTORY,
    get_session_instructions,
    get_session_voice,
)
from reachy_mini_conversation_app.tools.core_tools import (
    ToolDependencies,
    dispatch_tool_call,
    get_tool_specs,
)

logger = logging.getLogger(__name__)

SAMPLE_RATE: Final[Literal[24000]] = 24000
LIVE_MODEL = os.getenv("LIVE_MODEL", "gpt-live-1.1")
LIVE_BACKEND_MODEL = os.getenv("LIVE_BACKEND_MODEL", "gpt-5.6-luna")
LIVE_LINE_MODEL = os.getenv("LIVE_LINE_MODEL", "") or LIVE_BACKEND_MODEL
LIVE_VOICES = {
    "alloy", "ash", "ballad", "beacon", "bossa", "cedar", "cinder", "coral", "delta", "echo", "gleam",
    "marin", "meridian", "quartz", "ripple", "sage", "shida", "shimmer", "stone", "tempo", "verse",
    "vesper", "willow",
}  # fmt: skip

# Tools that only make sense for the Realtime API (image results) are left out.
LIVE_TOOL_EXCLUDES = ["camera"]

ADDRESSED_WINDOW_S = 12.0  # after "Reachy…", how long Reachy may answer out loud
SPEECH_END_GAP_S = 1.1  # silence after speech that ends a performance
SPEECH_START_TIMEOUT_S = 9.0  # cue sent but nothing spoken: give up
KEEPALIVE_CHUNK_S = 0.1
TRANSCRIPT_WINDOW_S = 6.0

PERFORMANCE_CUE = (
    "Performance cue from the show. Say the following {kind} to the person in front of you right now, "
    "exactly and in full, with warm comic timing. Do not add a greeting, a preface or a follow-up "
    "question, and do not explain it. When you finish, stop talking.\n\n{line}"
)


def live_voice() -> str:
    """Return the profile voice when GPT-Live has it, else ``marin``."""
    voice = os.getenv("LIVE_VOICE") or get_session_voice() or "marin"
    return voice if voice in LIVE_VOICES else "marin"


def live_tools() -> list[dict[str, Any]]:
    """Return the robot's function tools in GPT-Live delegation format."""
    tools = []
    for spec in get_tool_specs(LIVE_TOOL_EXCLUDES):
        tools.append(
            {
                "type": "function",
                "name": spec["name"],
                "description": spec.get("description", ""),
                "parameters": spec.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return tools


def build_live_session_config(demo: bool = False) -> dict[str, Any]:
    """Build the ``session.start`` payload."""
    instructions = get_session_instructions()
    if demo:
        instructions += (
            "\n\nYou are on a conference stand next to a screen. The room is noisy and full of people "
            "talking to each other, not to you. Stay completely silent unless someone says your name, "
            "Reachy, and asks you something. When you get a performance cue, deliver that line word "
            "for word and then go quiet."
        )
    backend_instructions = (
        "You control a small expressive robot called Reachy. Use the tools to move it. "
        "Only act on requests the user clearly addressed to Reachy. Keep results short."
    )
    return {
        "model": LIVE_MODEL,
        "instructions": instructions,
        "audio": {
            "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
            "output": {"voice": live_voice()},
        },
        "delegation": {
            "type": "responses",
            "responses": {
                "model": LIVE_BACKEND_MODEL,
                "instructions": backend_instructions,
                "tools": live_tools(),
                "tool_choice": "auto",
                "reasoning": {"effort": "low"},
            },
        },
    }


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


class _LivePerformance:
    def __init__(self, *, key: str, line: str, future: "asyncio.Future[str]", on_caption: Any) -> None:
        self.key = key
        self.line = line
        self.future = future
        self.on_caption = on_caption
        self.text = ""
        self.cued_at = time.monotonic()
        self.first_audio_at: float | None = None
        self.last_audio_at: float | None = None


class OpenaiLiveHandler(AsyncStreamHandler):
    """A GPT-Live handler for the fastrtc-style LocalStream."""

    def __init__(
        self,
        deps: ToolDependencies,
        gradio_mode: bool = False,
        instance_path: Optional[str] = None,
    ):
        """Initialize the handler."""
        super().__init__(
            expected_layout="mono",
            output_sample_rate=SAMPLE_RATE,
            input_sample_rate=SAMPLE_RATE,
        )
        self.output_sample_rate = SAMPLE_RATE
        self.input_sample_rate = SAMPLE_RATE
        self.deps = deps
        self.gradio_mode = gradio_mode
        self.instance_path = instance_path
        self.connection: Any = None
        self.client: AsyncOpenAI | None = None
        self.output_queue: "asyncio.Queue[Tuple[int, NDArray[np.int16]] | AdditionalOutputs]" = asyncio.Queue()
        self.last_activity_time = asyncio.get_event_loop().time()
        self._shutdown_requested = False
        self._connected_event = asyncio.Event()
        self._session_id: str | None = None

        # Show mode
        self.demo: Any = None
        self.idle_interval_s: float = 15.0
        self._perf: _LivePerformance | None = None
        self._addressed_until = 0.0
        self._heard: list[tuple[float, str]] = []
        self._last_mic_at = 0.0
        self._dropped_chunks = 0
        self._pending_calls: dict[str, dict[str, Any]] = {}
        self._call_tasks: set[asyncio.Task[Any]] = set()

    def copy(self) -> "OpenaiLiveHandler":
        """Create a copy of the handler."""
        clone = OpenaiLiveHandler(self.deps, self.gradio_mode, self.instance_path)
        clone.demo = self.demo
        clone.idle_interval_s = self.idle_interval_s
        return clone

    async def apply_personality(self, profile: str | None) -> str:
        """GPT-Live fixes instructions at startup; a new personality needs a restart."""
        return "GPT-Live cannot change its instructions mid-session. Restart the app to apply a new profile."

    async def get_available_voices(self) -> list[str]:
        """Return the GPT-Live built-in voices."""
        return sorted(LIVE_VOICES)

    # ------------------------------------------------------------------
    # Session
    # ------------------------------------------------------------------
    async def start_up(self) -> None:
        """Connect, retrying a few times on unexpected closes."""
        api_key = config.OPENAI_API_KEY or "DUMMY"
        self.client = AsyncOpenAI(api_key=api_key)
        for attempt in range(1, 4):
            try:
                await self._run_live_session()
                return
            except Exception as e:  # websockets errors differ between versions
                if self._shutdown_requested:
                    return
                logger.warning("GPT-Live session ended (attempt %d/3): %s", attempt, e)
                if attempt == 3:
                    raise
                await asyncio.sleep(2 ** (attempt - 1) + random.uniform(0, 0.5))
            finally:
                self.connection = None
                self._connected_event.clear()

    async def _run_live_session(self) -> None:
        assert self.client is not None
        session = build_live_session_config(demo=self.demo is not None)
        logger.info(
            "Starting GPT-Live: model=%s backend=%s voice=%s tools=%d",
            session["model"],
            LIVE_BACKEND_MODEL,
            session["audio"]["output"]["voice"],
            len(session["delegation"]["responses"]["tools"]),
        )
        async with self.client.live.connect() as conn:
            await conn.send({"type": "session.start", "session": session, "event_id": "start"})
            keepalive = asyncio.create_task(self._keepalive(conn), name="live-keepalive")
            watcher = asyncio.create_task(self._watch_performance(), name="live-perf-watch")
            try:
                async for event in conn:
                    await self._on_event(conn, event)
            finally:
                keepalive.cancel()
                watcher.cancel()
                self._fail_performance("GPT-Live session closed")

    async def _on_event(self, conn: Any, event: Any) -> None:
        etype = _get(event, "type", "")
        if etype == "session.started":
            self._session_id = _get(_get(event, "session"), "id")
            self.connection = conn
            self._connected_event.set()
            logger.info("GPT-Live session started: %s", self._session_id)
        elif etype == "session.output_audio.delta":
            await self._on_audio(_get(event, "delta", ""))
        elif etype == "session.output_transcript.delta":
            self._on_output_text(_get(event, "delta", "") or "")
        elif etype == "session.input_transcript.delta":
            self._on_input_text(_get(event, "delta", "") or "")
        elif etype == "response.event":
            await self._on_backend_event(conn, _get(event, "event") or {})
        elif etype == "session.delegation.created":
            logger.info("Delegated task to backend: %s", _get(_get(event, "delegation"), "id"))
        elif etype == "error":
            err = _get(event, "error")
            logger.error("GPT-Live error: %s %s", _get(err, "code"), _get(err, "message", err))
            if _get(event, "client_event_id", "") and str(_get(event, "client_event_id")).startswith("cue-"):
                self._fail_performance(f"cue rejected: {_get(err, 'message', err)}")
        elif etype == "session.closed":
            logger.info("GPT-Live session closed; usage=%s", _get(event, "usage"))
        elif etype in ("session.updated", "session.instructions.appended", "info"):
            logger.debug("GPT-Live %s", etype)

    # ------------------------------------------------------------------
    # Audio in / out
    # ------------------------------------------------------------------
    async def receive(self, frame: Tuple[int, NDArray[np.int16]]) -> None:
        """Forward a microphone frame to GPT-Live."""
        conn = self.connection
        if conn is None:
            return
        sr, audio = frame
        if audio.ndim == 2:
            if audio.shape[1] > audio.shape[0]:
                audio = audio.T
            if audio.shape[1] > 1:
                audio = audio[:, 0]
        if sr != SAMPLE_RATE:
            audio = resample(audio, int(len(audio) * SAMPLE_RATE / sr))
        audio = audio_to_int16(audio)
        self._last_mic_at = time.monotonic()
        try:
            await conn.send(
                {"type": "session.input_audio.append", "audio": base64.b64encode(audio.tobytes()).decode()}
            )
        except Exception as e:
            logger.debug("Dropping audio frame: %s", e)

    async def _keepalive(self, conn: Any) -> None:
        """Keep input audio flowing (as silence) while the show has the mic closed."""
        silence = base64.b64encode(b"\x00\x00" * int(SAMPLE_RATE * KEEPALIVE_CHUNK_S)).decode()
        while True:
            await asyncio.sleep(KEEPALIVE_CHUNK_S)
            if self.connection is None or time.monotonic() - self._last_mic_at < 0.25:
                continue
            try:
                await conn.send({"type": "session.input_audio.append", "audio": silence})
            except Exception:
                return

    def _speech_allowed(self) -> bool:
        if self.demo is None:
            return True
        if self._perf is not None:
            return True
        return time.monotonic() < self._addressed_until

    async def _on_audio(self, delta_b64: str) -> None:
        if not delta_b64:
            return
        if not self._speech_allowed():
            self._dropped_chunks += 1
            if self._dropped_chunks % 50 == 1:
                logger.info("Unprompted GPT-Live speech muted (%d chunks so far)", self._dropped_chunks)
            return
        now = time.monotonic()
        perf = self._perf
        if perf is not None:
            perf.first_audio_at = perf.first_audio_at or now
            perf.last_audio_at = now
        elif self._addressed_until:
            self._addressed_until = max(self._addressed_until, now + SPEECH_END_GAP_S + 1.0)
        if self.deps.head_wobbler is not None:
            self.deps.head_wobbler.feed(delta_b64)
        self.last_activity_time = asyncio.get_event_loop().time()
        pcm = np.frombuffer(base64.b64decode(delta_b64), dtype=np.int16).reshape(1, -1)
        await self.output_queue.put((SAMPLE_RATE, pcm))

    def _on_output_text(self, delta: str) -> None:
        perf = self._perf
        if perf is not None:
            perf.text += delta
            try:
                perf.on_caption(delta)
            except Exception:
                logger.debug("caption callback failed", exc_info=True)
        elif self._speech_allowed() and delta.strip():
            self.output_queue.put_nowait(AdditionalOutputs({"role": "assistant", "content": delta}))

    def _on_input_text(self, delta: str) -> None:
        now = time.monotonic()
        self._heard.append((now, delta))
        self._heard = [(t, d) for t, d in self._heard if now - t < TRANSCRIPT_WINDOW_S]
        if self.demo is None:
            return
        recent = "".join(d for _, d in self._heard)
        if self._perf is None and self.demo.should_respond(recent):
            if now >= self._addressed_until:
                logger.info("Addressed by name: %r", recent[-120:])
                self.output_queue.put_nowait(AdditionalOutputs({"role": "user", "content": recent.strip()}))
            self._addressed_until = now + ADDRESSED_WINDOW_S

    async def emit(self) -> Tuple[int, NDArray[np.int16]] | AdditionalOutputs | None:
        """Return the next audio chunk or chat message for the speaker loop."""
        return await wait_for_item(self.output_queue)  # type: ignore[no-any-return]

    async def shutdown(self) -> None:
        """Close the session."""
        self._shutdown_requested = True
        conn = self.connection
        if conn is not None:
            try:
                await conn.send({"type": "session.close"})
                await asyncio.sleep(0.2)
                await conn.close()
            except Exception as e:
                logger.debug("close ignored: %s", e)
        self.connection = None
        while not self.output_queue.empty():
            self.output_queue.get_nowait()

    # ------------------------------------------------------------------
    # Delegated tools
    # ------------------------------------------------------------------
    async def _on_backend_event(self, conn: Any, ev: dict[str, Any]) -> None:
        etype = ev.get("type", "")
        if etype == "response.output_item.done":
            item = ev.get("item") or {}
            if item.get("type") == "function_call":
                call_id = item.get("call_id")
                self._pending_calls[call_id] = item
        elif etype in ("response.completed", "response.done", "response.incomplete"):
            if self._pending_calls:
                calls, self._pending_calls = list(self._pending_calls.values()), {}
                task = asyncio.create_task(self._run_calls(conn, calls))
                self._call_tasks.add(task)
                task.add_done_callback(self._call_tasks.discard)
        elif etype in ("response.failed", "error"):
            logger.warning("Backend event %s: %s", etype, json.dumps(ev)[:400])

    async def _run_calls(self, conn: Any, calls: list[dict[str, Any]]) -> None:
        for item in calls:
            name, args, call_id = item.get("name", ""), item.get("arguments", "{}"), item.get("call_id")
            if self.demo is not None and not self._speech_allowed() and name not in ("do_nothing",):
                logger.info("Tool %s ignored: Reachy was not addressed", name)
                result: dict[str, Any] = {"ignored": "nobody addressed Reachy; do nothing and stay silent"}
            else:
                logger.info("Tool call %s(%s)", name, args)
                try:
                    result = await dispatch_tool_call(name, args, self.deps)
                except Exception as e:
                    result = {"error": str(e)}
                self.output_queue.put_nowait(
                    AdditionalOutputs(
                        {
                            "role": "assistant",
                            "content": json.dumps(result)[:2000],
                            "metadata": {"title": f"🛠️ Used tool {name}", "status": "done"},
                        }
                    )
                )
            await conn.send(
                {
                    "type": "response.item.create",
                    "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(result)},
                }
            )
        await conn.send({"type": "response.create"})

    # ------------------------------------------------------------------
    # Roast / toast
    # ------------------------------------------------------------------
    async def write_line(self, *, mode: str, image_b64: str, angle: str, avoid: list[str]) -> str:
        """Write one roast or toast from the photo with a vision-capable Responses model."""
        assert self.client is not None
        brief = (PROMPTS_LIBRARY_DIRECTORY / f"{mode}_brief.txt").read_text(encoding="utf-8").strip()
        avoid_text = " | ".join(a.replace("\n", " ")[:200] for a in avoid[-10:]) or "(none yet)"
        instructions = brief.replace("{angle}", angle).replace("{avoid}", avoid_text)
        instructions += "\n\nReply with only the words to be spoken, no stage directions or quotes."
        raw = image_b64.split(",", 1)[1] if "," in image_b64[:64] else image_b64
        verb = "Roast" if mode == "roast" else "Toast"
        started = time.monotonic()
        resp = await self.client.responses.create(
            model=LIVE_LINE_MODEL,
            instructions=instructions,
            input=[
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": f"{verb} me. This is me:"},
                        {"type": "input_image", "image_url": f"data:image/jpeg;base64,{raw}", "detail": "low"},
                    ],
                }
            ],
            max_output_tokens=600,
            reasoning={"effort": "low"},
        )
        line = (resp.output_text or "").strip().strip('"“”')
        logger.info("Line written by %s in %.1fs: %r", LIVE_LINE_MODEL, time.monotonic() - started, line)
        if not line:
            raise RuntimeError("line model returned nothing")
        return line

    async def perform(self, *, mode: str, image_b64: str, angle: str, avoid: list[str], on_caption: Any) -> str:
        """Write a line from the photo, have GPT-Live say it, return what was spoken."""
        conn = self.connection
        if conn is None:
            raise RuntimeError("GPT-Live session not connected")
        line = await self.write_line(mode=mode, image_b64=image_b64, angle=angle, avoid=avoid)
        if callable(getattr(self, "_clear_queue", None)):
            self._clear_queue()
        key = f"cue-{mode}-{int(time.time() * 1000)}"
        perf = _LivePerformance(
            key=key, line=line, future=asyncio.get_running_loop().create_future(), on_caption=on_caption
        )
        self._perf = perf
        try:
            await conn.send(
                {
                    "type": "session.instructions.append",
                    "content": PERFORMANCE_CUE.format(kind=mode, line=line),
                    "delegation_id": None,
                    "event_id": key,
                }
            )
            spoken = await perf.future
            logger.info("Performance %s spoken: %r", key, spoken)
            return spoken
        finally:
            if self._perf is perf:
                self._perf = None

    async def _watch_performance(self) -> None:
        """End a performance once speech stops, or fail it if speech never starts."""
        while True:
            await asyncio.sleep(0.1)
            perf = self._perf
            if perf is None or perf.future.done():
                continue
            now = time.monotonic()
            if perf.first_audio_at is None:
                if now - perf.cued_at > SPEECH_START_TIMEOUT_S:
                    perf.future.set_exception(RuntimeError("GPT-Live did not start speaking"))
            elif perf.last_audio_at is not None and now - perf.last_audio_at > SPEECH_END_GAP_S:
                # Audio arrives faster than real time; the console keeps the mic shut until playback ends.
                perf.future.set_result(perf.text.strip() or perf.line)

    def _fail_performance(self, reason: str) -> None:
        perf = self._perf
        if perf is not None and not perf.future.done():
            perf.future.set_exception(RuntimeError(reason))

    async def cancel_performance(self) -> None:
        """Stop a performance mid-sentence."""
        perf = self._perf
        conn = self.connection
        if perf is not None and not perf.future.done():
            perf.future.set_result(perf.text)
        self._perf = None
        if callable(getattr(self, "_clear_queue", None)):
            self._clear_queue()
        if conn is not None:
            try:
                await conn.send(
                    {
                        "type": "session.instructions.append",
                        "content": "Stop speaking now and stay quiet.",
                        "delegation_id": None,
                    }
                )
            except Exception:
                logger.debug("stop instruction failed", exc_info=True)

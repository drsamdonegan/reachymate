"""Roast me / Toast me show controller.

The conversation app normally talks whenever it hears speech. For the
conference demo it runs as the robot's "brain" behind the Roastmate UI:

* idle: Reachy looks around (people first) and stays silent; it only reacts to
  speech that addresses it by name, and then only with its normal tools;
* a button press in Roastmate runs one *performance*: lock on to the chosen
  person, deliver a roast or toast written from a photo of them, play a closing
  move, and go back to idle.

This module holds the state machine, the gaze maths and the event fan-out. It
has no FastAPI or OpenAI imports so it can be unit-tested with fakes; the
realtime handler and the HTTP routes call into it.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import random
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Literal, Optional, Protocol, Tuple

logger = logging.getLogger(__name__)

Mode = Literal["roast", "toast"]
State = Literal["idle", "locking", "performing", "cooldown"]
Listening = Literal["name", "push", "off"]

# Words the transcriber produces for "Reachy". Matched on word boundaries.
WAKE_NAMES = ("reachy", "reachie", "reachi", "richie", "ritchie", "ricci", "reechy", "reachee", "rachie")
_WAKE_RE = re.compile(r"\b(" + "|".join(WAKE_NAMES) + r")\b", re.IGNORECASE)

ANGLES: Dict[str, Tuple[str, ...]] = {
    "roast": (
        "their outfit",
        "their pose or facial expression",
        "whatever they are holding or wearing as an accessory",
        "the conference stereotype they most resemble",
        "a guess at their job based only on their vibe",
        "the confidence it took to press the roast button",
    ),
    "toast": (
        "a specific style choice they made",
        "their expression and the energy they bring",
        "a small detail most people would miss",
        "what their look says about how they work",
        "the confidence of volunteering to be toasted in public",
    ),
}

# Gaze geometry. Reachy Mini Lite's camera at 1920x1080 has fx ~= 821 px, so a
# horizontal half-angle of atan(960 / 821) ~= 49.5 deg and vertical ~= 33.3 deg.
HALF_FOV_X = math.atan(960 / 821)
HALF_FOV_Y = math.atan(540 / 821)
YAW_LIMIT = math.radians(40)
PITCH_LIMIT = math.radians(25)


def is_addressed(transcript: str) -> bool:
    """Return True when a user utterance names Reachy."""
    return bool(_WAKE_RE.search(transcript or ""))


def image_offset_to_angles(x: float, y: float) -> Tuple[float, float]:
    """Convert an image offset in [-1, 1] (0 = centre, +x right, +y down) to (yaw, pitch) errors.

    Positive yaw turns the head left and positive pitch tilts it down (Reachy's
    convention, see tools/move_head.py), so a person right of centre gives a
    negative yaw and a person below centre gives a positive pitch.
    """
    x = max(-1.0, min(1.0, x))
    y = max(-1.0, min(1.0, y))
    yaw = -math.atan(x * math.tan(HALF_FOV_X))
    pitch = math.atan(y * math.tan(HALF_FOV_Y))
    return yaw, pitch


@dataclass
class Gaze:
    """Latest tracking data from Roastmate, in normalised image coordinates."""

    people: List[Dict[str, float]] = field(default_factory=list)  # {x, y, size}; x, y are look offsets
    target: Optional[Tuple[float, float]] = None  # look offset of the locked person
    at: float = 0.0


class HeadAimer:
    """Closed-loop head aim from image offsets.

    The camera rides on the head, so each new observation of the target is an
    error relative to where the head is *now*. Integrating a fraction of that
    error converges on the person without knowing the exact intrinsics, and a
    low gain keeps the loop stable despite ~200 ms of detection latency.
    """

    def __init__(
        self,
        *,
        gain: float = 0.18,
        dead_zone: float = 0.06,
        max_step: float = math.radians(6),
        stale_after: float = 0.6,
        home_rate: float = math.radians(25),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.gain = gain
        self.dead_zone = dead_zone
        self.max_step = max_step
        self.stale_after = stale_after
        self.home_rate = home_rate
        self.clock = clock
        self.yaw = 0.0
        self.pitch = 0.0
        self._last_obs = -1e9
        self._last_tick = clock()
        self._lock = threading.Lock()
        self.active = False

    def observe(self, x: float, y: float) -> None:
        """Feed a new target observation (offsets in [-1, 1])."""
        with self._lock:
            self._last_obs = self.clock()
            self.active = True
            if abs(x) < self.dead_zone:
                x = 0.0
            if abs(y) < self.dead_zone:
                y = 0.0
            yaw_err, pitch_err = image_offset_to_angles(x, y)
            step_yaw = max(-self.max_step, min(self.max_step, yaw_err * self.gain))
            step_pitch = max(-self.max_step, min(self.max_step, pitch_err * self.gain))
            self.yaw = max(-YAW_LIMIT, min(YAW_LIMIT, self.yaw + step_yaw))
            self.pitch = max(-PITCH_LIMIT, min(PITCH_LIMIT, self.pitch + step_pitch))

    def aim_at(self, yaw: float, pitch: float) -> None:
        """Jump the set point (used for idle glances, which are absolute)."""
        with self._lock:
            self._last_obs = self.clock()
            self.active = True
            self.yaw = max(-YAW_LIMIT, min(YAW_LIMIT, yaw))
            self.pitch = max(-PITCH_LIMIT, min(PITCH_LIMIT, pitch))

    def release(self) -> None:
        with self._lock:
            self.active = False

    def offsets(self) -> Tuple[float, float, float, float, float, float]:
        """Return (x, y, z, roll, pitch, yaw) for MovementManager's secondary pose."""
        with self._lock:
            now = self.clock()
            dt = max(0.0, now - self._last_tick)
            self._last_tick = now
            if not self.active or now - self._last_obs > self.stale_after:
                # Ease home so the head never freezes off to one side.
                step = self.home_rate * dt
                self.yaw = _toward(self.yaw, 0.0, step)
                self.pitch = _toward(self.pitch, 0.0, step)
            return (0.0, 0.0, 0.0, 0.0, self.pitch, self.yaw)


def _toward(value: float, target: float, step: float) -> float:
    if abs(target - value) <= step:
        return target
    return value + step if target > value else value - step


class SmoothedOffsets:
    """Low-pass filter on the aimer output so the 100 Hz loop never sees steps."""

    def __init__(self, aimer: HeadAimer, tau: float = 0.25, clock: Callable[[], float] = time.monotonic) -> None:
        self.aimer = aimer
        self.tau = tau
        self.clock = clock
        self._value = [0.0] * 6
        self._t = clock()
        self._lock = threading.Lock()

    def __call__(self) -> Tuple[float, float, float, float, float, float]:
        target = self.aimer.offsets()
        with self._lock:
            now = self.clock()
            dt = max(0.0, now - self._t)
            self._t = now
            a = 1.0 - math.exp(-dt / self.tau) if self.tau > 0 else 1.0
            self._value = [v + (t - v) * a for v, t in zip(self._value, target)]
            return tuple(self._value)  # type: ignore[return-value]


class Performer(Protocol):
    """What the controller needs from the realtime handler."""

    async def perform(
        self,
        *,
        mode: Mode,
        image_b64: str,
        angle: str,
        avoid: List[str],
        on_caption: Callable[[str], None],
    ) -> str: ...


class Mover(Protocol):
    """What the controller needs from the movement side."""

    def play_emotion(self, name: str) -> bool: ...
    def is_busy(self) -> bool: ...


@dataclass
class PerformResult:
    ok: bool
    status: int
    id: Optional[int] = None
    error: Optional[str] = None


class DemoController:
    """State machine for the show. Thread-safe entry points; work runs on the app's asyncio loop."""

    LOCK_SETTLE_S = 1.2
    COOLDOWN_S = 2.0
    WATCHDOG_S = 30.0
    MIN_INTERVAL_S = 6.0
    PERFORM_TIMEOUT_S = 25.0
    ECHO_TAIL_S = 0.35

    CLOSING_EMOTIONS: Dict[str, Tuple[str, ...]] = {
        "roast": ("laughing1", "laughing2", "amused1"),
        "toast": ("cheerful1", "enthusiastic1", "proud1", "grateful1"),
    }
    SIZING_UP_EMOTIONS: Tuple[str, ...] = ("curious1", "inquiring1", "thoughtful1")

    def __init__(
        self,
        *,
        mover: Optional[Mover] = None,
        clock: Callable[[], float] = time.monotonic,
        idle_look: bool = True,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.clock = clock
        self.mover = mover
        self.performer: Optional[Performer] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.rng = rng or random.Random()

        self.state: State = "idle"
        self.mode: Optional[Mode] = None
        self.caption = ""
        self.error: Optional[str] = None
        self.listening: Listening = "name"
        self.talking = False
        self.performances = 0

        self.gaze = Gaze()
        self.aimer = HeadAimer(clock=clock)
        self.offsets = SmoothedOffsets(self.aimer, clock=clock)
        self.idle_look = idle_look

        self._lock = threading.RLock()
        self._ids = itertools.count(1)
        self._state_since = clock()
        self._last_perform_at = -1e9
        self._speaking_until = 0.0
        self._recent: Deque[str] = deque(maxlen=10)
        self._subscribers: List[Tuple[asyncio.AbstractEventLoop, "asyncio.Queue[Dict[str, Any]]"]] = []
        self._task: Optional["asyncio.Future[Any]"] = None
        self._next_glance = clock() + 2.0
        self._seq = 0

    # ------------------------------------------------------------------ wiring
    def attach(self, *, performer: Performer, loop: asyncio.AbstractEventLoop) -> None:
        self.performer = performer
        self.loop = loop

    # ------------------------------------------------------------------ events
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "state": self.state,
                "mode": self.mode,
                "caption": self.caption,
                "listening": self.listening,
                "talking": self.talking,
                "error": self.error,
                "connected": self.performer is not None and getattr(self.performer, "connection", True) is not None,
                "performances": self.performances,
            }

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> "asyncio.Queue[Dict[str, Any]]":
        queue: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue(maxsize=256)
        with self._lock:
            self._subscribers.append((loop, queue))
        return queue

    def unsubscribe(self, queue: "asyncio.Queue[Dict[str, Any]]") -> None:
        with self._lock:
            self._subscribers = [(lp, q) for lp, q in self._subscribers if q is not queue]

    def _emit(self, kind: str, **extra: Any) -> None:
        with self._lock:
            self._seq += 1
            event = {"type": kind, "seq": self._seq, **self.snapshot(), **extra}
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(_put_latest, queue, event)
            except RuntimeError:  # loop closed
                self.unsubscribe(queue)

    def _set_state(self, state: State, **extra: Any) -> None:
        with self._lock:
            self.state = state
            self._state_since = self.clock()
            if state == "idle":
                self.mode = None
        logger.info("demo state -> %s", state)
        self._emit("state", **extra)

    # ------------------------------------------------------------------ microphone
    def set_listening(self, mode: Listening, talking: Optional[bool] = None) -> None:
        with self._lock:
            self.listening = mode
            if talking is not None:
                self.talking = bool(talking)
            if mode != "push":
                self.talking = False
        self._emit("listening")

    def note_audio_out(self, seconds: float) -> None:
        """Called by the player for every chunk pushed to the speaker."""
        with self._lock:
            now = self.clock()
            self._speaking_until = max(self._speaking_until, now) + max(0.0, seconds)

    def speaking(self) -> bool:
        return self.clock() < self._speaking_until + self.ECHO_TAIL_S

    def mic_open(self) -> bool:
        """Whether microphone audio should reach the realtime session right now."""
        with self._lock:
            if self.state != "idle":
                return False
            if self.listening == "off":
                return False
            if self.listening == "push" and not self.talking:
                return False
        # Never let Reachy hear itself (the Lite's mic sits next to its speaker).
        return not self.speaking()

    def should_respond(self, transcript: str) -> bool:
        """Name gate for a completed user utterance."""
        with self._lock:
            if self.state != "idle":
                return False
            if self.listening == "push":
                return True  # holding the talk key is consent enough
            if self.listening == "off":
                return False
        return is_addressed(transcript)

    def allow_idle_turn(self) -> bool:
        with self._lock:
            return self.state == "idle" and not self.speaking()

    # ------------------------------------------------------------------ gaze
    def update_gaze(self, people: List[Dict[str, float]], target: Optional[Dict[str, float]]) -> None:
        with self._lock:
            self.gaze = Gaze(
                people=[p for p in people if _finite(p.get("x")) and _finite(p.get("y"))][:12],
                target=(float(target["x"]), float(target["y"])) if target else None,
                at=self.clock(),
            )
            state = self.state
        if state in ("locking", "performing") and target:
            self.aimer.observe(float(target["x"]), float(target["y"]))

    def tick(self) -> None:
        """Idle look-around; call a few times a second from the app loop."""
        now = self.clock()
        with self._lock:
            state = self.state
            gaze = self.gaze
            if state != "idle" and now - self._state_since > self.WATCHDOG_S:
                logger.warning("demo watchdog: %s for %.0fs, forcing idle", state, now - self._state_since)
                self.error = "watchdog"
                if self._task is not None:
                    self._task.cancel()
                stuck = True
            else:
                stuck = False
        if stuck:
            self._set_state("idle")
            self.aimer.release()
            return
        if state != "idle" or not self.idle_look:
            return
        if self.mover is not None and self.mover.is_busy():
            # A dance or emotion owns the head; look around again shortly after it ends.
            self._next_glance = max(self._next_glance, now + 2.0)
            return
        # Hold a glance at whoever the tracker has locked on, otherwise wander.
        fresh = now - gaze.at < 1.0
        if fresh and gaze.target is not None and now < self._next_glance:
            self.aimer.observe(*gaze.target)
            return
        if now < self._next_glance:
            return
        self._next_glance = now + self.rng.uniform(4.0, 8.0)
        if fresh and gaze.people and self.rng.random() < 0.7:
            weights = [max(0.01, float(p.get("size", 0.1))) for p in gaze.people]
            person = self.rng.choices(gaze.people, weights=weights)[0]
            yaw_err, pitch_err = image_offset_to_angles(person["x"], person["y"])
            self.aimer.aim_at(self.aimer.yaw + yaw_err * 0.8, self.aimer.pitch + pitch_err * 0.8)
        else:
            self.aimer.aim_at(
                self.rng.uniform(-YAW_LIMIT * 0.8, YAW_LIMIT * 0.8),
                self.rng.uniform(-PITCH_LIMIT * 0.4, PITCH_LIMIT * 0.3),
            )

    # ------------------------------------------------------------------ the show
    def request_perform(self, mode: str, image_b64: str, look: Optional[Dict[str, float]] = None) -> PerformResult:
        """Thread-safe entry point for POST /demo/perform."""
        if mode not in ("roast", "toast"):
            return PerformResult(False, 422, error="mode must be roast or toast")
        if not image_b64:
            return PerformResult(False, 422, error="image required")
        if self.performer is None or self.loop is None:
            return PerformResult(False, 503, error="voice session not ready")
        if getattr(self.performer, "connection", True) is None:
            return PerformResult(False, 503, error="voice session offline")
        with self._lock:
            now = self.clock()
            if self.state != "idle":
                return PerformResult(False, 409, error=f"busy ({self.state})")
            if now - self._last_perform_at < self.MIN_INTERVAL_S:
                return PerformResult(False, 429, error="too soon")
            perform_id = next(self._ids)
            self._last_perform_at = now
            self.mode = mode  # type: ignore[assignment]
            self.caption = ""
            self.error = None
            self.state = "locking"
            self._state_since = now
        if look:
            self.aimer.observe(float(look.get("x", 0.0)), float(look.get("y", 0.0)))
        self._emit("state", id=perform_id)
        self._task = asyncio.run_coroutine_threadsafe(
            self._run(perform_id, mode, image_b64),  # type: ignore[arg-type]
            self.loop,
        )
        return PerformResult(True, 202, id=perform_id)

    def cancel(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()
        cancel_cb = getattr(self.performer, "cancel_performance", None)
        if self.loop is not None and callable(cancel_cb):
            asyncio.run_coroutine_threadsafe(cancel_cb(), self.loop)
        with self._lock:
            busy = self.state != "idle"
        if busy:
            self.aimer.release()
            self._set_state("idle", cancelled=True)

    def _on_caption(self, delta: str) -> None:
        with self._lock:
            self.caption += delta
        self._emit("caption", delta=delta)

    async def _run(self, perform_id: int, mode: Mode, image_b64: str) -> None:
        assert self.performer is not None
        try:
            self._play_first(self.SIZING_UP_EMOTIONS)
            await asyncio.sleep(self.LOCK_SETTLE_S)

            self._set_state("performing", id=perform_id)
            angle = self.rng.choice(ANGLES[mode])
            try:
                text = await asyncio.wait_for(
                    self.performer.perform(
                        mode=mode,
                        image_b64=image_b64,
                        angle=angle,
                        avoid=list(self._recent),
                        on_caption=self._on_caption,
                    ),
                    timeout=self.PERFORM_TIMEOUT_S,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # timeout, socket loss, API error
                logger.warning("performance %s failed: %s", perform_id, exc)
                with self._lock:
                    self.error = "My wit has buffered. Press the button again."
                    self.caption = self.error
                self._emit("error")
                self._play_first(("confused1", "uncertain1"))
                text = ""

            if text:
                self._recent.append(text.strip())
                flagged = blocklisted(text)
                if flagged:
                    logger.warning(
                        "performance %s used flagged terms %s (mode=%s angle=%r)", perform_id, flagged, mode, angle
                    )
            with self._lock:
                self.performances += 1
            logger.info(
                "performance %s done: mode=%s angle=%r chars=%d total=%d",
                perform_id,
                mode,
                angle,
                len(text),
                self.performances,
            )

            # Let the last audio play out before the closing move and cooldown.
            while self.speaking():
                await asyncio.sleep(0.1)
            if text:
                self._play_first(self.CLOSING_EMOTIONS[mode])
            self._set_state("cooldown", id=perform_id)
            await asyncio.sleep(self.COOLDOWN_S)
        except asyncio.CancelledError:
            logger.info("performance %s cancelled", perform_id)
        finally:
            self.aimer.release()
            with self._lock:
                still_busy = self.state != "idle"
            if still_busy:
                self._set_state("idle", id=perform_id)

    def _play_first(self, names: Tuple[str, ...]) -> None:
        if self.mover is None:
            return
        for name in self.rng.sample(list(names), len(names)):
            try:
                if self.mover.play_emotion(name):
                    return
            except Exception:
                logger.debug("emotion %s failed", name, exc_info=True)


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _put_latest(queue: "asyncio.Queue[Dict[str, Any]]", event: Dict[str, Any]) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    queue.put_nowait(event)


# Terms that should never appear in a roast or toast. Logged for prompt tuning;
# audio has already played by the time the transcript is complete.
_BLOCKLIST_RE = re.compile(
    r"\b(fat|obese|skinny|ugly|wrinkl\w*|bald\w*|acne|disab\w*|wheelchair|ethnic\w*|racial|"
    r"religio\w*|hijab|turban|sexy|retard\w*|stupid|idiot|kill\w*|old (?:man|woman|lady|guy))\b",
    re.IGNORECASE,
)


def blocklisted(text: str) -> List[str]:
    return sorted({m.group(0).lower() for m in _BLOCKLIST_RE.finditer(text or "")})

"""Roast/toast show controller tests (no robot, no OpenAI)."""

import asyncio
import math
import random
import threading
from typing import Any, Callable, List

import pytest

from reachy_mini_conversation_app import demo as demo_mod
from reachy_mini_conversation_app.demo import (
    DemoController,
    HeadAimer,
    blocklisted,
    image_offset_to_angles,
    is_addressed,
)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakePerformer:
    def __init__(
        self, text: str = "Nice lanyard. Truly a choice. You wear it well.", delay: float = 0.0, fail: bool = False
    ):
        self.text = text
        self.delay = delay
        self.fail = fail
        self.calls: List[dict] = []
        self.connection = object()

    async def perform(self, *, mode, image_b64, angle, avoid, on_caption: Callable[[str], None]) -> str:
        self.calls.append({"mode": mode, "angle": angle, "avoid": list(avoid)})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("socket gone")
        for word in self.text.split(" "):
            on_caption(word + " ")
        return self.text


class FakeMover:
    def __init__(self, busy: bool = False) -> None:
        self.played: List[str] = []
        self.busy = busy

    def play_emotion(self, name: str) -> bool:
        self.played.append(name)
        return True

    def is_busy(self) -> bool:
        return self.busy


@pytest.fixture()
def fast(monkeypatch):
    monkeypatch.setattr(DemoController, "LOCK_SETTLE_S", 0.01)
    monkeypatch.setattr(DemoController, "COOLDOWN_S", 0.01)
    monkeypatch.setattr(DemoController, "MIN_INTERVAL_S", 0.0)


async def _wait_idle(ctrl: DemoController, timeout: float = 2.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if ctrl.state == "idle":
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"still {ctrl.state}")


def test_name_gate_matches_common_transcriptions():
    assert is_addressed("Reachy, dance for me")
    assert is_addressed("hey richie can you look left")
    assert is_addressed("REACHIE what do you see?")
    assert not is_addressed("I think we should dance later")
    assert not is_addressed("the reach is good")
    assert not is_addressed("")


def test_offset_to_angles_signs_follow_reachy_convention():
    yaw, pitch = image_offset_to_angles(0.5, 0.0)
    assert yaw < 0 and pitch == 0  # right of centre -> turn right (negative yaw)
    yaw, pitch = image_offset_to_angles(0.0, -0.5)
    assert pitch < 0  # above centre -> look up (negative pitch)
    yaw, _ = image_offset_to_angles(1.0, 0.0)
    assert math.degrees(abs(yaw)) == pytest.approx(49.5, abs=1)


def test_aimer_converges_in_closed_loop_without_oscillating():
    clock = Clock()
    aimer = HeadAimer(clock=clock)
    true_yaw = math.radians(-20)  # person 20 deg to the right
    errors = []
    for _ in range(60):  # 6 s at 10 Hz
        # Camera rides on the head: observed offset depends on remaining error.
        remaining = true_yaw - aimer.yaw
        x = -math.tan(remaining) / math.tan(demo_mod.HALF_FOV_X)
        aimer.observe(x, 0.0)
        errors.append(abs(remaining))
        clock.t += 0.1
    assert errors[-1] < math.radians(4)  # inside the dead zone
    assert all(b <= a + 1e-9 for a, b in zip(errors, errors[1:]))  # monotone, no overshoot


def test_aimer_eases_home_when_feed_goes_stale():
    clock = Clock()
    aimer = HeadAimer(clock=clock)
    aimer.aim_at(math.radians(30), 0.0)
    aimer.offsets()
    clock.t += 5.0
    assert aimer.offsets()[5] == pytest.approx(0.0)


def test_mic_gate_by_state_listening_and_echo():
    clock = Clock()
    ctrl = DemoController(clock=clock)
    assert ctrl.mic_open()
    ctrl.note_audio_out(1.0)
    assert not ctrl.mic_open()  # Reachy is talking
    clock.t += 1.5
    assert ctrl.mic_open()
    ctrl.set_listening("off")
    assert not ctrl.mic_open()
    ctrl.set_listening("push")
    assert not ctrl.mic_open()
    ctrl.set_listening("push", talking=True)
    assert ctrl.mic_open()
    ctrl.state = "performing"
    assert not ctrl.mic_open()


def test_should_respond_requires_name_unless_push_to_talk():
    ctrl = DemoController()
    assert not ctrl.should_respond("dance")
    assert ctrl.should_respond("Reachy, dance")
    ctrl.set_listening("push", talking=True)
    assert ctrl.should_respond("dance")
    ctrl.set_listening("off")
    assert not ctrl.should_respond("Reachy, dance")


def _run_loop_in_thread():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    return loop, thread


def test_perform_walks_all_states_and_rejects_second_request(fast):
    loop, _ = _run_loop_in_thread()
    try:
        mover = FakeMover()
        ctrl = DemoController(mover=mover, rng=random.Random(1))
        performer = FakePerformer(delay=0.2)
        ctrl.attach(performer=performer, loop=loop)
        seen: List[str] = []
        queue = asyncio.run_coroutine_threadsafe(_subscribe(ctrl), loop).result()

        first = ctrl.request_perform("roast", "abc", {"x": 0.2, "y": -0.1})
        assert first.ok and first.status == 202
        second = ctrl.request_perform("toast", "abc")
        assert second.status == 409

        asyncio.run_coroutine_threadsafe(_drain_until_idle(queue, seen), loop).result(timeout=3)
        assert seen[0] == "locking"
        assert "performing" in seen and "cooldown" in seen and seen[-1] == "idle"
        assert performer.calls[0]["mode"] == "roast"
        assert ctrl.caption.strip() == performer.text
        assert mover.played[0] in DemoController.SIZING_UP_EMOTIONS
        assert mover.played[-1] in DemoController.CLOSING_EMOTIONS["roast"]

        # The line is remembered so the next one avoids it.
        third = ctrl.request_perform("roast", "abc")
        assert third.ok
        asyncio.run_coroutine_threadsafe(_drain_until_idle(queue, []), loop).result(timeout=3)
        assert performer.calls[1]["avoid"] == [performer.text]
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_failed_performance_reports_error_and_recovers(fast):
    loop, _ = _run_loop_in_thread()
    try:
        ctrl = DemoController(mover=FakeMover())
        ctrl.attach(performer=FakePerformer(fail=True), loop=loop)
        assert ctrl.request_perform("toast", "abc").ok
        asyncio.run_coroutine_threadsafe(_wait_idle(ctrl), loop).result(timeout=3)
        assert ctrl.error and "buffered" in ctrl.error
        assert ctrl.request_perform("toast", "abc").ok  # usable again
        asyncio.run_coroutine_threadsafe(_wait_idle(ctrl), loop).result(timeout=3)
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_request_validation_and_offline():
    ctrl = DemoController()
    assert ctrl.request_perform("boast", "x").status == 422
    assert ctrl.request_perform("roast", "").status == 422
    assert ctrl.request_perform("roast", "x").status == 503  # no performer attached


def test_rate_limit(monkeypatch, fast):
    monkeypatch.setattr(DemoController, "MIN_INTERVAL_S", 60.0)
    loop, _ = _run_loop_in_thread()
    try:
        ctrl = DemoController()
        ctrl.attach(performer=FakePerformer(), loop=loop)
        assert ctrl.request_perform("roast", "x").ok
        asyncio.run_coroutine_threadsafe(_wait_idle(ctrl), loop).result(timeout=3)
        assert ctrl.request_perform("roast", "x").status == 429
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_cancel_returns_to_idle(fast):
    loop, _ = _run_loop_in_thread()
    try:
        ctrl = DemoController()
        ctrl.attach(performer=FakePerformer(delay=5), loop=loop)
        assert ctrl.request_perform("roast", "x").ok
        ctrl.cancel()
        assert ctrl.state == "idle"
        assert ctrl.mic_open()
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_watchdog_forces_idle():
    clock = Clock()
    ctrl = DemoController(clock=clock)
    ctrl.state = "performing"
    ctrl._state_since = clock.t
    clock.t += DemoController.WATCHDOG_S + 1
    ctrl.tick()
    assert ctrl.state == "idle" and ctrl.error == "watchdog"


def test_idle_tick_glances_at_people_and_pauses_for_moves():
    clock = Clock()
    mover = FakeMover()
    ctrl = DemoController(clock=clock, mover=mover, rng=random.Random(3))
    ctrl.update_gaze([{"x": 0.6, "y": 0.0, "size": 0.4}], None)
    clock.t += 10
    ctrl.update_gaze([{"x": 0.6, "y": 0.0, "size": 0.4}], None)
    ctrl.tick()
    assert ctrl.aimer.active
    mover.busy = True
    before = ctrl._next_glance
    ctrl.tick()
    assert ctrl._next_glance >= before


def test_gaze_only_steers_head_during_show():
    ctrl = DemoController()
    ctrl.update_gaze([], {"x": 0.5, "y": 0.0})
    assert ctrl.aimer.yaw == 0.0  # idle: handled by tick, not by raw feed
    ctrl.state = "locking"
    ctrl.update_gaze([], {"x": 0.5, "y": 0.0})
    assert ctrl.aimer.yaw < 0


def test_blocklist_is_word_bounded():
    assert blocklisted("You look like an old man with that tie") == ["old man"]
    assert blocklisted("A black jacket and a short commute") == []
    assert blocklisted("That fat stack of stickers") == ["fat"]


async def _subscribe(ctrl: DemoController) -> "asyncio.Queue[Any]":
    return ctrl.subscribe(asyncio.get_running_loop())


async def _drain_until_idle(queue: "asyncio.Queue[Any]", seen: List[str]) -> None:
    started = False
    while True:
        event = await asyncio.wait_for(queue.get(), timeout=3)
        if event["type"] != "state":
            continue
        seen.append(event["state"])
        if event["state"] != "idle":
            started = True
        elif started:
            return

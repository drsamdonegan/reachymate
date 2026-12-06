"""GPT-Live handler: playback gate, delegated tools and performances, with a fake connection."""

import asyncio
import base64
import sys
import types

import pytest

pytest.importorskip("fastrtc")
pytest.importorskip("scipy")

# The real tool registry imports the robot SDK; a stub keeps these tests hardware-free.
_calls: list[tuple[str, str]] = []


async def _dispatch(name, args, deps):
    _calls.append((name, args))
    return {"status": f"{name} ok"}


_core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
_core.ToolDependencies = object
_core.dispatch_tool_call = _dispatch
_core.get_tool_specs = lambda exclude=[]: [
    {"type": "function", "name": n, "description": n, "parameters": {"type": "object", "properties": {}}}
    for n in ("dance", "play_emotion", "camera", "do_nothing")
    if n not in exclude
]
sys.modules.setdefault("reachy_mini_conversation_app.tools", types.ModuleType("reachy_mini_conversation_app.tools"))
sys.modules["reachy_mini_conversation_app.tools.core_tools"] = _core

from reachy_mini_conversation_app import openai_live as L  # noqa: E402
from reachy_mini_conversation_app.demo import is_addressed  # noqa: E402


class FakeConn:
    def __init__(self):
        self.sent = []

    async def send(self, ev):
        self.sent.append(ev)

    def types(self):
        return [e["type"] for e in self.sent]


class FakeDemo:
    def should_respond(self, text):
        return is_addressed(text)


class Deps:
    head_wobbler = None


def make(demo=True):
    h = L.OpenaiLiveHandler(Deps())
    h.connection = FakeConn()
    h.demo = FakeDemo() if demo else None
    return h


def chunk(n=480):
    return base64.b64encode(b"\x01\x00" * n).decode()


def test_session_config_shape():
    s = L.build_live_session_config(demo=True)
    assert s["model"].startswith("gpt-live")
    assert s["audio"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert s["audio"]["output"]["voice"] in L.LIVE_VOICES
    names = [t["name"] for t in s["delegation"]["responses"]["tools"]]
    assert "camera" not in names and "dance" in names
    assert "Reachy" in s["instructions"]


@pytest.mark.asyncio
async def test_unprompted_speech_is_muted_in_show_mode():
    h = make()
    await h._on_audio(chunk())
    assert h.output_queue.empty()


@pytest.mark.asyncio
async def test_speech_plays_after_name_and_without_show():
    h = make()
    h._on_input_text("hey ")
    h._on_input_text("Reachy, can you dance")
    await h._on_audio(chunk())
    assert not h.output_queue.empty()

    plain = make(demo=False)
    await plain._on_audio(chunk())
    assert not plain.output_queue.empty()


@pytest.mark.asyncio
async def test_tools_only_run_when_addressed():
    _calls.clear()
    h = make()
    conn = h.connection
    await h._on_backend_event(
        conn,
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c1", "name": "dance", "arguments": "{}"},
        },
    )
    await h._on_backend_event(conn, {"type": "response.completed"})
    await asyncio.gather(*h._call_tasks)
    assert _calls == []
    assert conn.types() == ["response.item.create", "response.create"]
    assert "ignored" in conn.sent[0]["item"]["output"]

    conn.sent.clear()
    h._on_input_text("Reachy dance please")
    await h._on_backend_event(
        conn,
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c2", "name": "dance", "arguments": "{}"},
        },
    )
    await h._on_backend_event(conn, {"type": "response.completed"})
    await asyncio.gather(*h._call_tasks)
    assert _calls == [("dance", "{}")]
    assert conn.sent[0]["item"]["call_id"] == "c2"


@pytest.mark.asyncio
async def test_performance_cues_line_and_ends_on_silence(monkeypatch):
    monkeypatch.setattr(L, "SPEECH_END_GAP_S", 0.2)
    h = make()
    h._clear_queue = lambda: None

    async def fake_line(**kw):
        return "Nice lanyard."

    h.write_line = fake_line
    captions = []
    watcher = asyncio.create_task(h._watch_performance())
    task = asyncio.create_task(
        h.perform(mode="roast", image_b64="abc", angle="outfit", avoid=[], on_caption=captions.append)
    )
    await asyncio.sleep(0.05)
    cue = h.connection.sent[-1]
    assert cue["type"] == "session.instructions.append" and "Nice lanyard." in cue["content"]
    assert cue["delegation_id"] is None
    await h._on_audio(chunk())
    h._on_output_text("Nice ")
    h._on_output_text("lanyard.")
    result = await asyncio.wait_for(task, 2)
    watcher.cancel()
    assert result == "Nice lanyard."
    assert "".join(captions) == "Nice lanyard."
    assert not h.output_queue.empty()
    # After the act, unprompted chatter is muted again.
    while not h.output_queue.empty():
        h.output_queue.get_nowait()
    await h._on_audio(chunk())
    assert h.output_queue.empty()


@pytest.mark.asyncio
async def test_performance_fails_if_never_spoken(monkeypatch):
    monkeypatch.setattr(L, "SPEECH_START_TIMEOUT_S", 0.2)
    h = make()

    async def fake_line(**kw):
        return "Line."

    h.write_line = fake_line
    watcher = asyncio.create_task(h._watch_performance())
    with pytest.raises(RuntimeError, match="did not start"):
        await asyncio.wait_for(h.perform(mode="toast", image_b64="x", angle="a", avoid=[], on_caption=print), 2)
    watcher.cancel()
    assert h._perf is None

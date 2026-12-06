"""Run with: uv run pytest roastmate/tests -q"""

from __future__ import annotations

from fastapi.testclient import TestClient

from roastmate.camera import OpenCvSource, ReachySdkSource, make_source
from roastmate.server import Box, create_app, look_direction

TARGET = {"id": 7, "box": {"x": 0.4, "y": 0.2, "w": 0.2, "h": 0.6}, "lost": False, "pinned": False}


def test_index_and_static_files_are_served():
    client = TestClient(create_app())
    assert "Roast me" in client.get("/").text
    assert client.get("/static/tracker.js").status_code == 200


def test_config_without_server_camera():
    config = TestClient(create_app()).get("/api/config").json()
    assert config["serverCamera"] is None
    assert {"bundle", "wasm", "model", "local"} <= set(config["detector"])
    assert TestClient(create_app()).get("/stream.mjpg").status_code == 404


def test_action_without_anyone_in_view_is_refused():
    body = TestClient(create_app()).post("/api/action", json={"mode": "roast"}).json()
    assert body["ok"] is False


def test_action_echoes_target_and_look_direction():
    client = TestClient(create_app())
    body = client.post("/api/action", json={"mode": "toast", "target": TARGET, "people": 3}).json()
    assert body["ok"] is True and body["stub"] is True
    assert body["target"]["id"] == 7
    assert body["look"] == {"x": 0.0, "y": -0.36}


def test_action_rejects_unknown_mode():
    assert TestClient(create_app()).post("/api/action", json={"mode": "boast"}).status_code == 422


def test_tracking_socket_feeds_target_endpoint_and_buttons():
    app = create_app()
    client = TestClient(app)
    with client.websocket_connect("/ws/tracking") as socket:
        socket.send_json({"people": 2, "target": TARGET})
        socket.send_json({"people": 2, "target": TARGET})  # round trip so the first is processed
        seen = client.get("/api/target").json()
        assert seen["people"] == 2
        assert seen["target"]["id"] == 7
        assert seen["target"]["look"]["x"] == 0.0
        assert client.post("/api/action", json={"mode": "roast"}).json()["ok"] is True
    assert client.get("/api/target").json()["target"] is None


def test_look_direction_signs():
    left_high = look_direction(Box(x=0.0, y=0.0, w=0.2, h=0.5))
    assert left_high["x"] < 0 and left_high["y"] < 0
    right = look_direction(Box(x=0.8, y=0.3, w=0.2, h=0.6))
    assert right["x"] > 0


def test_make_source_parses_camera_argument():
    assert make_source("browser") is None
    assert isinstance(make_source("reachy"), ReachySdkSource)
    assert make_source("2").target == 2
    source = make_source("clips/rehearsal.mp4")
    assert isinstance(source, OpenCvSource) and source.target == "clips/rehearsal.mp4"


def test_brain_mode_forwards_action_with_photo_and_maps_errors(monkeypatch):
    from roastmate import brain as brain_mod

    sent = {}

    async def fake_post(self, path, body, *, timeout=None, quiet=False):
        sent[path] = body
        if path == "/demo/perform":
            return (409, {"error": "busy"}) if body["mode"] == "toast" else (202, {"ok": True, "id": 3})
        return 200, {"ok": True}

    monkeypatch.setattr(brain_mod.BrainClient, "_post", fake_post)
    monkeypatch.setattr(brain_mod.BrainClient, "start", lambda self: None)
    with TestClient(create_app(brain_url="http://127.0.0.1:9")) as client:
        assert client.get("/api/config").json()["brain"]["url"] == "http://127.0.0.1:9"
        missing = client.post("/api/action", json={"mode": "roast", "target": TARGET})
        assert missing.status_code == 422
        ok = client.post("/api/action", json={"mode": "roast", "target": TARGET, "image": "aGk="}).json()
        assert ok["ok"] and ok["id"] == 3
        assert sent["/demo/perform"]["image_b64"] == "aGk="
        assert sent["/demo/perform"]["look"] == {"x": 0.0, "y": -0.36}
        busy = client.post("/api/action", json={"mode": "toast", "target": TARGET, "image": "aGk="}).json()
        assert not busy["ok"] and "busy" in busy["message"]
        assert client.post("/api/listening", json={"mode": "push", "talking": True}).json()["ok"]
        assert sent["/demo/listening"] == {"mode": "push", "talking": True}
        assert client.post("/api/listening", json={"mode": "loud"}).status_code == 422


def test_people_for_gaze_skips_lost_tracks():
    from roastmate.server import people_for_gaze

    people = people_for_gaze(
        [
            {"box": {"x": 0.4, "y": 0.2, "w": 0.2, "h": 0.6}, "lost": False},
            {"box": {"x": 0.0, "y": 0.0, "w": 0.1, "h": 0.1}, "lost": True},
        ]
    )
    assert people == [{"x": 0.0, "y": -0.36, "size": 0.3464}]

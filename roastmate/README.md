# Roastmate: Roast me / Toast me

A conference demo for Reachy Mini. Two big buttons on the left, Reachy's camera on the right, and corner-bracket tracking on every person in view. One person is the target (green brackets); the lock stays on them until they have really left.

With the brain attached (v2), Reachy's head follows the locked person, the buttons send a photo of them to GPT realtime, and Reachy speaks the roast or toast out loud while the caption appears under the video. Between acts Reachy glances around the room in silence and only answers voice commands that start with its name ("Reachy, dance").

## Run the full show (robot + voice)

```sh
scripts/demo.sh            # daemon :8000, brain :7860, Roastmate :8765
scripts/demo.sh --check    # checks install, robot and emotion names, then exits
```

The first run creates `.venv-demo` from `requirements-demo.txt`. It needs `OPENAI_API_KEY` in the environment or `.env`. Extra brain flags go after `--`, for example `scripts/demo.sh -- --idle-interval 60`. Logs land in `data/demo-logs/`. Ctrl-C stops everything and sends Reachy to sleep.

Voice: GPT-Live (`gpt-live-1.1`) by default. GPT-Live can't see images, so a vision model (`LIVE_BACKEND_MODEL`, default `gpt-5.6-luna`) writes each roast or toast from the photo and GPT-Live performs it. Settings, in the environment or `.env`: `LIVE_MODEL`, `LIVE_BACKEND_MODEL`, `LIVE_LINE_MODEL` (line writer only), `LIVE_VOICE` (default `cedar`). For the older Realtime API voice run `scripts/demo.sh -- --voice realtime` (uses `MODEL_NAME`).

How the brain behaves:

- **Idle:** no speech. GPT-Live speaks when it likes, so Reachy's speaker only plays its audio during an act or for 12 s after someone says "Reachy". Every ~45 s Reachy glances at someone in view or at a random spot. Voice is ignored unless the transcript names Reachy (or push-to-talk is on), then it obeys: dance, emotions, look somewhere, stop.
- **Roast / Toast:** the target's crop goes to the model with a brief (`src/reachy_mini_conversation_app/prompts/*_brief.txt`). Sequence: sizing-up emotion, head locks on, line is spoken with captions, closing emotion, 2 s cooldown. The mic is closed throughout so Reachy does not hear itself.
- **Safety:** briefs forbid comments on body, age, race, religion, disability and similar; a blocklist logs any slip. A second press while busy says "one at a time".

## Run only the interface

```sh
uv run python -m roastmate
```

That opens <http://localhost:8765>. Allow camera access when the browser asks.

- **Reachy Mini Lite (USB):** nothing else to do. The robot's camera is a normal USB webcam, and the page picks the camera whose name contains "Reachy" on its own.
- **No robot plugged in:** the page falls back to the default webcam, so the whole demo can be rehearsed on a laptop.
- **Wrong camera:** use the picker at the bottom right of the video. The choice is remembered.
- **Wireless Reachy, or the camera is only reachable through the SDK:** start the daemon, then run `uv run python -m roastmate --camera reachy`. Frames then come from `ReachyMini().media.get_frame()` and are relayed to the page. This needs the `reachy` and `vision` extras.
- **Rehearse with a recording:** `--camera path/to/clip.mp4` loops a video file. `--camera 1` relays OpenCV camera index 1.

Use Chrome or Edge. The first start downloads the detector (about 37 MB) into `roastmate/static/vendor/`; after that the demo needs no internet. Run it once before going to the venue, or fetch explicitly with `uv run python -m roastmate.assets`.

Other flags: `--port 8765`, `--host 127.0.0.1`, `--no-open`, `--no-fetch`.

### On stage

| Key | Action |
| --- | --- |
| `R` / `T` | Roast me / Toast me |
| Click a person | Pin the lock on them |
| `Esc` or click empty space | Back to automatic target selection |
| `X` | Stop the current performance |
| `M` | Mic mode: say "Reachy…" / hold Space to talk / off |
| `Space` (hold) | Push to talk, in that mic mode |
| `F` | Full screen |

The chip at the top right shows people in view, detection rate, time per detection and whether the detector runs on the GPU or CPU. On an Apple Silicon Mac expect the camera's full frame rate.

## How it works

```
Reachy camera ──► browser <video> ──► MediaPipe ObjectDetector (WebGL / WASM)
                                          │ person boxes, every frame
                                          ▼
                                    PersonTracker (tracker.js)
                                          │ tracks + sticky target
                       ┌──────────────────┼──────────────────┐
                       ▼                  ▼                  ▼
                 canvas overlay     /ws/tracking        /api/action
                (corner brackets)  (target → server)   (button stub)
```

**Detection runs in the browser,** on the same machine the robot is plugged into. Video never makes a round trip through a server, so the brackets stay glued to people: the page shows the camera at native frame rate and detects on each new frame. The model is EfficientDet-Lite0 (person class only) through MediaPipe Tasks Vision. The page starts on the GPU, times the first detections, and moves to the CPU if the GPU turns out to be slower (software rendering). Force one with `?delegate=gpu` or `?delegate=cpu`.

**Brackets glide.** Each track is smoothed when a detection arrives, and the overlay eases toward it on every display frame, so boxes move at 60 Hz even when detection is slower. A person must be seen on three frames before they are drawn, which removes single-frame flicker.

**Target selection.** With no target, the tracker picks the person with the best score of size (a stand-in for closeness) times how central they are. They must have been tracked for 450 ms and be big enough to be plausibly at the booth.

**Stickiness.** Once chosen, the target is never out-scored by anyone else:

- Somebody walking through already has their own track, which matches their detection far better than the target's, so they keep their own identity and cannot inherit the lock.
- While the target is hidden, their brackets turn amber and hold position ("HOLDING 2.1s").
- A weak overlap is only accepted for the target if it also looks like them. The tracker keeps a small colour signature of the target's torso, and only learns it while nobody overlaps them.
- When they reappear near where they were, the lock snaps back. The search radius grows the longer they are gone.
- Only after 3 s missing is the target released and a new person picked.

All thresholds are in `DEFAULTS` at the top of `static/tracker.js`. The ones most likely to need tuning at the venue are `holdMs` (3000), `centreWeight` (0.65) and `minTargetSize` (0.12).

**Server.** `server.py` is a small FastAPI app. The page streams its tracking state to `/ws/tracking` about 15 times a second; `GET /api/target` returns the current target with a `look` offset (x, y in [-1, 1] from the image centre, aimed at the head). `POST /api/action` is the button stub: it logs the request and returns the target and look offset. That is the hook for the next step.

## Tests

```sh
node --test roastmate/tests/tracker.test.mjs   # tracking and stickiness logic
uv run pytest roastmate/tests -q               # server
```

Verified without hardware: the tracker tests, the server tests, and an end-to-end run in headless Chromium against a synthetic clip (through both a fake webcam and `--camera clip.mp4`) covering lock-on, a passer-by crossing in front, the target leaving and the re-pick. Not yet verified: a physical Reachy Mini, including `--camera reachy`.

## Background

- **Mondo Robotics' Beni** draws a box on people in its live view; you tap yourself and the box turns green once tracking locks. This demo copies that language (white brackets for everyone, green for the lock, click to pick) and adds automatic selection so nobody has to tap. Beni's own tracking pipeline is not public.
- **Reachy Mini camera:** the SDK exposes frames as `mini.media.get_frame()` (BGR `uint8` array); `media_backend="no_media"` makes the daemon release the camera for direct use. On the Lite the camera is a USB webcam named "Reachy Mini Camera", which is what the browser opens. The daemon also has built-in face tracking (`start_head_tracking()`), a candidate for the look-at step.

## Third-party

MediaPipe Tasks Vision 1.3.0 and the EfficientDet-Lite0 model are Apache-2.0, downloaded at first run with pinned checksums and not committed to this repository.

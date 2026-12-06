"""Optional server-side camera sources, relayed to the browser as MJPEG.

The browser normally opens Reachy Mini's USB camera itself (it is a standard
webcam on Reachy Mini Lite). These sources exist for the cases where it cannot:
a wireless Reachy whose camera is only reachable through the SDK, or a daemon
that already owns the camera.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Protocol

import numpy as np

logger = logging.getLogger(__name__)

MAX_STREAM_WIDTH = 960
JPEG_QUALITY = 80


class FrameSource(Protocol):
    label: str

    def open(self) -> None: ...
    def read(self) -> np.ndarray | None: ...
    def close(self) -> None: ...


class ReachySdkSource:
    """Frames from ``ReachyMini().media.get_frame()`` via the running daemon."""

    label = "Reachy (SDK stream)"

    def __init__(self, media_backend: str = "default") -> None:
        self.media_backend = media_backend
        self._mini: Any | None = None

    def open(self) -> None:
        from reachy_mini import ReachyMini

        self._mini = ReachyMini(media_backend=self.media_backend)

    def read(self) -> np.ndarray | None:
        return None if self._mini is None else self._mini.media.get_frame()

    def close(self) -> None:
        mini, self._mini = self._mini, None
        if mini is None:
            return
        try:
            mini.media.close()
        finally:
            mini.client.disconnect()


class OpenCvSource:
    """A local camera index, or a video file that loops (handy for rehearsals)."""

    def __init__(self, target: int | str) -> None:
        self.target = target
        self.label = f"Camera {target}" if isinstance(target, int) else f"Video file {target}"
        self._capture: Any | None = None
        self._frame_interval = 0.0
        self._next_frame_at = 0.0

    def open(self) -> None:
        import cv2

        capture = cv2.VideoCapture(self.target)
        if not capture.isOpened():
            capture.release()
            raise RuntimeError(f"Could not open {self.label}")
        if isinstance(self.target, int):
            capture.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        else:
            fps = capture.get(cv2.CAP_PROP_FPS) or 30.0
            self._frame_interval = 1.0 / max(1.0, fps)
        self._capture = capture

    def read(self) -> np.ndarray | None:
        import cv2

        capture = self._capture
        if capture is None:
            return None
        if self._frame_interval:  # pace a file at its own frame rate
            delay = self._next_frame_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self._next_frame_at = max(self._next_frame_at, time.monotonic() - 1.0) + self._frame_interval
        ok, frame = capture.read()
        if not ok and self._frame_interval:
            capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = capture.read()
        return frame if ok else None

    def close(self) -> None:
        capture, self._capture = self._capture, None
        if capture is not None:
            capture.release()


def make_source(spec: str) -> FrameSource | None:
    """``browser`` → no server camera; ``reachy`` → SDK; a number → device index; else a file path."""

    spec = spec.strip()
    if spec in {"", "browser", "none"}:
        return None
    if spec == "reachy":
        return ReachySdkSource()
    if spec.isdigit():
        return OpenCvSource(int(spec))
    return OpenCvSource(spec)


class CameraRelay:
    """Reads a source on a background thread and keeps only the newest JPEG."""

    def __init__(self, source: FrameSource) -> None:
        self.source = source
        self.error: str | None = None
        self._jpeg: bytes | None = None
        self._sequence = 0
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def label(self) -> str:
        return self.source.label

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="roastmate-camera", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)

    def wait_for_frame(self, after: int, timeout: float = 1.0) -> tuple[int, bytes | None]:
        """Block until a frame newer than ``after`` exists, or the timeout passes."""

        with self._condition:
            self._condition.wait_for(lambda: self._sequence > after, timeout=timeout)
            return self._sequence, self._jpeg

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                import cv2  # from the `vision` extra; reported in the UI if missing

                self.source.open()
                self.error = None
                logger.info("Camera relay started: %s", self.label)
                failures = 0
                while not self._stop.is_set():
                    frame = self.source.read()
                    if frame is None:
                        failures += 1
                        if failures > 100:
                            raise RuntimeError("camera stopped returning frames")
                        time.sleep(0.02)
                        continue
                    failures = 0
                    height, width = frame.shape[:2]
                    if width > MAX_STREAM_WIDTH:
                        scale = MAX_STREAM_WIDTH / width
                        frame = cv2.resize(frame, (MAX_STREAM_WIDTH, round(height * scale)))
                    ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
                    if not ok:
                        continue
                    with self._condition:
                        self._jpeg = encoded.tobytes()
                        self._sequence += 1
                        self._condition.notify_all()
            except Exception as exc:
                self.error = str(exc)
                logger.warning("Camera relay error (%s); retrying in 2 s", exc)
            finally:
                try:
                    self.source.close()
                except Exception:
                    logger.debug("Camera close failed", exc_info=True)
            self._stop.wait(2.0)

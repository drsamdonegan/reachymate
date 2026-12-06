"""Download the in-browser detector (MediaPipe Tasks Vision + EfficientDet-Lite0) once.

The files are cached in ``roastmate/static/vendor`` so the demo keeps working
with no internet at the venue. Nothing here is imported by the browser from a
CDN unless this download has never succeeded.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import tarfile
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

VENDOR_DIR = Path(__file__).parent / "static" / "vendor"

TASKS_VISION_VERSION = "1.3.0"
TASKS_VISION_URL = (
    f"https://registry.npmjs.org/@mediapipe/tasks-vision/-/tasks-vision-{TASKS_VISION_VERSION}.tgz"
)
TASKS_VISION_SHA512 = (
    "o6WLaHNBATRfbPJxK/gtsE8qpl4FWyyXNnDBERwRWymZ7Ep+/IcDdvj9hq0OYxotTgW1g8c2HCPRJwkFRVD1qA=="
)
# Only these members of the npm package are needed at runtime.
TASKS_VISION_FILES = {
    "package/vision_bundle.mjs": "vision_bundle.mjs",
    "package/wasm/vision_wasm_internal.js": "wasm/vision_wasm_internal.js",
    "package/wasm/vision_wasm_internal.wasm": "wasm/vision_wasm_internal.wasm",
    "package/wasm/vision_wasm_module_internal.js": "wasm/vision_wasm_module_internal.js",
    "package/wasm/vision_wasm_module_internal.wasm": "wasm/vision_wasm_module_internal.wasm",
    "package/LICENSE": "LICENSE.mediapipe",
}

MODEL_NAME = "efficientdet_lite0.tflite"
MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/object_detector/"
    "efficientdet_lite0/float16/1/efficientdet_lite0.tflite"
)
MODEL_SHA256 = "4b59100025bea1235a84c1038879a6cccc9f6c49f5e41144e91e74d99e780993"

# Used by the browser only when the local copy is missing.
CDN_FALLBACK = {
    "bundle": f"https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@{TASKS_VISION_VERSION}/vision_bundle.mjs",
    "wasm": f"https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@{TASKS_VISION_VERSION}/wasm",
    "model": MODEL_URL,
}
LOCAL = {
    "bundle": "/static/vendor/vision_bundle.mjs",
    "wasm": "/static/vendor/wasm",
    "model": f"/static/vendor/{MODEL_NAME}",
}


def _required_files() -> list[Path]:
    return [VENDOR_DIR / name for name in TASKS_VISION_FILES.values()] + [VENDOR_DIR / MODEL_NAME]


def assets_present() -> bool:
    return all(path.is_file() and path.stat().st_size > 0 for path in _required_files())


def _download(url: str) -> bytes:
    logger.info("Downloading %s", url)
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 - pinned https URLs
        return response.read()


def fetch_assets(*, force: bool = False) -> bool:
    """Make sure the detector files are on disk. Returns True when they are."""

    if assets_present() and not force:
        return True
    try:
        VENDOR_DIR.mkdir(parents=True, exist_ok=True)

        package = _download(TASKS_VISION_URL)
        digest = base64.b64encode(hashlib.sha512(package).digest()).decode()
        if digest != TASKS_VISION_SHA512:
            raise RuntimeError("tasks-vision package failed its integrity check")
        with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as archive:
            for member, target in TASKS_VISION_FILES.items():
                source = archive.extractfile(member)
                if source is None:
                    raise RuntimeError(f"{member} missing from tasks-vision package")
                destination = VENDOR_DIR / target
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(source.read())

        model = _download(MODEL_URL)
        if hashlib.sha256(model).hexdigest() != MODEL_SHA256:
            raise RuntimeError("detector model failed its integrity check")
        (VENDOR_DIR / MODEL_NAME).write_bytes(model)
    except Exception as exc:  # network failures must not stop the demo from starting
        logger.warning("Could not cache detector files locally (%s); the browser will use the CDN", exc)
        return False
    logger.info("Detector files cached in %s", VENDOR_DIR)
    return True


def detector_urls() -> dict[str, str | bool]:
    local = assets_present()
    return {**(LOCAL if local else CDN_FALLBACK), "local": local}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(0 if fetch_assets(force=True) else 1)

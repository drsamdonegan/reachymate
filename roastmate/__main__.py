"""Run the demo: ``python -m roastmate``."""

from __future__ import annotations

import argparse
import logging
import threading
import webbrowser

import uvicorn

from roastmate.assets import fetch_assets
from roastmate.camera import CameraRelay, make_source
from roastmate.server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m roastmate",
        description="Roast me / Toast me demo with live person tracking on Reachy's camera.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--camera",
        default="browser",
        help=(
            "browser (default): the page opens the camera itself, preferring one named 'Reachy'. "
            "reachy: relay frames from the Reachy Mini SDK. "
            "A number: relay that OpenCV camera index. A path: loop a video file."
        ),
    )
    parser.add_argument(
        "--brain",
        default=None,
        metavar="URL",
        help="voice app in --demo mode, e.g. http://127.0.0.1:7860 (without it the buttons are a stub)",
    )
    parser.add_argument("--no-fetch", action="store_true", help="do not download the detector files")
    parser.add_argument("--no-open", action="store_true", help="do not open a browser window")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.no_fetch:
        fetch_assets()

    source = make_source(args.camera)
    relay = CameraRelay(source) if source is not None else None
    if relay is not None:
        relay.start()

    url = f"http://{'localhost' if args.host in {'127.0.0.1', '0.0.0.0'} else args.host}:{args.port}"
    if not args.no_open:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    print(f"\n  Roastmate is running at {url}\n")
    try:
        uvicorn.run(
            create_app(relay, brain_url=args.brain), host=args.host, port=args.port, log_level="warning"
        )
    finally:
        if relay is not None:
            relay.stop()


if __name__ == "__main__":
    main()

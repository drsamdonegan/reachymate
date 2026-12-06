#!/usr/bin/env bash
# One command for the roast/toast show:
#   Reachy daemon (:8000) -> brain with GPT realtime voice (:7860) -> Roastmate UI (:8765)
# Usage: scripts/demo.sh [--check] [--no-open] [-- extra brain args]
# Ctrl-C stops everything this script started and puts Reachy to sleep.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"
VENV="$ROOT/.venv-demo"
PY="$VENV/bin/python"
LOGS="$ROOT/data/demo-logs"
mkdir -p "$LOGS"

CHECK=0; OPEN="" ; BRAIN_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) CHECK=1 ;;
    --no-open) OPEN="--no-open" ;;
    --) shift; BRAIN_ARGS=("$@"); break ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
  shift
done

say() { printf '\033[1;35m[demo]\033[0m %s\n' "$*"; }
port_open() { nc -z 127.0.0.1 "$1" >/dev/null 2>&1; }
wait_port() { for _ in $(seq 1 "${2:-60}"); do port_open "$1" && return 0; sleep 1; done; return 1; }

# 1. Brain venv
if [[ ! -x "$PY" ]]; then
  say "Creating $VENV (first run only)"
  uv venv --python 3.12 "$VENV"
  uv pip install --python "$PY" -r requirements-demo.txt
fi
if ! "$PY" -c "import fastrtc, reachy_mini, openai" 2>/dev/null; then
  uv pip install --python "$PY" -r requirements-demo.txt
fi
export PYTHONPATH="$ROOT/src:$ROOT${PYTHONPATH:+:$PYTHONPATH}"

# 2. Key
if [[ -z "${OPENAI_API_KEY:-}" ]] && ! grep -qs '^OPENAI_API_KEY=.\+' .env src/reachy_mini_conversation_app/.env; then
  say "OPENAI_API_KEY is not set (env or .env). The brain needs it for the voice."; exit 1
fi

PIDS=()
cleanup() {
  say "Stopping…"
  for p in "${PIDS[@]:-}"; do [[ -n "$p" ]] && kill "$p" 2>/dev/null || true; done
  sleep 1
  curl -s -X POST "http://127.0.0.1:8000/api/move/play/goto_sleep" >/dev/null 2>&1 || true
  for p in "${PIDS[@]:-}"; do [[ -n "$p" ]] && kill -9 "$p" 2>/dev/null || true; done
  say "Done. Logs are in $LOGS"
}
trap cleanup EXIT INT TERM

# 3. Daemon
if port_open 8000; then
  say "Reachy daemon already running on :8000"
else
  say "Starting Reachy daemon"
  "$VENV/bin/reachy-mini-daemon" --headless --fastapi-host 127.0.0.1 ${DAEMON_ARGS:-} >"$LOGS/daemon.log" 2>&1 & PIDS+=($!)
  wait_port 8000 40 || { say "Daemon did not come up. See $LOGS/daemon.log"; exit 1; }
fi
curl -s -X POST "http://127.0.0.1:8000/api/daemon/start?wake_up=true" >/dev/null 2>&1 || true

if [[ $CHECK == 1 ]]; then
  say "Checks:"
  "$PY" - <<'P'
from reachy_mini.motion.recorded_move import RecordedMoves
import reachy_mini, openai
print("  reachy_mini", getattr(reachy_mini, "__version__", "?"), "openai", openai.__version__)
moves = RecordedMoves("pollen-robotics/reachy-mini-emotions-library").list_moves()
print("  emotions:", len(moves))
from reachy_mini_conversation_app.demo import CLOSING_EMOTIONS, SIZING_UP_EMOTIONS
for m in sorted(set(CLOSING_EMOTIONS) | set(SIZING_UP_EMOTIONS)):
    print("   ", "ok " if m in moves else "MISSING", m)
P
  exit 0
fi

# 4. Brain
if port_open 7860; then say "Something is already on :7860. Stop it first."; exit 1; fi
say "Starting the brain (GPT realtime voice)"
"$PY" -m reachy_mini_conversation_app.main --demo "${BRAIN_ARGS[@]}" >"$LOGS/brain.log" 2>&1 & PIDS+=($!)
wait_port 7860 90 || { say "Brain did not come up. See $LOGS/brain.log"; exit 1; }
for _ in $(seq 1 30); do curl -sf http://127.0.0.1:7860/demo/state >/dev/null && break; sleep 1; done

# 5. Roastmate
say "Starting Roastmate on http://localhost:8765"
"$PY" -m roastmate --brain http://127.0.0.1:7860 $OPEN >"$LOGS/roastmate.log" 2>&1 & PIDS+=($!)
say "Running. Ctrl-C to stop. Tail logs: tail -f $LOGS/*.log"
wait

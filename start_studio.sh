#!/usr/bin/env bash
set -euo pipefail

# Unleash-Agent Studio Launcher (macOS / Linux)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
export PYTHONPATH="$SCRIPT_DIR"

echo "====================================================================="
echo "  Unleash-Agent Studio — Autonomous Workstation & Engineering Runtime"
echo "====================================================================="

# 1. Prefer project virtualenv if present
if [ -x "$SCRIPT_DIR/venv/bin/python" ]; then
    PY_BIN="$SCRIPT_DIR/venv/bin/python"
elif [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
    PY_BIN="$SCRIPT_DIR/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PY_BIN="$(command -v python3)"
elif command -v python >/dev/null 2>&1; then
    PY_BIN="$(command -v python)"
else
    echo "[ERROR] Python 3.10+ not found in PATH or ./venv."
    exit 1
fi
echo "[OK] Python runtime: $PY_BIN"

# 2. Pre-flight Ollama Check (optional if using cloud providers)
if command -v ollama >/dev/null 2>&1; then
    if ! pgrep -x "ollama" >/dev/null 2>&1; then
        echo "[*] Starting local Ollama daemon..."
        nohup ollama serve >/dev/null 2>&1 &
        sleep 2
    else
        echo "[OK] Ollama daemon is already running."
    fi
fi

# 3. Clean stale listener on port 8001 if present
if command -v lsof >/dev/null 2>&1; then
    STALE_PIDS="$(lsof -tiTCP:8001 -sTCP:LISTEN || true)"
    if [ -n "$STALE_PIDS" ]; then
        echo "[*] Freeing port 8001 (PIDs: $STALE_PIDS)..."
        kill -9 $STALE_PIDS >/dev/null 2>&1 || true
        sleep 1
    fi
fi

# 4. Open browser UI cleanly in background if desktop opener is available
(
    sleep 2
    if command -v open >/dev/null 2>&1; then
        open "http://localhost:8001" >/dev/null 2>&1 || true
    elif command -v xdg-open >/dev/null 2>&1; then
        xdg-open "http://localhost:8001" >/dev/null 2>&1 || true
    fi
) &

echo "[*] Booting FastAPI Runtime on http://localhost:8001 ..."
exec "$PY_BIN" -m uvicorn backend.api.main:app --host 127.0.0.1 --port 8001 --reload

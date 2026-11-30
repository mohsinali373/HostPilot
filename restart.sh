#!/usr/bin/env bash
# ==============================================================================
# HostPilot - Quick Service Restart
# ==============================================================================
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PORT="${1:-${PORT:-5005}}"
HOST="${HOST:-127.0.0.1}"

echo "===================================================================="
echo "   RESTARTING HOSTPILOT"
echo "===================================================================="

# 1. Identify Python binary
PYTHON_BIN=""
if [ -f "$SCRIPT_DIR/venv/bin/python" ]; then
    PYTHON_BIN="$SCRIPT_DIR/venv/bin/python"
elif [ -f "$SCRIPT_DIR/venv/Scripts/python.exe" ]; then
    PYTHON_BIN="$SCRIPT_DIR/venv/Scripts/python.exe"
else
    for cmd in python3.14 python3.13 python3.12 python3.11 python3.10 python3 python; do
        if command -v "$cmd" >/dev/null 2>&1; then
            PYTHON_BIN="$cmd"
            break
        fi
    done
fi

if [ -z "$PYTHON_BIN" ]; then
    echo "[-] Python 3 not found! Run 'bash setup.sh' first."
    exit 1
fi

# Touch restart.txt for cPanel Passenger (if applicable)
mkdir -p "$SCRIPT_DIR/tmp"
touch "$SCRIPT_DIR/tmp/restart.txt"

# 2. Run Python setup orchestrator to terminate old process and start fresh
"$PYTHON_BIN" setup.py --restart --port "$PORT" --host "$HOST"

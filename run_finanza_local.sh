#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

echo "============================================================"
echo "  FINANZA DIGITAL BANKING PLATFORM — LOCAL LAUNCHER"
echo "============================================================"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    echo "[ERROR] python3 is not installed or not on PATH."
    exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
    echo "[*] Creating local Python virtual environment (.venv)..."
    "$PYTHON_BIN" -m venv .venv
fi

echo "[*] Installing / verifying dependencies from requirements.txt..."
.venv/bin/python -m pip install --upgrade pip -q
.venv/bin/python -m pip install -r requirements.txt

export USE_LOCAL_DB=true
export ENVIRONMENT=development

echo "[*] Starting Finanza FastAPI Server on http://127.0.0.1:8000 ..."
(
    sleep 3
    if command -v xdg-open >/dev/null 2>&1; then
        xdg-open "http://127.0.0.1:8000/signin" >/dev/null 2>&1 || true
    elif command -v open >/dev/null 2>&1; then
        open "http://127.0.0.1:8000/signin" >/dev/null 2>&1 || true
    fi
) &

exec .venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload

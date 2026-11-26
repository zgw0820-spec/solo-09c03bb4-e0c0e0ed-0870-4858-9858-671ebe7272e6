#!/usr/bin/env bash
# Run the key-flow self-tests. Uses ./.venv if present, otherwise the current
# interpreter when it already has fastapi + httpx.
set -euo pipefail
cd "$(dirname "$0")/.."

PY=python3
if [[ -x .venv/bin/python ]]; then
  PY=.venv/bin/python
elif ! python3 -c "import fastapi, httpx" >/dev/null 2>&1; then
  echo ">> creating .venv and installing requirements-dev.txt"
  python3 -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -r requirements-dev.txt
  PY=.venv/bin/python
fi

exec "$PY" tests/selftest.py

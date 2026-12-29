#!/usr/bin/env bash
# Runs the whole test suite against its own local database (bankdb_test).
# Extra arguments go to pytest:  ./scripts/test.sh -k guild
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-.venv/bin/python}"
if [ ! -x "$PYTHON" ] && ! command -v "$PYTHON" >/dev/null; then
    echo "No Python at $PYTHON. Create it with:" >&2
    echo "  python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt" >&2
    exit 1
fi

docker compose up -d --wait db
exec "$PYTHON" -m pytest tests -rx "$@"

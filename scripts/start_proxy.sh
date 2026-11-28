#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -n "${PYTHON:-}" ]]; then
    PROXY_PYTHON="$PYTHON"
elif [[ -x "$PROJECT_DIR/.venv/bin/python" ]]; then
    PROXY_PYTHON="$PROJECT_DIR/.venv/bin/python"
elif [[ -x "$PROJECT_DIR/../.venv/bin/python" ]]; then
    PROXY_PYTHON="$PROJECT_DIR/../.venv/bin/python"
else
    PROXY_PYTHON="python3"
fi
cd "$PROJECT_DIR"
if ! "$PROXY_PYTHON" -c 'import flask, requests, dotenv' >/dev/null 2>&1; then
    echo "Missing Python dependencies. Create .venv and install requirements.txt (see README)." >&2
    exit 1
fi
exec "$PROXY_PYTHON" proxy_app.py

#!/usr/bin/env bash
# Phase 5: run the queue gateway on :8080 in front of the engine (plan.md Phase 5).
# Settings and keys come from ~/.config/m1model/gateway.env (see gateway/.env.example).
# First run creates the venv:  uv venv -p 3.12 gateway/.venv && uv pip install -p gateway/.venv/bin/python -r gateway/requirements.txt
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$HOME/.config/m1model/gateway.env}"
[[ -f "$ENV_FILE" ]] || { echo "missing $ENV_FILE (copy gateway/.env.example)" >&2; exit 1; }
set -a; source "$ENV_FILE"; set +a
cd "$ROOT/gateway"
exec "$ROOT/gateway/.venv/bin/python" -m uvicorn gateway:app \
  --host "${GATEWAY_HOST:-0.0.0.0}" --port "${GATEWAY_PORT:-8080}" \
  --timeout-keep-alive 75 --log-level info

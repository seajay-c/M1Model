#!/usr/bin/env bash
# Run SearXNG on 127.0.0.1:8888 (installed by scripts/install-searxng.sh).
set -euo pipefail
BASE="$HOME/services/searxng"
export SEARXNG_SETTINGS_PATH="${SEARXNG_SETTINGS_PATH:-$HOME/.config/m1model/searxng/settings.yml}"
cd "$BASE/src"
exec "$BASE/venv/bin/granian" --interface wsgi --host 127.0.0.1 --port 8888 \
  --workers 1 --blocking-threads 4 searx.webapp:app

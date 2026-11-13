#!/usr/bin/env bash
# Install or update SearXNG natively (no Docker) for the gateway's web_search tool.
# plan.md Phase 5b, research.md §7.5. No sudo needed. Re-run to update.
#   bash scripts/install-searxng.sh
# Then start it with scripts/start-searxng.sh, or as a service via scripts/install-services.sh.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BASE="$HOME/services/searxng"
SRC="$BASE/src"
VENV="$BASE/venv"
CONF_DIR="$HOME/.config/m1model/searxng"
PY="${PY:-/opt/homebrew/bin/python3.12}"

mkdir -p "$BASE" "$CONF_DIR"
if [[ -d "$SRC/.git" ]]; then
  git -C "$SRC" pull --ff-only
else
  git clone --depth 1 https://github.com/searxng/searxng.git "$SRC"
fi
echo "searxng commit: $(git -C "$SRC" rev-parse --short HEAD)"

[[ -x "$VENV/bin/python" ]] || "$PY" -m venv "$VENV"
"$VENV/bin/pip" install -q -U pip setuptools wheel pyyaml msgspec typing_extensions
"$VENV/bin/pip" install -q --use-pep517 --no-build-isolation -e "$SRC"
"$VENV/bin/pip" install -q granian

if [[ ! -f "$CONF_DIR/settings.yml" ]]; then
  secret="$(openssl rand -hex 32)"
  sed "s/__SECRET__/$secret/" "$ROOT/system/searxng-settings.yml" > "$CONF_DIR/settings.yml"
  chmod 600 "$CONF_DIR/settings.yml"
  echo "wrote $CONF_DIR/settings.yml"
else
  echo "kept existing $CONF_DIR/settings.yml (delete it to regenerate from system/searxng-settings.yml)"
fi
echo "done. start: bash $ROOT/scripts/start-searxng.sh"

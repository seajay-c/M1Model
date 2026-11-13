#!/usr/bin/env bash
# Install/refresh the engine, gateway and SearXNG LaunchAgents (plan.md Phases 5 and 5b). No sudo needed.
# They start at login (the server user auto-logs in) and restart if they crash.
# Usage: bash scripts/install-services.sh [--uninstall]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DOMAIN="gui/$(id -u)"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/logs"
labels=(local.m1model.engine local.m1model.gateway)
# SearXNG only once scripts/install-searxng.sh has run (or when uninstalling)
if [[ -x "$HOME/services/searxng/venv/bin/granian" || "${1:-}" == "--uninstall" ]]; then
  labels+=(local.m1model.searxng)
else
  echo "skipping local.m1model.searxng: run scripts/install-searxng.sh first"
fi
for label in "${labels[@]}"; do
  dst="$HOME/Library/LaunchAgents/$label.plist"
  launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
  if [[ "${1:-}" == "--uninstall" ]]; then rm -f "$dst"; echo "removed $label"; continue; fi
  cp "$ROOT/system/$label.plist" "$dst"
  plutil -lint "$dst" >/dev/null
  launchctl bootstrap "$DOMAIN" "$dst"
  echo "loaded $label"
done

#!/usr/bin/env bash
# Install/refresh the engine and gateway LaunchAgents (plan.md Phase 5). No sudo needed.
# They start at login (the server user auto-logs in) and restart if they crash.
# Usage: bash scripts/install-services.sh [--uninstall]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DOMAIN="gui/$(id -u)"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/logs"
for label in local.m1model.engine local.m1model.gateway; do
  dst="$HOME/Library/LaunchAgents/$label.plist"
  launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
  if [[ "${1:-}" == "--uninstall" ]]; then rm -f "$dst"; echo "removed $label"; continue; fi
  cp "$ROOT/system/$label.plist" "$dst"
  plutil -lint "$dst" >/dev/null
  launchctl bootstrap "$DOMAIN" "$dst"
  echo "loaded $label"
done

#!/usr/bin/env bash
# Install/refresh the engine, gateway, health-check and SearXNG LaunchAgents (plan.md Phases 5, 5b, 6). No sudo needed.
# They start at login (the server user auto-logs in) and restart if they crash.
# Usage: bash scripts/install-services.sh [--uninstall]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DOMAIN="gui/$(id -u)"
LOGS="$HOME/Library/Logs/llm"
mkdir -p "$HOME/Library/LaunchAgents" "$LOGS"
# Phase 6 moved logs from ~/logs; carry the old ones over once.
for f in engine gateway searxng; do
  if [[ -f "$HOME/logs/$f.log" && ! -f "$LOGS/$f.log" ]]; then mv "$HOME/logs/$f.log" "$LOGS/$f.log"; fi
done
labels=(local.m1model.engine local.m1model.gateway local.m1model.health)
# SearXNG only once scripts/install-searxng.sh has run (or when uninstalling)
if [[ -x "$HOME/services/searxng/venv/bin/granian" || "${1:-}" == "--uninstall" ]]; then
  labels+=(local.m1model.searxng)
else
  echo "skipping local.m1model.searxng: run scripts/install-searxng.sh first"
fi
for label in "${labels[@]}"; do
  dst="$HOME/Library/LaunchAgents/$label.plist"
  launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
  # bootout returns before the job is gone; bootstrapping too early fails with "5: Input/output error"
  for _ in $(seq 1 30); do launchctl print "$DOMAIN/$label" >/dev/null 2>&1 || break; /bin/sleep 1; done
  if [[ "${1:-}" == "--uninstall" ]]; then rm -f "$dst"; echo "removed $label"; continue; fi
  cp "$ROOT/system/$label.plist" "$dst"
  plutil -lint "$dst" >/dev/null
  launchctl bootstrap "$DOMAIN" "$dst"
  echo "loaded $label"
done

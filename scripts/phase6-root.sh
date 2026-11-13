#!/usr/bin/env bash
# Phase 6, the one part that needs root: the weekly-reboot LaunchDaemon.
# Usage: sudo bash scripts/phase6-root.sh [--uninstall]
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL=local.m1model.weeklyreboot
DST=/Library/LaunchDaemons/$LABEL.plist
BIN=/usr/local/libexec/m1model-weekly-reboot.sh
launchctl bootout "system/$LABEL" 2>/dev/null || true
for _ in $(seq 1 30); do launchctl print "system/$LABEL" >/dev/null 2>&1 || break; sleep 1; done
if [[ "${1:-}" == "--uninstall" ]]; then rm -f "$DST" "$BIN"; echo "removed $LABEL"; exit 0; fi
install -d -o root -g wheel -m 755 /usr/local/libexec
install -o root -g wheel -m 755 "$ROOT/scripts/weekly-reboot.sh" "$BIN"
install -o root -g wheel -m 644 "$ROOT/system/$LABEL.plist" "$DST"
plutil -lint "$DST" >/dev/null
launchctl bootstrap system "$DST"
echo "loaded $LABEL (Sundays 04:30, waits for an idle gateway). Dry run:"
DRY_RUN=1 WAIT_H=0 STEP_S=1 MIN_UPTIME_H=0 /bin/bash "$BIN"

#!/usr/bin/env bash
# Phase 2: raise the GPU wired-memory limit to 55 GB and persist it (plan.md Phase 2).
# Run on the Mac as m1max:  bash scripts/phase2-gpu-limit.sh
# Asks for your password once. Safe to re-run. Reboot afterwards and run with --check.
set -euo pipefail

LIMIT_MB=56320
LABEL=local.iogpu.wiredlimit
SRC="$(cd "$(dirname "$0")/.." && pwd)/system/$LABEL.plist"
DST="/Library/LaunchDaemons/$LABEL.plist"

check() {
  local cur; cur="$(sysctl -n iogpu.wired_limit_mb)"
  if [[ "$cur" == "$LIMIT_MB" ]]; then
    echo "OK: iogpu.wired_limit_mb=$cur ($((cur / 1024)) GB)"
  else
    echo "FAIL: iogpu.wired_limit_mb=$cur (want $LIMIT_MB)"; return 1
  fi
}

[[ "${1:-}" == "--check" ]] && { check; exit; }

[[ "$(uname -s)" == "Darwin" ]] || { echo "macOS only"; exit 1; }
sysctl -n iogpu.wired_limit_mb >/dev/null 2>&1 || { echo "iogpu.wired_limit_mb key missing on this macOS"; exit 1; }
plutil -lint "$SRC" >/dev/null

sudo -v

echo "==> Test the setting live"
sudo sysctl iogpu.wired_limit_mb=$LIMIT_MB

echo "==> Install LaunchDaemon $DST"
sudo launchctl bootout system "$DST" 2>/dev/null || true
sudo install -m 644 -o root -g wheel "$SRC" "$DST"
sudo launchctl bootstrap system "$DST"

check
echo "Now reboot and run:  bash scripts/phase2-gpu-limit.sh --check"

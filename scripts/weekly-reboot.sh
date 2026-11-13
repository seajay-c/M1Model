#!/bin/bash
# Weekly reboot (plan.md Phase 6; memory creep has been reported on Tahoe). Runs as root from
# /Library/LaunchDaemons/local.m1model.weeklyreboot.plist (installed by scripts/phase6-root.sh, which copies
# this file to /usr/local/libexec/m1model-weekly-reboot.sh so root never runs a user-writable script).
#
# Reboots only once the gateway has been idle (no active or queued requests) for two checks in a row,
# 5 min apart. Gives up for this week after WAIT_H hours of activity, so long agent runs aren't cut off.
# If the gateway doesn't answer at all, it reboots anyway (something is already broken).
# Test without rebooting: sudo DRY_RUN=1 WAIT_H=0 /usr/local/libexec/m1model-weekly-reboot.sh
set -u
ENV_FILE="${ENV_FILE:-/Users/m1max/.config/m1model/gateway.env}"
GW="${GW_URL:-http://127.0.0.1:8080}"
WAIT_H="${WAIT_H:-3}"; STEP_S="${STEP_S:-300}"; MIN_UPTIME_H="${MIN_UPTIME_H:-24}"
log() { echo "$(date '+%F %T') $*"; }

boot=$(sysctl -n kern.boottime | sed -E 's/^\{ sec = ([0-9]+).*/\1/')
up_h=$(( ($(date +%s) - boot) / 3600 ))
(( up_h < MIN_UPTIME_H )) && { log "up only ${up_h} h, skipping"; exit 0; }

key=$(grep -oE 'health:[^,"[:space:]]+' "$ENV_FILE" 2>/dev/null | cut -d: -f2)
deadline=$(( $(date +%s) + WAIT_H * 3600 )); idle=0
while :; do
  st=$(curl -sf -m 10 -H "Authorization: Bearer $key" "$GW/status")
  if [[ -z "$st" ]]; then log "gateway not answering /status, rebooting anyway"; idle=2; fi
  if (( idle < 2 )); then
    busy=$(/usr/bin/python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("active",0)+d.get("waiting",0))' <<< "$st" 2>/dev/null || echo 1)
    if [[ "$busy" == 0 ]]; then idle=$((idle + 1)); else idle=0; log "gateway busy ($busy requests), waiting"; fi
  fi
  (( idle >= 2 )) && break
  (( idle == 0 && $(date +%s) >= deadline )) && { log "gateway still busy after ${WAIT_H} h, skipping this week"; exit 0; }
  sleep "$STEP_S"
done

log "rebooting (up ${up_h} h)"
[[ "${DRY_RUN:-0}" == 1 ]] && { log "DRY_RUN: not rebooting"; exit 0; }
/sbin/shutdown -r now "m1model weekly reboot"

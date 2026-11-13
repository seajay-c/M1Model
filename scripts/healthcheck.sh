#!/usr/bin/env bash
# Phase 6 health check + log rotation. Run every 60 s by local.m1model.health (LaunchAgent).
#
# Liveness (every run):
#   gateway  GET :8080/health        3 misses in a row -> launchctl kickstart -k gateway
#   engine   GET :8000/v1/models     5 misses in a row -> kickstart -k engine
#   (the engine answers /v1/models in <0.1 s even mid-prefill, so misses mean it's hung or dead)
# Deep check (every DEEP_EVERY runs, only while the gateway is idle):
#   a 1-token completion straight to the engine; 2 failures in a row -> restart engine.
#   Catches a wedged GPU/Metal that still serves HTTP.
# Guards: nothing for BOOT_GRACE_S after boot or RESTART_GRACE_S after a restart; at most
#   MAX_RESTARTS per hour per service, after that it only alerts.
# Alerts: logged; also POSTed as plain text to $ALERT_URL if set (e.g. an ntfy topic).
# Logs: rotates ~/Library/Logs/llm/*.log over ROTATE_MB (copy + truncate, keep ROTATE_KEEP .gz).
#
# Manual run: bash scripts/healthcheck.sh   (DRY_RUN=1 to log decisions without restarting)
set -uo pipefail

LOG_DIR="${LOG_DIR:-$HOME/Library/Logs/llm}"
STATE="${STATE_DIR:-$HOME/.local/state/m1model}/health"
ENV_FILE="${ENV_FILE:-$HOME/.config/m1model/gateway.env}"
GW="${GW_URL:-http://127.0.0.1:8080}"
ENGINE="${ENGINE_URL:-http://127.0.0.1:8000}"
GW_FAILS="${GW_FAILS:-3}"; ENGINE_FAILS="${ENGINE_FAILS:-5}"; DEEP_FAILS="${DEEP_FAILS:-2}"
DEEP_EVERY="${DEEP_EVERY:-15}"; DEEP_TIMEOUT="${DEEP_TIMEOUT:-120}"
BOOT_GRACE_S="${BOOT_GRACE_S:-300}"; RESTART_GRACE_S="${RESTART_GRACE_S:-180}"; MAX_RESTARTS="${MAX_RESTARTS:-3}"
ROTATE_MB="${ROTATE_MB:-20}"; ROTATE_KEEP="${ROTATE_KEEP:-5}"
DOMAIN="gui/$(id -u)"
mkdir -p "$STATE" "$LOG_DIR"
now=$(date +%s)

log() { echo "$(date '+%F %T') $*"; }
get() { cat "$STATE/$1" 2>/dev/null || echo "${2:-0}"; }
put() { echo "$2" > "$STATE/$1"; }

alert() {
  log "ALERT: $*"
  [[ -n "${ALERT_URL:-}" ]] && curl -s -m 10 -o /dev/null -d "m1max: $*" "$ALERT_URL" || true
}

rotate_logs() {
  local f size i
  for f in "$LOG_DIR"/*.log; do
    [[ -f "$f" ]] || continue
    size=$(stat -f %z "$f")
    (( size > ROTATE_MB * 1024 * 1024 )) || continue
    for (( i = ROTATE_KEEP - 1; i >= 1; i-- )); do
      [[ -f "$f.$i.gz" ]] && mv -f "$f.$i.gz" "$f.$((i + 1)).gz"
    done
    # launchd opens StandardOutPath with O_APPEND, so truncating in place is safe.
    cp "$f" "$f.1" && : > "$f" && gzip -f "$f.1"
    log "rotated $(basename "$f") ($((size / 1048576)) MB)"
  done
}

# restart <label> <why>: kickstart with grace + hourly cap
restart() {
  local label=$1 why=$2 hist recent
  hist=$(get "restarts.$label" "")
  recent=$(for t in $hist; do (( now - t < 3600 )) && echo "$t"; done | tr '\n' ' ')
  if (( $(wc -w <<< "$recent") >= MAX_RESTARTS )); then
    # one alert per hour while capped
    (( now - $(get "capalert.$label") > 3600 )) && { alert "$label still unhealthy ($why); $MAX_RESTARTS restarts in the last hour, not restarting again"; put "capalert.$label" "$now"; }
    return
  fi
  alert "restarting $label: $why"
  if [[ "${DRY_RUN:-0}" != 1 ]]; then
    # A SIGSTOPped/hung process ignores SIGTERM; continue it first, kickstart -k then SIGKILLs if needed.
    local pid; pid=$(launchctl print "$DOMAIN/$label" 2>/dev/null | awk '/^\tpid =/ {print $3}')
    [[ -n "$pid" ]] && kill -CONT "$pid" 2>/dev/null
    launchctl kickstart -k "$DOMAIN/$label" || alert "kickstart $label failed"
  fi
  put "restarts.$label" "$recent $now"
  put "grace_until" "$((now + RESTART_GRACE_S))"
  put "fails.$label" 0
}

# check <label> <url> <threshold> <timeout>
check() {
  local label=$1 url=$2 limit=$3 t=$4 n
  if curl -sf -m "$t" -o /dev/null "$url"; then
    n=$(get "fails.$label")
    (( n > 0 )) && log "$label ok again after $n miss(es)"
    put "fails.$label" 0
    return 0
  fi
  n=$(( $(get "fails.$label") + 1 )); put "fails.$label" "$n"
  log "$label miss $n/$limit ($url)"
  (( n >= limit )) && restart "$label" "$url failed $n checks in a row"
  return 1
}

gateway_idle() {
  local key st
  key=$(grep -oE 'health:[^,"[:space:]]+' "$ENV_FILE" 2>/dev/null | cut -d: -f2)
  [[ -n "$key" ]] || return 1
  st=$(curl -sf -m 10 -H "Authorization: Bearer $key" "$GW/status") || return 1
  python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if not d.get("active",0) and not d.get("waiting",0) else 1)' <<< "$st"
}

deep_check() {
  local model body
  model=$(curl -sf -m 10 "$ENGINE/v1/models" | python3 -c 'import json,sys; print(next(m["id"] for m in json.load(sys.stdin)["data"] if m.get("loaded")))' 2>/dev/null) || return 0
  body=$(printf '{"model":"%s","messages":[{"role":"user","content":"Reply with OK."}],"max_tokens":1}' "$model")
  if curl -sf -m "$DEEP_TIMEOUT" -o /dev/null -H 'Content-Type: application/json' -d "$body" "$ENGINE/v1/chat/completions"; then
    put deepfails 0
  else
    local n=$(( $(get deepfails) + 1 )); put deepfails "$n"
    log "engine deep check failed $n/$DEEP_FAILS"
    (( n >= DEEP_FAILS )) && { put deepfails 0; restart local.m1model.engine "1-token completion failed $n times while idle"; }
  fi
}

rotate_logs

boot=$(sysctl -n kern.boottime | sed -E 's/^\{ sec = ([0-9]+).*/\1/')
(( now - boot < BOOT_GRACE_S )) && exit 0
(( now < $(get grace_until) )) && exit 0

check local.m1model.gateway "$GW/health" "$GW_FAILS" 10
check local.m1model.engine "$ENGINE/v1/models" "$ENGINE_FAILS" 15 || exit 0

run=$(( $(get runs) + 1 )); put runs "$run"
if (( run % DEEP_EVERY == 0 )) && gateway_idle; then deep_check; fi
exit 0

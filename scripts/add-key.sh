#!/usr/bin/env bash
# Issue a gateway API key for a new client (plan.md Phase 7: one key per client).
# Appends name:key to GATEWAY_KEYS in ~/.config/m1model/gateway.env, restarts the gateway once it's
# idle (keys are read at startup) and prints the key once. Save it on the client; it isn't shown again
# (it stays readable in gateway.env on the M1).
#
#   bash scripts/add-key.sh <name>            # e.g. laptop, homeassistant
#   bash scripts/add-key.sh <name> --now      # restart even if requests are running (they get cut off)
#   bash scripts/add-key.sh --list            # key names only
set -euo pipefail
ENV_FILE="${ENV_FILE:-$HOME/.config/m1model/gateway.env}"
GW="${GW_URL:-http://127.0.0.1:8080}"
names() { grep -E '^GATEWAY_KEYS=' "$ENV_FILE" | cut -d= -f2- | tr ',' '\n' | cut -d: -f1; }

[[ "${1:-}" == "--list" ]] && { names; exit 0; }
name="${1:-}"
[[ "$name" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || { echo "usage: $0 <name: lowercase letters, digits, dashes>" >&2; exit 1; }
names | grep -qx "$name" && { echo "key '$name' already exists" >&2; exit 1; }

key=$(openssl rand -hex 24)
cp -p "$ENV_FILE" "$ENV_FILE.bak-addkey"
sed -i '' -E "s/^(GATEWAY_KEYS=[^#[:space:]]*)/\1,$name:$key/" "$ENV_FILE"
names | grep -qx "$name" || { mv "$ENV_FILE.bak-addkey" "$ENV_FILE"; echo "failed to add key" >&2; exit 1; }

health=$(grep -oE 'health:[^,"[:space:]]+' "$ENV_FILE" | cut -d: -f2)
if [[ "${2:-}" != "--now" ]]; then
  for i in $(seq 1 180); do
    busy=$(curl -sf -m 5 -H "Authorization: Bearer $health" "$GW/status" \
      | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["active"]+d["waiting"])' 2>/dev/null || echo 0)
    [[ "$busy" == 0 ]] && break
    (( i == 1 )) && echo "gateway busy ($busy requests); waiting for it to go idle (Ctrl-C keeps the key, restart later)..." >&2
    sleep 10
  done
fi
launchctl kickstart -k "gui/$(id -u)/local.m1model.gateway"
for _ in $(seq 1 30); do curl -sf -m 2 -o /dev/null -H "Authorization: Bearer $key" "$GW/v1/models" && break; sleep 1; done
curl -sf -m 5 -o /dev/null -H "Authorization: Bearer $key" "$GW/v1/models" || { echo "gateway didn't accept the new key; check ~/Library/Logs/llm/gateway.log" >&2; exit 1; }
echo "added '$name'. Key (shown once):"
echo "$key"

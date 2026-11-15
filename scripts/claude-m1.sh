#!/usr/bin/env bash
# Run Claude Code against the M1 (local Qwen3.8-27B) instead of Anthropic.
# Works from any machine on the tailnet. All other arguments pass through to `claude`.
#
#   scripts/claude-m1.sh                 # interactive, straight to the M1 gateway
#   scripts/claude-m1.sh --omniroute     # same model, routed through OmniRoute on Unraid
#   scripts/claude-m1.sh -p "fix the bug in calc.py" --permission-mode acceptEdits
#
# Route can also be set with M1_VIA=omniroute.
#
# Keys:
#   direct:    $M1_CLAUDE_KEY, else ~/.config/m1model/claude-code.key, else the claude-code entry in
#              ~/.config/m1model/gateway.env (only exists on the M1 itself).
#   omniroute: $OMNIROUTE_KEY, else ~/.config/m1model/omniroute-claude.key,
#              else ~/.config/m1model/omniroute-test.key.
set -euo pipefail

via="${M1_VIA:-direct}"
if [[ "${1:-}" == "--omniroute" ]]; then via=omniroute; shift; fi

cfg="$HOME/.config/m1model"
key=""

case "$via" in
  direct)
    URL="${M1_URL:-http://100.67.98.112:8080}"     # Tailscale IP; on the M1 itself use http://127.0.0.1:8080
    MODEL="${M1_MODEL:-mlx-community/Qwen3.8-27B-4bit}"
    key="${M1_CLAUDE_KEY:-}"
    [[ -z "$key" && -f "$cfg/claude-code.key" ]] && key="$(<"$cfg/claude-code.key")"
    [[ -z "$key" && -f "$cfg/gateway.env" ]] && \
      key="$(grep -oE 'claude-code:[^,"]+' "$cfg/gateway.env" | cut -d: -f2 || true)"
    ;;
  omniroute)
    URL="${OMNIROUTE_URL:-http://100.68.114.6:20128}"   # Unraid (plutus) on Tailscale
    # OmniRoute knows the M1 by its old synced name; the gateway rewrites it to the 27B.
    # Use the m1/ prefix: other providers also expose Qwen models.
    MODEL="${M1_MODEL:-m1/mlx-community/Qwen3.6-35B-A3B-4bit}"
    key="${OMNIROUTE_KEY:-}"
    for f in "$cfg/omniroute-claude.key" "$cfg/omniroute-test.key"; do
      [[ -z "$key" && -f "$f" ]] && key="$(<"$f")"
    done
    ;;
  *) echo "unknown route '$via' (use direct or omniroute)" >&2; exit 1 ;;
esac
[[ -n "$key" ]] || { echo "no key for route '$via' (see header of $0)" >&2; exit 1; }

# An Anthropic key in the environment would win over the token below.
unset ANTHROPIC_API_KEY
export ANTHROPIC_BASE_URL="$URL"
export ANTHROPIC_AUTH_TOKEN="$key"
# Every model slot points at the one local model (the gateway also rewrites stray names).
export ANTHROPIC_MODEL="$MODEL"
export ANTHROPIC_DEFAULT_OPUS_MODEL="$MODEL"
export ANTHROPIC_DEFAULT_SONNET_MODEL="$MODEL"
export ANTHROPIC_DEFAULT_HAIKU_MODEL="$MODEL"
export CLAUDE_CODE_SUBAGENT_MODEL="$MODEL"
# Compact well before the model's 262k limit (Claude Code assumes 1M for unknown models).
# 90k, not more: an uncached prompt prefills at ~60-100 tok/s, so 90k is ~15-25 min worst
# case, inside the 60 min timeouts; smaller prompts are also faster every turn.
export CLAUDE_CODE_AUTO_COMPACT_WINDOW="${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-90000}"
# Claude Code gives up on a request after 10 min by default; an uncached 68k-token prompt
# takes ~12.5 min to prefill on the 27B. 60 min = the gateway's request timeout.
export API_TIMEOUT_MS="${API_TIMEOUT_MS:-3600000}"
# Separate from API_TIMEOUT_MS: Claude Code's stream watchdog aborts and retries a stream that
# sends no SSE event for max(CLAUDE_STREAM_IDLE_TIMEOUT_MS, 300 s). Before the gateway's keepalive
# pings, any prompt needing > 5 min of prefill (~30k+ uncached tokens) looped forever (stress s1,
# 2026-11-13: a 49k prompt aborted at exactly 300 s twice). Kept as a second layer for direct
# engine routes; 30 min is the byte watchdog's hard cap and covers a 90k-token prefill.
export CLAUDE_STREAM_IDLE_TIMEOUT_MS="${CLAUDE_STREAM_IDLE_TIMEOUT_MS:-1800000}"
# No telemetry/update checks to Anthropic while running locally.
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

exec claude "$@"

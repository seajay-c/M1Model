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
# Permissions: Claude Code's auto mode needs a classifier on Anthropic's servers, which cannot
# run when requests go to the M1, so on its own it denies every Bash call. Every session here
# therefore loads scripts/claude-m1-guard.py as a PreToolUse hook that decides locally: routine
# actions run, outward/irreversible ones (git push, publish, ssh, sudo, curl | sh) ask, destructive or
# secret-reading ones are denied with a reason. Sessions start in acceptEdits; auto mode
# (--permission-mode auto, or Shift+Tab) works the same way. default/plan modes keep the
# normal prompts. Not added when you pass your own --settings (the stress suite does).
#   M1_GUARD=0           no guard (plain Claude Code permissions)
#   M1_GUARD_ASK=deny    unattended: every "ask" becomes a deny     (=allow: becomes an allow)
#   decisions other than allow are logged to ~/.cache/claude-m1/guard.log
#
# Install elsewhere (vm1): copy both files into the same directory, e.g.
#   scp scripts/claude-m1.sh vm1@100.100.88.116:.local/bin/claude-m1
#   scp scripts/claude-m1-guard.py vm1@100.100.88.116:.local/bin/claude-m1-guard.py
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

# Started from inside another Claude Code session (an Opus session delegating with m1-task):
# that session's own auth and host variables (OAuth token, SDK host auth, messaging socket...)
# would win over the M1 key below and every request gets a 401. Drop them; keep the knobs this
# script reads and the config dir.
if [[ -n "${CLAUDECODE:-}" || -n "${CLAUDE_CODE_ENTRYPOINT:-}" ]]; then
  while IFS= read -r v; do
    case "$v" in
      CLAUDE_CODE_AUTO_COMPACT_WINDOW|CLAUDE_STREAM_IDLE_TIMEOUT_MS|CLAUDE_CONFIG_DIR|CLAUDE_CODE_MAX_OUTPUT_TOKENS) ;;
      CLAUDECODE|CLAUDE_*|ANTHROPIC_*) unset "$v" ;;
    esac
  done < <(compgen -e)
fi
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
# How long requests may take: the gateway sends keepalive pings while a request is queued, in
# prefill, or generating silently, so the client never sees silence; its watchdog decides
# liveness from real engine progress and cuts stalls (no progress for 5 min -> retryable error)
# and repeating output. The client-side limits below are only backstops.
#
# Compaction window: 200k (Claude Code assumes 1M for unknown models). Claude Code reserves room
# for output below it, so it compacts around 165-185k. Measured on the M1 (2026-11-19): an uncached
# 202k-token prompt prefills in 58 min and peaks at the 55 GB GPU wired limit; 233k ran out of GPU
# memory at 97.6%. So 200k is the ceiling, and it needs APC_MEMORY_MAX_GB=4 on the engine.
# Compaction is costly here (20 min to 2 h per summary), so rarer is better.
export CLAUDE_CODE_AUTO_COMPACT_WINDOW="${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-200000}"
# Claude Code gives up on a request after 10 min by default. 2 h = the gateway's backstop.
export API_TIMEOUT_MS="${API_TIMEOUT_MS:-7200000}"
# Separate from API_TIMEOUT_MS: Claude Code's stream watchdog aborts and retries a stream that
# sends no SSE event for max(CLAUDE_STREAM_IDLE_TIMEOUT_MS, 300 s). The gateway's pings keep it
# fed; 30 min (the variable's maximum) is a second layer for routes without the gateway. Stress
# s1 (2026-11-13) also found a fixed 360 s no-data abort no variable reaches: only pings fix it.
export CLAUDE_STREAM_IDLE_TIMEOUT_MS="${CLAUDE_STREAM_IDLE_TIMEOUT_MS:-1800000}"
# No telemetry/update checks to Anthropic while running locally.
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

# Local permission guard (see header).
guard_args=()
if [[ "${M1_GUARD:-1}" != 0 ]] && [[ " $* " != *" --settings "* && " $* " != *" --settings="* ]]; then
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  guard=""
  for g in "$here/claude-m1-guard.py" "$HOME/.local/bin/claude-m1-guard.py"; do
    [[ -f "$g" ]] && { guard="$g"; break; }
  done
  if [[ -z "$guard" ]]; then
    echo "claude-m1: claude-m1-guard.py not found next to $0; running without the guard (auto mode will deny Bash)" >&2
  elif ! command -v python3 >/dev/null; then
    echo "claude-m1: python3 not found; running without the guard (auto mode will deny Bash)" >&2
  else
    guard_args=(--settings "{\"permissions\":{\"defaultMode\":\"acceptEdits\"},\"hooks\":{\"PreToolUse\":[{\"matcher\":\"*\",\"hooks\":[{\"type\":\"command\",\"command\":\"python3 '$guard'\",\"timeout\":10}]}]}}")
  fi
fi

exec claude ${guard_args[@]+"${guard_args[@]}"} "$@"

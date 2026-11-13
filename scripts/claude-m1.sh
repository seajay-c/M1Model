#!/usr/bin/env bash
# Run Claude Code against the M1 gateway (local Qwen3.6-35B-A3B) instead of Anthropic.
# Works from any machine on the tailnet. All arguments pass through to `claude`.
#
#   scripts/claude-m1.sh                 # interactive
#   scripts/claude-m1.sh -p "fix the bug in calc.py" --permission-mode acceptEdits
#
# Key: $M1_CLAUDE_KEY, else ~/.config/m1model/claude-code.key, else the claude-code entry in
# ~/.config/m1model/gateway.env (only exists on the M1 itself).
set -euo pipefail

M1_URL="${M1_URL:-http://100.67.98.112:8080}"     # Tailscale IP; on the M1 itself use http://127.0.0.1:8080
MODEL="${M1_MODEL:-mlx-community/Qwen3.6-35B-A3B-4bit}"

key="${M1_CLAUDE_KEY:-}"
[[ -z "$key" && -f "$HOME/.config/m1model/claude-code.key" ]] && key="$(<"$HOME/.config/m1model/claude-code.key")"
[[ -z "$key" && -f "$HOME/.config/m1model/gateway.env" ]] && \
  key="$(grep -oE 'claude-code:[^,"]+' "$HOME/.config/m1model/gateway.env" | cut -d: -f2 || true)"
[[ -n "$key" ]] || { echo "no gateway key: set M1_CLAUDE_KEY or write ~/.config/m1model/claude-code.key" >&2; exit 1; }

# An Anthropic key in the environment would win over the token below.
unset ANTHROPIC_API_KEY
export ANTHROPIC_BASE_URL="$M1_URL"
export ANTHROPIC_AUTH_TOKEN="$key"
# Every model slot points at the one local model (the gateway also rewrites stray names).
export ANTHROPIC_MODEL="$MODEL"
export ANTHROPIC_DEFAULT_OPUS_MODEL="$MODEL"
export ANTHROPIC_DEFAULT_SONNET_MODEL="$MODEL"
export ANTHROPIC_DEFAULT_HAIKU_MODEL="$MODEL"
export CLAUDE_CODE_SUBAGENT_MODEL="$MODEL"
# Compact well before the model's 262k limit (Claude Code assumes 1M for unknown models).
export CLAUDE_CODE_AUTO_COMPACT_WINDOW="${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-160000}"
# No telemetry/update checks to Anthropic while running locally.
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

exec claude "$@"

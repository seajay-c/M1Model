#!/usr/bin/env bash
# Phase 3: serve the main model on 127.0.0.1:8000 (plan.md Phase 3).
# Run on the Mac as m1max:  bash scripts/start-engine.sh
# Default engine is mlx-vlm (Phase 5b): same weights and speed as mlx-lm, plus image input, tool
# calls and a per-request thinking switch (off unless the request sends "enable_thinking": true).
# mlx-lm (text only, thinking always on) and vllm-metal (23 tok/s here) remain as fallbacks.
# See bench/results-2026-11-12.md.
# Override with env vars, e.g.  ENGINE=mlx bash scripts/start-engine.sh   or   MAX_SEQS=4 ...
set -euo pipefail

MODEL="${MODEL:-mlx-community/Qwen3.8-27B-4bit}"   # default since 2026-11-13; before: mlx-community/Qwen3.6-35B-A3B-4bit (~4x faster, see plan.md)
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
MAX_SEQS="${MAX_SEQS:-4}"      # = GLOBAL_CONCURRENCY, chosen in Phase 4
PROMPT_CONC="${PROMPT_CONC:-2}" # prompts prefilled together; 2 balances TTFT vs throughput
ENGINE="${ENGINE:-vlm}"
VENV_BIN="$(brew --prefix vllm-metal)/libexec/bin"   # mlx-lm ships inside the vllm-metal formula

case "$ENGINE" in
  vlm)
    # Automatic prefix cache: agents (Claude Code, tool loops) resend a long, mostly identical
    # prompt every turn; without it a 27k-token turn re-prefills in ~41 s. Blocks are 16 tokens.
    export APC_ENABLED="${APC_ENABLED:-1}"
    export APC_NUM_BLOCKS="${APC_NUM_BLOCKS:-16384}"          # ~262k tokens in memory
    export APC_MEMORY_MAX_GB="${APC_MEMORY_MAX_GB:-4}"   # was 12; a 202k-token prefill peaks at the 55 GB wired limit with 4 (233k ran out at 12)
    # The SSD tier is required for long contexts: it is write-through (~24-50 GB/day in normal use,
    # ~0.5-1%/yr of this SSD's rated life), and it is where a long conversation's cache survives
    # while the next turn's prefill takes the RAM. RAM-only (APC_DISK_ENABLED=0, 10 GB) was tested
    # 2026-11-19: a 152k conversation's cache was evicted by its own next turn, which re-prefilled
    # from token 0 (~37 min).
    export APC_DISK_ENABLED="${APC_DISK_ENABLED:-1}"
    export APC_DISK_PATH="${APC_DISK_PATH:-$HOME/models/apc-cache}"   # SSD spill, survives restarts
    export APC_DISK_MAX_GB="${APC_DISK_MAX_GB:-60}"
    # Max wait for the next token, in seconds (default 600). A backstop only: the gateway's watchdog
    # cancels requests that stop making progress. Claude Code now compacts near 250k tokens, and an
    # uncached prompt that size prefills for 40-70 min on the 27B. Match the gateway's 7200 s.
    export MLX_VLM_TOKEN_QUEUE_TIMEOUT="${MLX_VLM_TOKEN_QUEUE_TIMEOUT:-7200}"
    exec "$VENV_BIN/mlx_vlm.server" --model "$MODEL" \
      --host "$HOST" --port "$PORT" \
      --max-num-seqs "$MAX_SEQS" \
      "$@" ;;
  mlx)
    exec "$VENV_BIN/mlx_lm.server" --model "$MODEL" \
      --host "$HOST" --port "$PORT" \
      --decode-concurrency "$MAX_SEQS" --prompt-concurrency "$PROMPT_CONC" \
      "$@" ;;
  vllm)
    exec vllm serve "$MODEL" \
      --host "$HOST" --port "$PORT" \
      --gpu-memory-utilization "${GPU_UTIL:-0.8}" \
      --max-num-seqs "$MAX_SEQS" \
      --enable-prefix-caching \
      "$@" ;;
  *) echo "unknown ENGINE=$ENGINE (vlm|mlx|vllm)" >&2; exit 1 ;;
esac

#!/usr/bin/env bash
# Phase 3: serve the main model on 127.0.0.1:8000 (plan.md Phase 3).
# Run on the Mac as m1max:  bash scripts/start-engine.sh
# Default engine is mlx-lm (77 tok/s raw; ~51 tok/s single-stream through the server on this Mac);
# vllm-metal 0.33.0 ran the same model at only 23 tok/s single-stream. See bench/results-2026-11-12.md.
# Override with env vars, e.g.  ENGINE=vllm bash scripts/start-engine.sh   or   MAX_SEQS=4 ...
set -euo pipefail

MODEL="${MODEL:-mlx-community/Qwen3.6-35B-A3B-4bit}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
MAX_SEQS="${MAX_SEQS:-4}"      # = GLOBAL_CONCURRENCY, chosen in Phase 4
PROMPT_CONC="${PROMPT_CONC:-2}" # prompts prefilled together; 2 balances TTFT vs throughput
ENGINE="${ENGINE:-mlx}"
VENV_BIN="$(brew --prefix vllm-metal)/libexec/bin"   # mlx-lm ships inside the vllm-metal formula

case "$ENGINE" in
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
  *) echo "unknown ENGINE=$ENGINE (mlx|vllm)" >&2; exit 1 ;;
esac

# Stress study findings

Run `s1`, started 2026-11-13 14:58 CST (vm1 clock). Goal: ≥ 24 h of workload.

## Baseline before the run (server logs, 2026-11-13)

- **Engine `stream_closed_before_completion`**, repeated at ~10-minute spacing (10:49, 10:59, 11:09, 11:34…). The interval matches a 600 s client timeout: a client gives up mid-prefill and the engine logs the closed stream. Suspects: PlutusBot (`AsyncAnthropic()` default 600 s timeout, see plan.md) and anything else still on a 10-minute default.
- **Engine `Timed out waiting for 600s for the next generated token`** → HTTP 500 at 11:09 (before the 30 → 60 min timeout change).
- **Gateway 500 and 502 bursts on requests from OmniRoute (100.68.114.6)**: 500s, then runs of 502s. 502 = the gateway couldn't reach the engine (engine restarting or down).
- **Health check restarted the engine at 04:39** after 5 missed `/v1/models` checks.

## Smoke test (pre-run)

- A trivial 3-tool-call task through `claude-m1` on vm1: **212 s wall, 147 s to the first token**. Claude Code's ~11k-token system prompt prefills uncached at the start of every new session. Every short headless use of `claude-m1` pays this.
- Claude Code reports `contextWindow: 1000000` for the model (unknown model), and stderr logs `[claude-code:unrecognized_model]`. Compaction relies on `CLAUDE_CODE_AUTO_COMPACT_WINDOW=90000`.
- All 7 API probes pass on an idle server (0.02–4.3 s).

## Check-ins

<!-- appended by each check-in: time, window, what failed, root cause, change made -->

### 2026-11-13 ~15:40 CST check-in (0.7 h, t1 phase)

- **Sessions:** t1 12/13 pass, no transport errors, no timeouts, no client retries. Wall p50 3.6 min, p90 11.4 min; TTFT p50 79 s. The single 19 min session spent its time searching ~600-file Play / plutus trees, not waiting on the server.
- **Suite bug (fixed):** `find_symbol` picked `__init__`, which is defined in many files, so the question had no unique answer (wrong_answer, 19 min). The generator now picks only non-dunder names defined in exactly one source file. Also, sessions killed by a driver stop are recorded as `aborted`, not `error`. Rolled out with the new `stress.sh restart` (drain, push, relaunch; the clock is kept).
- **Probes:** 100% ok (168), but latency spikes. `oai_chat` p90 23 s, max 101 s; `oai_tool` max 99 s; `anth_msg` max 24 s. Cause: tiny requests queue behind Claude Code session-start prefills (~11–20k tokens, which take the single long-prompt lane plus the per-key slots). **Real-world effect:** a quick automation/PlutusBot call can wait 1–2 min whenever a Claude Code session starts. Not an error yet, but it's how 600 s client timeouts get hit once t2/t3 prompts grow. Watching.
- **Client permission note:** the model tried `find … -exec`, which the Bash prefix allow rule can't auto-approve, got denied, and recovered. Expected; not a server issue.
- **M1:** swap flat at 413 MB (pre-existing), memory free ≥ 56%, engine RSS 19 GB, no thermal limiting, no engine/gateway restarts, 0 server error lines, gateway 0 rejected / 0 timeouts / 0 upstream errors.

### 2026-11-13 ~16:37 CST check-in (1.6 h, end of t1 phase)

- **t1 complete:** 39/40 pass, and 28/28 since the find_symbol fix. All 8 tiny edits were verified on disk (no phantom edits). 0 transport errors, 0 timeouts, 0 client retries. Wall p50 3.6 min / p90 7.1 min; TTFT p50 78 s (session-start prefill is most of the wall time on short tasks).
- **Tool errors (model-side, recovered):** 9 in 6 sessions: 3× wrong relative path ("File does not exist"), and 5× Bash compound/`-exec`/escaped-path commands that the prefix allowlist can't auto-approve. No server involvement. Production `claude-m1` runs in interactive mode, where these would be approval prompts instead.
- **Probes:** 284/284 ok. The latency tail is unchanged (oai_chat p90 28 s, max 101 s; oai_stream max 37 s) and comes only from queueing behind session-start prefills.
- **M1:** 0 server error lines in 1.6 h, no restarts, swap flat at 413 MB, memory free ≥ 54%, no thermal limiting. Gateway served 492 requests: 0 rejected, 0 timeouts, 0 upstream errors.
- **Phase 2 (t2 reasoning over master context + SRS) has started.** No tuning changes.

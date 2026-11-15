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

### 2026-11-13 ~15:50 check-in (1.8 h, early t2 phase) — times are M1 local (engine.log)

- **t1:** 24/24 pass in the last hour. 0 transport errors.
- **REAL CLIENT BUG (fixed): Claude Code's 300 s stream-idle watchdog vs. long prefills.** A t2 session sent a 49,303-token prompt (master context + SRS). The engine prefilled it at ~100 tok/s (~8 min needed). The client closed the stream at **exactly 300 s** (15:32:49 → 15:37:49, `stream_closed_before_completion`, prefill 85% done and then cancelled). It **retried the same 49,303-token prompt** at 15:39:35, which was **aborted again at exactly 300 s** (15:44:35). *(Corrected at the next check-in: not infinite. After two stream aborts, Claude Code fell back to a non-streaming request, which succeeded at 464 s, then re-sent it once more (71 s, cached). Net: one ~8 min turn cost ~22 min, and 10 min of M1 prefill was thrown away while blocking everyone else. That session then timed out at its 60 min limit.)*
  - **Cause:** Claude Code 2.1.323 has a stream watchdog, separate from `API_TIMEOUT_MS`. It is on by default and fires after `max(CLAUDE_STREAM_IDLE_TIMEOUT_MS, 300000)` ms with no SSE event. The byte watchdog is capped at 1,800,000 ms. Verified in the binary. `claude-m1` only raised `API_TIMEOUT_MS` (60 min), and neither the engine nor the gateway emits SSE `ping` events during prefill. So any turn needing > 5 min of uncached prefill (~30k+ tokens at the observed rate) failed silently and retried. This is very likely a big share of the "too many errors" seen in real use.
  - **Fix:** `scripts/claude-m1.sh` now exports `CLAUDE_STREAM_IDLE_TIMEOUT_MS=1800000` (30 min, the byte-watchdog cap; covers a 90k compaction-window prefill). Deployed to vm1 `~/.local/bin/claude-m1` at 15:49 M1 time (16:49 on vm1's CST clock). New sessions pick it up; no driver restart. The in-flight looping session will likely end as a timeout at its 60 min limit, and that is expected.
  - **Proposed follow-up (not done):** have the gateway write SSE keep-alives (`event: ping` for /v1/messages, `: keepalive` comments for OpenAI streams) every ~15 s until the first upstream byte. That makes *every* client robust (OmniRoute, PlutusBot, other Claude Code installs without the wrapper), not just `claude-m1`.
- **Probes:** 100% ok, but a 17-token `oai_chat` waited **358.9 s** (TTFT 358.6 s in the engine) behind that 49k prefill. The tail has grown from ~100 s (t1) to ~6 min (t2). A 600 s client (PlutusBot) is now within 2x of timing out from queueing alone.
- **M1:** swap flat 413 MB, mem free ≥ 53%, engine RSS 19 GB, no thermal limit, 0 restarts. Gateway: 0 rejected / 0 timeouts / 0 upstream errors. The aborts are client-side, so the gateway doesn't count them.

### 2026-11-13 ~17:40 CST check-in (2.7 h, t2 phase) — **first real fish: Claude Code's 5-minute stream watchdog**

- **Symptom:** t2 `srs_trace CookBook` (`1113-162934-L0-0026`) timed out at 60 min with 3× `api_retry` (`error: unknown`, `error_status: null`). Over the same window: engine `stream_closed_before_completion` ×2 (15:37, 15:44 M1 time), gateway `disconnected_in_queue` 0 → 3, and probe max latency up to 6 min (oai_chat) / 5.6 min (oai_tool).
- **Timeline:** the other lane (ChromaSense `srs_trace`, 80k-char master context) sent a 49,303-token prompt with only 10,979 cached, and the prefill took **406 s** (15:45:21 → 15:52:27). The **identical** 49,303-token prompt arrived again at 15:53:25 and was served from cache in 0.1 s: the client had already abandoned the first request and retried. Meanwhile the CookBook session's requests sat in the gateway queue behind that prefill, were dropped by the client (counted as `disconnected_in_queue`) and retried. Each of its turns took 5–10 min even though only 0.3–4k new tokens were added per turn.
- **Root cause (client):** Claude Code 2.1.323 has a stream watchdog, on by default (`CLAUDE_ENABLE_STREAM_WATCHDOG`). `CLAUDE_STREAM_IDLE_TIMEOUT_MS` defaults to **300 000 ms** (minimum 300 s, maximum 1 800 000). There is also a byte-level idle timer (`CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS`) and a response-header timer (`CLAUDE_STREAM_FIRST_BYTE_TIMEOUT_MS`). If no bytes arrive for 5 min, it aborts and retries (up to 10). `API_TIMEOUT_MS=3600000` in `claude-m1.sh` doesn't cover this. On the 27B, any uncached prompt over about 30k tokens (or any request queued behind one) goes silent for more than 5 min. Each abort throws away the client's wait, and the engine often keeps prefilling the abandoned request, wasting GPU time and delaying everyone else. This also explains the pre-run `stream_closed_before_completion` lines.
- **Tuning (2026-11-13 17:40 CST):** `control.env` now sets `CLAUDE_STREAM_IDLE_TIMEOUT_MS`, `CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS` and `CLAUDE_STREAM_FIRST_BYTE_TIMEOUT_MS` to `1800000` (the 30 min maximum) for all new sessions. Not yet in `scripts/claude-m1.sh` or the vm1 install; validate on the run first. The A/B split is sessions before and after this timestamp.
- **Still open:** 30 min is the client maximum, but prefill plus queue wait can exceed it once t3 contexts approach 90k tokens. The server-side fix: the gateway sends SSE `event: ping` keepalives (Anthropic protocol; also OpenAI-style comments) while a streaming request is queued or prefilling. That fixes every streaming client (Claude Code, OmniRoute, PlutusBot) regardless of their timers. Proposed, not applied (gateway change plus restart mid-study).
- **Other:** t1 25/25 pass this window. t2 1 pass (ChromaSense srs_trace, 40 min), 1 timeout (above). Memory free dipped to 39% (engine RSS 24 GB with ~50k-token contexts); swap still flat at 413 MB; no thermal limiting; no restarts.

### 2026-11-13 ~16:45 check-in (2.7 h, t2 phase), M1 local time

- **Sessions (2 h window):** t1 24/24 pass. t2 1/2: ChromaSense `srs_trace` passed (40 min, 11 turns). CookBook `srs_trace` (`1113-162934-L0-0026`) **timed out at 60 min**. That's the session hit by the 300 s stream-watchdog loop; it lost ~22 min on one turn and logged `api_retry`×3. Counted as a client-config failure, not a model failure.
- **Fix verification (`CLAUDE_STREAM_IDLE_TIMEOUT_MS=1800000`, live 15:49):** both sessions running now show the variable in `/proc/<pid>/environ`. **0 `stream_closed_before_completion` since 15:44:35**, and no stream-to-non-stream fallbacks from sessions since then. The fix hasn't been tested under load yet: since 15:55, every large turn (31k–63k tokens) hit the prefix cache (prefill 700–9000 tok/s), so no streamed TTFT went over 300 s. The test case is the next session whose first big prompt is uncached; the next check-in should look for a TTFT > 300 s that *completes* with `stream=True`.
- **Gateway `disconnected_in_queue` 0 → 4** (15:52, 16:09, ~16:30, 16:39). Probes never disconnect (900 s timeout, all ok), so these are Claude Code clients. 16:09 and ~16:30 line up with new session starts, which suggests Claude Code cancelled queued side requests. Likely harmless; not root-caused yet. 0 rejected, 0 queue timeouts, 0 upstream errors.
- **Probes:** 100% ok (52 per type). The latency tail comes from queueing: `oai_chat` max 6.0 min (15:33, behind the uncached 49k prefill), and `oai_tool` max 5.6 min. Since 15:55, the worst has been ~62 s.
- **Long decode noted:** one t2 turn generated 7,518 tokens in 599 s (16:43, finish=tool_use). It's normal streaming and not a timeout risk with the new watchdog, but a 10-min single turn shows how expensive verbose t2 turns are at ~13 tok/s.
- **Model-side tool errors:** 11 in 5 sessions, all recovered (wrong relative paths; compound Bash commands the allowlist won't auto-approve).
- **M1:** swap flat at 413 MB, mem free min 39% (down from 53%; engine RSS up to 24.2 GB with ~50–63k-token KV caches), compressed 1.05 GB, no thermal limiting, 0 engine/gateway restarts. Watch the RSS trend when t3 starts at 5 h.
- **No tuning changes this check-in.**

### 2026-11-13 ~19:40 CST check-in (4.7 h, t2 phase). Engine times are M1 local (MST); session ids are vm1 (CST)

- **Sessions (2 h window):** t1 2/3 (`1113-180901-L1-0029` tiny_edit timed out at 25 min: repeated Edit `old_string` mismatches by the model, plus ~100 s queue wait per turn behind t2 prefills). t2 0/2: `0031` ChromaSense srs_trace scored wrong_answer for printing a literal `VERDICT: implemented/5` (suite prompt bug, see below). `0032` ChromaSense increment_plan timed out at 60 min with 2× `api_retry`. Throughput is low: with 2 lanes, every Claude Code request is > 8k tokens, so everything goes through the single long-prompt lane.
- **Stream drops continue with the watchdog fix in place.** The engine logged `stream_closed_before_completion` at 17:29:40, 17:45:18 and 18:28:10, each followed by a client retry. The two analysed drops came **~318–330 s after the request went quiet**: a 49,303-token prefill started 17:39:49 and dropped 17:45:18; a 37,557-token prefill started 18:22:52 and dropped 18:28:10. Each time, `disconnected_in_queue` also went up by 1 in the same minute: **a second session's queued request (other lane, other process) dropped at the same instant.** The driver env and `/proc/<pid>/environ` confirm all three watchdog variables were 1800000.
- **Isolation experiments (all on vm1 → M1, Claude Code 2.1.323, watchdog vars = 1800000):**
  1. Real `claude -p` against a localhost fake engine that withholds response headers for 330 s: **no retry**, succeeded at 330 s. Same with headers first and `ping` events every 30 s. *(A separate session also showed that with no env vars the client aborts at exactly 300.0 s, so the env fix works client-side.)*
  2. Raw idle TCP over Tailscale, vm1 → M1, 420 s silence before headers and 420 s silence after headers: **both fine**.
  3. Real `claude -p` → Tailscale → a **copy of the current gateway** on the M1 → fake engine silent for 330 s before headers: **no retry**, succeeded. Same through the new keepalive gateway.
  - **Conclusion:** no single component (client watchdog, Tailscale idle, gateway, uvicorn) drops a silent 330 s request in isolation. The live drops kill **two independent clients' connections at once**, which points at a shared event under real load: the engine (prefill holding the GIL/event loop?), the M1 network stack, or something on vm1. **Not yet root-caused.**
- **Suite changes (deployed by drain-restart, ~20:00 CST):**
  - `driver.py`: every stream event is stamped with receive time (`_t`). For any non-passing session, or one with `api_retry`, Claude Code's own transcript (per-request timestamps and API error text) is kept as `sessions/<id>.cc-*.jsonl.gz` instead of being deleted. The next drop will show the exact client-side error and timing.
  - `tasks.py` (from a duplicate monitoring session): the srs_trace prompt now asks for `VERDICT: N/5` with a digit, so `0031` was a suite false negative.
- **Gateway keepalive implemented and tested, NOT deployed** (`gateway/gateway.py`, 8 new tests, 48/48 pass ×3):
  - for streaming requests, if the slot and the engine's response headers don't arrive within `KEEPALIVE_S` (15 s), the client gets 200 at once with `event: ping` (Anthropic) / `: keepalive` (OpenAI) every 15 s while it is queued or prefilling;
  - a later failure becomes an SSE error event (`overloaded_error` for queue timeout/full);
  - fast errors keep their real status codes;
  - pings are only inserted between events;
  - setting `KEEPALIVE_S=0` restores the old behaviour.
  - While building it, I found and fixed a cancellation bug: awaiting the connection-owner task from a cancelled request kept re-cancelling it, so the engine connection was never closed. The engine would have kept generating for a client that was gone.
  - Deploying it needs a gateway restart mid-study, which is the user's call. It should also protect clients without the env fix (OmniRoute/PlutusBot, other Claude Code installs).
- **M1:** swap max 244 MB, flat; mem free min 27% (engine RSS max 26.5 GB); no thermal limiting; 0 engine/gateway restarts. Gateway 0 rejected / 0 timeouts / 0 upstream errors; `disconnected_in_queue` 14 total.

### 2026-11-13 ~22:00 CST check-in (6.7 h, t3 phase started). **Root cause of the remaining drops found**

- **Cause:** Claude Code 2.1.323 abandons a request after **360 s of silence**, even with `API_TIMEOUT_MS=3600000` and all three stream-watchdog variables at their 1,800,000 maximum. The first kept Claude Code transcript (`1113-210150-L1-0003`) shows `api_error "Request timed out."` exactly 360.3 s after the request was sent (03:01:51.2 → 03:07:51.5 UTC); then it retried. The earlier "~320–330 s after prefill start" drops are this same 360 s limit, measured from when the client sent the request: the request first waited in the gateway queue. *(This corrects the ~19:40 entry: my 330 s experiments were too short to hit it.)*
- **Reproduced in isolation** (real `claude -p` on vm1, production timeout env, fake engine on localhost):
  - 420 s with no headers → retry at 361 s;
  - 420 s silent after headers → retry at 360 s (the retry is a re-POST);
  - **headers first, then `event: ping` every 30 s for 450 s → success at 450 s, no retry.**
- **Fix:** the gateway keepalive (implemented, 48/48 tests, not yet deployed) sends `event: ping` every 15 s while a request is queued or prefilling, which removes every silent gap. No client-side setting reaches the 360 s limit. Until it's deployed, every Claude Code turn whose queue wait plus prefill goes over 6 min (uncached ~35k+ tokens, or any request queued behind one) is abandoned and retried. The engine keeps prefilling the abandoned copy, so each drop costs up to 6 min of client time plus wasted M1 work. **Awaiting the user's OK to deploy (needs a ~10 s gateway restart).**
- **Suite bug fixed:** `1113-210150-L1-0003` tiny_edit was scored wrong_answer, but the edit was correct: the marker went on line 1 after the UTF-8 BOM, and CRLF was preserved. The checker saw the BOM move onto the marker line. `tasks.py` now compares without BOMs; verified on a synthetic BOM+CRLF file (correct edit passes, a content change still fails). Synced to vm1; takes effect at the next driver restart.
- **t2:** 2 timeouts at 60 min (`0036` studybuddy review: slow, with 11 permission-denied compound Bash commands; `0038` Play increment_plan: `api_retry`, the same 360 s drop). t1 3/4 (the 4th is the BOM false negative). **t3 increment campaigns have started** (Play).
- **Probes:** 100% ok. Queueing tail: anth_msg max 4.5 min, oai_chat 4.3 min.
- **M1:** swap ≤ 236 MB flat, mem free min 35%, engine RSS max 24.3 GB, no thermal limiting, 0 restarts. Gateway 0 rejected / 0 timeouts / 0 upstream errors; `disconnected_in_queue` 20 (these are 360 s client aborts of queued requests).

## 2026-11-13 ~23:40 CST check-in (elapsed 8.7 h)

- Probes: 59/59 on every probe and 16/16 burst4 in the window. `oai_chat` p90 32 s, max 2.5 min: it queues behind long Claude Code prefills.
- M1 health: swap max 228 MB, mem free min 35%, engine RSS max 23.2 GB, no thermal limiting, no restarts.
- `disconnected_in_queue` is now 33 (cumulative), so the 360 s client drops continue. The keepalive gateway is still not deployed and awaits the user's OK.
- Session 1113-212957-L1-0005 (t3 increment, Play/nyrna baseline) hit the 2 h wall clock (rc 143):
  - 11 `api_retry`, all the 360 s silence drops, so a large share of the session was spent re-sending turns;
  - 19 permission denials: compound Bash (`... ; command -v flutter`, `git`, `ls ~/development`) is not on the allowlist;
  - vm1 has no flutter, dart or dotnet, so Flutter and C# increments cannot build or test there (node and python3 only). This is a workload limit, not a server error; I'll note it in the final summary rather than install toolchains mid-run.
- Suite fix (23:40 CST): added read-only and workspace-git commands to `stress/session-settings.json` (`command -v`, `which`, `test`, `cd`, `awk`, `cut`, `uniq`, `xargs`, `file`, `stat`, `du`, `git status/diff/log/init/add/commit`, `true`). Synced to vm1. The driver reads this file per session, so no restart.
- In flight: L0-0006 (t3 plutus-assistant, 112 min), L1-0007 (t3 BID-TAB-BOT; one retry at 6.0 min, the 360 s limit again).

## 2026-11-14 ~01:40 CST check-in (elapsed 10.7 h)

- Every Claude Code session since 21:47 CST hit its wall clock:
  - 1113-214722-L0-0006, t3 increment plutus-assistant: 120 min, one compaction, no INCREMENT line;
  - 1113-233004-L1-0007, t3 increment BID-TAB-BOT: 120 min, 8 `api_retry`, one compaction;
  - 1113-234729-L0-0008, t2 srs_trace Play: 60 min, 6 `api_retry`, no VERDICT.
- `disconnected_in_queue` went from 33 to 49 in 2 h. With two Claude Code lanes sharing the single long-prompt slot, queue wait plus prefill often goes past 360 s. Each drop adds about 6 min of dead time, and the abandoned prefill keeps running on the engine and delays everything behind it. Probe tails show the same thing: `oai_chat` max 7.0 min and `anth_msg` max 4.6 min, against p50 of 1 s.
- This is the dominant failure of the study. Fixing it needs either the gateway keepalive (built and tested, not deployed: awaiting the user's OK) or dropping to one Claude Code lane. I'm not changing the lane count, because that changes the concurrency profile the study measures.
- Two new permission denials come from Claude Code's own safety rule ("changes directory before running a version-control command") and from `git -C <path> status`. These are client policy, not suite bugs; left as is.
- M1 health: swap max 220 MB, mem free min 42%, RSS max 21.7 GB, no thermal limiting, no restarts. The only server error lines are 2× "client went away", which are the drops.

## 2026-11-14 ~03:50 CST check-in (elapsed 12.7 h)

- Every session still hits its wall clock:
  - 1114-004735-L0-0009, t3 increment: 120 min, 2 retries, one compaction;
  - 1114-013010-L1-0010, t2 increment_plan: 60 min, 5 retries;
  - 1114-023017-L1-0011, t2 srs_trace: 60 min, 3 retries.
  - `disconnected_in_queue` is now 60.
- Second cause of silent streams found: **tool calls are not streamed.**
  - Reproduced from vm1 through the production gateway with a forced `Write` of a ~150-line file: `message_start` at 4 s, then 484 s with no bytes, then the whole tool_use block at once.
  - The engine's tool-call parser buffers the call until it is complete. Thinking deltas, by contrast, stream fine (653 deltas, max gap 0.3 s).
  - Any tool call that takes over ~360 s to generate (about 4k tokens at ~11 tok/s) is abandoned by Claude Code and re-sent. The prompt is identical, so it is a cache hit, but the model regenerates the same silent call and is abandoned again: a livelock.
  - Seen in the engine log: one 48,019-token prompt completed three times, each with 5,497 generated tokens; the two copies after the first had a cached prefill and still took 478–481 s each.
  - This is why the t3 increments (which write files) cannot finish.
- Compaction is also slow: L0-0009 spent ~36 min in a `compacting` status. Summarizing a 90k context means a long uncached prefill plus a long generation.
- Fix: the pending gateway keepalive already pings during mid-stream silence at event boundaries. Added a test for exactly this case (`message_start`, silence, rest): 49/49 pass. Still not deployed, awaiting the user's OK.
- Longer-term: stream tool-call argument deltas in the engine (mlx-vlm Anthropic adapter) instead of buffering.
- M1 health: swap max 220 MB, mem free min 35%, RSS max 23.4 GB, no thermal limiting, no restarts.

## 2026-11-14 ~05:40 CST check-in (elapsed 14.7 h)

- No change in the pattern: 1114-024741-L0-0012 and 1114-033023-L1-0013 (t3 increments) both hit 120 min, with 4 and 3 retries. `disconnected_in_queue` is now 74.
- Their permission denials are the model looking for a Flutter toolchain outside the workspace (`~/development/flutter`), plus Claude Code's built-in safety rules (cd before git, a relative path after cd while a Read deny rule exists, runtime-determined find arguments). These are not suite bugs, so no allowlist change. The fact that Flutter is missing on vm1 stands, as noted at 23:40.
- Probes are all OK. Tails improved a little: `oai_chat` max 5.4 min, `oai_stream` max 53 s.
- M1 health: swap max 220 MB, mem free min 38%, RSS max 22.7 GB, no thermal limiting, no restarts.
- The gateway keepalive (covering queue, prefill and tool-call silence) is still undeployed, awaiting the user's OK.

## 2026-11-14 07:05 CST: gateway keepalive deployed (user approved)

- Restarted `local.m1model.gateway` (`launchctl kickstart -k`) at 06:05:47 MST. It was healthy after 2 s and vm1 traffic resumed at once. Two sessions were in flight (L0 t3 ChromaSense, L1 t2 ChromaSense); Claude Code retries a refused connection.
- Config: `KEEPALIVE_S=15` (default). Streaming requests get an `event: ping` (Anthropic) or `: keepalive` comment (OpenAI) every 15 s of silence, at event boundaries, while queued, in prefill, or while the engine buffers a tool call.
- Verified from vm1 through production with the forced-`Write` reproduction: 549 s total (330 s queued behind stress traffic, 219 s of silent tool-call generation). 36 pings; the longest gap the client saw was 15.1 s (it was 484 s before the fix).
- Expected effect: `disconnected_in_queue` (74 at deploy) and `api_retry` should flatten, and t3 increments should be able to finish. Check at the next check-ins.

## 2026-11-14 ~07:40 CST check-in (elapsed 16.7 h; 33 min after the keepalive deploy)

- Since the deploy, `disconnected_in_queue` is 0 (counters reset on restart; it was 74 before). The two running sessions (L1-0016, L0-0017) each had exactly one `api_retry`, at +0.1 min: that was the restart itself. None since.
- Finished in the window, both started before the deploy: 1114-044747-L0-0014 (t3, 120 min, 8 retries) and 1114-053029-L1-0015 (t2 increment_plan, 60 min, 3 retries) timed out.
- Probe tails grew, from the pre-deploy queueing plus the restart: `oai_chat` max 7.9 min, `anth_msg` max 6.8 min, `anth_count` max 118 s, burst4 p90 25 s. All 43 probe rounds were OK.
- M1 health: swap max 220 MB, mem free min 33%, compressed max 3.2 GB (up from 1.7), RSS max 24.1 GB, no thermal limiting, no engine restart. The 1 gateway restart is the deploy.
- Next check: whether the t3 increments started after the deploy (L1-0016, L0-0017) finish inside 120 min.

## 2026-11-14 ~09:45 CST check-in (elapsed 18.7 h)

- Correction to the 07:40 note: 1114-063036-L1-0016 and 1114-064755-L0-0017 both started *before* the deploy. The session ids use vm1 time (CST), an hour ahead of the M1's MST. All their 360 s retries were before 06:05 MST, and the last retry in each was the restart itself. **There have been no 360 s retries since the keepalive went live.** The gateway's `disconnected_in_queue` of 4 since the restart matches the driver killing two timed-out sessions (rc 143) and the 2× "client went away" engine lines.
- Both still timed out at 120 min, with zero Write/Edit calls. The 0017 transcript shows a healthy but slow agent:
  - each step is a 4–11 min wait (thinking 8k–23k chars at ~10 tok/s on a 50–60k context, while sharing the single long-prompt slot with the other Claude Code lane);
  - its last ~60 min were spent verifying that increment 01 holds.
- Suite issue: the campaign workspace copies are already-built projects (BID-TAB-BOT SRC is at 1.0.0b1, tracking row 01 is green). So "implement increment 01" turns into a verification task. vm1 also has no uv, pytest or project deps, and no network for installs, so the model checks by hand with `python3 -c`. Left as is for this run; noted for the summary. A future run should use a fresh skeleton, or the next red increment, plus a provisioned toolchain.
- Tuning (09:45 CST): `stress.sh set s1 "c['limits']['t3']['timeout_s']=14400"`, raising t3 from 2 h to 4 h. It applies to t3 sessions that start from now (the running L1 t3 keeps 2 h), so that at least one t3 can show whether an increment completes once the drops are gone.
- t1 count_files 1114-084801-L0-0019 passed (17 min, TTFT 4.9 min while queued behind the t3 prefill).
- Probes all OK (`oai_chat` max 4.8 min, `oai_stream` 6.0 min: queueing behind long prefills; the probes are short prompts on the normal lane, so this is engine contention, not the gateway lanes). M1: swap 220 MB, mem free min 33%, compressed 1.9 GB, RSS 23.3 GB, no thermal limiting, no restarts.

## 2026-11-14 ~09:55 CST: study extended to 42 h (user request)

- `stress.sh set s1 "c['duration_h']=44"` (was 26). The driver stops itself at 44 h; the final summary and stop come at the first check-in at or after 42 h elapsed.
- The 2-hourly check-in job is replaced with a 42 h stop condition.
- At 18.7 h elapsed, the planned end is around 2026-11-15 ~09:00 MST.

## 2026-11-14 ~11:40 CST check-in (elapsed 20.6 h): head-of-line blocking fixed

- All 4 sessions that ended in the window timed out, with **zero** `api_retry` (the keepalive holds):
  - 1114-090507-L0-0020 t2 srs_trace;
  - 1114-100514-L0-0021 t1 count_files: 25 min, no response at all;
  - 1114-103019-L0-0022 and 1114-103048-L1-0023, t2 reviews;
  - plus 1114-083042-L1-0018, t3 (started before the t3 4 h limit, so it still had 2 h).
- Root cause, from the engine log:
  - at 09:05:07 MST, a t3 request (56,068 prompt tokens, all but 109 cached) generated **13,832 tokens in 1,411 s** (one huge tool call at 10.1 tok/s);
  - every Claude Code request is >8k tokens, so all of them use the long-prompt lane, which allows 1 at a time and was held until the request *finished*;
  - so 0021's first request (~11k tokens) waited the full 23.5 min and the t1 hit its 25 min limit with no answer; the reviews lost time the same way.
  - The lane exists to serialize prefills, and decode doesn't need it: the engine does continuous batching with `--max-num-seqs 4`.
- Fix (gateway code, tests, deployed):
  - `Slot.release_long()` leaves the long-prompt lane on the engine's first streamed bytes, in both the plain relay and the keepalive pump;
  - the per-key and global slots stay held through decode;
  - verified in mlx-vlm's `server/anthropic.py` that `message_start` is only emitted with the first generated token, so the first byte means the prefill is over (the OpenAI path is the same);
  - non-streaming requests keep the lane to the end (no first-byte signal);
  - tests: lane released after the first chunk (with and without keepalive; fails without the fix) and prefill still serialized. 52/52 pass.
  - Gateway restarted 10:35:47 MST, up in 2 s; traffic resumed.
- M1 health: all probes OK (burst4 p90 2.6 min and `oai_chat` max 6.3 min, same HOL cause, since the probes queue behind the same engine), swap 220 MB, mem free ≥33%, no thermal limiting, no engine restart.

## 2026-11-14 ~13:40 CST check-in (elapsed 22.6 h; 2 h after the lane fix)

- Since the lane fix:
  - `disconnected_in_queue` 0, `timeouts` 0;
  - both t1s passed: 1114-113025-L0-0024 tiny_edit in 6.2 min, 1114-113054-L1-0025 count_files in 7.4 min (their single `api_retry` was the 10:35 restart);
  - probe tails shrank: `oai_chat` max 2.3 min (was 6–8 min), burst4 p90 6 s (was 2.6 min), `anth_msg` max 9 s;
  - the one `oai_tool` RemoteDisconnected was the restart.
- 1114-113823-L1-0027 (t2 review, 60 min) timed out on capacity, not on an error:
  - its 13th-minute request (52,030 prompt tokens, 40k cached; 2.3 min prefill) then decoded **10,129 tokens in 44.5 min at 3.9 tok/s** and was cancelled by the driver's kill;
  - the transcript shows nothing for those 47 min because the driver records completed messages only.
- Capacity finding:
  - with the lane released after prefill, 2–3 requests decode at once (`in_flight` 2–3 for ~95% of engine log lines);
  - per-stream decode falls from ~11–13 tok/s to ~3–4 tok/s;
  - aggregate decode does **not** rise: completed-token throughput was ~8.5–9.2 tok/s before and ~6.9 tok/s after (a rough measure: long generations are counted at their end time).
  - The engine's continuous batching on the M1 gives fair sharing, not more total throughput, and concurrent prefill chunks interrupt decode.
  - Net effect: short tasks no longer wait behind a 20+ min generation; long tasks run ~3× slower each.
  - Kept: it removes 25 min of head-of-line stalls and the server stays responsive.
- The model is verbose for this hardware: a single review or increment turn often generates 5–14k tokens (mostly reasoning or one big tool call). That is 8–25 min at full speed, so t2 (60 min) and t3 limits are tight by design. Not changing the limits again; the timeouts are the capacity result.
- M1 health: swap max 212 MB, mem free min 31%, compressed max 2.3 GB, RSS max 21.8 GB, no thermal limiting, no engine restart (1 gateway restart = the deploy).

### 2026-11-14 ~15:35 CST check-in (elapsed 24.6 h)

- **First t3 increment pass:** L0 `1114-113644-L0-0026` (Play, increment) passed in 12,058 s (3.35 h, 42 turns), inside the 4 h t3 limit raised at ~09:45. Before that change, every t3 had hit its 2 h limit.
- In flight: L1 `0028` (BID-TAB-BOT t3, 174 min) and L0 `0029` (Play t3, 35 min). No sessions finished in the 2 h window apart from those listed above.
- Probes: 476/476 ok. p90 ≤ 11 s, one oai_chat max of 19 s. The lane fix keeps the probe tails short.
- Gateway: served 953, `disconnected_in_queue` 0, timeouts 0, upstream_errors 0. No new engine error lines since 11:38 MST (that one was the 0027 review timeout closing its stream).
- Memory: `mem free` dipped to 11% (report minimum) and briefly 0.06 GB free at one sample, with wired up to 43 GB. These are transient KV/prefill spikes during concurrent long prompts. Wired returns to 25–30 GB within the next sample, swap stays flat at 212 MB, and pageouts are near flat (+0 since 13:00). Not a leak, so no action. Engine RSS ≤ 23 GB, no thermal limiting, no restarts.
- No tuning changes.

### 2026-11-14 ~17:35 CST check-in (elapsed 26.6 h)

- **t3 increments now pass routinely:** L1 `0028` (BID-TAB-BOT, 3.1 h, 43 turns) and L0 `0029` (Play, 1.9 h, 46 turns) both passed. That makes 3 passes in a row since the 4 h limit and the lane fix. `0030`/`0031` (t3) are in flight.
- **Suite bug fixed (report.py):** `--since-h` filtered sessions by `ts_start`, so multi-hour sessions that *finished* inside the window were left out ("No sessions yet"). It now filters by `ts_end` (falling back to `ts_start`). Synced to vm1. The driver doesn't use it, so no restart was needed.
- **Probe tails:** 464/464 ok, but 8 probes took 21–199 s (oai_chat 199 s at 14:37 MST, 154 s at 14:54; oai_tool 106 s; anth_msg 71 s). Root cause, from the engine log: a Claude Code turn prefilled 22,741 tokens with `cached_tokens=0` at 107 tok/s for 212 s (14:37:02–14:40:38 MST). While a prefill runs, mlx-vlm's continuous batching doesn't interleave other work, so the small probe waited behind it. Uncached large prefills are rare (3 of 54 large prefills from 14:00–16:59 MST; the rest hit the prefix cache at ~2,000 tok/s). Likely triggers are the client's compaction (`compact_boundary`×1) or a cache miss after the other lane's prompt displaced it. This is an engine limitation, not a gateway bug. Follow-up candidate: chunked prefill that yields to decode/short requests. No tuning.
- Gateway: served 1,416, `disconnected_in_queue` 0, timeouts 0, upstream_errors 0. No new engine error lines.
- Memory: report min `mem free` 7%, which is the same transient wired-memory spike pattern during concurrent long prefills. Swap is flat at 212 MB, with no thermal limiting and no restarts.

### 2026-11-14 ~19:35 CST check-in (elapsed 28.6 h)

- L1 `1114-154613-L1-0030` (BID-TAB-BOT t3, 3.5 h, 32 turns) passed. That makes 4 t3 passes in a row. L0 `0031` (Play t3, 163 min) and L1 `0032` are in flight.
- Probes: 464/464 ok. The tails are the same as at the last check-in (oai_chat max 3.6 m, oai_tool 120 s), and the cause is unchanged: 3 of 47 large prefills from 16:00–18:59 MST had `cached_tokens=0` and ran at ~107 tok/s (26k tokens in 246 s at 16:54, 11k in 104 s at 18:18). While each one runs, everything else stalls. Logged as an engine limitation only, with no change.
- Gateway: served 1,884, with 0 timeouts, disconnects and upstream errors. No new engine error lines (24 total, the last one at 11:38 MST). `mem free` min 26%, swap flat at 212 MB, no thermal limiting, no restarts.
- No tuning changes.

### 2026-11-14 ~21:35 CST check-in (elapsed 30.6 h)

- **t3 timeout:** L0 `1114-164939-L0-0031` (Play `03-nyrna-parse-pid-flags.md`) hit the 4 h limit after 115 assistant messages, rc 143. The transcript shows the code and tests were written (`argument_parser.dart` plus its test). The model then spent its last turns double-checking which files it had changed: `find -newer`, then `-mmin -60`, then `ls --time-style`. It also couldn't run the Dart tests, because vm1 has no flutter/dart; 11 `permission_denied` events were `which flutter dart` and `ls ~/...` outside the workspace. Classification: capacity plus the known missing-toolchain gap, not a server error. The one new engine `stream_closed_before_completion` line is the driver killing this session at its limit.
- The t3 record since the 4 h limit and lane fix is now 4 pass, 1 timeout. L0 `0033` (Play) and L1 `0032` (BID-TAB-BOT, 136 min) are in flight.
- Probes: 465/465 ok, with tails up to 4.4 m. Same cause as before: 2 of 20 large prefills from 19:00–20:59 MST were uncached and stalled the engine.
- Gateway: served 2,338, with 0 timeouts, disconnects and upstream errors. `mem free` min 15% (transient), swap flat at 212 MB, no thermal limiting, no restarts.
- No tuning changes.

### 2026-11-14 ~23:35 CST check-in (elapsed 32.6 h)

- **t3 timeout, and a new finding: auto-compaction costs about 2 h on this model.** L1 `1114-191628-L1-0032` (BID-TAB-BOT `03-contracts-and-errors.md`) hit its 4 h limit with only 45 assistant messages.
  - The transcript shows the client in `status: compacting` from 19:34 to 22:00 CST (262 status events), with one `compact_boundary` at 22:01: trigger auto, pre 85,792 tokens, post 20,812, **`duration_ms` 7,237,174 (2.0 h)**.
  - The engine log has the compaction request: prompt 76,588 tokens, **14,603 generated tokens in 5,593 s (2.6 tok/s, finished 21:01 MST)**. The model writes a very long, thinking-heavy summary while the other lane is also decoding.
  - After compaction, the session resumed at ~21k-token prompts but ran out of time while still checking for pydantic/pytest (missing on vm1).
  - Classification: a real cost of the claude-m1 setup (client compaction × verbose model × slow shared decode), not a gateway error.
  - Mitigation candidates, not applied mid-run and not clearly right: cap the summary's output length or turn off thinking for compaction requests at the gateway (needs a reliable way to detect the compaction prompt); or let long sessions compact less often by raising the compaction threshold, trading longer prefills.
- The t3 record since the 4 h limit and lane fix is now 4 pass, 2 timeout. L0 `0033` (Play, 163 min) and L1 t2 review (plutus-assistant) are in flight.
- Probes: 472/472 ok, tails up to 4.4 m. Same uncached-prefill cause (2 of 24 large prefills from 21:00–22:59 MST).
- Gateway: served 2,787, with 0 timeouts, disconnects and upstream errors. The new engine `stream_closed_before_completion` is this session's kill at its limit. `mem free` min 15% (transient), swap flat at 212 MB, no thermal limiting, no restarts.
- No tuning changes.

### 2026-11-15 ~01:35 CST check-in (elapsed 34.6 h)

- L0 `1114-204946-L0-0033` (Play t3, 3.4 h, 33 turns) **passed via BLOCKED**. The model correctly reported that the increment couldn't be verified without the toolchain, following the protocol.
- L1 `1114-231635-L1-0034` (t2 review, plutus-assistant `modules/tickets`) **timed out at 60 min**. It was still exploring after 58 assistant messages (sed/grep reads across `reasoning/claude/*`) and never wrote its FINDINGS line. Every t2 review in this run has now timed out: they become wide read-everything explorations that one hour at ~3–4 tok/s can't finish. Classification: capacity plus model behavior. A 2 h review limit would be the tuning if review completion mattered, but it would also take time away from t3 in the remaining hours, so it's left at 1 h.
- The t3 record since the 4 h limit and lane fix is now 5 pass (one of them a correct BLOCKED), 2 timeout. In flight: L0 Play t3 (82 min) and L1 plutus-assistant t3 (76 min).
- Probes: 472/472 ok, tails ≤ 65 s. No uncached large prefills from 23:00–00:59 MST (0 of 11).
- Gateway: served 3,256, with 0 timeouts, disconnects and upstream errors. The one engine stream-closed line is 0034's kill. `mem free` min 32%, swap flat at 212 MB, no thermal limiting, no restarts.
- No tuning changes.

### 2026-11-15 ~03:35 CST check-in (elapsed 36.6 h)

- Quiet window. No sessions finished. Both lanes are on t3 increments (Play 202 min, plutus-assistant 196 min), and both reach their 4 h limits within about 40 min.
- Probes: 470/470 ok. One oai_chat took 2.9 m; the cause is the same as before, an uncached large prefill (1 of 5 from 01:00–02:59 MST).
- Gateway: served 3,711, with 0 timeouts, disconnects and upstream errors. No new engine error lines. `mem free` min 27%, swap flat at 212 MB, no thermal limiting, no restarts.
- No tuning changes.

### 2026-11-15 ~05:35 CST check-in (elapsed 38.6 h)

- L1 `1115-001641-L1-0036` (plutus-assistant t3) **passed** in 3.9 h, 29 turns. It included one auto-compaction (pre 71,568 tokens) that took **62.8 min**. That's the second sample of the compaction cost: 1–2 h per compaction on this setup.
- L0 `1115-001100-L0-0035` (Play `02-switcher-skeleton.md` t3) **timed out** at 4 h after 89 assistant messages, with no compaction. It was a long verification-heavy run without the toolchain, plus permission denials (`cd … && git …`, `ls ~/…`). Capacity, not a server error.
- L0 `1115-041107-L0-0038` (t2 review, studybuddy `gateways`) **timed out** at 60 min: the same over-exploration pattern as every other review.
- t3 record since the 4 h limit and lane fix: 6 pass, 3 timeout. In flight: L0 t2 increment_plan (BID-TAB-BOT) and L1 t3 (plutus-assistant, 84 min).
- Probes: 458/458 ok. Tails up to 2.7 m and oai_chat p90 48 s, from 3 uncached large prefills of 33 in 03:00–04:59 MST.
- Gateway: served 4,173, with 0 timeouts, disconnects and upstream errors. The 2 engine stream-closed lines are the two driver kills at the limit. `mem free` min 30%, swap flat at 212 MB, no thermal limiting, no restarts.
- No tuning changes. About 3.4 h remain to the 42 h mark.

### 2026-11-15 ~07:35 CST check-in (elapsed 40.6 h)

- L0 `1115-051113-L0-0039` (t2 increment_plan, BID-TAB-BOT `14-reference-store.md`) **timed out** at 60 min. It ran an auto-compaction (pre 78,267 tokens) that took **22.3 min**, about a third of its budget. That's the third sample of the compaction cost: 22 min to 2 h depending on how much the summary decodes and what runs alongside.
- **Worst probe of the run: oai_chat took 9.4 m (564 s) at 04:48:55 MST.** From the engine log: a Claude Code request with 53,649 prompt tokens finished at 04:48:50. Its next turn (54,089 tokens, so the same conversation plus a few hundred tokens) then prefilled with **`cached_tokens=0`** for 558 s at 97 tok/s. The probe waited behind it.
  - This is a prefix-cache miss on a direct continuation, which shows the uncached prefills aren't only post-compaction. Either the prefix changed early in the prompt (the client re-rendering earlier content, such as reminders or stripped thinking), or the other lane's long prompt evicted the entry.
  - Follow-up: log the prompt prefix hash per request in the gateway to tell the two apart. Chunked or preemptible prefill in the engine would bound the stall either way.
- In flight: L1 t3 plutus-assistant (204 min) and L0 t3 Play (82 min).
- Probes: 448/448 ok; apart from the case above, tails ≤ 40 s. Gateway: served 4,604, with 0 timeouts, disconnects and upstream errors. The engine stream-closed line is 0039's kill. `mem free` min 21%, swap flat at 212 MB, no thermal limiting, no restarts.
- No tuning changes. The 42 h mark arrives around 08:30 MST / 09:30 CST. The final summary and stop happen at the first check-in after that.

### 2026-11-15 ~09:35 CST check-in (elapsed 42.6 h) — 42 h reached

- Last window: L1 `1115-040906-L1-0037` (plutus-assistant `02-dependencies-and-tooling.md` t3) timed out at 4 h. It spent its time hunting for pip/pydantic, which vm1 lacks. L1 `1115-080914-L1-0041` (t2 increment_plan) timed out at 60 min. Both are the known capacity and toolchain pattern. Probes 495/495 ok; gateway errors 0; M1 healthy.

## Final study summary (s1, 2026-11-13 19:30 CST → 2026-11-15 09:35 CST, 42.6 h of workload)

**Setup:** Claude Code (`claude-m1`) ran on vm1 against copies of the user's repos and SRS/master-prompt docs, sending requests through the gateway (:8080) to mlx-vlm Qwen3.8-27B-4bit on the M1 Max (`--max-num-seqs 4`, continuous batching). Two Claude Code lanes ran alongside tier-0 API probes every ~2 min. Phase limits were 25 min (t1), 60 min (t2) and 2 h (t3; raised to 4 h at ~09:45 CST on 11-14).

**Results (94 Claude Code sessions, 9,621 probes):**

| tier | n | pass | wrong | timeout | notes |
|---|---|---|---|---|---|
| t1 (lookups, tiny edits) | 53 | 49 | 2 | 2 | p50 4.3 min; 6–7 min after the lane fix |
| t2 (review, plan, SRS trace) | 21 | 2 | 1 | 18 | review 0/7, increment_plan 0/6, srs_trace 2/8 |
| t3 (multi-step increments) | 20 | 6 | 0 | 14 | 0/10 at the 2 h limit; **6/10 at 4 h** after the gateway fixes |

- Probes: 9,620/9,621 ok. The one failure was a `RemoteDisconnected` during a planned gateway restart. p50 ≤ 2 s (oai_tool 8 s); max 9.4 min (see the uncached prefill finding below).
- M1: swap max 413 MB (212 MB for the last 30 h, flat), engine RSS ≤ 26.5 GB. `mem free` fell as low as 7% only in transient wired-memory spikes during concurrent long prefills. No thermal limiting at any point (CPU speed limit 100%). **Zero engine restarts in 42 h**; the 2 gateway restarts were my deploys. All 32 engine error lines are `stream_closed_before_completion`, which is the client leaving: driver kills at the phase limit, plus pre-fix retries.

**Fixed during the study (gateway, uncommitted, 52/52 tests pass):**
1. **SSE keepalive pings** (`KEEPALIVE_S=15`). Claude Code drops a stream after 360 s of silence and retries. The engine is silent during long uncached prefills and **while it buffers whole tool calls** (it doesn't stream tool_use argument deltas; one large Write meant 484 s of silence and a retry livelock). Pings at event boundaries removed every 360 s abandon (verified max gap 15.1 s over a 549 s request).
2. **Long-prompt lane released at the first upstream byte.** All Claude Code turns are over 8k tokens, so all of them used the concurrency-1 long lane, and the lane was held through decode. A single 13.8k-token generation blocked everything for 23.5 min. Now the lane serializes prefill only. Result: t1 back to 6–7 min, `disconnected_in_queue` 0 for the rest of the run, probe p90 down to ~2 s.

Suite fixes: allowlist extensions in `session-settings.json`, a BOM fix in `tasks.py`, and the `report.py --since-h` window now filters by session end. Tuning: t3 limit 2 h → 4 h, duration 26 h → 44 h.

**Capacity findings (not bugs):**
- Decode is the bottleneck. One stream gets about 9–11 tok/s; with 2–3 concurrent streams each gets ~3–4 tok/s, and aggregate throughput stays about the same (~7–9 tok/s). This model often writes 5–14k tokens per turn (heavy thinking), so a single turn can take 25–60 min.
- **Auto-compaction costs 22 min to 2 h per event.** The model writes a 10–15k-token summary at 2–4 tok/s (measured: 2.0 h, 63 min, 22 min). This alone caused at least one t3 timeout.
- **Uncached large prefills block the engine.** Prefill without cache runs at ~100–110 tok/s, versus ~2,000 tok/s with the prefix cache. A 54k-token uncached prefill is 9+ min, during which mlx-vlm serves nothing else; this caused every multi-minute probe tail. About 5–10% of large prefills missed the cache, including direct continuations of the previous turn.
- **Reviews and plans don't converge in 60 min.** The model explores broadly (50–60 reads) and runs out of time before writing.

**Workload limits:** vm1 has only node and python3 (no flutter/dart/dotnet/uv/pip/pytest, no install network). Increments therefore can't run their tests, and models burn turns probing for toolchains; 155 `permission_denied` events came mostly from `ls ~/…` outside the workspace and compound `cd && git` commands.

**Recommended follow-ups:**
1. Engine: stream tool_use argument deltas, so the keepalive isn't the only defense against long silences.
2. Engine: chunked or preemptible prefill, so an uncached long prompt can't stall short requests for minutes.
3. Gateway: log a prompt-prefix hash per request, to find out why continuations miss the prefix cache (client prefix churn vs eviction by the other lane).
4. claude-m1: cap compaction output or turn off thinking for it (needs a reliable way to detect compaction requests). Consider a lower `max_tokens` or reasoning effort for agentic use, to cut 10k-token turns.
5. For practical use, run **one** Claude Code session at a time on this box. Concurrency adds no throughput and doubles each turn's latency.
6. Commit the gateway fixes (keepalive + lane release) and their tests.

Run stopped at 42.6 h with `stress/stress.sh stop s1`. This is a graceful stop: the driver starts no new sessions, and the two in-flight ones (a Play t3 at 201 min and a BID-TAB-BOT review) finish within their limits, about 40 min, before the driver exits. Those two aren't counted above.

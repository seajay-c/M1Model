# Lessons Learned: M1 Max 64 GB as an LLM Server

What the benchmarks, the 42 h stress study (`stress/FINDINGS.md`) and the build itself taught us, written so it
still applies if the model, engine or client changes. Each lesson says where the evidence is.

Hardware: MacBook Pro 16" (2021), M1 Max, 64 GB, 400 GB/s, run headless on AC. Measured Nov 2026.

---

## 1. Hardware and cooling

- **Cooling is a throughput setting.** Thermal pads between the internal heatsink and the bottom case make the
  backplate a heat spreader. The laptop runs upside down with old desktop CPU heatsinks on thermal pads over the
  hot spot, plus a raised fan curve (Macs Fan Control). Result: no thermal limiting (CPU speed limit 100%) at any
  point in 42 h of sustained load. *(stress/FINDINGS.md, final summary)*
- **Lid open with the display off cools better than lid closed.** If closed, `pmset -a disablesleep 1` is required.
- **Network:** at setup the Mac was on Wi-Fi (en0). Wired is preferable for a server.

## 2. macOS as a dedicated server

- **Don't sign into an Apple ID.** It removes iCloud sync, photo analysis and other background daemons.
- **Strip overhead:** Spotlight off (`mdutil -a -i off`), Time Machine off, Siri/Apple Intelligence off, Reduce Motion
  and Reduce Transparency on, non-essential apps and login items removed. *(scripts/phase1-harden.sh)*
- **Automatic updates off, by hand only.** An update can reset `pmset`, force a reboot mid-job or change the
  `iogpu` sysctl. Keep security data files on. Re-run the install scripts after each update.
- **Power:** `pmset -a sleep 0 disksleep 0 powernap 0 standby 0 autopoweroff 0 autorestart 1 womp 1`, High Power Mode
  (`powermode 2`) on the 16".
- **Auto-login needs FileVault off.** That's a conscious trade: services start unattended, but the disk is not encrypted.
- **Tailscale must run as a LaunchDaemon** (headless), or it isn't up before login.
- **Firewall on**, only SSH and the gateway port open. The engine binds 127.0.0.1 only.

## 3. Memory

- **Raise the GPU wired limit:** `sysctl iogpu.wired_limit_mb=56320` (55 GB), reapplied at boot by a LaunchDaemon.
  The default leaves much of the 64 GB unusable for the model. *(scripts/phase2-gpu-limit.sh)*
- **Long context is bounded by memory, not the model's advertised window.** An uncached 233k-token prompt ran Metal
  out of memory at 97.6% of prefill (after 70 min). 202k worked, peaking at the 55 GB limit. Practical ceiling:
  about 200k tokens for one request on a 27B 4-bit model. *(commit f2b69da)*
- **Only one very long request at a time.** A single ~200k prefill reaches the wired limit by itself, so two would
  crash the engine. The gateway's "huge lane" allows one >120k-token request at a time, held through decode.
  *(commit 94791f8)*
- **Token estimates must count everything:** system prompt, tool_use, tool_result and thinking blocks. Counting text
  only underestimated Claude Code prompts by ~30%. *(commit 7e4634c)*
- Swap stayed flat (~200–400 MB) through 42 h. Free memory dipped to 7% only in short spikes during concurrent long
  prefills.

## 4. Choosing a model

- **MoE beats dense on this bandwidth.** Qwen3.6-35B-A3B (MoE, ~3B active): 51–68 tok/s single, 136 tok/s total at 8
  streams. Qwen3.8-27B (dense): ~20 tok/s single (9–11 tok/s in long agent turns), ~27 tok/s total, prefill ~6× slower.
  We chose the dense 27B for quality anyway. Decide by the work: speed-bound jobs → MoE. *(bench/results-2026-11-12.md, plan.md)*
- **Speculative decoding (MTP) didn't help:** break-even at best, up to 2.3× slower at 4 streams. Benchmark before
  enabling it on any new model. *(bench/results-2026-11-13.md)*
- **Thinking models write a lot.** The 27B often wrote 5–14k tokens per agent turn. At ~10 tok/s that's 25–60 min.
  Keep thinking off by default and turn it on per request.
- **One model that does text, tools and images** (mlx-vlm with a vision-capable checkpoint) is simpler than a vision
  sidecar and costs about the same speed.

## 5. Engine

- **Plain MLX servers beat vllm-metal here.** mlx-lm was ~2.2× faster than vllm-metal 0.33.0 single-stream (23 tok/s)
  on the same model, but its server dropped connections above 8 concurrent requests. mlx-vlm became the engine.
  llama.cpp was never benchmarked. Re-test whenever versions change; these projects move monthly.
  *(bench/results-2026-11-12.md)*
- **The engine reports every cached model in `/v1/models`.** Health checks must use the one flagged `loaded`.
- **Known engine gaps (worth checking in any engine):**
  - It doesn't stream tool-call arguments, so a big tool call produces minutes of silence.
  - Prefill isn't chunked or preemptible: an uncached long prompt blocks every other request until it finishes.

## 6. Concurrency

- **4 concurrent streams is the knee.** Going 4 → 8 added 7% total throughput while each stream halved and
  time-to-first-token doubled. Benchmark the knee for each new model; don't guess. *(bench/results-2026-11-12.md)*
- **Concurrency doesn't add throughput for long agent turns.** With 2–3 streams, each got 3–4 tok/s and the total
  stayed ~7–9 tok/s. For agent work, run **one** session at a time.
- **Separate long prompts from short ones.** A 32k prompt slowed other streams ~5× for about a minute. The gateway lets
  prompts over 8k tokens prefill one at a time.
- **…but release that lane when prefill ends.** Holding it through decode let one 13.8k-token generation block
  everything for 23.5 min. The first streamed byte marks the end of prefill. *(FINDINGS, 2026-11-14 11:40)*

## 7. Prompt processing and caching

- **Prompt processing is the real bottleneck, not generation.** Uncached prefill ran at ~100–110 tok/s, cached at
  ~2,000 tok/s. A 54k-token uncached prefill takes 9+ minutes, and nothing else gets served meanwhile.
- **Prefix caching is what makes agents usable.** Keep system prompts and tool definitions byte-identical across
  requests. Cache misses still happened on 5–10% of large prefills, including direct continuations; logging a
  prompt-prefix hash per request would find out why.
- **Keep the SSD tier of the cache.** RAM-only (4 GB) evicted a 152k conversation's cache during its own next turn,
  forcing a full re-prefill. *(commit 67fd8db)* Watch SSD write volume.
- **Every new Claude Code session pays its ~11k-token system prompt uncached** (~2.5 min before the first token).
  Short one-off headless tasks are expensive for that reason.

## 8. The gateway (what every client-facing layer here needed)

- **Queue, don't reject.** Off-the-shelf proxies (LiteLLM) reject at their limit. A custom gateway with per-key,
  long-lane, huge-lane and global slots queues fairly; one flooding key never held more than 3 slots.
- **Send keepalives.** Clients drop silent streams: Claude Code after 360 s, then retries, which re-sends the whole
  prompt and can livelock. SSE `ping` every 15 s at event boundaries removed every abandoned stream.
- **Keepalives hide real stalls, so add a watchdog.** The gateway follows the engine log for prefill/decode progress
  and cancels a stream with no progress for 300 s (retryable error). *(commit 5f7011a)*
- **Detect repetition loops.** A response that turns into one repeated block is cut. Judge only the smallest
  repeating period, or a repeated line also looks like a repeated larger block. *(commit cafc0a8)*
- **Free slots on disconnect**, both while queued and mid-stream. Tested.
- **Rewrite model names** to the served model, so clients and OmniRoute keep working after a model swap.

## 9. Timeouts (check every layer)

- **Every layer has its own default, and the shortest one wins.** Failures came from: the Anthropic SDK's 600 s
  default (PlutusBot), Claude Code's stream watchdog (5–6 min), engine token wait, gateway queue/request, OmniRoute.
- **Size timeouts from the worst real prefill,** not from typical requests: uncached long prompts took 10–70 min.
  Current backstops are 2 h, with the watchdog doing the real stall detection.
- **The 10-minute pattern in logs** (`stream_closed_before_completion` every ~600 s) meant a client with a default
  timeout giving up mid-prefill.

## 10. Using Claude Code (or any agent harness) against a local model

- **Point it at the Anthropic-compatible endpoint** (`ANTHROPIC_BASE_URL`). Use a wrapper script (`claude-m1`) that
  sets base URL, key, timeouts and compaction window, and drops a parent session's `CLAUDE_*`/`ANTHROPIC_*`
  variables (they caused 401s).
- **Auto mode's safety check runs on Anthropic's servers**, so it denied every Bash call. A local PreToolUse hook
  (`claude-m1-guard.py`) replaces it: routine actions run, push/ssh/sudo ask, destructive commands are denied.
- **Set the compaction window yourself;** the harness doesn't know the model and assumes a 1M context. Compaction is
  expensive: the model writes a 10–15k-token summary at 2–4 tok/s (22 min to 2 h). Current setting: 200k.
- **What it's good at:** lookups and small edits (49/53 passed). **What it isn't:** broad reviews and plans in under an
  hour (2/21). It explores widely and runs out of time. Multi-step increments passed 6/10 with 4 h each.
- **Delegate, then check.** Use it for well-scoped tasks from a stronger model's session (`m1-task`) and review the
  diff.
- **Give the agent its toolchain.** Sessions without the project's test tools burned turns probing for them.

## 11. Operations

- **Everything as LaunchAgents with KeepAlive**, plus a health check every 60 s that restarts anything that stops
  answering, log rotation past 20 MB, and a weekly reboot (memory creep) that waits until the gateway is idle.
- **Result:** zero engine restarts in 42 h; 9,620/9,621 API probes passed (the one failure was a planned restart).
- **Keep all plists and install scripts in the repo** (`system/`, `scripts/install-services.sh`) so a rebuild is
  scripted.

## 12. Process

- **Measure before choosing.** Every concurrency, lane and timeout value came from a benchmark or stress run, and
  several guesses were wrong (the long lane held through decode, RAM-only cache, 90k compaction).
- **Long unattended stress runs find what benchmarks don't:** client watchdogs, cache misses, head-of-line blocking.
  Run one (≥ 24 h, realistic agent workload) after any engine, model or gateway change. *(stress/)*
- **Record decisions with dates and reasons** (`plan.md` decisions log). Things that changed: the model twice,
  the engine three times, the compaction window from 90k to 250k to 200k.
- **One source of truth:** GitHub. The Mac and vm1 both pull from it; rsync over SSH is only a fallback.

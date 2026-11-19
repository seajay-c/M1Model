# Long-run stress study

Drives the real production path for 24 h+: **vm1 → `claude-m1` (Claude Code, headless) → Tailscale → gateway :8080 → mlx-vlm (Qwen3.8-27B)**, using copies of the user's repos (`~/Repos/mine` on vm1, `.git` excluded) and their own `00-master-context.md`, increment prompts and SRS documents as the workload.

## Tests (escalating: small fish first)

| Tier | When | What | Pass check |
|---|---|---|---|
| **t0 probes** | every 2 min, whole run | 7 tiny API calls: OpenAI chat / stream / tool call, Anthropic messages / stream / count_tokens, stray `claude-haiku` alias. Burst of 4 concurrent streams every 30 min (per-key cap is 3) | HTTP 200, stream ends with `[DONE]` / `message_stop`, valid tool call, no error event |
| **t1 small** | from 0 h | One Claude Code session on one project copy: explain a file (≤400 lines), find which file defines a symbol, count files in a dir, **tiny edit** (insert one marker line) | Objective: `DONE` line; correct file; exact count; marker on disk and the rest of the file byte-identical (catches "claimed an edit it didn't make") |
| **t2 reasoning** | from 1.5 h | Read master context + SRS: trace 5 requirements to code (file:line), plan an increment from its prompt, review a source dir for bugs. Read-only | `VERDICT: n/5`, `PLAN-END` + paths, `FINDINGS: n` |
| **t3 agentic** | from 5 h | Increment campaigns: fresh project copy, then increments `01, 02, 03…` in order in the same workspace (state carries over, like a real build). Runs tests, writes code, updates tracking | `INCREMENT-DONE NN` or `INCREMENT-BLOCKED NN: reason` |

Projects: Play, plutus-assistant, ChromaSense (BlindSpot), BID-TAB-BOT (master context + increments + SRS); studybuddy, CookBook, agent-blueprint, SE-PROJECT-TEMPLATE (SRS / prompts only).

Default load: 2 concurrent Claude Code lanes plus the probes (the `claude-code` key allows 3 at once). From 5 h the mix is t1:t2:t3 = 1:2:3. Each session gets a fresh Claude config dir and fresh workspace. Limits: t1 25 min / 15 turns, t2 60 min / 40 turns, t3 120 min / 80 turns.

Every session is classified as `pass`, `wrong_answer` (transport fine, check failed), `timeout`, `max_turns` or `error` (API/client failure). This keeps "server broke" separate from "model got it wrong".

## Safety

`bwrap` can't run on vm1 (Ubuntu 24.04 restricts unprivileged user namespaces; changing that needs sudo, so it's not done). Sessions use `session-settings.json` instead:

- `acceptEdits` (edits only inside the workspace)
- Bash limited to build/test/inspect commands
- no web tools, `curl`, `ssh`, `sudo` or `git push`
- reads of `~/.ssh`, `~/.config`, `~/.claude`, `~/.aws` and `~/.gnupg` denied (verified)

## Files

| Where | What |
|---|---|
| `driver.py`, `tasks.py`, `probe.py` | run on vm1 (`~/stress/suite`), systemd user unit `m1stress-<name>` |
| `m1_monitor.py` | runs on the M1, LaunchAgent `local.m1model.stressmon`: swap, memory, compressor, thermal limit, engine/gateway RSS and PID (restarts), `/status` (including `stalls`, `loops` and the `watchdog` section: each in-flight streaming request's phase and progress), new error lines from engine/gateway/health logs |
| `report.py` | per-tier outcomes, p50/p90 wall time and TTFT, client retry events, tool errors, probe failures, server error classes, hourly timeline |
| `stress.sh` | `start / status / report / set / stop / kill <name>` |
| `FINDINGS.md` | check-in log: errors found, root causes, tuning changes |

Run data: vm1 `~/stress/runs/<name>/` (`results.jsonl`, `probes.jsonl`, `control.json`, `sessions/*.jsonl.gz`, kept `ws/FAILED-*`); M1 `~/stress-runs/<name>/`.

## Operating

```bash
stress/stress.sh report s1 --since-h 2
stress/stress.sh status s1
stress/stress.sh set s1 "c['schedule'][2]['lanes']=3"      # live tuning, no restart
stress/stress.sh set s1 "c['env']['CLAUDE_CODE_AUTO_COMPACT_WINDOW']=60000"
stress/stress.sh set s1 "c['pause']=True"
stress/stress.sh stop s1      # drain
```

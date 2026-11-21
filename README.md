# M1Model

A local LLM server on a MacBook Pro M1 Max (64 GB): **Qwen3.8-27B (4-bit, dense)** behind a queueing gateway,
reachable on the home LAN and over Tailscale. OpenAI- and Anthropic-compatible, with tool calling, vision
and optional server-side web search. How it was built and why: `plan.md`, `research.md`.

## Endpoint

| | |
|---|---|
| Base URL (Tailscale) | `http://100.67.98.112:8080/v1` |
| Base URL (home LAN) | `http://12.0.0.68:8080/v1` |
| On the M1 itself | `http://127.0.0.1:8080/v1` |
| Model | `mlx-community/Qwen3.8-27B-4bit` (any other name is rewritten to this one). Until 2026-11-13 it was `mlx-community/Qwen3.6-35B-A3B-4bit`, which is about 4× faster; to switch back, change `MODEL` in `scripts/start-engine.sh` and `SERVED_MODEL` in `gateway.env`, then restart both. |
| Through OmniRoute | `http://100.68.114.6:20128/v1`, model `m1/mlx-community/Qwen3.6-35B-A3B-4bit` (old name; the gateway serves the 27B for it), with an OmniRoute key; falls back to cloud models when the M1 is busy or down |
| Auth | `Authorization: Bearer <key>` or `x-api-key: <key>`, one key per client |

Not exposed to the internet. Engine port 8000 listens on localhost only; always go through the gateway.

## Using it

OpenAI SDK (Python):

```python
from openai import OpenAI

client = OpenAI(base_url="http://100.67.98.112:8080/v1", api_key="<your key>")
r = client.chat.completions.create(
    model="mlx-community/Qwen3.8-27B-4bit",
    messages=[{"role": "user", "content": "Summarise RFC 9110 in two sentences."}],
)
print(r.choices[0].message.content)
```

curl:

```bash
curl http://100.67.98.112:8080/v1/chat/completions \
  -H "Authorization: Bearer $M1_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"mlx-community/Qwen3.8-27B-4bit","messages":[{"role":"user","content":"hi"}]}'
```

Supported on `/v1/chat/completions`:
- **Streaming** (`"stream": true`) and **tool calling** (OpenAI `tools`, plain and streaming).
- **Images**: `image_url` parts (data URLs or http URLs). The main model reads them itself.
- **Thinking**: off by default; `"enable_thinking": true` turns it on per request, and the reasoning comes back in `message.reasoning`.
- **Agent mode**: `"server_tools": ["web_search", "fetch_url", "view_image"]` makes the gateway run the tool loop itself (SearXNG search, page fetch, image viewing) and return a final answer with citations. Up to 6 model steps or 600 s. Private and Tailscale addresses can't be fetched. Your own `tools` still work alongside it: if the model calls one, it comes back to you as usual. The response has a `server_tools` field with the steps it took.

Anthropic Messages API (`/v1/messages`) works too, which is how Claude Code connects.

**Claude Code** on the M1: run `scripts/claude-m1.sh` in place of `claude` (all arguments pass through).
On another tailnet machine, copy the script over and put the `claude-code` key in
`~/.config/m1model/claude-code.key` (mode 600). vm1 already has it as `claude-m1`.
`claude-m1 --omniroute` (or `M1_VIA=omniroute`) sends the same model through OmniRoute instead, with an OmniRoute key in
`~/.config/m1model/omniroute-claude.key` (falls back to `omniroute-test.key`). OmniRoute translates to
`/v1/chat/completions` and sets `reasoning_effort`, which turns thinking on, so turns are slower than direct.
`scripts/claude-omniroute.sh` is the same as `claude-m1 --omniroute` but takes no flag, for tools that only accept a
binary path. vm1 has it as `~/.local/bin/claude-omniroute`; T3 Code there uses it as a second Claude provider
(Settings → Providers → Add provider → Claude, binary path `/home/vm1/.local/bin/claude-omniroute`), next to the
normal Claude one.
**Permissions:** auto mode's safety check runs on Anthropic's servers and can't run against the M1, so `claude-m1` loads
`scripts/claude-m1-guard.py` as a local PreToolUse hook: routine actions run, git push / publish / ssh / sudo / `curl | sh`
ask, destructive commands and credential reads are denied. Starts in acceptEdits; auto mode works too. `M1_GUARD=0` turns it
off, `M1_GUARD_ASK=deny|allow` resolves asks unattended. Copy the guard next to `claude-m1` on other machines.

**Delegating from your main Claude Code session:** `m1-task --cwd DIR "task"` (`scripts/m1-task.py`) runs one unattended
`claude-m1 -p` task and prints a short report (result, guard refusals, changed files, new commits, transcript path). The
`m1` skill (`system/claude-skills/m1/`) tells Opus when and how to use it and to check the diff. Install on this Mac:
`ln -sfn $PWD/system/claude-skills/m1 ~/.claude/skills/m1` and `ln -sfn $PWD/scripts/m1-task.py ~/.local/bin/m1-task`.
Then say "send this to the M1" or `/m1 <task>`.
Check its work: this is a 27B local model, not Opus. It's slow on big prompts (see Limits), so long Claude Code sessions take a while per turn until the prompt cache warms up.

## Limits

| | |
|---|---|
| Context | 262k tokens on paper, about 200k in practice: an uncached 233k-token prompt runs the GPU out of memory (55 GB wired limit), 202k fits. Claude Code compacts around 165-185k (`claude-m1.sh` sets `CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000`). Uncached prefill slows as context grows: 100k ≈ 21 min, 160k ≈ 40 min, 200k ≈ 58 min. |
| Concurrency | 4 requests generate at once; 3 per key. Prompts over 8k tokens prefill one at a time. Prompts over ~120k tokens run one at a time start to finish (two would exhaust GPU memory). |
| Queue | 64 waiting requests; past that, `503` with `Retry-After`. |
| Timeouts | Streaming requests get an SSE ping every 15 s of silence, so clients never time out. A watchdog judges them by real progress instead: no bytes and no engine progress (engine log) for 300 s → `overloaded_error` (clients retry); a response that turns into the same block repeated → ended as `max_tokens` with a note. The 7200 s queue and request limits are backstops. Live view: `/status` → `watchdog`. |
| Speed | About 20 tok/s for one stream, about 27 tok/s total across 4 (7 each). A ~25k-token prompt takes about 8.5 min before the first token; repeated prompt prefixes are cached (RAM + SSD), so agent loops speed up after the first turn. |

Errors: `401` bad or missing key, `503` queue full or queue timeout, `502` engine down. Inside an already-started stream, the same failures (and watchdog stalls) arrive as an SSE `error` event.

## Operations (on the M1)

Everything runs as LaunchAgents under the auto-login user and restarts itself if it crashes.

| Job | What |
|---|---|
| `local.m1model.engine` | mlx-vlm server on 127.0.0.1:8000 (`scripts/start-engine.sh`); takes up to 1 min to load the model |
| `local.m1model.gateway` | queue gateway on :8080 (`scripts/start-gateway.sh`, settings and keys in `~/.config/m1model/gateway.env`) |
| `local.m1model.health` | every 60 s: restarts a gateway or engine that stops answering, rotates logs (`scripts/healthcheck.sh`) |
| `local.m1model.weeklyreboot` | root LaunchDaemon, Sunday 04:30, only once the gateway is idle (`scripts/weekly-reboot.sh`) |

```bash
# status
curl -s localhost:8080/health
curl -s -H "Authorization: Bearer <key>" localhost:8080/status   # active/queued/served per key
launchctl print gui/$(id -u)/local.m1model.engine | grep -E 'state|pid'

# restart one service
launchctl kickstart -k gui/$(id -u)/local.m1model.gateway
launchctl kickstart -k gui/$(id -u)/local.m1model.engine

# reinstall all user services after editing system/*.plist (sudo for the reboot daemon)
bash scripts/install-services.sh
sudo bash scripts/phase6-root.sh

# logs: rotated past 20 MB, last 5 kept as .gz
tail -f ~/Library/Logs/llm/gateway.log     # one line per request, with client IP
tail -f ~/Library/Logs/llm/engine.log
cat ~/Library/Logs/llm/health.log          # restarts and missed checks
cat /Library/Logs/m1model-weekly-reboot.log

# keys
bash scripts/add-key.sh <client-name>      # adds a key, restarts the gateway once idle, prints the key once
bash scripts/add-key.sh --list
```

To revoke a key, delete its `name:key` entry from `GATEWAY_KEYS` in `gateway.env`, then restart the gateway.

Gateway tests: `cd gateway && .venv/bin/python -m pytest`.

## Layout

```
gateway/   FastAPI queue gateway + agent mode, with tests
scripts/   start/install/health/reboot scripts, claude-m1.sh, claude-omniroute.sh, add-key.sh
system/    LaunchAgent/Daemon plists, SearXNG settings
bench/     benchmarks and results
plan.md    phases, decisions log    research.md  background research
```

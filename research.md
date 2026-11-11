# M1 Max 64 GB: Dedicated LLM API Server Research

**Date:** 2026-11-10
**Target:** Apple M1 Max, 64 GB unified memory (~400 GB/s), dedicated to LLM inference, serving several clients over an OpenAI-compatible API.

**Evidence labels:**
- **[S]**: sourced fact (link given)
- **[U]**: user-supplied context
- **[I]**: my inference or estimate
- **[R]**: recommendation

---

## TL;DR

| Decision | Pick | Why |
|---|---|---|
| Primary model | **Qwen3.6-35B-A3B, 4-bit MLX** | MoE with ~3B active params. About 68 tok/s single-stream measured on M1 Max, which is 4–5x a dense 27–31B. That speed is what makes serving several clients workable. |
| Quality model (optional) | **Qwen3.8-27B, 4-bit (or Q6/Q8)** | The strongest dense open model that fits. It runs at ~15 tok/s, so it suits low-concurrency, high-quality requests. |
| Inference engine | **vllm-metal** (first choice) or **oMLX** | Both offer continuous batching, paged KV / prefix cache, and an OpenAI API. Avoid Ollama for concurrency on MLX. |
| Fallback engine | **llama.cpp `llama-server --parallel N`** | Mature and predictable. Measured at 122 tok/s aggregate at 8 streams on M1 Max (9B model). |
| Queue | Small **Python asyncio gateway** in front of the engine (code in §4) | LiteLLM and llama-swap *reject* (429) at their limit instead of queueing. |
| GPU memory | `sudo sysctl iogpu.wired_limit_mb=56320` (55 GB), persisted with a LaunchDaemon | The default cap is ~75% of RAM (~48 GB). |
| OS | No sleep, Spotlight off, Apple Intelligence off, auto-restart, no GUI apps | The machine does nothing else. |

---

## 1. Models

### 1.1 Hardware facts that drive the choice

- **[S]** By default, macOS lets the GPU wire roughly **75% of RAM**, which is about 48 GB on a 64 GB machine. ([dralart.com](https://dralart.com/personal/local-llm-optimizations-for-apple-silicon-m1-max.html), [hardware-corner.net](https://hardware-corner.net/increase-mac-vram))
- **[I]** Decode speed on Apple Silicon is limited by memory bandwidth. Each generated token reads every *active* weight once. The M1 Max's ~400 GB/s therefore caps:
  - a dense 27B at 4-bit (~16 GB of weights) at about 25 tok/s theoretical, and roughly 15 tok/s in practice;
  - a MoE with ~3B active params at far higher speed.
- **[I]** For a server shared by several clients, **MoE models are the clear choice on this machine.**

### 1.2 Measured M1 Max numbers (MLX 4-bit, single stream, no speculation)

Source: [bishal.io: Six local models on M1 Max, llama.cpp vs MLX](https://bishal.io/blog/six-local-models-m1-max-llama-cpp-vs-mlx/) **[S]**. Note that this was a 32 GB M1 Max, which has the same bandwidth.

| Model | tok/s | Notes |
|---|---|---|
| **Qwen3.6-35B-A3B** (MoE) | **67.8** | 81.0 tok/s with MTP on llama-server |
| Gemma 4 31B (dense) | 14.9 | |
| Gemma 4 12B | 33.1 | |
| Gemma 4 E4B | 52.4 | |

Other sources:
- **[S]** willitrunai lists Qwen 3.5 35B-A3B at ~28.5 GB (Q4_K_M) and ~33 tok/s on M1 Max 64 GB. ([willitrunai.com](https://willitrunai.com/best-local-llm-for/m1-max-64gb)) These model-fit sites disagree with each other; the measured blog above is the more reliable source.
- **[S]** Qwen3-30B-A3B is reported at 40+ tok/s on M1 Max 64 GB (community comment).

### 1.3 Candidate shortlist (as of 2026-11-10)

| Model | Type | Approx. weight size | Fit on 64 GB | Role |
|---|---|---|---|---|
| **Qwen3.6-35B-A3B** 4-bit MLX | MoE, 3B active | ~20 GB **[I]** | Easy fit, leaves ~30 GB for KV cache | **Default serving model [R]** |
| **Qwen3.8-27B** | Dense, vision, 262K ctx, Apache-2.0 | 4-bit ~16 GB; Q8_0 27 GiB **[S]** | Fits at Q8 | Highest-quality single-user option **[R]** |
| Qwen3.6-27B | Dense | Q6/Q8 | Fits | Still recommended for coding ([insiderllm](https://insiderllm.com/guides/best-local-llms-mac-2026/)) |
| Gemma 4 31B | Dense | ~18 GB 4-bit | Fits | Alternative dense model at ~15 tok/s |
| Gemma 4 26B-A4B | MoE, 4B active | ~15 GB | Fits | Fast alternative MoE; supports MTP in vllm-metal |
| Gemma 4 E4B | Small | ~3 GB | Trivial fit | Cheap or fast tier, or a draft model |

- **[S]** Qwen3.8-27B was released in August 2026 (sources say Aug 5 or Aug 14) under Apache-2.0, as a dense 28B with vision and 262K context. ([epoch.ai](https://epoch.ai/models/qwen-3-8-27b), [artificialanalysis](https://artificialanalysis.ai/models/qwen3-8-27b), [openclawdc](https://openclawdc.com/blog/best-local-llms-64gb-ram/))
- **[S]** The vLLM team suggests `mlx-community/Qwen3.8-27B-4bit --gpu-memory-utilization 0.7` for 64 GB Macs. ([vllm.ai blog, 2026-09-22](https://vllm.ai/blog/2026-09-22-vllm-metal-v0-28-0))
- **[S]** The top-ranked open model overall (Kimi K3.1 Pro, Nov 2026) is far too large for 64 GB. ([benchlm.ai](https://benchlm.ai/best/open-source))

### 1.4 Memory budget example (55 GB GPU limit) [I]

| Item | GB |
|---|---|
| Qwen3.6-35B-A3B 4-bit weights | ~20 |
| KV cache pool (8 concurrent × ~16K ctx) | ~10–20, depending on architecture and KV quantization |
| Headroom / activations | ~5 |
| **Total** | **~35–45**, which fits comfortably |
| Left for macOS (outside the GPU limit) | ~9 |

Keeping both Qwen3.6-35B-A3B and Qwen3.8-27B-4bit loaded together (~36 GB) is possible but squeezes the KV cache. Pick one resident model, or let oMLX handle LRU swapping.

---

## 2. Serving engines (concurrency is what matters)

### 2.1 M1 Max 64 GB concurrency benchmark

Source: [lilting.ch, 2026-10-28](https://lilting.ch/en/articles/m1-max-llm-engine-benchmark) **[S]**. Setup: Qwen3.5-9B 4-bit, code generation, 512 tokens per request, macOS 27.0.

| Engine | 2 streams | 4 streams | 8 streams (aggregate tok/s) | TTFT @ 8 |
|---|---|---|---|---|
| Locals 0.2.1 (MLX) | 100 | 125 | **203** | 2.0 s |
| Magnitude | 57 | 72 | 133 | 3.7 s |
| **llama.cpp `--parallel 8`** | 42 | 78 | **122** | 2.4 s |
| mlx-lm (8 slots) | 71 | 79 | 70 | 3.1 s |
| Ollama `NUM_PARALLEL=8` | 53 | 55 | 55 | **30 s** (effectively serial) |
| uzu | 55 | 55 | 55 | 2.2 s; broken code output |

Takeaways:
- **[S]** Ollama's MLX engine still serializes requests even with `OLLAMA_NUM_PARALLEL` set ([ollama#17280](https://github.com/ollama/ollama/issues/17280)). **[R] Don't use Ollama for this server.**
- **[S]** In the same article, plain mlx-lm server batching did not scale past 4 streams.
- **[S]** vllm-metal and oMLX were not in that test. The vLLM blog reports that going from 1 to 8 concurrent requests raised M1 Max throughput **1.63×** (31.4 → 51.1 tok/s, Gemma 4 E4B), which is lower scaling than newer chips (M5 Pro 2.58×). ([vllm.ai](https://vllm.ai/blog/2026-09-22-vllm-metal-v0-28-0), [modelfit.io](https://modelfit.io/blog/vllm-metal-apple-silicon-concurrent-serving/))
- **[I]** On M1 Max, batching roughly doubles total throughput. It does not multiply it 8×. Plan around a 4–8 active-stream sweet spot and queue the rest.

### 2.2 Engine options

#### vllm-metal (official vLLM backend for Apple Silicon) [R: first choice]

- **[S]** Released 2026-09-22 (v0.28.0); v0.29.0 is recommended. It uses vLLM's V1 scheduler, paged KV blocks, chunked prefill, prefix caching and an OpenAI-compatible server, with mlx_lm models running on Metal.
- **[S]** Requests that don't fit the KV pool wait for free pages, so the engine queues natively.
- **[S]** Supports Qwen3.5/3.6/3.8 hybrids, GGUF, LoRA, structured outputs and speculative decoding. Gemma 4 MTP requires `temperature=0` and `--no-async-scheduling`.
- **[S]** In a packed 8-request test on Qwen3.6-35B-A3B, vllm-metal finished in 3.64–3.87 s, versus llama.cpp 5.29–5.33 s, oMLX 7.2–7.3 s and mlx_lm 4.5–11 s (hardware not stated).
- **[S]** Install and run:

```bash
brew tap vllm-project/vllm-metal https://github.com/vllm-project/vllm-metal
brew install vllm-project/vllm-metal/vllm-metal
vllm serve mlx-community/Qwen3.6-35B-A3B-4bit \
  --host 127.0.0.1 --port 8000 \
  --gpu-memory-utilization 0.8 \
  --max-num-seqs 8 \
  --enable-prefix-caching
```

- **[I]** Check the flag names (`--max-num-seqs`, `--enable-prefix-caching`) against `vllm serve --help` on the installed version. They are standard vLLM flags, but the Metal backend may differ.

#### oMLX ([jundot/omlx](https://github.com/jundot/omlx)) [R: strong alternative, easiest ops]

- **[S]** About 23.5k stars, Apache-2.0. It offers continuous batching (mlx-lm BatchGenerator, FCFS), `--max-concurrent-requests` (default 8), and **a tiered KV cache in RAM and on SSD that survives restarts**.
- **[S]** It also provides `--memory-guard safe|balanced` or `--memory-guard-gb 48`, multi-model LRU with pin/TTL, OpenAI and Anthropic APIs, and an API key that is required when binding to 0.0.0.0.
- **[S]** Native kernels (`--with-custom-kernel`, which needs Xcode) are required for fast Qwen3.5-family models.

```bash
brew tap jundot/omlx https://github.com/jundot/omlx
brew install jundot/omlx/omlx --with-custom-kernel
omlx serve --model-dir ~/models --max-concurrent-requests 8 \
  --memory-guard-gb 52 --paged-ssd-cache-dir ~/.omlx/cache \
  --paged-ssd-cache-max-size 40GB --api-key "$OMLX_API_KEY"
```

#### vllm-mlx ([waybarrios/vllm-mlx](https://github.com/waybarrios/vllm-mlx))

- **[S]** About 1.7k stars, Apache-2.0; oMLX was originally forked from it.
- **[S]** You must pass `--continuous-batching` explicitly. It also supports SSD KV cache, `--enable-mtp`, `--moe-top-k` (+7–16% on Qwen3-30B-A3B), Prometheus `--enable-metrics`, and a built-in `bench-serve --concurrency N` load tester.
- **[S]** Its docs report a 1.5–3× throughput gain with continuous batching at 5 concurrent requests on an M4 Max ([guide](https://github.com/waybarrios/vllm-mlx/blob/main/docs/guides/continuous-batching.md)).

#### llama.cpp `llama-server` [R: fallback / baseline]

- **[S]** It uses slots: `--parallel N --ctx-size M` gives each slot M/N tokens (unless KV is unified). Continuous batching is on by default in recent builds; check with `--help`. ([lilting.ch](https://lilting.ch/en/articles/m1-max-llm-engine-benchmark), [medium: tuning llama-server](https://medium.com/@michael.hannecke/tuning-llama-server-on-apple-silicon-9b3e778ab100))
- **[S]** MTP speculative decoding gave 1.62× on code but was ~7–10% slower on long context.

```bash
llama-server -m Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf \
  --host 127.0.0.1 --port 8000 \
  --parallel 8 --ctx-size 131072 \
  -ngl 999 --flash-attn on --cache-type-k q8_0 --cache-type-v q8_0 \
  --mlock --api-key "$KEY"
```

### 2.3 Off-the-shelf gateways and queues on GitHub

| Project | What it gives | Queue behavior |
|---|---|---|
| **LiteLLM proxy** | Multi-key auth, budgets, logging, routing | `max_parallel_requests` **rejects** with 429 instead of queueing **[S]** ([source](https://huggingface.co/spaces/Shyamnath/inferencing-llm/blob/7d17b4824c97fbae4c746afff1eb41d236f2ee23/litellm/proxy/hooks/parallel_request_limiter.py), older copy) |
| **llama-swap** | Starts and swaps model backends on demand | `concurrencyLimit` **rejects** with 429 **[S]** ([betterstack](https://betterstack.com/community/guides/ai/llama-swap/)) |
| **ollamaMQ** (Rust) | Fair-share queue proxy, VIP/boosted tiers, OpenAI or Ollama backends | **Queues** **[S]** ([ecosyste.ms](https://awesome.ecosyste.ms/projects/github.com%2FChleba%2FollamaMQ)) |
| **onwards** (Rust crate) | Per-key rate and concurrency limits, priority load balancing | Limits **[S]** ([docs.rs](https://docs.rs/crate/onwards/latest)) |
| ModelGate (Go), VoidLLM | OpenAI-compatible routing and rate limits | Limits **[S]** |

**[R]** The engine (vllm-metal or oMLX) already does continuous batching and holds overflow. Put a **thin Python gateway** in front to handle:

- per-client API keys;
- per-client fairness, so one client can't take every slot;
- a bounded wait queue with a clean 503 when it's full;
- timeouts and metrics.

That is about 150 lines (below). Use LiteLLM instead only if you also need budgets or a UI.

---

## 3. System configuration for a dedicated inference Mac

### 3.1 Raise the GPU wired-memory limit ("VRAM unlock")

- **[S]** On macOS 14 and later, run `sudo sysctl iogpu.wired_limit_mb=<MB>`. Setting `0` restores the default. Older macOS used `debug.iogpu.wired_limit` (in bytes). ([mehmetbaykar](https://mehmetbaykar.com/posts/increase-vram-apple-silicon-local-llm/), [llmconfigurator](https://llmconfigurator.com/en/guides/troubleshooting/increase-metal-vram-limit-apple-silicon), [ivanopcode devnote](https://github.com/ivanopcode/devnote-override-macos-metal-vram-cap))
- **[S]** Guides suggest leaving 8–16 GB for macOS. Apple does not document this key. ([llmconfigurator](https://llmconfigurator.com/en/guides/troubleshooting/increase-metal-vram-limit-apple-silicon))
- **[S]** The setting does **not** survive a reboot. ([macos-tahoe.com](https://macos-tahoe.com/blog/mac-unified-memory-local-llm-how-much-ram-m5-ultra-512gb-guide-2026/))
- **[R]** On a headless, dedicated box, use **55 GB (56320)**. Raise it to 57–58 GB only if memory pressure stays green under load.

```bash
sudo sysctl iogpu.wired_limit_mb=56320
```

To persist it, use a LaunchDaemon. This is more reliable than `/etc/sysctl.conf`, which some sources say needs SIP changes **[I]**. Create `/Library/LaunchDaemons/local.iogpu.wiredlimit.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>local.iogpu.wiredlimit</string>
  <key>ProgramArguments</key>
  <array><string>/usr/sbin/sysctl</string><string>iogpu.wired_limit_mb=56320</string></array>
  <key>RunAtLoad</key><true/>
</dict></plist>
```

```bash
sudo chown root:wheel /Library/LaunchDaemons/local.iogpu.wiredlimit.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/local.iogpu.wiredlimit.plist
```

Also:
- **[S]** Engine-side caps still apply: vllm-metal `--gpu-memory-utilization`, oMLX `--memory-guard-gb`. LM Studio was reported to cap usage regardless of the sysctl ([bug #651](https://github.com/lmstudio-ai/lmstudio-bug-tracker/issues/651)).
- **[S]** Raising the limit is not the right fix for every out-of-memory error. Sometimes a smaller quant or context is the answer. ([localaimaster](https://localaimaster.com/blog/mac-memory-pressure-local-llm))

### 3.2 Power, sleep and uptime

Sources: [summithq](https://summithq.com/mac-mini-as-a-server/), [travis.media](https://travis.media/blog/mac-homelab-ai-agent-server), [anurmatov/mac-studio-server](https://relatedrepos.com/gh/anurmatov/mac-studio-server).

```bash
sudo pmset -a sleep 0 displaysleep 0 disksleep 0
sudo pmset -a powernap 0 womp 1 autorestart 1   # wake-on-LAN, restart after power loss
sudo pmset -a standby 0 autopoweroff 0
```

- **[S]** Re-apply these after every macOS upgrade, because updates sometimes reset them.
- **[S]** Background updates can leave the machine waiting on a restart. **[R]** Turn off automatic macOS updates and update by hand.
- **If this is a MacBook Pro (M1 Max):**
  - **[I]** Run it on AC power. To run with the lid closed without sleeping, either attach an external display or HDMI dummy plug, or use `sudo pmset -a disablesleep 1`.
  - **[I]** The 16" M1 Max has a **High Power Mode** (Battery settings, or `sudo pmset -a powermode 2` on recent macOS; check with `pmset -g`). It sustains clocks under long load.
  - **[I]** Raise the machine for airflow. Consider an "optimized charging" cap such as AlDente to protect the battery at 100% on AC.

### 3.3 Freeing RAM and background load

The **[S]** sources here are mostly community guides. One Mac Studio server repo reports total system usage dropping from ~11 GB to ~3 GB after these steps ([reddit summary](https://cal1.lr.ggtyler.dev/r/ollama/comments/1j0cwah/mac_studio_server_guide_run_ollama_with_optimized)), but that figure is anecdotal.

| Action | Command / location | Label |
|---|---|---|
| Disable Spotlight indexing | `sudo mdutil -a -i off` | [S] |
| Exclude model dirs at minimum | `mdutil -i off ~/models` | [S] |
| **Turn off Apple Intelligence & Siri** | System Settings → Apple Intelligence & Siri (its on-device models use GBs of RAM when loaded) | [I] |
| Sign out of iCloud, or disable Photos/Drive sync | System Settings → Apple ID | [I] |
| Disable Time Machine | `sudo tmutil disable` | [I] |
| Turn off login items, widgets, menu-bar apps | System Settings → General → Login Items | [I] |
| Reduce Transparency + Reduce Motion | System Settings → Accessibility → Display / Motion. Cuts WindowServer GPU/CPU work, **minor RAM effect** | [S] ([pctechmag](https://pctechmag.com/2026/03/why-windowserver-consumes-your-macs-resources-and-how-to-fix-it/)) |
| Use a low-resolution display or dummy plug | Smaller framebuffers mean less WindowServer memory | [I] |
| Scheduled weekly reboot | Memory pressure creep reported after 3–5 days on Tahoe | [S] anecdotal ([macrumors](https://forums.macrumors.com/threads/macos-tahoe-windowserver-memory-pressure-over-long-uptimes-anyone-else-seeing-this.2476977/page-2)) |
| Keep swap enabled | Use it as a safety net. If you see swap during inference, the model or context is too large. | [I] |
| Remote admin over SSH only | Remote Login on; avoid Screen Sharing sessions | [I] |

On the accessibility settings: Reduce Transparency and Reduce Motion are the only Accessibility settings with any documented effect, and it is mainly CPU/GPU, not RAM. **[I]** The real memory gains come from not running GUI apps and from disabling Apple Intelligence, iCloud and Spotlight.

### 3.4 Running it as a service

- **[I]** Run the engine and gateway as **LaunchAgents** under an auto-login user. Set `KeepAlive=true` so they restart if they crash.
  - Metal and MLX are most reliable inside a user session. A system LaunchDaemon without a GUI session is possible but less tested.
  - FileVault blocks auto-login. On a dedicated box behind a firewall, weigh turning it off.
- **[R]** Bind the engine to `127.0.0.1`. Expose only the gateway, on LAN or over Tailscale. Require API keys.

---

## 4. Python queue gateway

### Design

```text
clients ──HTTPS/LAN──► gateway :8080 ──► engine :8000 (vllm-metal / oMLX / llama-server)
                         │
                         ├─ API-key auth
                         ├─ global concurrency cap  (= engine batch size, e.g. 8)
                         ├─ per-key concurrency cap (fairness, e.g. 3)
                         ├─ bounded wait queue → 503 + Retry-After when full
                         ├─ queue-wait timeout
                         ├─ streaming (SSE) pass-through
                         └─ /status counters
```

- **[I]** Why queue in front instead of only relying on the engine:
  - The engine admits by KV pages, so a long-context client can starve the others.
  - A front queue gives fairness, back-pressure and observability.
- **[R]** Set `GLOBAL_CONCURRENCY` equal to the engine's `--max-num-seqs`, `--parallel` or `--max-concurrent-requests`. Requests then wait in the gateway, where they are visible and fair, instead of inside the engine.

### Code (`gateway.py`, Python 3.11+)

```python
"""
Async queueing gateway for a local OpenAI-compatible LLM engine.
pip install fastapi uvicorn httpx
Run: GATEWAY_KEYS="alice:key1,bob:key2" uvicorn gateway:app --host 0.0.0.0 --port 8080
"""
import asyncio
import json
import os
import time
from collections import defaultdict
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

UPSTREAM = os.getenv("UPSTREAM", "http://127.0.0.1:8000")
UPSTREAM_KEY = os.getenv("UPSTREAM_KEY", "")
GLOBAL_CONCURRENCY = int(os.getenv("GLOBAL_CONCURRENCY", "8"))   # = engine batch slots
PER_KEY_CONCURRENCY = int(os.getenv("PER_KEY_CONCURRENCY", "3"))
MAX_QUEUE = int(os.getenv("MAX_QUEUE", "64"))                    # max waiting requests
QUEUE_TIMEOUT_S = float(os.getenv("QUEUE_TIMEOUT_S", "120"))
REQUEST_TIMEOUT_S = float(os.getenv("REQUEST_TIMEOUT_S", "600"))

# "name:key,name2:key2" -> {key: name}
KEYS = {k: n for n, k in (p.split(":", 1) for p in os.getenv("GATEWAY_KEYS", "").split(",") if ":" in p)}

global_sem = asyncio.Semaphore(GLOBAL_CONCURRENCY)
key_sems: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(PER_KEY_CONCURRENCY))
stats = {"waiting": 0, "active": 0, "served": 0, "rejected": 0, "timeouts": 0}
client: httpx.AsyncClient


@asynccontextmanager
async def lifespan(_app):
    global client
    client = httpx.AsyncClient(
        base_url=UPSTREAM,
        timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=10),
        limits=httpx.Limits(max_connections=GLOBAL_CONCURRENCY * 2),
    )
    yield
    await client.aclose()


app = FastAPI(lifespan=lifespan)


def auth(request: Request) -> str:
    if not KEYS:
        return "anonymous"
    token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if token not in KEYS:
        raise HTTPException(401, "invalid API key")
    return KEYS[token]


class Slot:
    """Acquire per-key then global slot, with a bounded queue and wait timeout."""

    def __init__(self, user: str):
        self.user = user
        self.held: list[asyncio.Semaphore] = []
        self.active = False

    async def acquire(self):
        if stats["waiting"] >= MAX_QUEUE:
            stats["rejected"] += 1
            raise HTTPException(503, "queue full", headers={"Retry-After": "5"})
        stats["waiting"] += 1
        try:
            async with asyncio.timeout(QUEUE_TIMEOUT_S):
                for sem in (key_sems[self.user], global_sem):  # per-key first => fairness
                    await sem.acquire()
                    self.held.append(sem)
        except TimeoutError:
            self.release()
            stats["timeouts"] += 1
            raise HTTPException(503, "queue wait timeout", headers={"Retry-After": "10"})
        except BaseException:  # client disconnected while waiting (CancelledError)
            self.release()
            raise
        finally:
            stats["waiting"] -= 1
        self.active = True
        stats["active"] += 1

    def release(self):
        if self.active:
            self.active = False
            stats["active"] -= 1
            stats["served"] += 1
        while self.held:
            self.held.pop().release()


def upstream_headers() -> dict:
    h = {"content-type": "application/json"}
    if UPSTREAM_KEY:
        h["authorization"] = f"Bearer {UPSTREAM_KEY}"
    return h


@app.api_route("/v1/{path:path}", methods=["POST"])
async def proxy(path: str, request: Request):
    user = auth(request)
    body = await request.body()
    try:
        wants_stream = bool(json.loads(body).get("stream"))
    except (ValueError, AttributeError):
        wants_stream = False

    slot = Slot(user)
    await slot.acquire()
    try:
        req = client.build_request("POST", f"/v1/{path}", content=body, headers=upstream_headers())
        upstream = await client.send(req, stream=True)
    except Exception:
        slot.release()
        raise HTTPException(502, "upstream unavailable")

    if wants_stream:
        async def relay():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:  # runs on completion AND on client disconnect
                await upstream.aclose()
                slot.release()

        return StreamingResponse(relay(), status_code=upstream.status_code,
                                 media_type=upstream.headers.get("content-type", "text/event-stream"))

    try:
        data = await upstream.aread()
        return Response(data, status_code=upstream.status_code,
                        media_type=upstream.headers.get("content-type", "application/json"))
    finally:
        await upstream.aclose()
        slot.release()


@app.get("/v1/models")
async def models(request: Request):
    auth(request)
    r = await client.get("/v1/models", headers=upstream_headers())
    return JSONResponse(r.json(), status_code=r.status_code)


@app.get("/status")
async def status():
    return {**stats, "global_limit": GLOBAL_CONCURRENCY, "per_key_limit": PER_KEY_CONCURRENCY,
            "max_queue": MAX_QUEUE, "ts": time.time()}
```

**Notes on the code [I]:**
- This is a starting sketch and has not been run against a live engine yet.
- Taking the per-key semaphore before the global one means a client that already holds `PER_KEY_CONCURRENCY` slots waits on its own semaphore and doesn't sit in line for global slots. This gives rough fairness without a scheduler. For strict round-robin or priority tiers, replace this with an `asyncio.PriorityQueue` dispatcher.
- Streaming releases its slot in the generator's `finally`, which also runs on client disconnect. Without that, a dropped client would leak a slot.
- A client that disconnects while still queued is cleaned up by the `BaseException` branch.
- Clients use any OpenAI SDK with `base_url="http://<mac>:8080/v1"` and their key.
- Load-test with `vllm-mlx bench-serve --url http://<mac>:8080 --concurrency 8` or a small `httpx` script, and watch `/status` alongside `sudo powermetrics --samplers gpu_power`.

---

## 5. Recommended rollout [R]

1. Configure the OS (§3.2, §3.3), then set and persist `iogpu.wired_limit_mb=56320` (§3.1).
2. Install **vllm-metal** and serve `mlx-community/Qwen3.6-35B-A3B-4bit` with `--max-num-seqs 8` on `127.0.0.1:8000`.
3. Benchmark concurrency at 1, 2, 4 and 8. Pick the knee of the aggregate tok/s curve and set `GLOBAL_CONCURRENCY` to it (expect 4–8).
4. If vllm-metal is unstable on M1, swap to **oMLX** with the same model. Its SSD prefix cache helps clients that reuse long system prompts. If MLX engines fail, fall back to **llama.cpp `--parallel`**.
5. Deploy `gateway.py` as a LaunchAgent on `:8080` with per-client keys. Expose it only on LAN or Tailscale.
6. Optional: add Qwen3.8-27B as a "quality" model, routed by the `model` field. Expect ~15 tok/s and low concurrency.

### Monitoring

**[R]** Rerun this research in about 3 months. Models and Apple Silicon engines in this space change monthly; for example, vllm-metal 0.28 shipped in Sep 2026 and Qwen3.8 in Aug 2026. A recurring check could cover:

- new mlx-community releases that fit in 64 GB;
- vllm-metal and oMLX releases;
- the Ollama MLX concurrency issue (#17280).

---

## 6. Open questions / verify on the machine

- Which macOS version is installed? vllm-metal and oMLX need macOS 15+, and the sysctl key name depends on the version.
- Is it a MacBook Pro or a Mac Studio? This changes the lid, thermal and High Power Mode advice.
- Expected number of clients, typical context length, and whether clients share system prompts (which makes prefix and SSD caching very valuable).
- Is a vision model needed? Qwen3.8-27B has vision; Qwen3.6-35B-A3B is text-focused **[I]**.
- vllm-metal flag names on the installed version (`vllm serve --help`).

---

## Sources

- vLLM blog: vllm-metal v0.28.0 (2026-09-22): https://vllm.ai/blog/2026-09-22-vllm-metal-v0-28-0
- M1 Max 5-engine benchmark (2026-10-28): https://lilting.ch/en/articles/m1-max-llm-engine-benchmark
- Six local models on M1 Max (llama.cpp vs MLX): https://bishal.io/blog/six-local-models-m1-max-llama-cpp-vs-mlx/
- oMLX: https://github.com/jundot/omlx
- vllm-mlx: https://github.com/waybarrios/vllm-mlx · batching guide: https://github.com/waybarrios/vllm-mlx/blob/main/docs/guides/continuous-batching.md
- mlx-lm batching issue: https://github.com/ml-explore/mlx-lm/issues/178
- Ollama MLX concurrency issue: https://github.com/ollama/ollama/issues/17280
- LM Studio parallel requests: https://lmstudio.ai/docs/app/advanced/parallel-requests
- modelfit vllm-metal summary: https://modelfit.io/blog/vllm-metal-apple-silicon-concurrent-serving/
- Tuning llama-server on Apple Silicon: https://medium.com/@michael.hannecke/tuning-llama-server-on-apple-silicon-9b3e778ab100
- Tuning llama.cpp on Apple Silicon: https://medium.com/@michael.hannecke/tuning-llama-cpp-on-apple-silicon-843f37a6c3dc
- willitrunai M1 Max 64GB: https://willitrunai.com/best-local-llm-for/m1-max-64gb
- M1 Max optimization guide: https://dralart.com/personal/local-llm-optimizations-for-apple-silicon-m1-max.html
- Qwen3.8-27B: https://epoch.ai/models/qwen-3-8-27b · https://artificialanalysis.ai/models/qwen3-8-27b · https://openclawdc.com/blog/best-local-llms-64gb-ram/
- Best local LLMs for Mac 2026: https://insiderllm.com/guides/best-local-llms-mac-2026/
- Open-source leaderboard: https://benchlm.ai/best/open-source
- Model GPU guide (Oct 2026): https://dev.to/rigbase/what-gpu-do-you-need-for-qwen38-qwen36-gemma-4-and-gpt-oss-locally-measured-oct-2026-1eg6
- VRAM sysctl: https://mehmetbaykar.com/posts/increase-vram-apple-silicon-local-llm/ · https://llmconfigurator.com/en/guides/troubleshooting/increase-metal-vram-limit-apple-silicon · https://github.com/ivanopcode/devnote-override-macos-metal-vram-cap · https://hardware-corner.net/increase-mac-vram
- LM Studio VRAM cap bug: https://github.com/lmstudio-ai/lmstudio-bug-tracker/issues/651
- Memory pressure: https://localaimaster.com/blog/mac-memory-pressure-local-llm · https://macos-tahoe.com/blog/mac-unified-memory-local-llm-how-much-ram-m5-ultra-512gb-guide-2026/
- Mac server setup: https://summithq.com/mac-mini-as-a-server/ · https://travis.media/blog/mac-homelab-ai-agent-server · https://relatedrepos.com/gh/anurmatov/mac-studio-server · https://hometechops.com/mac/mac-mini-local-ai-server-ram-sizing
- WindowServer / accessibility: https://pctechmag.com/2026/03/why-windowserver-consumes-your-macs-resources-and-how-to-fix-it/ · https://forums.macrumors.com/threads/macos-tahoe-windowserver-memory-pressure-over-long-uptimes-anyone-else-seeing-this.2476977/page-2
- Gateways: https://betterstack.com/community/guides/ai/llama-swap/ · https://awesome.ecosyste.ms/projects/github.com%2FChleba%2FollamaMQ · https://docs.rs/crate/onwards/latest · LiteLLM limiter (older copy): https://huggingface.co/spaces/Shyamnath/inferencing-llm/blob/7d17b4824c97fbae4c746afff1eb41d236f2ee23/litellm/proxy/hooks/parallel_request_limiter.py

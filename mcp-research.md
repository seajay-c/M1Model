# MCP (Model Context Protocol): Basics, Use Cases and a Future-Proof Design

**Date:** 2026-11-12
**Companion to:** [research.md](research.md) (server and tooling), [plan.md](plan.md) (rollout), [use-cases.md](use-cases.md) (jobs)
**Reader:** CS background, comfortable with data structures, new to MCP.
**Goal:** understand MCP from first principles, then design an MCP layer that survives new models, new harnesses (Claude Code, Open WebUI, Cursor and others), new spec versions and new developers **without a rewrite each time**.

**Evidence labels:**
- **[S]**: sourced fact (link given)
- **[K]**: background knowledge from before 2026-07; check it against the current spec before relying on it
- **[U]**: your context
- **[I]**: my inference or estimate
- **[R]**: recommendation

---

## TL;DR

| Question | Answer |
|---|---|
| What is MCP? | A standard **RPC protocol** (JSON-RPC 2.0) that lets an AI application discover and call **tools**, read **resources** and fetch **prompts** from a separate process, called a *server*. Think "USB-C for AI tools" or "LSP for agents". |
| What problem does it solve? | Without it, every app × every tool needs custom glue: **N×M integrations**. With it, each tool is written once as a server and each app once as a client: **N+M**. |
| Does the model speak MCP? | **No.** The model only sees tool schemas and emits tool calls. The *host app* translates MCP tools into the model's tool format and runs the calls. That's why MCP works with Qwen on your M1 just as well as with Claude. |
| Current spec | **2026-07-28**: stateless (no sessions, no `initialize` handshake), `server/discover`, Multi Round-Trip Requests, cache hints, an extensions framework, and a 12-month deprecation policy. [S] |
| Who runs it | Donated by Anthropic to the Linux Foundation's **Agentic AI Foundation (AAIF)** in Dec 2025. It's vendor-neutral now. [S] |
| Biggest future-proofing rule | **Keep the business logic out of the MCP layer.** Write tools as plain functions in a core package with one registry, and make MCP *one adapter* among several (OpenAI tool schema for your gateway, CLI, tests). When the protocol, model or harness changes, you rewrite a thin adapter, not your tools. [R] |
| Biggest risk | **Prompt injection through tool output.** Any tool that reads untrusted content (web, email) can steer the model into misusing your other tools. Design for it from day one (§7). |

---

## 1. Mental model: what MCP actually is

### 1.1 The problem

Before MCP, if you wanted Claude Code, Open WebUI and your own gateway all to be able to search SearXNG and read Home Assistant state, you wrote:

```text
                 SearXNG   Home Assistant   Unraid   Gmail
Claude Code        glue        glue          glue     glue
Open WebUI         glue        glue          glue     glue
gateway.py         glue        glue          glue     glue      → N×M = 12 integrations
```

Each harness had its own plugin format, and each one broke differently when the harness updated.

With MCP:

```text
Claude Code ─┐                       ┌─ searxng MCP server
Open WebUI  ─┼── MCP (one protocol) ─┼─ home-assistant MCP server
gateway.py  ─┘                       ├─ unraid MCP server
                                     └─ gmail MCP server        → N+M = 7 pieces
```

**[I]** This is the same move as **LSP** (Language Server Protocol): editors stopped writing a Python plugin each, and every editor got every language server for free. MCP's designers explicitly borrowed from LSP. [K]

### 1.2 The three roles

```text
┌──────────────────────── HOST (the app the user runs) ───────────────────────┐
│  e.g. Claude Code, Open WebUI, your gateway in agent mode                    │
│                                                                              │
│   LLM  ◄──── tool schemas / tool calls ────►  host logic                     │
│                                                  │                           │
│                         ┌────────────────────────┼──────────────────┐        │
│                         ▼                        ▼                  ▼        │
│                     MCP client               MCP client         MCP client   │
└─────────────────────────┼────────────────────────┼──────────────────┼────────┘
                          │ stdio                  │ HTTP             │ HTTP
                          ▼                        ▼                  ▼
                    MCP server               MCP server          MCP server
                  (local process)          (on Unraid box)      (SaaS, OAuth)
```

- **Host**: the application. It owns the LLM conversation, the user and the permissions UI. It decides *which* tools the model may see and *whether* a call is allowed.
- **Client**: a connector inside the host. One client per server connection.
- **Server**: a program that exposes capabilities. It knows nothing about which model is on the other side.

**Key insight [I]:** the model never talks MCP. The flow for one tool call is:

1. The host asks each server `tools/list` and gets JSON Schemas back.
2. The host converts them into the model's native format (OpenAI `tools`, Anthropic `tools`, a Qwen chat template) and sends them with the prompt.
3. The model emits a tool call, e.g. `{"name": "web_search", "arguments": {...}}`.
4. The host maps the name back to the right client and sends `tools/call` to that server.
5. The server returns content. The host appends it to the conversation as a tool result, and the model continues.

So **swapping the model doesn't touch the server at all**. This is the first layer of future-proofing, and the protocol gives it to you for free.

### 1.3 CS framing: it's just RPC plus a type system plus discovery

If you know data structures, you already know most of MCP:

| MCP concept | CS equivalent |
|---|---|
| JSON-RPC 2.0 messages with `id` | Classic RPC. The client keeps a **hash map `id → pending future`** and resolves the entry when a response with that `id` arrives. Notifications have no `id` and no reply. |
| `tools/list` | Reflection / service discovery. It returns a **list of (name, description, input schema)**, and the host builds a `dict[name → client]` for dispatch. |
| JSON Schema on inputs and outputs | A **type signature**. The model is the caller, and the schema is the only "header file" it reads. |
| Resources with URIs (`file:///…`, `ha://entity/…`) | A **read-only key-value store**, or a filesystem namespace, addressed by URI. |
| Server-minted handles (2026-07-28) | **Opaque references**, like file descriptors or cursor IDs. State lives on the server; the client only carries a token. |
| Multi Round-Trip Requests | A **continuation**. Instead of blocking a connection while it waits for user input, the server returns "input required" plus serialized state, and the client calls again with the answer. It's a resumable state machine and not a held socket. |
| `ttlMs` / `cacheScope` on list results | **DNS-style TTLs** for caching discovery results. |
| `_meta` on every request | **Request headers**: protocol version, client capabilities and trace context ride with each call, like HTTP headers. |

### 1.4 Wire example

A tool call over JSON-RPC, simplified [K, shape per spec]:

```json
// client → server
{"jsonrpc": "2.0", "id": 7, "method": "tools/call",
 "params": {"name": "web_search",
            "arguments": {"query": "M1 Max vllm-metal benchmark", "num_results": 5},
            "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}}

// server → client
{"jsonrpc": "2.0", "id": 7,
 "result": {"resultType": "complete",
            "content": [{"type": "text", "text": "1. ... 2. ..."}],
            "structuredContent": {"results": [{"title": "...", "url": "..."}]},
            "isError": false}}
```

Note the two layers of failure **[K]**:
- **Protocol error** (JSON-RPC `error`): unknown tool, malformed request. The host handles it; the model usually never sees it.
- **Tool error** (`isError: true` inside a normal result): "city not found", "rate limited". It goes **back to the model** so it can retry or change course. Use this for anything the model could fix.

---

## 2. The primitives

### 2.1 Server-side: what a server offers

The useful question is **who decides when each one is used** (the control model). [K]

| Primitive | Controlled by | What it is | Example in your stack |
|---|---|---|---|
| **Tools** | **The model** decides to call them | Functions with side effects or computation | `web_search`, `ha_call_service`, `get_container_logs` |
| **Resources** | **The application** decides what to attach | Read-only data addressed by URI | `searxng://config`, a log file, an RSS feed snapshot |
| **Prompts** | **The user** picks them (often as slash commands) | Parameterized prompt templates | `/morning-brief`, `/triage-ticket` |

**[I]** In practice, **tools are 90% of real-world MCP usage.** Many hosts support resources and prompts unevenly. Design for tools first, and add resources and prompts where a host you care about actually uses them.

**Tool annotations [K]** (since 2025-03-26) are hints a host can use for its permission UI:
- `readOnlyHint`: doesn't modify anything
- `destructiveHint`: may delete or overwrite
- `idempotentHint`: safe to retry
- `openWorldHint`: touches the outside world (internet), not just a closed system

They are **hints, not security**. A malicious server can lie, so the host still enforces policy.

### 2.2 Client-side: what a server can ask of the host

| Primitive | Status in 2026-07-28 [S] | Use |
|---|---|---|
| **Elicitation** | Active. Now done through Multi Round-Trip Requests | Server asks the *user* for input mid-call ("Which calendar?", "Confirm send?") |
| **Sampling** | **Deprecated** (SEP-2577) | Server borrows the host's LLM. Migration: call an LLM API directly |
| **Roots** | **Deprecated** (SEP-2577) | Host tells server which directories it may touch. Migration: pass paths as tool params or config |
| **Logging** (protocol-level) | **Deprecated** (SEP-2577) | Migration: log to stderr or OpenTelemetry |

**[R]** Don't build on Sampling, Roots or protocol Logging. They still work for at least 12 months, but they are on their way out.

### 2.3 Extensions (2026-07-28)

Optional features now live in a formal **extensions framework**, advertised in `capabilities.extensions`. [S] The ones named so far:
- **Tasks** (`io.modelcontextprotocol/tasks`): long-running jobs. You start one, get a handle, and poll `tasks/get`.
- **MCP Apps**: interactive UI returned by servers.
- **Enterprise Managed Authorization (EMA)**.

**[I]** This is good news for stability. The *core* can stay small and stable while new ideas ship as opt-in extensions that a client may ignore.

---

## 3. Transports and lifecycle

### 3.1 Transports

| Transport | When | Notes |
|---|---|---|
| **stdio** | Server runs **on the same machine**, launched by the host as a subprocess | Simplest. No network, no auth. stdout is the protocol channel, so **logs must go to stderr**: one stray `print()` corrupts the stream. [K] |
| **Streamable HTTP** | Server runs **elsewhere** (Unraid, the M1, SaaS), or is shared by several hosts | The standard remote transport. Plain HTTP POST, optionally streaming the response as SSE. 2026-07-28 requires `Mcp-Method` / `Mcp-Name` headers, so proxies can route and authorize without parsing the body. [S] |
| HTTP+SSE (old) | Never for new work | Deprecated since 2025-03-26. Formally on the 12-month off-ramp. [S] |

### 3.2 Lifecycle in 2026-07-28 (stateless)

Old way (≤ 2025-11-25) [K]: `initialize` → negotiate version and capabilities → `initialized` → a session ID pins you to one server instance → calls.

New way [S]:
- **No handshake** (SEP-2575). Every request carries the protocol version and client capabilities in `_meta`. A mismatch returns `UnsupportedProtocolVersionError`.
- **`server/discover`**: servers MUST implement it, and clients MAY call it to learn versions and capabilities up front.
- **No sessions** (SEP-2567). There's no `Mcp-Session-Id`. If you need state across calls, the server returns a **handle** that the model passes back as an argument.
- **`subscriptions/listen`**: one long-lived stream for "tool list changed" or "resource changed" notifications.
- **Broken stream = lost request.** The client re-issues it with a new ID, so **make tools idempotent where you can**.

**[I] Why this matters to you:** a stateless server is like a stateless HTTP API. You can restart it, run two copies behind a load balancer, or move it from the M1 to Unraid, and no client notices. It's also much easier to test: each request is a pure function of its input plus your backing store.

### 3.3 How the spec evolves (why "future-proof" is a real concern)

| Version | Headline changes |
|---|---|
| 2024-11-05 | First release: stdio + HTTP+SSE, tools / resources / prompts, sampling, roots [K] |
| 2025-03-26 | Streamable HTTP, OAuth 2.1 auth, tool annotations, audio content [K] |
| 2025-06-18 | Structured tool output (`structuredContent` + `outputSchema`), elicitation, resource links; JSON-RPC batching removed; auth tightened (server = OAuth resource server) [K] |
| 2025-11-25 | Tasks (experimental), URL-mode elicitation, Client ID Metadata Documents (CIMD) [K] |
| **2026-07-28** | Stateless core, no handshake, MRTR, cache hints, extensions framework, Tasks moved to an extension, Sampling / Roots / Logging deprecated, Dynamic Client Registration (DCR) deprecated in favor of CIMD, **formal 12-month deprecation policy** (SEP-2596) [S] |

**[I] Lessons:**
- Roughly two spec releases a year, with breaking changes in the transport and lifecycle layers. Tools, resources and prompts — the parts *you* write — have barely changed in shape.
- Now there is a written deprecation policy with a minimum 12-month window, so you can plan upgrades once a year instead of reacting.
- **Never hand-roll the protocol.** Use a Tier 1 SDK — TypeScript, **Python**, Go and C# all support 2026-07-28 [S] — and let the SDK absorb wire changes.

---

## 4. Governance (why betting on MCP is reasonable)

- **[S]** Anthropic donated MCP to the **Agentic AI Foundation** (AAIF), a Linux Foundation directed fund, in **December 2025**. Co-founding projects include OpenAI's AGENTS.md and Block's goose. ([MCP blog](https://blog.modelcontextprotocol.io/posts/2025-12-09-mcp-joins-agentic-ai-foundation/))
- **[S]** Changes go through **SEPs** (Specification Evolution Proposals), a public RFC-style process formalized in SEP-1850.
- **[I]** OpenAI, Google, Microsoft and most agent harnesses support MCP as clients. It's the de facto standard for "tools for agents", similar to what LSP became for editors. The risk that it disappears is low. The realistic risk is **churn**, which §6 is designed for.

---

## 5. When to use MCP and when not to

### 5.1 Decision table

| Situation | Use | Why |
|---|---|---|
| Same capability wanted by **2+ hosts** (Claude Code *and* Open WebUI *and* your gateway) | **MCP server** | This is the N+M payoff |
| Capability for one fixed script that never uses an LLM to pick the call (cron fetches RSS, then summarizes) | **Plain code** | use-cases.md already says it: fetch with code, use the LLM only for judgment. No protocol needed |
| Tool used only inside your gateway's agent loop | **Core function + OpenAI tool schema**, with MCP *optional* | With the design in §6 you get MCP for free later anyway |
| You want a third-party integration (Home Assistant, GitHub, Gmail) | **Use an existing MCP server** | Don't rewrite what exists. *Vet it first* (§7.2) |
| You need a server to call an LLM | Call the M1 gateway's OpenAI API directly | Sampling is deprecated |
| Bulk data transfer (GBs of logs) | Not MCP | MCP returns content into a context window. Return a summary or a handle instead |

### 5.2 Use cases mapped to your stack

You already run several MCP servers in Claude Code: `ha-mcp` (Home Assistant), `unraid`, `gbrain` and `claude-in-chrome`. **[U, seen in this session's tool list]**

| # | Use case | Shape | Notes |
|---|---|---|---|
| 1 | **Search for everything**: the SearXNG backend from research §7.5 | Your own `m1-tools` server (or `mcp-searxng`) | One server, used by Claude Code, Open WebUI and the gateway |
| 2 | **Home lab ops from any harness** | Reuse `ha-mcp` and `unraid` MCP | The gateway becomes an MCP *client* so local Qwen can use the same servers Claude Code uses |
| 3 | **PlutusBot capabilities as MCP** (Sonarr, SABnzbd, Plex, Kometa) | Expose PlutusBot's validated actions as an MCP server | Keeps its "model fills validated specs, never acts directly" rule (use-cases.md). Any harness can then drive Plutus |
| 4 | **MSP intake (Cyprus Communications)** | Tools: `classify_ticket`, `lookup_vendor`, `draft_reply` (draft only) | Client data stays on-prem. Writes need human approval |
| 5 | **RSS / news digest** | A *resource* for feeds, a *prompt* `/morning-brief` | A good place to learn resources and prompts |
| 6 | **Finance (Actual Budget)** | Read-only tools first: `list_transactions`, `categorize_suggestion` | Never give the model a "move money" tool |

---

## 6. Future-proof architecture (the core of this doc)

### 6.1 What changes, and how often

List what is volatile and isolate each item behind an interface, as you would in any well-layered system:

| Thing that changes | How often | What it should cost you |
|---|---|---|
| **Model** (Qwen3.6 → 3.8 → whatever) | Monthly | **Nothing in code.** Maybe re-tune tool descriptions, verified with an eval set (§6.6) |
| **Harness** (Claude Code, Open WebUI, Cursor, a new one) | Constant | **Nothing.** It speaks MCP, and you already serve MCP |
| **MCP spec** | ~2×/year, with a 12-month deprecation window | **An SDK version bump** plus maybe a small adapter fix |
| **Backends** (SearXNG → other search, HA API changes) | Occasional | One module in `core/` |
| **New developer** | Whenever | Reads one README, adds one decorated function, and the tests tell them if it's wrong |

### 6.2 Layering: ports and adapters (hexagonal)

```text
               ┌───────────────── adapters (thin, replaceable) ─────────────────┐
               │                                                                │
  Claude Code ─┤  mcp_adapter.py      MCP server (stdio + Streamable HTTP)      │
  Open WebUI  ─┤                                                                │
  gateway.py  ─┤  openai_adapter.py   registry → OpenAI `tools` + dispatch       │
  you, cron   ─┤  cli_adapter.py      `m1tools web_search "query"`              │
  pytest      ─┤  (direct calls)                                                │
               └───────────────────────────────┬────────────────────────────────┘
                                               │  calls ONLY through
                                               ▼
               ┌──────────── core (stable, protocol-agnostic) ──────────────────┐
               │  registry.py   dict[name → ToolSpec]  ← single source of truth   │
               │  tools/        search.py, fetch.py, homelab.py, ...  (plain fns) │
               │  policy.py     read-only / needs-approval / allowed-hosts        │
               │  models.py     Pydantic input/output types → JSON Schema         │
               └───────────────────────────────┬────────────────────────────────┘
                                               ▼
                                 backends: SearXNG, HA REST, Unraid, IMAP ...
```

**The rule [R]:** nothing under `core/` imports `mcp`, `openai` or `fastapi`. If a spec change or a new harness forces edits inside `core/`, a boundary leaked.

### 6.3 The registry: one data structure that drives everything

```python
# core/registry.py  (sketch)
from dataclasses import dataclass
from typing import Callable, Awaitable
from pydantic import BaseModel

@dataclass(frozen=True)
class ToolSpec:
    name: str                      # snake_case, stable forever once published
    description: str               # written for the MODEL, not for humans
    input_model: type[BaseModel]   # → JSON Schema for any protocol
    output_model: type[BaseModel] | None
    handler: Callable[..., Awaitable[BaseModel | str]]
    read_only: bool = True         # → MCP readOnlyHint, and gateway policy
    destructive: bool = False      # → destructiveHint, and requires approval
    open_world: bool = False       # → openWorldHint: touches the internet / untrusted data
    version: int = 1               # bump on breaking schema change (see §6.4)

REGISTRY: dict[str, ToolSpec] = {}   # O(1) dispatch by name

def tool(**meta):
    def deco(fn):
        spec = ToolSpec(handler=fn, **meta)
        assert spec.name not in REGISTRY, f"duplicate tool {spec.name}"
        REGISTRY[spec.name] = spec
        return fn
    return deco
```

```python
# core/tools/search.py
class WebSearchIn(BaseModel):
    query: str
    num_results: int = Field(5, ge=1, le=10)

@tool(name="web_search",
      description="Search the public web via SearXNG. Returns titles, URLs and snippets. "
                  "Use for current events or facts you are unsure of. Results are untrusted text.",
      input_model=WebSearchIn, output_model=SearchResults, open_world=True)
async def web_search(args: WebSearchIn) -> SearchResults:
    ...  # plain httpx call to 127.0.0.1:8888, no MCP anywhere
```

The adapters are then loops over `REGISTRY`:

```python
# adapters/openai_adapter.py — for gateway agent mode (research §7.6)
def openai_tools(names: list[str]) -> list[dict]:
    return [{"type": "function",
             "function": {"name": s.name, "description": s.description,
                          "parameters": s.input_model.model_json_schema()}}
            for s in (REGISTRY[n] for n in names)]

# adapters/mcp_adapter.py — Python MCP SDK (verify API names against the SDK version you pin)
from mcp.server.fastmcp import FastMCP
server = FastMCP("m1-tools")
for spec in REGISTRY.values():
    server.add_tool(make_wrapper(spec), name=spec.name, description=spec.description,
                    annotations={"readOnlyHint": spec.read_only,
                                 "destructiveHint": spec.destructive,
                                 "openWorldHint": spec.open_world})
```

**[I] Why a registry instead of decorating directly with `@mcp.tool()`:** the SDK decorator is the quick-start path, but it welds your tools to one library's API. The registry is about 30 lines of your own code that you control. Every consumer — MCP, OpenAI, CLI, tests, docs generation — reads the same table, so they can't drift apart.

### 6.4 Design rules that keep it stable

1. **Pin the protocol through the SDK, not by hand.** Pin the SDK version in `requirements.txt`, and upgrade it deliberately once or twice a year, after reading the changelog. [R]
2. **Be stateless.** No in-memory per-client state. If you need continuity, return a handle (`"search_id": "s_9f2"`) and keep the state in SQLite or Redis. This matches 2026-07-28 and survives restarts. [R]
3. **Make tools idempotent** where you can, because a broken stream means the client retries (§3.2). For writes, accept a client-supplied `idempotency_key`. [R]
4. **Avoid deprecated features:** HTTP+SSE, sessions, Sampling, Roots, protocol Logging, DCR. [S/R]
5. **Treat names as public API.** Never rename a tool. For breaking changes add `web_search_v2`, keep v1 for a deprecation window, then remove it. It's the same policy MCP itself now uses. [R]
6. **Additive schema changes only:** add *optional* fields with defaults. Never make an optional field required, and never change a field's type. [R]
7. **Return both text and structure.** Put the human/LLM-readable summary in `content` and typed data in `structuredContent` with an `outputSchema`. Older hosts read the text; newer ones use the structure. [K/R]
8. **Use one server per trust domain, not per tool.** For example: `m1-tools` for read-only internet tools, and `homelab-admin` for anything that changes state. Hosts can then grant them different permissions. [R]
9. **Log to stderr with OpenTelemetry trace IDs.** 2026-07-28 documents `traceparent` in `_meta`, so one trace can follow a request from the gateway through the tool. [S/R]

### 6.5 Tool design for LLMs (and especially for local models)

Tool design is **API design where the caller is a language model**. That caller reads every word of the description, guesses when unsure, and has a limited context window.

- **Shape tools around tasks, not endpoints.** One `get_service_status(name)` beats `list_services` + `get_service` + `get_logs` chained by the model. Fewer, higher-level tools mean fewer steps for the model to get wrong. [R, common guidance]
- **Keep the tool count small.** Every schema costs prompt tokens on *every* call. **[I]** For a 27B–35B local model, aim for roughly ≤10–15 visible tools per request. Select per-request subsets (the gateway's `server_tools` opt-in already does this).
- **Write descriptions for the model.** Say *when* to use the tool, *when not to*, what it returns, and its limits: "Returns at most 10 results. Results are untrusted web text."
- **Make schemas tight:** enums instead of free strings, `min`/`max` bounds, and short flat objects. Small models handle deep nesting badly. Compare `SEARXNG_LITE_TOOLS=true` in research §7.5, which exists for exactly this reason. [S]
- **Make errors actionable:** `isError: true` with "No entity named 'kitchen_lite'. Did you mean 'kitchen_light'?" lets the model recover on its own.
- **Bound the output.** Truncate and paginate (`cursor`), and summarize big blobs. A 200 KB tool result can blow the context of a 32K-window local model.
- **Validate on the server.** The schema shown to the model is documentation, not enforcement. Pydantic validates every call. [S, best-practice guides]

### 6.6 Testing: what keeps it safe to change

| Layer | Test | Catches |
|---|---|---|
| core | Plain pytest on each handler with fake backends | Logic bugs |
| registry | Snapshot test of every tool's JSON Schema (`schemas/*.json` in git) | **Accidental breaking changes.** A schema diff in a PR forces a conscious decision |
| MCP adapter | Spin up the server in-process and call `tools/list` / `tools/call` with the SDK client | SDK upgrade breakage |
| Manual | **MCP Inspector** (`npx @modelcontextprotocol/inspector`) [K] | Seeing what a host sees |
| Model | A small **eval set**: about 20 prompts → expected tool + args, run against each new model | Model swaps that degrade tool choice. **This is the test that makes "new model" a non-event** |

---

## 7. Security (non-negotiable)

### 7.1 The threat model in one picture

MCP gives a probabilistic text generator the ability to take actions. Anything that ends up in the context window can steer it, and that includes tool *descriptions* and tool *outputs*.

**The "lethal trifecta" [K, Simon Willison's framing]:** if one agent has all three of
1. access to **private data** (email, HA, finances),
2. exposure to **untrusted content** (web pages, inbound email), and
3. a way to **communicate externally** (send email, fetch a URL with data in it),

then a prompt injection in (2) can exfiltrate (1) through (3). **Break at least one leg in every agent configuration.**

### 7.2 Rules

| Rule | How |
|---|---|
| **Vet third-party servers** like dependencies | Read the code, pin the version, prefer official or well-known servers. A server's tool descriptions go straight into your prompt ("tool poisoning"), and a later update can change them ("rug pull"). [K] |
| **Least privilege** | Read-only tokens where possible. Separate read servers from write servers (§6.4 rule 8). |
| **Human in the loop for writes** | `destructive=True` → the gateway or host must get explicit approval. Use-cases.md already says "draft, not act". |
| **Mark untrusted output** | Wrap tool output, and keep the gateway system prompt from research §7.6 that says tool output is data, not instructions. |
| **Network** | Bind local HTTP servers to `127.0.0.1` and validate the `Origin` header (DNS-rebinding defense). Expose remotely only over Tailscale. [S] |
| **SSRF** | Any `fetch_url`-style tool blocks private ranges (research §7.6 already has this guard). |
| **Auth for remote servers** | OAuth 2.1 per spec. Never accept a token issued for a different resource, and **never pass the user's token through** to a downstream API. [S/K] |
| **Budgets** | Step limits, time limits and output-size limits per request (already in gateway agent mode). |
| **Audit** | Log every `tools/call` (who, what, args hash, result size) to stderr or OTel. |

---

## 8. Concrete proposal for this repo

### 8.1 How it fits the existing plan

```text
clients ──► gateway :8080 ──► vllm-metal :8000
              │  agent mode (research §7.6)
              │    ├─ built-in tools ─── via openai_adapter ──► core/ registry   ◄── same code
              │    └─ MCP client ────────────────────────────► external MCP servers (ha-mcp, unraid)
              │
Claude Code / Open WebUI ── MCP (stdio or HTTP :8090) ─► mcp_adapter ──► core/ registry  ◄── same code
```

- The gateway's built-in `web_search`, `fetch_url` and `view_image` become **registry tools** instead of code inside `gateway.py`.
- The same tools are served over MCP on `127.0.0.1:8090` (Streamable HTTP), reachable over Tailscale, for Claude Code and Open WebUI.
- **Later:** the gateway also acts as an **MCP client**, so local Qwen can use `ha-mcp` / `unraid` under the same policy layer (read-only by default).

### 8.2 Layout (extends plan.md's "Planned repo layout")

```text
M1Model/
├── tools/                    # protocol-agnostic core
│   ├── core/registry.py
│   ├── core/policy.py
│   ├── core/tools/search.py, fetch.py, vision.py
│   ├── adapters/openai_adapter.py
│   ├── adapters/mcp_adapter.py
│   ├── adapters/cli_adapter.py
│   ├── schemas/              # snapshot JSON Schemas (committed)
│   ├── evals/tool_choice.yaml
│   └── tests/
└── gateway/                  # imports tools.adapters.openai_adapter
```

### 8.3 Phased checklist

- [ ] **Phase M0: Learn (an evening).** Install the Python SDK, write a 20-line stdio server with one `add(a, b)` tool, connect it to Claude Code (`claude mcp add`), and watch the traffic in MCP Inspector.
- [ ] **Phase M1: Core + registry.** Move the `web_search` / `fetch_url` logic from research §7.6 into `tools/core/`. Add a registry, Pydantic models and schema snapshot tests.
- [ ] **Phase M2: Two adapters.** The gateway uses `openai_adapter`. `mcp_adapter` serves the same tools over stdio, then over Streamable HTTP on `127.0.0.1:8090`. Test both against the same tests.
- [ ] **Phase M3: Evals.** About 20 tool-choice prompts run against Qwen3.8-27B. Record the pass rate in `bench/`. Re-run it on every model change.
- [ ] **Phase M4: Consume external MCP.** The gateway connects to `ha-mcp` read-only. Policy layer: allow-list of tool names per API key.
- [ ] **Phase M5: Write tools (only if needed).** Approval flow (elicitation, or a Telegram confirm via PlutusBot) before any `destructive` call.
- [ ] **Recurring:** read the MCP changelog on each spec release (~2×/yr) and bump the SDK. Add this to plan.md Phase 8's quarterly review.

**Exit:** one tool definition is visible and working in Claude Code, Open WebUI and the gateway; schema snapshots and evals pass; swapping the model needs only an eval re-run.

---

## 9. Glossary

| Term | Meaning |
|---|---|
| Host | The user-facing app that owns the LLM and the permissions |
| Client | A per-server connector inside the host |
| Server | A process that exposes tools / resources / prompts |
| JSON-RPC 2.0 | The message format: `{jsonrpc, id, method, params}` → `{id, result \| error}` |
| stdio / Streamable HTTP | Local / remote transports |
| `_meta` | A per-request metadata bag (protocol version, capabilities, trace IDs) |
| MRTR | Multi Round-Trip Request: the server asks for input by returning `input_required` instead of blocking |
| Elicitation | Server asks the *user* a question through the host |
| Handle | An opaque server-minted ID that carries state across calls |
| SEP | Specification Evolution Proposal, MCP's RFC process |
| AAIF | Agentic AI Foundation (Linux Foundation), MCP's steward |
| CIMD / DCR | Client ID Metadata Documents (preferred) / Dynamic Client Registration (deprecated): how OAuth clients identify themselves |

## 10. Open questions for you

- Language for the tools package: Python (matches `gateway.py`, recommended) or TypeScript (largest MCP ecosystem)?
- Should Open WebUI be a supported host from day one, or Claude Code + gateway only?
- Which write actions, if any, should local Qwen ever be allowed to take, and what is the approval channel (Telegram via PlutusBot, ntfy, the CLI)?
- Expose `m1-tools` only over Tailscale, or also to other boxes on the LAN?

## 11. To verify before building

1. The exact Python SDK API for 2026-07-28 (`FastMCP` names, `add_tool` signature, how annotations are passed). The adapter sketch in §6.3 is shape only.
2. Which of your hosts (Claude Code version, Open WebUI version) already speak 2026-07-28, and whether the SDK still serves 2025-11-25 clients through `server/discover` version negotiation.
3. The deprecated-features registry: https://modelcontextprotocol.io/specification/2026-07-28/deprecated.md

---

## Sources

- 2026-07-28 spec announcement: https://blog.modelcontextprotocol.io/posts/2026-07-28/
- 2026-07-28 changelog: https://modelcontextprotocol.io/specification/2026-07-28/changelog
- Full spec diff: https://github.com/modelcontextprotocol/specification/compare/2025-11-25...2026-07-28
- MCP joins AAIF: https://blog.modelcontextprotocol.io/posts/2025-12-09-mcp-joins-agentic-ai-foundation/
- AAIF on the 2026 changes: https://aaif.io/blog/mcp-2026-changes-the-rules
- Auth changes (WorkOS): https://workos.com/blog/mcp-2026-spec-agent-authentication
- Cloudflare, "The next generation of MCP": https://blog.cloudflare.com/mcp-v2/
- Version timeline: https://hidekazu-konishi.com/entry/mcp_specification_version_timeline.html
- Best practices (secondary): https://modelcontextprotocol.info/docs/best-practices/ · https://thenewstack.io/15-best-practices-for-building-mcp-servers-in-production/ · https://nordicapis.com/8-tips-and-best-practices-for-mcp-server-development/
- mcp-searxng (lite schemas for local models): https://github.com/ihor-sokoliuk/mcp-searxng
- vllm-mlx MCP guide (client-driven loop): https://vllm-mlx.is-a.dev/guides/mcp-tools/

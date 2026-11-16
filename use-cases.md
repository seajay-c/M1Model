# Everyday Use Cases: Lightweight, Low-Token Jobs for the M1 Max Server

**Date:** 2026-11-10
**Companion to:** [research.md](research.md) (server and tooling) and [plan.md](plan.md) (rollout)

**Evidence labels:**
- **[S]**: sourced (link given)
- **[U]**: your idea
- **[I]**: my inference or estimate
- **[R]**: recommendation

**What "lightweight" means here:**
- **Input:** under ~8k tokens (a feed, an inbox page, a statement).
- **Output:** under ~1k tokens (a summary, a draft, a category).
- **Scheduling:** most jobs run on a schedule, or get triggered, through the gateway.
- **[I] Speed:** on this box they take seconds to a minute. Many can run overnight in parallel, which is what the queue is for.

---

## The pattern that keeps showing up

Community write-ups describe the same shape again and again:

```text
scheduler (launchd / n8n / cron) → fetch data with plain code → LLM summarizes / classifies / drafts → deliver (email, ntfy, Telegram, Obsidian note)
```

- **[S]** Home Assistant builders keep timers and automations in normal code and use the LLM only for judgment and phrasing. In one builder's words: "the LLM only does what only an LLM can do." ([Hestia, HA community](https://community.home-assistant.io/t/hestia-a-local-llm-house-brain-that-treats-home-assistant-as-its-hands-no-cloud-agpl/1016481))
- **[R]** Fetch with code, not with LLM tool calls, wherever the source is fixed (RSS, weather API, IMAP). It's cheaper, deterministic and safer. Save agent mode (research §7) for open-ended questions.
- **[R]** Have the model **draft, not act**, for anything outbound (email, payments). ([local email triage guide](https://localaimaster.com/blog/local-ai-email-triage))

---

## Your ideas, made concrete

### 1. News digest [U]

- **What:** a morning digest that dedupes a set of RSS feeds, groups stories by theme and gives 3–5 bullets each, with links.
- **Data:** self-hosted **FreshRSS or Miniflux**. Both expose a GReader/Fever API.
- **Existing tools [S]:**
  - [rss-digest](https://pypi.org/project/rss-digest/): daily digest from FreshRSS or Miniflux, local model OK.
  - [Politics Dashboard](https://whitemattertech.pages.dev/posts/politics-dashboard/): FreshRSS plus per-article summaries plus a 24h thematic digest, run on Ollama.
  - [FeedMind](https://github.com/black-hak/feedmind): Telegram or email delivery.
  - [rss-ai-middleware](https://pypi.org/project/rss-ai-middleware/): MCP access to your feeds.
- **Tokens [I]:** summarize each article (~1.5k in, 100 out) with the fast model, then one digest pass (~6k in, 800 out).
- **Tip [I]:** summarize per article first, then digest the summaries. This keeps every call small and lets the queue run them in parallel.

### 2. Weather report [U]

- **What:** a one-paragraph "what to wear / what to plan around" note each morning, plus alerts.
- **Data [I]:**
  - **api.weather.gov** (US NWS, free, no key);
  - **Open-Meteo** (free, no key).
  - Fetch the JSON with code.
- **Tokens [I]:** ~1k in, ~150 out. The smallest job on the list.
- **Bonus:** a Home Assistant TTS announcement of the same text. **[S]** This is a common pattern: [HA local-LLM morning briefing](https://community.home-assistant.io/t/running-a-local-llm-on-an-intel-n150-mini-pc-for-home-assistant-a-practical-journey/1007724).

### 3. Finance / market brief ("Bloomberg-style") [U]

- **What:** a pre-market or evening brief covering indices, your watchlist moves, notable headlines, earnings and filings for the tickers you hold.
- **Data [I]:**
  - **Bloomberg is paywalled and its terms forbid scraping. Don't build on it.**
  - Free substitutes:
    - market RSS feeds (Yahoo Finance, Reuters, CNBC);
    - `yfinance` for prices;
    - **SEC EDGAR** (free JSON API) for 8-K/10-Q filings on your tickers;
    - **FRED** for macro data.
- **Tokens [I]:** ~4–6k in (numbers plus headlines), ~600 out.
- **Caution [I]:** the LLM must **not** compute numbers. Calculate % moves in code and pass them in, and have it write prose around them. It is not investment advice.

### 4. Email reading and replying [U]

- **What:**
  - **Triage:** label each email urgent / reply-needed / FYI / promo.
  - **Digest:** a summary of everything that came in overnight.
  - **Draft:** a reply saved to Drafts for you to review and send.
- **Tooling:**
  - **[S]** n8n plus a local model is the most common stack. One user reported cutting daily email time from about 45 to about 5 minutes (self-reported). ([DEV](https://dev.to/paarthurnax_3f967358857ce/how-to-automate-email-with-an-ai-agent-without-losing-control-of-your-inbox-ijg))
  - **[I]** Or a ~100-line Python script using IMAP and SMTP (or `himalaya` CLI) that calls the gateway.
- **Tokens [I]:** classifying is ~600 in and 20 out per email (fast model); drafting is ~2k in and 300 out.
- **Safety [R]:**
  - Never auto-send.
  - Treat email bodies as untrusted input, because prompt injection arrives through email.
  - Never give the email job access to agent-mode web tools at the same time.

### 5. "Things I never knew about" research [U]

- **What:** ask a question and get a cited explainer. This is the gateway's agent mode (research §7: `web_search` → `fetch_url` → answer).
- **Variants [I]:**
  - **Topic of the day:** pick a random Wikipedia article or a topic from a list you keep, and get a 5-minute explainer.
  - **Weekly deep dive:** a longer piece on one topic.
- **Tokens [I]:** a medium job of 3–6 model calls, ~15–30k tokens total. Use the quality model with `reasoning_effort: low`.
- **Caution [S]:** local models can **fabricate references**. Always link the fetched sources and don't trust citations the model "remembers". ([UCL blog, Feb 2026](https://reflect.ucl.ac.uk/education-ai-innovation-andrew-williams-blog/2026/02))

### 6. Home finances and planning [U]

- **What:**
  - automatic transaction categorization;
  - a monthly "where did the money go" summary;
  - subscription detection;
  - "can we afford X by June" scenarios, with the math done in code.
- **Existing tools [S]:**
  - **Actual Budget** plus [actual-ai](https://github.com/sakowicz/actual-ai): categorizes uncategorized transactions, OpenAI-compatible or Ollama, point it at the gateway.
  - [actual-categorizer](https://github.com/annis-souames/actual-categorizer): Ollama.
  - **Firefly III** through its API (no built-in AI) ([blog](https://baerentsen.space/automating_firefly_iii_budgeting/)).
  - Standalone: [Budgetron](https://www.mintlify.com/budgetron-org/budgetron/introduction) and [FinSight](https://github.com/aj/finsight), both of which parse PDFs and CSVs with Ollama.
- **Tip [S]:** NumbyAI runs a **rules engine first**, so repeat merchants never reach the LLM; only new ones do. Copy this pattern. ([HN](https://hnshowcase.com/post/47377333/numbyai-self-hosted-personal-finance-app-powered-by-a-local-))
- **Tokens [I]:** ~300 tokens per new transaction, and ~5k in / 800 out for the monthly summary.
- **Why local matters most here [I]:** bank data never leaves the house.

---

## More common local-stack uses worth adding

| # | Idea | Data / tool | Tokens [I] | Notes |
|---|---|---|---|---|
| 7 | **Document inbox** (scanned mail, receipts, PDFs → titled, tagged, dated, searchable) | **paperless-ngx** + paperless-gpt / paperless-ai **[I: projects known, not re-verified today]** | ~2k in / 100 out per doc | Use the VL model for OCR of receipts and photos |
| 8 | **Meeting and voice notes** (transcribe → summary, decisions, action items) | whisper.cpp / MLX Whisper → LLM | ~8k in / 500 out | **[S]** Small models built for this exist: [LFM2-2.6B-Transcript](https://huggingface.co/LiquidAI/LFM2-2.6B-Transcript/commit/5f40e8d6d2ea198b9d9b5826485e2f1156297047) |
| 9 | **Notes assistant** (summarize or tag Obsidian notes; "what did I write about X") | Obsidian + embeddings | small | **[S]** A frequently cited local use ([DEV](https://dev.to/itsaryanchauhan/gemma-vs-ollama-vs-local-llms-which-one-should-you-actually-use-1kp5)) |
| 10 | **Homelab / Mac health report** (daily log summary, disk, failed jobs) | n8n or a cron script → LLM | ~4k in / 300 out | **[S]** [HomeLab Log Analyzer](https://theresanaiforthat.com/company/whiskeycoder/repository/HomeLab-Log-Analyzer/). It could monitor this very server |
| 11 | **Home Assistant voice / announcements** | HA OpenAI-compatible conversation agent → gateway | tiny | **[S]** [Hestia](https://community.home-assistant.io/t/hestia-a-local-llm-house-brain-that-treats-home-assistant-as-its-hands-no-cloud-agpl/1016481) |
| 12 | **Calendar + daily plan** ("here's your day", conflicts, prep notes) | CalDAV / ICS export | ~2k / 300 | Combine with weather (2) and email digest (4) into **one morning briefing** |
| 13 | **Meal planning** (pantry list → week of meals → shopping list) | Plain-text pantry note | ~2k / 800 | Weekly |
| 14 | **Receipt and warranty capture** (photo → merchant, amount, date, warranty end) | VL model → CSV / Actual | ~1k / 100 | Feeds #6 and #7 |
| 15 | **Read-later digest** (articles saved through the week → Sunday summary) | Wallabag / Readeck / Karakeep API | per-article summaries, then a digest | Same pattern as #1 |
| 16 | **Translation / rewriting / tone check** | Direct API call from any app | tiny | Point any OpenAI-compatible app at the gateway |
| 17 | **Coding helper** | Editors and CLIs (vllm-mlx validated Claude Code, Codex, Cline and others) | large | **[S]** Not "small token", but the most common local use overall ([DEV](https://dev.to/murat_aslan_fa44b545aaa2c/the-complete-guide-to-local-ai-coding-in-2026-205l)) |

---

## Suggested routing

**[I]** This is the reason to keep a fast model next to the quality model:

| Job type | Examples | Model |
|---|---|---|
| Classify / extract / tag | 4-triage, 6-categorize, 7, 14 | Fast tier: Qwen3.6-35B-A3B or Gemma 4 E4B, thinking **off** |
| Summarize / digest / brief | 1, 2, 3, 8, 10, 12, 15 | Fast tier, thinking off or low |
| Draft prose for you | 4-replies, 13 | Quality: Qwen3.8-27B, thinking low |
| Open research with tools | 5 | Quality + agent mode, thinking low/medium |

Notes:
- **Memory [I]:** keeping both tiers loaded (~20 GB + ~16 GB) fits under the 55 GB limit only with a smaller KV cache. Alternatively, use Gemma 4 E4B (~3 GB) as the fast tier.
- **Schedule [R]:** run the batch jobs (1, 3, 4-digest, 6, 10, 15) at **05:00–06:00**, before you're up, so they don't compete with interactive use. The gateway queue handles the burst.

## Delivery options [I]

- **ntfy** (self-hosted push to your phone)
- Telegram bot
- A daily email to yourself
- A markdown note in an Obsidian vault
- Home Assistant TTS

**[R]** Start with one: a single **Morning Briefing** that combines weather, calendar, email digest, news and market data in one message.

---

## Suggested build order [R]

1. **Morning briefing v1:** weather (2) + news (1) + market (3) → ntfy or email. Read-only, no risk, and it exercises the whole stack.
2. **Email triage + digest (4):** read-only first, add drafting second.
3. **Home finances (6):** Actual Budget + actual-ai pointed at the gateway.
4. **Document inbox (7) + receipts (14):** this is where the VL sidecar earns its place.
5. **Research on demand (5):** once agent mode is solid.
6. Everything else as wanted.

## Where the M1 server plugs into your other projects

Found by scanning your other Claude Code sessions on 2026-11-10. Ranked by payoff.

| # | Project | Current LLM setup | Where the M1 helps | Effort |
|---|---|---|---|---|
| 1 | **PlutusBot** (`cmm519/plutus-assistant`): Telegram home assistant for Plex, Sonarr, SABnzbd, Home Assistant and Kometa | Anthropic SDK, through **OmniRoute** (`ANTHROPIC_BASE_URL`), to `claude-opus-5-5`. The `any-model` worktree already loosens the Opus requirement | Add the M1 gateway as an **OmniRoute provider** and route the cheap, high-volume calls to it: **Main Bot routing (effort `low`)**, Kometa `CollectionSpec` filling ("make a nature shows list"), daily Telegram reports (SABnzbd failed imports, media status). Keep Claude for module bots and dev work. All household data stays on the LAN | Low: OmniRoute config only |
| 2 | **OmniRoute** (self-hosted router on Unraid) | Routes to free and cloud providers | Register the M1 as a provider once, and every app behind OmniRoute can use it, with fallback to cloud when the M1 is busy or down | Low |
| 3 | **Cyprus Communications LLC** (small IT/MSP) | None yet | The business model is to **take the first call and forward the issue to the right outsourced vendor**. That is an intake → classify → route-to-vendor → draft-reply job: the email triage pattern (#4 above) with a vendor table. Client data stays on-prem, which is a selling point. Also: drafting proposals and SOWs, summarizing vendor quotes, and the `agents/` folder | Medium |
| 4 | **ProjectManager** (master planner over all repos) | Claude | A weekly **"what changed in my starred repos" digest** after the existing GitHub sync script runs. Per-repo summaries and tags to feed the planner, so Claude reads short summaries instead of whole repos | Low/Med |
| 5 | **Claude helpers for atomic tasks** (your earlier 2× RTX 2080 + Ollama idea) | Ollama on the 2080s | The M1 becomes a second (or the main) helper endpoint. It has more memory (64 GB vs 2×8 GB), so it can run larger models. Possible split: 2080s for small, fast coding helpers; M1 for general, vision and longer context | Low |
| 6 | **OpenExecutive** (starred) | Needs a paid API | The local API can be the backend instead of a paid key: it's OpenAI-compatible, and Anthropic-compatible through OmniRoute | Low |
| 7 | **Plutus dev cron** (daily ticket triage agent) | Claude Code | Pre-triage tickets locally (dedupe, label, summarize), so the Claude run only gets the actionable ones | Low |

Notes:
- **[I]** PlutusBot uses the **Anthropic Messages** format, and the M1 engine speaks OpenAI format. OmniRoute is the translation layer. Alternatively, vllm-mlx and oMLX serve `/v1/messages` natively (research §2.2).
- **[I]** PlutusBot's `13-claude-reasoner` hard-codes Opus-only request rules: adaptive thinking, no `tool_choice`, `output_config.effort`. Routing those calls to Qwen needs a model-agnostic Reasoner, which is what the `any-model` branch is for.
- **[I]** Keep the safety rule PlutusBot already follows: the model fills validated specs and never writes config or performs actions directly.
- Not a fit: Play (nyrna + Playnite) and SE-PROJECT-TEMPLATE. No LLM workload there.

## Open questions for you

- Where should results land: phone push, email, Obsidian or Home Assistant?
- Which email provider? Gmail needs an app password or OAuth for IMAP.
- Do you already use a budgeting app, or start fresh with Actual Budget?
- Which tickers and news sources do you want in the market brief?

---

## Sources

- Hestia (HA + local LLM): https://community.home-assistant.io/t/hestia-a-local-llm-house-brain-that-treats-home-assistant-as-its-hands-no-cloud-agpl/1016481
- HA local LLM on N150, morning briefing: https://community.home-assistant.io/t/running-a-local-llm-on-an-intel-n150-mini-pc-for-home-assistant-a-practical-journey/1007724
- Email automation with local agent: https://dev.to/paarthurnax_3f967358857ce/how-to-automate-email-with-an-ai-agent-without-losing-control-of-your-inbox-ijg · https://localaimaster.com/blog/local-ai-email-triage · https://n8n.io/workflows/15913
- HomeLab Log Analyzer: https://theresanaiforthat.com/company/whiskeycoder/repository/HomeLab-Log-Analyzer/
- RSS + AI: https://pypi.org/project/rss-digest/ · https://whitemattertech.pages.dev/posts/politics-dashboard/ · https://github.com/black-hak/feedmind · https://pypi.org/project/rss-ai-middleware/ · https://dev.to/babarot/i-built-a-self-hosted-rss-reader-with-ai-summarization-translation-and-an-mcp-server-316c
- Finance: https://github.com/sakowicz/actual-ai · https://github.com/annis-souames/actual-categorizer · https://baerentsen.space/automating_firefly_iii_budgeting/ · https://www.mintlify.com/budgetron-org/budgetron/introduction · https://github.com/aj/finsight · https://hnshowcase.com/post/47377333/numbyai-self-hosted-personal-finance-app-powered-by-a-local-
- Meeting summaries: https://huggingface.co/LiquidAI/LFM2-2.6B-Transcript/commit/5f40e8d6d2ea198b9d9b5826485e2f1156297047
- General local use: https://dev.to/itsaryanchauhan/gemma-vs-ollama-vs-local-llms-which-one-should-you-actually-use-1kp5 · https://dev.to/murat_aslan_fa44b545aaa2c/the-complete-guide-to-local-ai-coding-in-2026-205l
- Fabricated references caution: https://reflect.ucl.ac.uk/education-ai-innovation-andrew-williams-blog/2026/02

My Lord, the shortlist, ranked by payoff for a homelab:

1. **Local coding agent.** This is the model's strongest suit: Alibaba's own evals put it at 61.7% on SWE-bench Pro (vendor-reported, so discount accordingly). Point OpenCode, Aider, or Cline at an OpenAI-compatible endpoint for IaC, compose files, Ansible, and scripts.
2. **Infra ops agent.** Tool calling is supported, so wire it to MCP servers for Proxmox, Docker, and SSH, plus log triage from Loki or journald and alert summarisation. Keep it read-only by default and gate writes behind approval.
3. **Document pipeline.** Vision is native rather than an adapter, with text, image and video inputs, so it can do the OCR, tagging, and titling for paperless-ngx (via paperless-ai or paperless-gpt) on receipts, scans, and manuals.
4. **Private RAG over your own data.** Native context is 262,144 tokens, so whole repos or config trees fit without chunking, VRAM permitting. Open WebUI with Qdrant or pgvector covers notes, wikis, and homelab docs.
5. **Home Assistant brain.** Use it as the conversation agent with Whisper and Piper via Wyoming for voice, and feed it Frigate snapshots for camera event descriptions ("person at the door carrying a package").
6. **Self-hosted research.** SearXNG plus Open WebUI or Perplexica gives you web search with synthesis and nothing leaving the LAN.
7. **Batch automation glue.** n8n workflows for email and RSS triage, digest generation, transcript summarisation, and media library metadata cleanup. Run these overnight, when throughput doesn't matter.

**Backend**
- **Serving:** vLLM and SGLang both have official recipes; use either if you want concurrency across several of the above. For a single user or tight VRAM, use llama.cpp with a GGUF.
- **Quant:** Q4_K_M fits in roughly 17-18 GB, so a 24 GB card leaves room for context. Qwen also publishes an FP8 artifact if you have 32 GB or more.
- **Routing:** put LiteLLM in front as a single endpoint, so every service gets its own key and you can swap models without touching clients.
- **Thinking:** Reasoning can be toggled, so turn it off for Home Assistant and tagging (latency) and on for coding and ops.

The main constraint is KV cache: the 262K window is theoretical on consumer VRAM, so budget 32-64K per slot in practice.

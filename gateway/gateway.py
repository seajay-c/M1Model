"""
Async queueing gateway for the local OpenAI-compatible engine (plan.md Phase 5, research.md §4).

Clients use any OpenAI SDK with base_url="http://<mac>:8080/v1" and their own key.
Requests wait here, fairly, instead of being rejected or piling up inside the engine:

  per-key slot  ->  long-prompt lane (only for big prompts)  ->  global slot  ->  engine

Agent mode (Phase 5b): a chat request with "server_tools": [...] runs the tool loop in agent.py.
Each model call takes a slot as above; tools run with no slot held.

Run:  scripts/start-gateway.sh   (reads ~/.config/m1model/gateway.env)
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from agent import AgentConfig, Tools, completion_to_sse, run_agent


# reasoning_effort values the model's chat template rejects → nearest accepted one
# (template accepts low, medium, xhigh; xhigh is its default).
EFFORT_MAP = {"none": "low", "minimal": "low", "high": "xhigh", "max": "xhigh"}


def _env(name: str, default: str) -> str:
    return os.getenv(name, default)


@dataclass
class Config:
    upstream: str = "http://127.0.0.1:8000"
    upstream_key: str = ""
    keys: dict[str, str] = field(default_factory=dict)  # {api_key: client_name}
    global_concurrency: int = 4        # = engine --decode-concurrency (Phase 4)
    per_key_concurrency: int = 3       # one client can never take every slot
    long_prompt_tokens: int = 8000     # prompts above this share a single lane
    long_concurrency: int = 1
    max_queue: int = 64                # max requests waiting at once
    queue_timeout_s: float = 900       # a 32K prompt alone takes ~55 s to first token
    request_timeout_s: float = 1800    # upstream read timeout (non-streaming waits for the whole answer)
    disconnect_poll_s: float = 0.25
    # Single-model server: any other model name (e.g. Claude Code's "claude-haiku-...") is
    # rewritten to this, so the engine never tries to load a model it doesn't have. "" = off.
    served_model: str = ""
    agent: AgentConfig = field(default_factory=AgentConfig)

    @classmethod
    def from_env(cls) -> "Config":
        raw = _env("GATEWAY_KEYS", "")
        keys = {k.strip(): n.strip() for n, k in (p.split(":", 1) for p in raw.split(",") if ":" in p)}
        return cls(
            upstream=_env("UPSTREAM", cls.upstream),
            upstream_key=_env("UPSTREAM_KEY", ""),
            keys=keys,
            global_concurrency=int(_env("GLOBAL_CONCURRENCY", "4")),
            per_key_concurrency=int(_env("PER_KEY_CONCURRENCY", "3")),
            long_prompt_tokens=int(_env("LONG_PROMPT_TOKENS", "8000")),
            long_concurrency=int(_env("LONG_CONCURRENCY", "1")),
            max_queue=int(_env("MAX_QUEUE", "64")),
            queue_timeout_s=float(_env("QUEUE_TIMEOUT_S", "900")),
            request_timeout_s=float(_env("REQUEST_TIMEOUT_S", "1800")),
            served_model=_env("SERVED_MODEL", ""),
            agent=AgentConfig(
                searxng_url=_env("SEARXNG_URL", AgentConfig.searxng_url),
                max_steps=int(_env("AGENT_MAX_STEPS", "6")),
                time_budget_s=float(_env("AGENT_TIME_BUDGET_S", "600")),
                tool_timeout_s=float(_env("AGENT_TOOL_TIMEOUT_S", "20")),
                tool_chars=int(_env("AGENT_TOOL_CHARS", "8000")),
                user_agent=_env("AGENT_USER_AGENT", AgentConfig.user_agent),
            ),
        )


def estimate_prompt_tokens(body: dict) -> int:
    """Rough token estimate (~4 chars/token) of everything the engine must prefill."""
    chars = 0
    for m in body.get("messages") or []:
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            chars += sum(len(p.get("text", "")) for p in c if isinstance(p, dict))
        if m.get("tool_calls"):
            chars += len(json.dumps(m["tool_calls"]))
    if isinstance(body.get("prompt"), str):
        chars += len(body["prompt"])
    if body.get("tools"):
        chars += len(json.dumps(body["tools"]))
    return chars // 4


class QueueFull(Exception):
    pass


class Gateway:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.global_sem = asyncio.Semaphore(cfg.global_concurrency)
        self.long_sem = asyncio.Semaphore(cfg.long_concurrency)
        self.key_sems: dict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(cfg.per_key_concurrency))
        self.stats = {"waiting": 0, "active": 0, "served": 0, "rejected": 0,
                      "timeouts": 0, "disconnected_in_queue": 0, "upstream_errors": 0}
        self.active_by_key: dict[str, int] = defaultdict(int)
        self.client: httpx.AsyncClient | None = None

    def auth(self, request: Request) -> str:
        if not self.cfg.keys:
            return "anonymous"
        # OpenAI SDKs send "Authorization: Bearer"; Anthropic SDKs / Claude Code send "x-api-key".
        token = (request.headers.get("authorization", "").removeprefix("Bearer ").strip()
                 or request.headers.get("x-api-key", "").strip())
        if token not in self.cfg.keys:
            raise HTTPException(401, "invalid API key")
        return self.cfg.keys[token]

    def upstream_headers(self) -> dict:
        h = {"content-type": "application/json"}
        if self.cfg.upstream_key:
            h["authorization"] = f"Bearer {self.cfg.upstream_key}"
        return h


class Slot:
    """Holds per-key, (optional) long-lane and global semaphores for one request."""

    def __init__(self, gw: Gateway, user: str, long: bool):
        self.gw, self.user, self.long = gw, user, long
        self.held: list[asyncio.Semaphore] = []
        self.active = False

    async def _take_all(self):
        sems = [self.gw.key_sems[self.user]]
        if self.long:
            sems.append(self.gw.long_sem)
        sems.append(self.gw.global_sem)
        for sem in sems:  # per-key first => one busy client doesn't hog the global line
            await sem.acquire()
            self.held.append(sem)

    async def acquire(self, request: Request):
        gw = self.gw
        if gw.stats["waiting"] >= gw.cfg.max_queue:
            gw.stats["rejected"] += 1
            raise HTTPException(503, "queue full", headers={"Retry-After": "5"})
        gw.stats["waiting"] += 1
        take = asyncio.ensure_future(self._take_all())
        watch = asyncio.ensure_future(_wait_disconnect(request, gw.cfg.disconnect_poll_s))
        try:
            done, _ = await asyncio.wait({take, watch}, timeout=gw.cfg.queue_timeout_s,
                                         return_when=asyncio.FIRST_COMPLETED)
            if take in done:
                take.result()
            elif watch in done:
                gw.stats["disconnected_in_queue"] += 1
                raise HTTPException(499, "client disconnected while queued")
            else:
                gw.stats["timeouts"] += 1
                raise HTTPException(503, "queue wait timeout", headers={"Retry-After": "10"})
        except BaseException:
            await _cancel(take)
            self.release()
            raise
        finally:
            await _cancel(watch)
            gw.stats["waiting"] -= 1
        self.active = True
        gw.stats["active"] += 1
        gw.active_by_key[self.user] += 1

    def release(self):
        if self.active:
            self.active = False
            self.gw.stats["active"] -= 1
            self.gw.stats["served"] += 1
            self.gw.active_by_key[self.user] -= 1
        while self.held:
            self.held.pop().release()


async def _wait_disconnect(request: Request, poll: float):
    while not await request.is_disconnected():
        await asyncio.sleep(poll)


async def _cancel(task: asyncio.Future):
    if not task.done():
        task.cancel()
        try:
            await task
        except BaseException:
            pass


def create_app(cfg: Config | None = None) -> FastAPI:
    gw = Gateway(cfg or Config.from_env())

    @asynccontextmanager
    async def lifespan(_app):
        gw.client = httpx.AsyncClient(
            base_url=gw.cfg.upstream,
            timeout=httpx.Timeout(gw.cfg.request_timeout_s, connect=10),
            limits=httpx.Limits(max_connections=gw.cfg.global_concurrency * 2 + 4),
        )
        yield
        await gw.client.aclose()

    app = FastAPI(lifespan=lifespan, title="M1Model gateway")
    app.state.gw = gw

    @app.api_route("/v1/{path:path}", methods=["POST"])
    async def proxy(path: str, request: Request):
        user = gw.auth(request)
        body = await request.body()
        try:
            parsed = json.loads(body)
            if not isinstance(parsed, dict):
                parsed = {}
        except ValueError:
            parsed = {}
        if (gw.cfg.served_model and isinstance(parsed.get("model"), str)
                and parsed["model"] != gw.cfg.served_model):
            gw.stats["model_rewrites"] = gw.stats.get("model_rewrites", 0) + 1
            parsed["model"] = gw.cfg.served_model
            body = json.dumps(parsed).encode()
        effort = parsed.get("reasoning_effort")
        if isinstance(effort, str) and effort in EFFORT_MAP:
            # The 27B's chat template rejects anything but low/medium/xhigh with a 500.
            # OpenAI clients (and OmniRoute translating Claude Code) send high/minimal/etc.
            parsed["reasoning_effort"] = EFFORT_MAP[effort]
            body = json.dumps(parsed).encode()
        wants_stream = bool(parsed.get("stream"))
        if path == "chat/completions" and "server_tools" in parsed:
            return await agent_request(parsed, user, request, wants_stream)
        long = estimate_prompt_tokens(parsed) > gw.cfg.long_prompt_tokens

        slot = Slot(gw, user, long)
        await slot.acquire(request)
        try:
            req = gw.client.build_request("POST", f"/v1/{path}", content=body,
                                          headers=gw.upstream_headers())
            upstream = await gw.client.send(req, stream=True)
        except Exception:
            slot.release()
            gw.stats["upstream_errors"] += 1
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
        except Exception:
            gw.stats["upstream_errors"] += 1
            raise HTTPException(502, "upstream failed mid-response")
        finally:
            await upstream.aclose()
            slot.release()
        return Response(data, status_code=upstream.status_code,
                        media_type=upstream.headers.get("content-type", "application/json"))

    async def model_call(payload: dict, user: str, request: Request) -> tuple[int, dict]:
        """One non-streaming engine call that holds a slot only while it runs."""
        payload = {**payload, "stream": False}
        slot = Slot(gw, user, estimate_prompt_tokens(payload) > gw.cfg.long_prompt_tokens)
        await slot.acquire(request)
        try:
            r = await gw.client.post("/v1/chat/completions", json=payload, headers=gw.upstream_headers())
        except Exception:
            gw.stats["upstream_errors"] += 1
            raise HTTPException(502, "upstream unavailable")
        finally:
            slot.release()
        try:
            return r.status_code, r.json()
        except ValueError:
            gw.stats["upstream_errors"] += 1
            raise HTTPException(502, "upstream returned non-JSON")

    async def agent_request(body: dict, user: str, request: Request, wants_stream: bool):
        gw.stats["agent_requests"] = gw.stats.get("agent_requests", 0) + 1

        async def vision(data_url: str, question: str) -> str:
            status, d = await model_call({
                "model": body.get("model", ""), "max_tokens": 800,
                "messages": [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": question}]}]}, user, request)
            if status != 200:
                raise RuntimeError(f"vision call failed: HTTP {status}")
            return d["choices"][0]["message"].get("content") or "(no answer)"

        status, data = await run_agent(
            body, lambda p: model_call(p, user, request), Tools(gw.cfg.agent, vision), gw.cfg.agent,
            is_disconnected=request.is_disconnected)
        if wants_stream and status == 200:
            chunks = completion_to_sse(data)

            async def gen():
                for c in chunks:
                    yield c
            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse(data, status_code=status)

    @app.get("/v1/models")
    async def models(request: Request):
        gw.auth(request)
        try:
            r = await gw.client.get("/v1/models", headers=gw.upstream_headers())
        except Exception:
            raise HTTPException(502, "upstream unavailable")
        return JSONResponse(r.json(), status_code=r.status_code)

    @app.get("/status")
    async def status(request: Request):
        gw.auth(request)
        return {**gw.stats, "active_by_key": dict(gw.active_by_key),
                "global_limit": gw.cfg.global_concurrency, "per_key_limit": gw.cfg.per_key_concurrency,
                "long_prompt_tokens": gw.cfg.long_prompt_tokens, "max_queue": gw.cfg.max_queue,
                "ts": time.time()}

    @app.get("/health")
    async def health():
        return {"ok": True}

    return app


app = create_app() if os.getenv("GATEWAY_NO_AUTOAPP") != "1" else None

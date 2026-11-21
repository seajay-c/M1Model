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
import logging
import os
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from agent import AgentConfig, Tools, completion_to_sse, run_agent
from stallwatch import EngineLogTail, LoopDetector, RequestTracker, SSEContent

log = logging.getLogger("uvicorn.error")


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
    # Prompts above this hold a single "huge" lane for their whole run, prefill AND decode. One
    # ~200k-token prompt alone reaches the M1's 55 GB GPU wired limit (233k ran out of memory,
    # 2026-11-19), so two must never be in flight together. Taken before the long-prompt lane, so a
    # waiting huge request never blocks ordinary long prefills. 0 = off.
    huge_prompt_tokens: int = 120000
    max_queue: int = 64                # max requests waiting at once
    # Wall-clock backstops only. Streaming requests are judged by the watchdog (engine progress),
    # so these just need to exceed the slowest legitimate wait: an uncached ~250k-token prefill.
    queue_timeout_s: float = 7200
    request_timeout_s: float = 7200    # upstream read timeout (non-streaming waits for the whole answer)
    disconnect_poll_s: float = 0.25
    # Streaming requests: if the engine has sent nothing for this long (queued, prefilling, or a
    # silent gap), send an SSE keepalive. Claude Code's runtime drops a stream that is silent for
    # 5 min regardless of its timeout settings, and a 30k+ uncached prefill takes longer. 0 = off.
    keepalive_s: float = 15
    # Watchdog for keepalive streams (stallwatch.py). Pings hide silence from the client, so liveness
    # comes from the engine log instead: a stream with no bytes of its own and no engine progress
    # line for stall_s is cancelled with a retryable overloaded_error. A response whose text turns
    # into one block repeated over and over is cut: loop_action "stop" ends the message as if it hit
    # max_tokens with a note ("log" only counts it). No readable engine log = no stall check.
    watchdog: bool = True
    engine_log: str = os.path.expanduser("~/Library/Logs/llm/engine.log")
    engine_log_poll_s: float = 1.0
    stall_s: float = 300
    loop_action: str = "stop"
    loop_min_chars: int = 2000
    loop_min_repeats: int = 4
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
            huge_prompt_tokens=int(_env("HUGE_PROMPT_TOKENS", "120000")),
            max_queue=int(_env("MAX_QUEUE", "64")),
            queue_timeout_s=float(_env("QUEUE_TIMEOUT_S", "7200")),
            request_timeout_s=float(_env("REQUEST_TIMEOUT_S", "7200")),
            keepalive_s=float(_env("KEEPALIVE_S", "15")),
            watchdog=_env("WATCHDOG", "1") not in ("0", "false", "off", ""),
            engine_log=os.path.expanduser(_env("ENGINE_LOG", cls.engine_log)),
            engine_log_poll_s=float(_env("ENGINE_LOG_POLL_S", "1")),
            stall_s=float(_env("STALL_S", "300")),
            loop_action=_env("LOOP_ACTION", "stop"),
            loop_min_chars=int(_env("LOOP_MIN_CHARS", "2000")),
            loop_min_repeats=int(_env("LOOP_MIN_REPEATS", "4")),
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


_SKIP_KEYS = frozenset({"type", "id", "tool_use_id", "cache_control", "signature", "media_type"})


def _text_chars(obj) -> int:
    """Length of every string the chat template will render: text, thinking,
    tool_result content, tool_use input. Skips ids, block types and signatures."""
    if isinstance(obj, str):
        return len(obj)
    if isinstance(obj, list):
        return sum(_text_chars(x) for x in obj)
    if isinstance(obj, dict):
        n = 0
        for k, v in obj.items():
            if k in _SKIP_KEYS:
                continue
            if k in ("input", "arguments") and not isinstance(v, str):
                n += len(json.dumps(v))  # tool_use input is rendered as JSON
            else:
                n += _text_chars(v)
        return n
    return 0


def estimate_prompt_tokens(body: dict) -> int:
    """Rough token estimate (~4 chars/token) of everything the engine must prefill."""
    chars = _text_chars(body.get("messages") or [])
    chars += _text_chars(body.get("system") or "")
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
        self.huge_sem = asyncio.Semaphore(1)
        self.key_sems: dict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(cfg.per_key_concurrency))
        self.stats = {"waiting": 0, "active": 0, "served": 0, "rejected": 0,
                      "timeouts": 0, "disconnected_in_queue": 0, "upstream_errors": 0,
                      "stalls": 0, "loops": 0}
        self.active_by_key: dict[str, int] = defaultdict(int)
        self.client: httpx.AsyncClient | None = None
        self.tail = EngineLogTail(cfg.engine_log) if cfg.watchdog else None
        self.tracker = RequestTracker(self.tail)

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
    """Holds per-key, (optional) huge-lane, (optional) long-lane and global semaphores."""

    def __init__(self, gw: Gateway, user: str, tokens: int):
        self.gw, self.user = gw, user
        self.long = tokens > gw.cfg.long_prompt_tokens
        self.huge = bool(gw.cfg.huge_prompt_tokens) and tokens > gw.cfg.huge_prompt_tokens
        self.held: list[asyncio.Semaphore] = []
        self.active = False

    async def _take_all(self):
        sems = [self.gw.key_sems[self.user]]
        if self.huge:  # before the long lane: a waiting huge request must not hold it
            sems.append(self.gw.huge_sem)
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

    def release_long(self):
        """Leave the long-prompt lane, keeping the per-key and global slots.

        Called on the engine's first streamed bytes: the engine sends nothing until the first token,
        so the prefill the lane serializes is over. Holding the lane through decode let one
        13.8k-token generation (23 min) block every other >8k-token request behind it.
        """
        sem = self.gw.long_sem
        if sem in self.held:
            self.held.remove(sem)
            sem.release()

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


def _keepalive_frame(path: str) -> bytes:
    # Anthropic clients expect named events (ping is part of the protocol); OpenAI clients skip
    # SSE comment lines.
    if path.startswith("messages"):
        return b'event: ping\ndata: {"type": "ping"}\n\n'
    return b": keepalive\n\n"


def _error_frame(path: str, status: int, message: str) -> bytes:
    """An error delivered inside an already-started (HTTP 200) event stream."""
    if path.startswith("messages"):
        kind = "overloaded_error" if status in (429, 503, 529) else "api_error"
        d = {"type": "error", "error": {"type": kind, "message": message}}
        return f"event: error\ndata: {json.dumps(d)}\n\n".encode()
    d = {"error": {"message": message, "type": "server_error", "code": status}}
    return f"data: {json.dumps(d)}\n\ndata: [DONE]\n\n".encode()


LOOP_NOTE = ("\n\n[gateway: generation stopped - the output was repeating the same text. "
             "Do not repeat it; continue differently.]")


def _at_event_boundary(tail: bytes) -> bool:
    return tail.endswith(b"\n\n") or tail.endswith(b"\r\n\r\n")


async def _stop(task: asyncio.Future):
    """Cancel task once and wait for its cleanup, even if we are being cancelled ourselves.

    A plain `await task` would forward every cancellation of the caller into the task (anyio
    re-cancels a cancelled scope at each checkpoint), interrupting its finally block before it
    closes the engine connection.
    """
    task.cancel()
    try:
        await asyncio.shield(task)
    except BaseException:
        pass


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
        tail_task = asyncio.ensure_future(follow_engine_log()) if gw.tail else None
        yield
        if tail_task:
            await _cancel(tail_task)
            gw.tail.close()
        await gw.client.aclose()

    async def follow_engine_log():
        warned = None
        while True:
            try:
                gw.tail.poll()
            except Exception as e:  # never let the tail kill the gateway
                log.warning("watchdog: engine log read failed: %r", e)
            if gw.tail.available != warned:
                warned = gw.tail.available
                if not warned:
                    log.warning("watchdog: engine log %s not readable; stall detection off until it is",
                                gw.cfg.engine_log)
            await asyncio.sleep(gw.cfg.engine_log_poll_s)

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
        slot = Slot(gw, user, estimate_prompt_tokens(parsed))
        if wants_stream and gw.cfg.keepalive_s > 0:
            return await stream_with_keepalive(path, body, slot, request,
                                               estimate_prompt_tokens(parsed))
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
                        slot.release_long()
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

    async def stream_with_keepalive(path: str, body: bytes, slot: Slot, request: Request,
                                    est_tokens: int = 0):
        """Streaming proxy that never goes quiet for longer than keepalive_s, with a watchdog.

        One task (pump) owns the slot and the engine connection: it queues for the slot, opens the
        engine stream and feeds complete SSE events into a small queue; cancelling it closes
        everything, as a cancelled plain relay would. The response side reads that queue:

        - If the engine answers (or the request fails) within keepalive_s, status codes pass
          through unchanged.
        - Otherwise the client gets 200 + keepalives at once, so a long queue wait or prefill
          can't trip its idle timeout; a later failure becomes an SSE error event.
        - Mid-stream, a keepalive goes out after keepalive_s of engine silence, only between events.

        Watchdog (cfg.watchdog): because the client never sees silence, the gateway judges
        liveness itself. Stall: no bytes for this request and no engine-log progress for stall_s
        -> cancel upstream, send a retryable overloaded_error. Loop: the generated text's tail is
        one block repeated -> cancel upstream and end the message as if it hit max_tokens, with a
        note (or an error event if a tool call's JSON is open, since that can't be closed validly).
        """
        ka = gw.cfg.keepalive_s
        ping = _keepalive_frame(path)
        q: asyncio.Queue = asyncio.Queue(maxsize=64)
        wd = gw.cfg.watchdog
        tr = gw.tracker.add(slot.user, path, est_tokens) if wd else None
        sse = SSEContent(path)
        loops = LoopDetector(gw.cfg.loop_min_chars, gw.cfg.loop_min_repeats) if wd else None
        # Tool input (file contents for Write/Edit) can legitimately repeat lines (fixtures, tables,
        # zero-filled data), and a trip there costs a retry, so it needs far more evidence.
        tool_loops = LoopDetector(gw.cfg.loop_min_chars * 3, gw.cfg.loop_min_repeats * 2,
                                  long_period=400, long_repeats=6) if wd else None

        def note_trip(kind: str, detail: str):
            gw.stats[kind + "s"] += 1
            if tr:
                tr.tripped = kind
            log.warning("watchdog %s: req=%s user=%s path=%s phase=%s age=%.0fs est_tokens=%s "
                        "engine=%s bytes=%s %s", kind, tr.id if tr else "-", slot.user, path,
                        tr.phase if tr else "-", time.time() - tr.t_start if tr else 0,
                        est_tokens, tr.engine_id if tr else None, tr.bytes if tr else 0, detail)

        async def pump():
            try:
                await slot.acquire(request)
            except HTTPException as e:
                await q.put(("error", e.status_code, str(e.detail)))
                return
            upstream = None
            try:
                req = gw.client.build_request("POST", f"/v1/{path}", content=body,
                                              headers=gw.upstream_headers())
                if tr:
                    tr.set_phase("upstream")
                try:
                    upstream = await gw.client.send(req, stream=True)
                except Exception:
                    gw.stats["upstream_errors"] += 1
                    await q.put(("error", 502, "upstream unavailable"))
                    return
                ctype = upstream.headers.get("content-type", "application/json")
                if upstream.status_code != 200:
                    await q.put(("reply", upstream.status_code, ctype, await upstream.aread()))
                    return
                await q.put(("head", ctype))
                looped = False
                try:
                    async for chunk in upstream.aiter_raw():
                        slot.release_long()  # prefill is over once the engine sends anything
                        if not wd:
                            await q.put(("chunk", chunk))
                            continue
                        tr.last_byte = time.time()
                        tr.bytes += len(chunk)
                        if tr.phase != "streaming":
                            tr.set_phase("streaming")
                        for ev in sse.split(chunk):  # forward whole events only
                            await q.put(("chunk", ev))
                            if looped:
                                continue
                            text = sse.text(ev)
                            tr.chars += len(text)
                            hit = (loops if sse.closable() else tool_loops).feed(text)
                            if hit:
                                looped = True
                                note_trip("loop", "period=%d repeats=%d sample=%r" % (
                                    hit["period"], hit["repeats"], hit["sample"][:120]))
                                if gw.cfg.loop_action == "stop":
                                    await q.put(("loop", hit))
                                    return
                    if wd and sse.buf:
                        await q.put(("chunk", sse.flush()))
                except Exception:
                    gw.stats["upstream_errors"] += 1
                    await q.put(("error", 502, "upstream failed mid-stream"))
                    return
                await q.put(("end",))
            finally:  # completion, error, or cancelled because the client went away
                try:
                    if upstream is not None:
                        await upstream.aclose()
                finally:
                    slot.release()

        task = asyncio.ensure_future(pump())

        async def next_item(timeout: float):
            try:
                return await asyncio.wait_for(q.get(), timeout)
            except asyncio.TimeoutError:
                return None

        def done():
            if tr:
                gw.tracker.remove(tr)

        try:
            first = await next_item(ka)
        except BaseException:
            await _stop(task)
            done()
            raise
        if first is not None and first[0] in ("error", "reply"):
            await _stop(task)
            done()
            if first[0] == "error":
                raise HTTPException(first[1], first[2])
            return Response(first[3], status_code=first[1], media_type=first[2])

        def stalled() -> float | None:
            if not wd:
                return None
            age = gw.tracker.stall_age(tr)
            return age if age is not None and age >= gw.cfg.stall_s else None

        async def gen():
            item = first
            tail = b"\n\n"
            try:
                if item is None:
                    yield ping
                while True:
                    if item is None:
                        item = await next_item(ka)
                        if item is None:
                            age = stalled()
                            if age is not None:
                                note_trip("stall", "no progress for %.0fs" % age)
                                await _stop(task)
                                if _at_event_boundary(tail):
                                    yield _error_frame(path, 529, "stalled: no engine progress for %.0f s" % age)
                                return
                            if _at_event_boundary(tail):
                                yield ping
                            continue
                    kind = item[0]
                    if kind == "chunk" and item[1]:
                        tail = (tail + item[1])[-4:]
                        yield item[1]
                    elif kind == "end":
                        return
                    elif kind == "error":
                        if _at_event_boundary(tail):
                            yield _error_frame(path, item[1], item[2])
                        return
                    elif kind == "reply":
                        yield _error_frame(path, item[1], item[3].decode(errors="replace")[:2000])
                        return
                    elif kind == "loop":
                        # The pump is already returning; let its finally close the engine stream
                        # (a cancel now would interrupt that close and leave the engine generating).
                        await asyncio.wait({task}, timeout=10)
                        await _stop(task)
                        if not _at_event_boundary(tail):
                            return
                        if sse.closable():
                            yield sse.close_frames(LOOP_NOTE)
                        else:
                            yield _error_frame(path, 529, "repeated output detected; generation stopped")
                        return
                    item = None
            finally:
                await _stop(task)
                done()

        ctype = first[1] if first is not None and first[0] == "head" else "text/event-stream"
        return StreamingResponse(gen(), status_code=200, media_type=ctype)

    async def model_call(payload: dict, user: str, request: Request) -> tuple[int, dict]:
        """One non-streaming engine call that holds a slot only while it runs."""
        payload = {**payload, "stream": False}
        slot = Slot(gw, user, estimate_prompt_tokens(payload))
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
                "watchdog": gw.tracker.snapshot() if gw.cfg.watchdog else None,
                "global_limit": gw.cfg.global_concurrency, "per_key_limit": gw.cfg.per_key_concurrency,
                "long_prompt_tokens": gw.cfg.long_prompt_tokens,
                "huge_prompt_tokens": gw.cfg.huge_prompt_tokens, "huge_busy": gw.huge_sem.locked(),
                "max_queue": gw.cfg.max_queue,
                "ts": time.time()}

    @app.get("/health")
    async def health():
        return {"ok": True}

    return app


app = create_app() if os.getenv("GATEWAY_NO_AUTOAPP") != "1" else None

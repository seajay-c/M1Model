"""Gateway tests: real uvicorn servers (gateway + fake engine) on random local ports."""
import asyncio
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from gateway import Config, create_app
from fake_upstream import create_fake

KEY_A, KEY_B = "key-a", "key-b"
KEYS = {KEY_A: "alice", KEY_B: "bob"}
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class Server:
    def __init__(self, app):
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port,
                                                    log_level="warning", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                return self
            time.sleep(0.02)
        raise RuntimeError("server did not start")

    def __exit__(self, *a):
        self.server.should_exit = True
        self.thread.join(5)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture
def fake():
    app = create_fake()
    with Server(app) as s:
        s.st = app.state.st
        yield s


@pytest.fixture
def make_gw(fake):
    servers = []

    def _make(**kw):
        # Never follow the real engine log from tests: no log = stall detection off unless a test
        # passes its own engine_log.
        kw.setdefault("engine_log", "/nonexistent/m1model-test-engine.log")
        kw.setdefault("engine_log_poll_s", 0.02)
        cfg = Config(upstream=kw.pop("upstream", fake.url), keys=KEYS, disconnect_poll_s=0.05, **kw)
        app = create_app(cfg)
        s = Server(app).__enter__()
        s.gw = app.state.gw
        servers.append(s)
        return s
    yield _make
    for s in servers:
        s.__exit__()


def body(tag="", delay=0.0, stream=False, **extra):
    return {"model": "m", "messages": [{"role": "user", "content": extra.pop("content", "hi")}],
            "tag": tag, "fake_delay": delay, "stream": stream, **extra}


def hdr(key=KEY_A):
    return {"Authorization": f"Bearer {key}"}


async def post(gw, b, key=KEY_A, timeout=30):
    async with httpx.AsyncClient(base_url=gw.url, timeout=timeout) as c:
        return await c.post("/v1/chat/completions", json=b, headers=hdr(key))


# --- tests -------------------------------------------------------------------------------

async def test_requests_beyond_global_wait_then_complete(make_gw, fake):
    gw = make_gw(global_concurrency=2, per_key_concurrency=10)
    t0 = time.monotonic()
    rs = await asyncio.gather(*(post(gw, body(f"r{i}", 0.4)) for i in range(6)))
    assert [r.status_code for r in rs] == [200] * 6
    assert fake.st["max_in_flight"] == 2
    assert time.monotonic() - t0 >= 1.1  # 3 waves of 0.4 s


async def test_per_key_cap_lets_other_keys_through(make_gw, fake):
    gw = make_gw(global_concurrency=4, per_key_concurrency=2)
    a = [asyncio.create_task(post(gw, body(f"a{i}", 0.6), KEY_A)) for i in range(4)]
    await asyncio.sleep(0.1)
    assert gw.gw.active_by_key["alice"] == 2           # capped although 2 global slots are free
    t0 = time.monotonic()
    rb = await post(gw, body("b0", 0.2), KEY_B)
    assert rb.status_code == 200 and time.monotonic() - t0 < 0.5   # bob didn't queue behind alice
    assert [r.status_code for r in await asyncio.gather(*a)] == [200] * 4


async def test_full_queue_returns_503_with_retry_after(make_gw, fake):
    gw = make_gw(global_concurrency=1, max_queue=1)
    first = asyncio.create_task(post(gw, body("hold", 0.8)))
    await asyncio.sleep(0.1)
    second = asyncio.create_task(post(gw, body("waits", 0.1)))
    await asyncio.sleep(0.1)
    r = await post(gw, body("rejected"))
    assert r.status_code == 503 and r.headers.get("retry-after") == "5"
    assert (await first).status_code == 200 and (await second).status_code == 200


async def test_queue_timeout_returns_503(make_gw, fake):
    gw = make_gw(global_concurrency=1, queue_timeout_s=0.3)
    first = asyncio.create_task(post(gw, body("hold", 1.0)))
    await asyncio.sleep(0.1)
    r = await post(gw, body("late"))
    assert r.status_code == 503 and "timeout" in r.text and r.headers.get("retry-after") == "10"
    assert gw.gw.stats["waiting"] == 0
    assert (await first).status_code == 200


async def test_disconnect_mid_stream_frees_slot(make_gw, fake):
    gw = make_gw(global_concurrency=1)
    async with httpx.AsyncClient(base_url=gw.url, timeout=10) as c:
        async with c.stream("POST", "/v1/chat/completions", headers=hdr(),
                            json=body("long", stream=True, fake_chunks=100, fake_chunk_delay=0.1)) as r:
            async for _ in r.aiter_raw():
                break  # read one chunk, then hang up
    t0 = time.monotonic()
    r2 = await post(gw, body("next"), timeout=5)
    assert r2.status_code == 200 and time.monotonic() - t0 < 2   # stream would have run ~10 s
    await asyncio.sleep(0.3)
    assert gw.gw.stats["active"] == 0
    assert fake.st["cancelled"] == 1                               # upstream generation was stopped too


async def test_disconnect_while_queued_frees_place(make_gw, fake):
    gw = make_gw(global_concurrency=1)
    first = asyncio.create_task(post(gw, body("hold", 1.0)))
    await asyncio.sleep(0.1)
    with pytest.raises(httpx.ReadTimeout):
        await post(gw, body("gives-up"), timeout=0.3)
    await asyncio.sleep(0.3)
    assert gw.gw.stats["waiting"] == 0 and gw.gw.stats["disconnected_in_queue"] == 1
    assert (await first).status_code == 200
    r = await post(gw, body("after"))
    assert r.status_code == 200
    assert ("start", "gives-up") not in fake.st["log"]             # abandoned request never hit the engine


async def test_bad_or_missing_key_is_401(make_gw):
    gw = make_gw()
    assert (await post(gw, body(), key="wrong")).status_code == 401
    async with httpx.AsyncClient(base_url=gw.url) as c:
        assert (await c.post("/v1/chat/completions", json=body())).status_code == 401
        assert (await c.get("/v1/models")).status_code == 401
        assert (await c.get("/health")).status_code == 200


async def test_upstream_outage_is_502_and_frees_slot(make_gw):
    gw = make_gw(upstream=f"http://127.0.0.1:{free_port()}", global_concurrency=1)
    for _ in range(3):  # would hang on the 2nd call if the slot leaked
        r = await post(gw, body(), timeout=15)
        assert r.status_code == 502
    assert gw.gw.stats["active"] == 0


async def test_streaming_passthrough(make_gw):
    gw = make_gw()
    async with httpx.AsyncClient(base_url=gw.url, timeout=10) as c:
        r = await c.post("/v1/chat/completions", headers=hdr(), json=body(stream=True, fake_chunks=3))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert r.text.count("data: ") == 4 and r.text.rstrip().endswith("[DONE]")


async def test_long_prompts_share_one_lane(make_gw, fake):
    gw = make_gw(global_concurrency=4, per_key_concurrency=4, long_prompt_tokens=100)
    big = "x" * 2000  # ~500 tokens > 100
    longs = [asyncio.create_task(post(gw, body(f"long{i}", 0.5, content=big))) for i in range(2)]
    await asyncio.sleep(0.1)
    t0 = time.monotonic()
    short = await post(gw, body("short", 0.1), KEY_B)
    assert short.status_code == 200 and time.monotonic() - t0 < 0.4   # short jobs not blocked
    assert [r.status_code for r in await asyncio.gather(*longs)] == [200, 200]
    log = [e for e in fake.st["log"] if e[1].startswith("long")]
    assert log[0][0] == "start" and log[1][0] == "end"               # second long started after first ended


@pytest.mark.parametrize("keepalive", [0, 0.1])
async def test_streaming_long_prompt_leaves_lane_after_first_chunk(make_gw, fake, keepalive):
    # A long generation must not hold the long-prompt lane: only its prefill should.
    gw = make_gw(global_concurrency=4, per_key_concurrency=4, long_prompt_tokens=100, keepalive_s=keepalive)
    big = "x" * 2000
    async with httpx.AsyncClient(base_url=gw.url, timeout=10) as c:
        async with c.stream("POST", "/v1/chat/completions", headers=hdr(),
                            json=body("gen", 0.1, stream=True, content=big,
                                      fake_chunks=20, fake_chunk_delay=0.1)) as r:
            it = r.aiter_raw()
            while b"data: " not in await it.__anext__():  # wait for the first real chunk
                pass
            t0 = time.monotonic()
            second = await post(gw, body("long2", 0.1, content=big), KEY_B)
            assert second.status_code == 200 and time.monotonic() - t0 < 0.8  # not behind the 2 s decode
            assert gw.gw.stats["active"] == 1 and gw.gw.long_sem._value == 1     # first still holds global
            async for _ in it:
                pass
    assert gw.gw.long_sem._value == 1 and gw.gw.global_sem._value == 4


async def test_long_prompt_lane_still_serializes_prefill(make_gw, fake):
    # Before its first byte (queued or prefilling) a long streaming request keeps the lane.
    gw = make_gw(global_concurrency=4, per_key_concurrency=4, long_prompt_tokens=100, keepalive_s=0.1)
    big = "x" * 2000
    first = asyncio.create_task(stream_text(gw, "/v1/chat/completions", body("p1", 0.5, stream=True, content=big)))
    await asyncio.sleep(0.1)
    await post(gw, body("p2", 0.0, content=big), KEY_B)
    await first
    log = [e for e in fake.st["log"] if e[1] in ("p1", "p2")]
    assert log[:2] == [("start", "p1"), ("end", "p1")]  # p2's engine call began only after p1's prefill


async def test_models_and_status(make_gw):
    gw = make_gw()
    async with httpx.AsyncClient(base_url=gw.url, headers=hdr()) as c:
        assert (await c.get("/v1/models")).json()["data"][0]["id"] == "fake-model"
        s = (await c.get("/status")).json()
        assert s["global_limit"] == 4 and s["active"] == 0


async def test_x_api_key_header_is_accepted(make_gw):
    gw = make_gw()
    async with httpx.AsyncClient(base_url=gw.url, timeout=10) as c:
        ok = await c.post("/v1/chat/completions", json=body(), headers={"x-api-key": KEY_A})
        bad = await c.post("/v1/chat/completions", json=body(), headers={"x-api-key": "nope"})
    assert ok.status_code == 200 and bad.status_code == 401


async def test_unknown_model_names_are_rewritten(make_gw, fake):
    gw = make_gw(served_model="served-model")
    await post(gw, {**body(), "model": "claude-haiku-4-5"})
    await post(gw, {**body(), "model": "served-model"})
    assert [b["model"] for b in fake.st["bodies"]] == ["served-model", "served-model"]
    assert gw.gw.stats["model_rewrites"] == 1


async def test_unsupported_reasoning_effort_is_mapped(make_gw, fake):
    gw = make_gw()
    for e in ["high", "minimal", "medium", "max"]:
        await post(gw, {**body(), "reasoning_effort": e})
    await post(gw, body())
    sent = [b.get("reasoning_effort") for b in fake.st["bodies"]]
    assert sent == ["xhigh", "low", "medium", "xhigh", None]


async def test_anthropic_messages_path_is_proxied(make_gw, fake):
    gw = make_gw()
    async with httpx.AsyncClient(base_url=gw.url, timeout=10) as c:
        r = await c.post("/v1/messages?beta=true", json={"model": "m", "max_tokens": 5,
                         "messages": [{"role": "user", "content": "hi"}]}, headers={"x-api-key": KEY_A})
    assert r.status_code == 200 and r.json()["type"] == "message"


# --- keepalive (Claude Code drops a stream that is silent for 5 min) ---------------------------

async def stream_text(gw, path, b, timeout=10):
    async with httpx.AsyncClient(base_url=gw.url, timeout=timeout) as c:
        r = await c.post(path, json=b, headers=hdr())
        return r.status_code, r.text


async def test_silent_prefill_gets_keepalives_then_data(make_gw):
    gw = make_gw(keepalive_s=0.1)
    status, text = await stream_text(gw, "/v1/chat/completions", body(stream=True, delay=0.55))
    assert status == 200
    assert text.count(": keepalive\n\n") >= 3
    assert text.count("data: ") == 4 and text.rstrip().endswith("[DONE]")


async def test_anthropic_stream_gets_ping_events(make_gw):
    gw = make_gw(keepalive_s=0.1)
    status, text = await stream_text(gw, "/v1/messages", body(stream=True, delay=0.45))
    assert status == 200
    events = [e for e in text.split("\n\n") if e]
    assert events[0] == 'event: ping\ndata: {"type": "ping"}'
    assert [e.split("\n")[0] for e in events if "ping" not in e] == [
        "event: message_start", "event: content_block_delta", "event: message_stop"]


async def test_anthropic_silence_after_message_start_gets_pings(make_gw):
    # The engine sends message_start, then buffers a whole tool call: minutes of silence mid-stream.
    gw = make_gw(keepalive_s=0.1)
    status, text = await stream_text(gw, "/v1/messages", {**body(stream=True), "fake_mid_delay": 0.45})
    assert status == 200
    heads = [e.split("\n")[0] for e in text.split("\n\n") if e]
    assert heads[0] == "event: message_start" and heads[-1] == "event: message_stop"
    assert heads[1:-2] and set(heads[1:-2]) == {"event: ping"} and len(heads[1:-2]) >= 3


async def test_queued_stream_gets_keepalives_while_waiting(make_gw, fake):
    gw = make_gw(global_concurrency=1, keepalive_s=0.1)
    first = asyncio.create_task(post(gw, body("hold", 0.6)))
    await asyncio.sleep(0.1)
    async with httpx.AsyncClient(base_url=gw.url, timeout=10) as c:
        async with c.stream("POST", "/v1/chat/completions", headers=hdr(),
                            json=body("queued", stream=True)) as r:
            t0 = time.monotonic()
            it = r.aiter_raw()
            first_bytes = await it.__anext__()
            assert r.status_code == 200 and time.monotonic() - t0 < 0.4   # before the slot frees
            assert first_bytes.startswith(b": keepalive")
            rest = b"".join([b async for b in it])
    assert rest.rstrip().endswith(b"[DONE]")
    assert (await first).status_code == 200
    assert gw.gw.stats["active"] == 0


@pytest.mark.parametrize("watchdog", [False, True])
async def test_no_keepalive_inside_an_event(make_gw, watchdog):
    gw = make_gw(keepalive_s=0.05, watchdog=watchdog)
    status, text = await stream_text(gw, "/v1/chat/completions",
                                     body(stream=True, fake_chunks=2, fake_split_pause=0.3))
    assert status == 200 and text.count("data: ") == 3
    if not watchdog:  # raw relay: the half-sent event blocks pings
        assert ": keepalive" not in text
    # with the watchdog the gateway forwards whole events, so pings may fall between them
    for ev in filter(None, text.split("\n\n")):
        assert ev == ": keepalive" or (ev.startswith("data: ") and ev.count("data: ") == 1), ev


async def test_fast_errors_keep_their_status(make_gw):
    gw = make_gw(upstream=f"http://127.0.0.1:{free_port()}", global_concurrency=1, keepalive_s=5)
    for _ in range(2):  # slot must not leak
        status, _ = await stream_text(gw, "/v1/chat/completions", body(stream=True), timeout=15)
        assert status == 502
    assert gw.gw.stats["active"] == 0


async def test_queue_timeout_after_keepalives_is_an_error_event(make_gw, fake):
    gw = make_gw(global_concurrency=1, keepalive_s=0.05, queue_timeout_s=0.3)
    first = asyncio.create_task(post(gw, body("hold", 1.0)))
    await asyncio.sleep(0.1)
    status, text = await stream_text(gw, "/v1/messages", body(stream=True))
    assert status == 200
    assert "event: error" in text and "overloaded_error" in text and "queue wait timeout" in text
    assert gw.gw.stats["timeouts"] == 1
    assert (await first).status_code == 200
    await asyncio.sleep(0.1)
    assert gw.gw.stats["active"] == 0 and gw.gw.stats["waiting"] == 0


async def test_disconnect_during_keepalive_wait_frees_place(make_gw, fake):
    gw = make_gw(global_concurrency=1, keepalive_s=0.05)
    first = asyncio.create_task(post(gw, body("hold", 1.0)))
    await asyncio.sleep(0.1)
    async with httpx.AsyncClient(base_url=gw.url, timeout=10) as c:
        async with c.stream("POST", "/v1/chat/completions", headers=hdr(),
                            json=body("gives-up", stream=True)) as r:
            await r.aiter_raw().__anext__()  # got a keepalive, then hang up
    await asyncio.sleep(0.4)
    assert gw.gw.stats["waiting"] == 0
    assert (await first).status_code == 200
    assert (await post(gw, body("after"))).status_code == 200
    assert ("start", "gives-up") not in fake.st["log"]
    assert gw.gw.stats["active"] == 0


async def test_keepalive_off_restores_plain_passthrough(make_gw):
    gw = make_gw(keepalive_s=0)
    status, text = await stream_text(gw, "/v1/chat/completions", body(stream=True, delay=0.3))
    assert status == 200 and "keepalive" not in text


# --- huge lane (one ~200k prompt fills the M1's GPU memory) ---------------------------------------

@pytest.mark.parametrize("keepalive", [0, 0.1])
async def test_huge_prompts_run_one_at_a_time_through_decode(make_gw, fake, keepalive):
    gw = make_gw(global_concurrency=4, per_key_concurrency=4, long_prompt_tokens=100,
                 huge_prompt_tokens=1000, keepalive_s=keepalive)
    huge = "x" * 8000
    first = asyncio.create_task(stream_text(gw, "/v1/chat/completions",
                                            body("h1", 0.1, stream=True, content=huge, fake_chunks=5, fake_chunk_delay=0.1)))
    await asyncio.sleep(0.3)  # h1 is decoding: it has left the long lane but still holds the huge one
    assert gw.gw.huge_sem.locked() and not gw.gw.long_sem.locked()
    t0 = time.monotonic()
    r_long = await post(gw, body("long", 0.0, content="x" * 2000), KEY_B)   # long, not huge: not blocked
    assert r_long.status_code == 200 and time.monotonic() - t0 < 0.3
    second = await post(gw, body("h2", 0.0, content=huge), KEY_B)
    assert second.status_code == 200
    await first
    log = [e for e in fake.st["log"] if e[1] in ("h1", "h2")]
    assert log == [("start", "h1"), ("end", "h1"), ("start", "h2"), ("end", "h2")]
    assert not gw.gw.huge_sem.locked()


async def test_huge_lane_off(make_gw, fake):
    gw = make_gw(global_concurrency=4, per_key_concurrency=4, huge_prompt_tokens=0)
    rs = await asyncio.gather(*(post(gw, body(f"h{i}", 0.3, content="x" * 8000)) for i in range(2)))
    assert [r.status_code for r in rs] == [200, 200] and fake.st["max_in_flight"] == 2


def test_estimate_counts_anthropic_system_prompt():
    from gateway import estimate_prompt_tokens
    b = {"system": [{"type": "text", "text": "s" * 4000}], "messages": [{"role": "user", "content": "u" * 400}]}
    assert estimate_prompt_tokens(b) == 1101  # + "user" role


def test_estimate_counts_tool_blocks():
    from gateway import estimate_prompt_tokens
    b = {"messages": [
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "t" * 400, "signature": "S" * 9000},
            {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"p": "x" * 390}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1",
             "content": [{"type": "text", "text": "r" * 4000}]}]}]}
    # thinking 400 + "Read" 4 + json input 400 + result 4000 + role strings
    assert 1195 <= estimate_prompt_tokens(b) <= 1210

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

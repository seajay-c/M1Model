"""Watchdog tests: loop detection, SSE parsing, engine-log tailing, and stall/loop handling end to end."""
import asyncio
import json
import os
import threading
import time

import httpx
import pytest

from stallwatch import EngineLogTail, LoopDetector, SSEContent
from test_gateway import body, fake, hdr, make_gw, stream_text  # noqa: F401 (fixtures)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def feed_all(text, step=37, **kw):
    d = LoopDetector(**kw)
    hit = None
    for i in range(0, len(text), step):
        hit = d.feed(text[i:i + step]) or hit
    return hit or d.check()


# --- LoopDetector -------------------------------------------------------------------------------

PARA = ("Let me re-read the configuration file to make sure the timeout values are correct, "
        "then I will compare them against the gateway defaults and the engine settings before "
        "making any change, because a mismatch here is what caused the retries last time. ")


def test_loop_repeated_paragraph():
    hit = feed_all("Intro text that is unique. " + PARA * 5)
    assert hit and hit["period"] == len(PARA) and hit["repeats"] >= 3


def test_loop_repeated_short_line():
    hit = feed_all("Start.\n" + "I need to check the file again.\n" * 100)
    assert hit and hit["period"] == len("I need to check the file again.\n")


def test_loop_repeated_tool_json():
    hit = feed_all('{"file_path": "/tmp/a.py", "content": "' + '    print(\\"same line\\")\\n' * 120)
    assert hit


@pytest.mark.parametrize("text", [
    "".join(f"Sentence number {i} talks about item {i * 7 % 13} and why it matters. " for i in range(300)),
    "\n".join(f"    assert square({i}) == {i * i}" for i in range(300)),
    "| name | value |\n|---|---|\n" + "".join(f"| key_{i} | {i * 3.5} |\n" for i in range(150)),
    "Some text." + " " * 5000 + "end",
    "Unique start. " + "".join(f"w{i} " for i in range(250)) * 2,  # a ~1k block twice: too few repeats
    # 12 copies of a 59-char line (708 chars): its multiples (a 236-char block x3) mustn't count
    "Start.\n" + "The gateway keeps the stream alive while the engine works.\n" * 12,
])
def test_no_loop_on_normal_output(text):
    assert feed_all(text) is None


# --- SSEContent ---------------------------------------------------------------------------------

def test_sse_split_keeps_partial_events_and_handles_crlf():
    s = SSEContent("messages")
    assert s.split(b"event: a\ndata: {}\n\nevent: b\nda") == [b"event: a\ndata: {}\n\n"]
    assert s.split(b"ta: {}\r\n\r\n") == [b"event: b\ndata: {}\r\n\r\n"]
    assert s.flush() == b""


def test_sse_anthropic_text_and_blocks():
    s = SSEContent("messages")
    ev = lambda d: f"event: x\ndata: {json.dumps(d)}\n\n".encode()
    s.text(ev({"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use"}}))
    assert s.open_block == (2, "tool_use") and not s.closable()
    assert s.text(ev({"type": "content_block_delta", "index": 2,
                      "delta": {"type": "input_json_delta", "partial_json": "{\"a"}})) == "{\"a"
    s.text(ev({"type": "content_block_stop", "index": 2}))
    assert s.closable() and s.max_index == 2
    assert s.text(b"event: ping\ndata: {\"type\": \"ping\"}\n\n") == ""


def test_sse_openai_text_reasoning_and_tools():
    s = SSEContent("chat/completions")
    ev = lambda d: f"data: {json.dumps(d)}\n\n".encode()
    assert s.text(ev({"id": "c1", "choices": [{"delta": {"reasoning_content": "hm", "content": "ok"}}]})) == "hmok"
    assert s.closable()
    assert s.text(ev({"choices": [{"delta": {"tool_calls": [{"function": {"arguments": "{}"}}]}}]})) == "{}"
    assert not s.closable()
    assert s.text(b"data: [DONE]\n\n") == "" and s.text(b": keepalive\n\n") == ""


# --- EngineLogTail ------------------------------------------------------------------------------

def L(msg):
    return f"2026-11-19 10:56:30,084 - INFO - {msg}\n"


def test_tail_skips_history_then_follows(tmp_path):
    p = tmp_path / "engine.log"
    p.write_text(L("Prefill progress: request=old tokens=1/2 (50.0%)"))
    clock = [100.0]
    t = EngineLogTail(str(p), clock=lambda: clock[0])
    t.poll()
    assert t.available and t.last_progress == 0 and not t.requests
    with p.open("a") as f:
        f.write(L("Generation queued: request=r1 prompt_tokens=5000 max_tokens=32000 images=0"))
        f.write(L("Prefill started: request=r1 backend=continuous_batching prompt_tokens=5000"))
        f.write(L("Prefill progress: request=r1 tokens=2048/5000 (41.0%)"))
        f.write("2026-11-19 10:56:31,000 - INFO - Prefill progress: request=r1 tok")  # partial line
    clock[0] = 105.0
    t.poll()
    assert t.last_progress == 105.0
    assert t.requests["r1"]["phase"] == "prefill" and t.requests["r1"]["done"] == 2048
    clock[0] = 110.0
    with p.open("a") as f:
        f.write("ens=4096/5000 (82.0%)\n")
    t.poll()
    assert t.requests["r1"]["done"] == 4096 and t.progress_age(115.0) == 5.0
    with p.open("a") as f:
        f.write(L("Prefill completed: request=r1 prompt_tokens=5000 cached_tokens=100 elapsed=1s"))
        f.write(L("Decode progress: request=r1 generated_tokens=10 elapsed=1s rate=10 tok/s"))
    t.poll()
    assert t.requests["r1"]["phase"] == "decode" and t.requests["r1"]["generated"] == 10
    with p.open("a") as f:
        f.write(L("Decode completed: request=r1 generated_tokens=20 elapsed=2s"))
    t.poll()
    assert "r1" not in t.requests
    assert t.match(104.0, 5000, set()) == "r1" and t.match(104.0, 50, set()) is None


def test_tail_drops_requests_that_stop_updating(tmp_path):
    # e.g. a Metal OOM: "Request failed" carries no id, so the prefill entry would stay forever.
    t = EngineLogTail(str(tmp_path / "engine.log"))
    t.feed(L("Prefill progress: request=oom tokens=227328/232974 (97.6%)"), 0.0)
    t.feed(L("Request failed: endpoint=/v1/messages stream=True error=[METAL] Insufficient Memory"), 1.0)
    assert "oom" in t.requests
    t.feed(L("Prefill progress: request=next tokens=2048/9000 (22.8%)"), 700.0)
    assert set(t.requests) == {"next"}


def test_tail_rotation_truncation_and_missing(tmp_path):
    p = tmp_path / "engine.log"
    p.write_text("x" * 1000 + "\n")
    t = EngineLogTail(str(p))
    t.poll()
    os.rename(p, tmp_path / "engine.log.1")       # rotated: new file read from the start
    p.write_text(L("Prefill progress: request=r2 tokens=1/9 (11.1%)"))
    t.poll()
    assert "r2" in t.requests
    p.write_text("")                               # truncated
    t.poll()
    with p.open("a") as f:
        f.write(L("Prefill progress: request=r3 tokens=1/9 (11.1%)"))
    t.poll()
    assert "r3" in t.requests
    p.unlink()
    t.poll()
    assert not t.available and t.progress_age() is None


# --- end to end through the gateway -------------------------------------------------------------

@pytest.fixture
def engine_log(tmp_path):
    p = tmp_path / "engine.log"
    p.write_text("")
    return p


class ProgressWriter:
    """Appends engine progress lines while running (an engine busy with some prefill)."""

    def __init__(self, path, every=0.05):
        self.path, self.every, self.stop = path, every, threading.Event()
        self.th = threading.Thread(target=self.run, daemon=True)

    def run(self):
        i = 0
        while not self.stop.is_set():
            i += 1
            with open(self.path, "a") as f:
                f.write(L(f"Prefill progress: request=busy tokens={i}/100000 (0.0%)"))
            time.sleep(self.every)

    def __enter__(self):
        self.th.start()
        return self

    def __exit__(self, *a):
        self.stop.set()
        self.th.join(2)


def events(text):
    out = []
    for ev in filter(None, text.split("\n\n")):
        lines = dict(l.split(": ", 1) for l in ev.split("\n") if ": " in l)
        out.append((lines.get("event"), json.loads(lines["data"]) if "data" in lines else None))
    return out


async def test_stall_without_engine_progress_is_cancelled(make_gw, fake, engine_log):
    gw = make_gw(keepalive_s=0.05, stall_s=0.4, engine_log=str(engine_log))
    status, text = await stream_text(gw, "/v1/messages", body("hang", stream=True, fake_hang=1))
    assert status == 200
    evs = events(text)
    assert evs[0][0] in ("ping", "message_start")
    assert evs[-1][0] == "error" and evs[-1][1]["error"]["type"] == "overloaded_error"
    assert "stalled" in evs[-1][1]["error"]["message"]
    assert gw.gw.stats["stalls"] == 1
    await asyncio.sleep(0.2)
    assert fake.st["cancelled"] >= 1 and gw.gw.stats["active"] == 0
    assert gw.gw.tracker.live == {}


async def test_no_stall_while_engine_makes_progress(make_gw, fake, engine_log):
    gw = make_gw(keepalive_s=0.05, stall_s=0.3, engine_log=str(engine_log))
    with ProgressWriter(engine_log):
        status, text = await stream_text(gw, "/v1/messages", body(stream=True, delay=1.0))
    assert status == 200 and "event: error" not in text and "message_stop" in text
    assert gw.gw.stats["stalls"] == 0


async def test_queued_behind_progressing_prefill_is_not_a_stall(make_gw, fake, engine_log):
    gw = make_gw(global_concurrency=1, keepalive_s=0.05, stall_s=0.3, engine_log=str(engine_log))
    with ProgressWriter(engine_log):
        hold = asyncio.create_task(stream_text(gw, "/v1/chat/completions", body("hold", 1.0)))
        await asyncio.sleep(0.1)
        status, text = await stream_text(gw, "/v1/chat/completions", body("queued", stream=True))
    assert status == 200 and text.rstrip().endswith("[DONE]") and "error" not in text
    assert (await hold)[0] == 200 and gw.gw.stats["stalls"] == 0


async def test_queued_with_no_progress_anywhere_trips(make_gw, fake, engine_log):
    gw = make_gw(global_concurrency=1, keepalive_s=0.05, stall_s=0.3, engine_log=str(engine_log))
    hold = asyncio.create_task(stream_text(gw, "/v1/chat/completions", body("hold", 1.0)))
    await asyncio.sleep(0.1)
    status, text = await stream_text(gw, "/v1/chat/completions", body("queued", stream=True))
    assert status == 200 and "stalled" in text and text.rstrip().endswith("[DONE]")
    assert (await hold)[0] == 200
    await asyncio.sleep(0.1)
    assert gw.gw.stats["waiting"] == 0 and ("start", "queued") not in fake.st["log"]


async def test_loop_in_text_ends_message_cleanly(make_gw, fake):
    gw = make_gw(keepalive_s=0.5)
    status, text = await stream_text(gw, "/v1/messages",
                                     body("loop", stream=True, fake_loop="I will check the file again. "))
    assert status == 200
    evs = events(text)
    names = [e for e, _ in evs if e != "ping"]
    assert names[0] == "message_start" and names.count("message_stop") == 1
    tail = evs[-6:]
    assert [e for e, _ in tail] == ["content_block_stop", "content_block_start", "content_block_delta",
                                    "content_block_stop", "message_delta", "message_stop"]
    assert tail[0][1]["index"] == 0 and tail[1][1]["index"] == 1
    assert "repeating" in tail[2][1]["delta"]["text"]
    assert tail[4][1]["delta"]["stop_reason"] == "max_tokens"
    assert gw.gw.stats["loops"] == 1
    for _ in range(50):  # the fake notices the closed connection on its next write
        if fake.st["cancelled"]:
            break
        await asyncio.sleep(0.1)
    assert fake.st["cancelled"] == 1, fake.st


async def test_loop_openai_ends_with_length(make_gw, fake):
    gw = make_gw(keepalive_s=0.5)
    status, text = await stream_text(gw, "/v1/chat/completions",
                                     body("loop", stream=True, fake_loop="again and again. ", fake_chunk_delay=0.001))
    assert status == 200 and text.rstrip().endswith("[DONE]")
    last = json.loads(text.rstrip().split("\n\n")[-2][len("data: "):])
    assert last["choices"][0]["finish_reason"] == "length" and last["id"] == "chatcmpl-1"
    assert gw.gw.stats["loops"] == 1


async def test_loop_inside_tool_call_is_an_error(make_gw, fake):
    gw = make_gw(keepalive_s=0.5)
    status, text = await stream_text(gw, "/v1/messages",
                                     body("tl", stream=True, fake_tool_loop='    x = 1\\n'))
    evs = events(text)
    assert status == 200 and evs[-1][0] == "error" and "message_stop" not in text
    assert not any(e == "content_block_start" and d["index"] == 1 for e, d in evs)


async def test_repeated_lines_in_tool_input_need_more_evidence(make_gw, fake):
    # 60 identical fixture lines inside a Write call (~2.2k chars) would trip the text detector,
    # but not the stricter tool-input one.
    gw = make_gw(keepalive_s=0.5)
    status, text = await stream_text(gw, "/v1/messages",
                                     body(stream=True, fake_tool_loop='0, 0, 0, 0, 0, 0, 0, 0,\\n',
                                          fake_text=['0, 0, 0, 0, 0, 0, 0, 0,\\n'] * 60))
    assert status == 200 and '"end_turn"' in text and gw.gw.stats["loops"] == 0


async def test_loop_action_log_only_counts(make_gw, fake):
    gw = make_gw(keepalive_s=0.5, loop_action="log")
    texts = ["Same sentence over and over. "] * 200
    status, text = await stream_text(gw, "/v1/messages", body(stream=True, fake_text=texts))
    assert status == 200 and '"end_turn"' in text and "repeating" not in text
    assert text.count("event: content_block_delta") == 200 and gw.gw.stats["loops"] == 1


async def test_watchdog_off_passes_loops_through(make_gw, fake):
    gw = make_gw(keepalive_s=0.5, watchdog=False)
    texts = ["Same sentence over and over. "] * 200
    status, text = await stream_text(gw, "/v1/messages", body(stream=True, fake_text=texts))
    assert status == 200 and text.count("event: content_block_delta") == 200 and gw.gw.stats["loops"] == 0


async def test_status_shows_in_flight_request(make_gw, fake, engine_log):
    gw = make_gw(keepalive_s=0.05, stall_s=60, engine_log=str(engine_log))
    task = asyncio.create_task(stream_text(gw, "/v1/messages", body("hang", stream=True, fake_hang=1)))
    await asyncio.sleep(0.4)
    async with httpx.AsyncClient(base_url=gw.url) as c:
        st = (await c.get("/status", headers=hdr())).json()
    wd = st["watchdog"]
    assert wd["engine_log_available"] and len(wd["requests"]) == 1
    r = wd["requests"][0]
    assert r["phase"] == "streaming" and r["user"] == "alice" and r["bytes"] > 0
    task.cancel()
    try:
        await task
    except BaseException:
        pass

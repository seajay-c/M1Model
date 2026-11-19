"""Fake OpenAI-compatible engine for gateway tests.

Request body extras control behaviour:
  fake_delay        seconds to wait before answering (non-streaming) or before the first chunk
  fake_chunks       number of SSE chunks to stream (default 3)
  fake_chunk_delay  seconds between chunks
  fake_agent        scripted tool-calling behaviour for agent-mode tests (see _agent_reply)
  fake_url          URL the scripted model passes to fetch_url / view_image
  fake_hang         streaming: send the first event, then go silent until cancelled
  fake_loop         streaming: send this text as a delta over and over (up to 5000 times)
  fake_tool_loop    streaming: same, but inside a tool call's arguments / input_json_delta
  fake_text         streaming: list of text deltas to send
It records how many requests were in flight at once, and every agent-mode body.
Also serves a fake SearXNG (/search) and a test page (/page).
"""
import asyncio
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse


def create_fake() -> FastAPI:
    app = FastAPI()
    st = {"in_flight": 0, "max_in_flight": 0, "completed": 0, "cancelled": 0, "log": [],
          "bodies": [], "searches": []}
    app.state.st = st

    def enter(tag):
        st["in_flight"] += 1
        st["max_in_flight"] = max(st["max_in_flight"], st["in_flight"])
        st["log"].append(("start", tag))

    def leave(tag, ok=True):
        st["in_flight"] -= 1
        st["completed" if ok else "cancelled"] += 1
        st["log"].append(("end" if ok else "cancel", tag))

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        b = await request.json()
        st["bodies"].append(b)
        tag = b.get("tag", "")
        if not b.get("stream"):
            reply = _agent_reply(b)
            if reply is not None:
                return JSONResponse({"id": "x", "object": "chat.completion", "model": "fake-model",
                                     "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                                     "choices": [{"index": 0, **reply}]})
        delay = float(b.get("fake_delay", 0))
        if not b.get("stream"):
            enter(tag)
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                leave(tag, ok=False); raise
            leave(tag)
            return JSONResponse({"id": "x", "object": "chat.completion", "tag": tag,
                                 "choices": [{"index": 0, "finish_reason": "stop",
                                              "message": {"role": "assistant", "content": "ok"}}]})

        n = int(b.get("fake_chunks", 3)); cd = float(b.get("fake_chunk_delay", 0))

        async def gen():
            enter(tag); ok = False
            try:
                await asyncio.sleep(delay)
                if _special(b):
                    async for ev in _oai_special(b, cd, request):
                        yield ev
                    ok = True
                    return
                for i in range(n):
                    d = {"choices": [{"index": 0, "delta": {"content": f"t{i} "}}]}
                    ev = f"data: {json.dumps(d)}\n\n".encode()
                    if b.get("fake_split_pause"):  # half an event, a pause, then the rest
                        yield ev[:10]
                        await asyncio.sleep(float(b["fake_split_pause"]))
                        ev = ev[10:]
                    yield ev
                    await asyncio.sleep(cd)
                yield b"data: [DONE]\n\n"
                ok = True
            finally:
                leave(tag, ok)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/v1/messages")
    async def messages(request: Request):
        b = await request.json()
        st["bodies"].append(b)
        if b.get("stream"):
            delay = float(b.get("fake_delay", 0))
            tag = b.get("tag", "")

            async def agen():
                await asyncio.sleep(delay)  # silent "prefill"
                if _special(b):
                    enter(tag); ok = False
                    try:
                        async for ev in _anth_special(b, float(b.get("fake_chunk_delay", 0.001)), request):
                            yield ev
                        ok = True
                    finally:
                        leave(tag, ok)
                    return
                for name in ("message_start", "content_block_delta", "message_stop"):
                    yield f"event: {name}\ndata: {json.dumps({'type': name})}\n\n".encode()
                    if name == "message_start":  # silent tool-call generation (the engine buffers it)
                        await asyncio.sleep(float(b.get("fake_mid_delay", 0)))
            return StreamingResponse(agen(), media_type="text/event-stream")
        return JSONResponse({"type": "message", "role": "assistant", "model": b.get("model"),
                             "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                             "usage": {"input_tokens": 1, "output_tokens": 1}})

    @app.get("/search")
    async def search(q: str, format: str = "html"):
        st["searches"].append(q)
        if q == "slow":
            await asyncio.sleep(1.0)
        return {"results": [{"title": "Example Result", "url": "https://example.com/a",
                             "content": "the answer is 42"}]}

    @app.get("/page")
    async def page():
        from fastapi.responses import HTMLResponse
        return HTMLResponse("<html><head><title>T</title><script>evil()</script></head>"
                            "<body><p>Hello page</p></body></html>")

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "fake-model", "object": "model"}]}

    return app


def _special(b):
    return any(b.get(k) for k in ("fake_hang", "fake_loop", "fake_tool_loop", "fake_text"))


def _sse(name, d):
    return f"event: {name}\ndata: {json.dumps(d)}\n\n".encode()


async def _anth_special(b, cd, request):
    yield _sse("message_start", {"type": "message_start", "message": {"id": "msg_1", "type": "message",
                                  "role": "assistant", "content": [], "usage": {"input_tokens": 1}}})
    if b.get("fake_hang"):
        await asyncio.sleep(3600)
    tool = bool(b.get("fake_tool_loop"))
    block = {"type": "tool_use", "id": "toolu_1", "name": "Write", "input": {}} if tool else {"type": "text", "text": ""}
    yield _sse("content_block_start", {"type": "content_block_start", "index": 0, "content_block": block})
    texts = b.get("fake_text") or [b.get("fake_tool_loop") or b.get("fake_loop")] * 5000
    for t in texts:
        delta = {"type": "input_json_delta", "partial_json": t} if tool else {"type": "text_delta", "text": t}
        yield _sse("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta})
        await asyncio.sleep(cd)
        if await request.is_disconnected():
            raise asyncio.CancelledError
    yield _sse("content_block_stop", {"type": "content_block_stop", "index": 0})
    yield _sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                 "usage": {"output_tokens": len(texts)}})
    yield _sse("message_stop", {"type": "message_stop"})


async def _oai_special(b, cd, request):
    def chunk(delta, finish=None):
        d = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "fake-model",
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return f"data: {json.dumps(d)}\n\n".encode()
    yield chunk({"role": "assistant", "content": ""})
    if b.get("fake_hang"):
        await asyncio.sleep(3600)
    tool = b.get("fake_tool_loop")
    texts = b.get("fake_text") or [tool or b.get("fake_loop")] * 5000
    for i, t in enumerate(texts):
        if tool:
            tc = {"index": 0, "function": {"arguments": t}}
            if i == 0:
                tc.update(id="call_1", type="function", function={"name": "write", "arguments": t})
            yield chunk({"tool_calls": [tc]})
        else:
            yield chunk({"content": t})
        await asyncio.sleep(cd)
        if await request.is_disconnected():
            raise asyncio.CancelledError
    yield chunk({}, "tool_calls" if tool else "stop")
    yield b"data: [DONE]\n\n"


def _call(name, args):
    return {"id": f"call_{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def _agent_reply(b):
    """Scripted model for agent tests. Returns a choice dict, or None for normal behaviour."""
    msgs = b.get("messages") or []
    first = msgs[-1].get("content") if msgs else None
    if isinstance(first, list) and any(p.get("type") == "image_url" for p in first):
        return {"finish_reason": "stop", "message": {"role": "assistant", "content": "saw a blue circle"}}
    mode = b.get("fake_agent")
    if not mode:
        return None
    tool_msgs = [m for m in msgs if m.get("role") == "tool"]
    def calls(*c):
        return {"finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": None, "tool_calls": list(c)}}
    def final():
        return {"finish_reason": "stop",
                "message": {"role": "assistant", "content": "ANSWER: " + (tool_msgs[-1]["content"] if tool_msgs else "")}}
    if mode == "always":
        return calls(_call("web_search", {"query": "again"}))
    if mode == "client":
        return calls(_call("my_tool", {"x": 1}))
    if mode == "mixed":
        return calls(_call("web_search", {"query": "q"}), _call("my_tool", {"x": 1}))
    if tool_msgs:
        return final()
    if mode == "search":
        return calls(_call("web_search", {"query": "q"}))
    if mode == "slow":
        return calls(_call("web_search", {"query": "slow"}))
    if mode == "fetch":
        return calls(_call("fetch_url", {"url": b["fake_url"]}))
    if mode == "image":
        return calls(_call("view_image", {"url": b["fake_url"], "question": "what is it?"}))
    if mode == "badargs":
        return calls({"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": "{not json"}})
    return None

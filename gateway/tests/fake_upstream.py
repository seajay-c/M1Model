"""Fake OpenAI-compatible engine for gateway tests.

Request body extras control behaviour:
  fake_delay        seconds to wait before answering (non-streaming) or before the first chunk
  fake_chunks       number of SSE chunks to stream (default 3)
  fake_chunk_delay  seconds between chunks
It records how many requests were in flight at once.
"""
import asyncio
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse


def create_fake() -> FastAPI:
    app = FastAPI()
    st = {"in_flight": 0, "max_in_flight": 0, "completed": 0, "cancelled": 0, "log": []}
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
        tag = b.get("tag", "")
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
                for i in range(n):
                    d = {"choices": [{"index": 0, "delta": {"content": f"t{i} "}}]}
                    yield f"data: {json.dumps(d)}\n\n".encode()
                    await asyncio.sleep(cd)
                yield b"data: [DONE]\n\n"
                ok = True
            finally:
                leave(tag, ok)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "fake-model", "object": "model"}]}

    return app

"""
Progress watchdog for streaming requests.

The gateway's keepalive pings keep every client's idle timers happy, so wall-clock timeouts can no
longer tell a slow request from a dead one. This module supplies the real signal:

  EngineLogTail   follows the engine log (mlx-vlm writes "Prefill progress", "Decode progress", ...
                  every few seconds while it works) and records when the engine last made progress.
  LoopDetector    watches the decoded text of one response and trips when its tail is the same
                  block repeated over and over.
  SSEContent      pulls the decoded text out of Anthropic / OpenAI SSE events and tracks which
                  content block is open (needed to end a looping message cleanly).
  RequestTracker  one record per in-flight streaming request, shown on /status.

gateway.py decides what to do when something trips (see stream_with_keepalive).
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field
from itertools import count


# --- engine log ----------------------------------------------------------------------------------

_LINE = re.compile(r" - \w+ - (Generation queued|Prefill started|Prefill progress|Prefill completed|"
                   r"Decode started|Decode progress|Decode completed|Generation cancelled|"
                   r"Request completed|Request failed): (.*)$")
_KV = re.compile(r"(\w+)=([^\s]+)")
_PROGRESS = re.compile(r"tokens=(\d+)/(\d+)")


class EngineLogTail:
    """Follows the engine log and keeps per-engine-request state plus a global progress time.

    Times are when *we* read the line (clock()), not the log's own timestamps, so a stuck writer and
    a stuck reader look the same: no progress. The file is followed across rotation (new inode:
    read the new file from the start) and truncation (size < position: start over).
    """

    def __init__(self, path: str, clock=time.time):
        self.path = path
        self.clock = clock
        self.available = False
        self.last_progress = 0.0           # clock() of the last line that shows the engine working
        self.requests: dict[str, dict] = {}
        self.stale_s = 600
        self.queued: deque = deque(maxlen=64)  # (clock, engine_id, prompt_tokens) for id matching
        self._f = None
        self._ino = None
        self._pos = 0
        self._partial = b""
        self._opened_once = False

    def close(self):
        if self._f is not None:
            try:
                self._f.close()
            except OSError:
                pass
        self._f = None

    def poll(self):
        """Read whatever was appended since the last call."""
        try:
            st = os.stat(self.path)
        except OSError:
            self.close()
            self.available = False
            return
        if self._f is None or st.st_ino != self._ino or st.st_size < self._pos:
            self.close()
            try:
                self._f = open(self.path, "rb")
            except OSError:
                self.available = False
                return
            self._ino = st.st_ino
            # First open: skip history (it's not progress). After rotation/truncation: read it all.
            self._pos = st.st_size if not self._opened_once else 0
            self._opened_once = True
            self._partial = b""
            self._f.seek(self._pos)
        self.available = True
        data = self._f.read()
        if not data:
            return
        self._pos += len(data)
        data = self._partial + data
        lines = data.split(b"\n")
        self._partial = lines.pop()
        now = self.clock()
        for raw in lines:
            self.feed(raw.decode("utf-8", "replace"), now)

    def feed(self, line: str, now: float):
        m = _LINE.search(line)
        if not m:
            return
        kind, rest = m.groups()
        self.last_progress = now
        kv = dict(_KV.findall(rest))
        rid = kv.get("request")
        if kind == "Generation queued" and rid:
            self.queued.append((now, rid, int(kv.get("prompt_tokens", 0) or 0)))
        if not rid:
            return  # Request completed / failed carry no id: still progress
        r = self.requests.setdefault(rid, {"phase": "queued", "prompt_tokens": 0, "done": 0,
                                           "cached": 0, "generated": 0, "t": now})
        r["t"] = now
        if "prompt_tokens" in kv:
            r["prompt_tokens"] = int(kv["prompt_tokens"])
        if kind == "Prefill started":
            r["phase"] = "prefill"
        elif kind == "Prefill progress":
            p = _PROGRESS.search(rest)
            if p:
                r["phase"], r["done"], r["prompt_tokens"] = "prefill", int(p.group(1)), int(p.group(2))
        elif kind == "Prefill completed":
            r["phase"], r["done"] = "decode", r["prompt_tokens"]
            r["cached"] = int(kv.get("cached_tokens", 0) or 0)
        elif kind in ("Decode started", "Decode progress"):
            r["phase"] = "decode"
            if "generated_tokens" in kv:
                r["generated"] = int(kv["generated_tokens"])
        elif kind in ("Decode completed", "Generation cancelled"):
            self.requests.pop(rid, None)
        # A failed request ("Request failed", e.g. a Metal OOM) logs no id, and an engine restart
        # logs nothing, so entries that stop updating are dropped. Even at ~35 tok/s a long prefill
        # logs progress every ~60 s, and decode every few seconds.
        for k in [k for k, v in self.requests.items() if now - v["t"] > self.stale_s]:
            del self.requests[k]

    def progress_age(self, now: float | None = None) -> float | None:
        """Seconds since the engine last showed progress; None if the log isn't readable."""
        if not self.available:
            return None
        now = self.clock() if now is None else now
        return now - self.last_progress if self.last_progress else None

    def match(self, t_sent: float, est_tokens: int, taken: set[str]) -> str | None:
        """Best-effort engine id for a request we sent upstream at t_sent (display only)."""
        best = None
        for t, rid, ptok in self.queued:
            if rid in taken or not (t_sent - 0.5 <= t <= t_sent + 3):
                continue
            if est_tokens and ptok and not (0.5 * est_tokens <= ptok <= 2.0 * est_tokens):
                continue
            if best is None or abs(t - t_sent) < best[0]:
                best = (abs(t - t_sent), rid)
        return best[1] if best else None


# --- loop detection ------------------------------------------------------------------------------

class LoopDetector:
    """Trips when the tail of the generated text is one block repeated many times.

    Exact repeats only: a loop that varies a counter each time is not caught (the wall-clock
    backstops still apply). Thresholds: the repeated span is >= min_chars with >= min_repeats copies,
    or the block is >= long_period chars and repeats >= long_repeats times.
    """

    def __init__(self, min_chars: int = 2000, min_repeats: int = 4, long_period: int = 200,
                 long_repeats: int = 3, window: int = 8000, check_every: int = 256, anchor: int = 64):
        self.min_chars, self.min_repeats = min_chars, min_repeats
        self.long_period, self.long_repeats = long_period, long_repeats
        self.window, self.check_every, self.anchor = window, check_every, anchor
        self.buf = ""
        self.since_check = 0
        self.total = 0

    def feed(self, text: str) -> dict | None:
        if not text:
            return None
        self.buf = (self.buf + text)[-self.window:]
        self.total += len(text)
        self.since_check += len(text)
        if self.since_check < self.check_every:
            return None
        self.since_check = 0
        return self.check()

    def check(self) -> dict | None:
        buf, n, a = self.buf, len(self.buf), self.anchor
        if n < 2 * a:
            return None
        needle = buf[n - a:]
        end = n - 1  # occurrences must start before the anchor itself
        # Candidates come smallest period first. Once the tail repeats with some period, longer
        # candidates are just multiples of it (12 copies of a 59-char line also look like 3 copies
        # of a 236-char block), so only that smallest period is judged.
        for _ in range(32):
            p = buf.rfind(needle, 0, end)
            if p < 0:
                break
            end = p + a - 1
            d = (n - a) - p
            if d <= 0 or d > n // 2:
                continue
            block = buf[n - d:]
            if not block.strip():
                continue
            r = 1
            while n - (r + 1) * d >= 0 and buf[n - (r + 1) * d:n - r * d] == block:
                r += 1
            if r < 2:
                continue
            span = r * d
            if (r >= self.min_repeats and span >= self.min_chars) or \
                    (d >= self.long_period and r >= self.long_repeats):
                return {"period": d, "repeats": r, "span": span, "sample": block[:200]}
            return None  # the smallest period didn't qualify; its multiples mustn't either
        return None


# --- SSE content ---------------------------------------------------------------------------------

class SSEContent:
    """Splits a raw SSE byte stream into complete events and extracts their generated text.

    Also remembers the open content block (Anthropic) / whether a tool call is being streamed
    (OpenAI), the highest block index seen and the last chunk's id/model, so a stopped message can
    be closed with valid events.
    """

    def __init__(self, path: str):
        self.anthropic = path.startswith("messages")
        self.buf = b""
        self.open_block: tuple[int, str] | None = None   # (index, type)
        self.max_index = -1
        self.in_tool = False                               # OpenAI tool_calls streaming
        self.last_meta: dict = {}
        self.output_tokens = 0

    def split(self, chunk: bytes) -> list[bytes]:
        """Complete events (each ending in a blank line) from chunk; keeps any partial event."""
        self.buf += chunk
        out = []
        while True:
            i, j = self.buf.find(b"\n\n"), self.buf.find(b"\r\n\r\n")
            cut = [(i, 2)] if i >= 0 else []
            if j >= 0:
                cut.append((j, 4))
            if not cut:
                return out
            pos, ln = min(cut)
            out.append(self.buf[:pos + ln])
            self.buf = self.buf[pos + ln:]

    def flush(self) -> bytes:
        rest, self.buf = self.buf, b""
        return rest

    def text(self, event: bytes) -> str:
        """Generated text carried by one complete event ('' for framing, pings, usage...)."""
        data = []
        for line in event.decode("utf-8", "replace").splitlines():
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
        if not data:
            return ""
        raw = "\n".join(data)
        if raw.strip() == "[DONE]":
            return ""
        try:
            d = json.loads(raw)
        except ValueError:
            return ""
        if not isinstance(d, dict):
            return ""
        return self._anthropic(d) if self.anthropic else self._openai(d)

    def _anthropic(self, d: dict) -> str:
        t = d.get("type")
        if t == "content_block_start":
            idx = int(d.get("index", 0))
            self.max_index = max(self.max_index, idx)
            self.open_block = (idx, (d.get("content_block") or {}).get("type", "text"))
        elif t == "content_block_stop":
            self.open_block = None
        elif t == "content_block_delta":
            delta = d.get("delta") or {}
            return delta.get("text") or delta.get("thinking") or delta.get("partial_json") or ""
        elif t == "message_delta":
            self.output_tokens = int((d.get("usage") or {}).get("output_tokens", 0) or 0)
        return ""

    def _openai(self, d: dict) -> str:
        self.last_meta = {k: d[k] for k in ("id", "model", "created") if k in d}
        out = []
        for ch in d.get("choices") or []:
            delta = ch.get("delta") or {}
            for k in ("reasoning_content", "reasoning", "content"):
                if isinstance(delta.get(k), str):
                    out.append(delta[k])
            if isinstance(ch.get("text"), str):          # /v1/completions
                out.append(ch["text"])
            for tc in delta.get("tool_calls") or []:
                self.in_tool = True
                args = (tc.get("function") or {}).get("arguments")
                if isinstance(args, str):
                    out.append(args)
        return "".join(out)

    def closable(self) -> bool:
        """True if the message can be ended cleanly here (not inside a tool call's JSON)."""
        if self.anthropic:
            return not (self.open_block and self.open_block[1] == "tool_use")
        return not self.in_tool

    def close_frames(self, note: str) -> bytes:
        """Events that end the message as if it hit max_tokens, with a visible note."""
        if self.anthropic:
            ev = []

            def e(name, d):
                ev.append(f"event: {name}\ndata: {json.dumps(d)}\n\n")
            if self.open_block:
                e("content_block_stop", {"type": "content_block_stop", "index": self.open_block[0]})
            i = self.max_index + 1
            e("content_block_start", {"type": "content_block_start", "index": i,
                                      "content_block": {"type": "text", "text": ""}})
            e("content_block_delta", {"type": "content_block_delta", "index": i,
                                      "delta": {"type": "text_delta", "text": note}})
            e("content_block_stop", {"type": "content_block_stop", "index": i})
            e("message_delta", {"type": "message_delta",
                                "delta": {"stop_reason": "max_tokens", "stop_sequence": None},
                                "usage": {"output_tokens": self.output_tokens}})
            e("message_stop", {"type": "message_stop"})
            return "".join(ev).encode()
        d = {**self.last_meta, "object": "chat.completion.chunk",
             "choices": [{"index": 0, "delta": {"content": note}, "finish_reason": "length"}]}
        return f"data: {json.dumps(d)}\n\ndata: [DONE]\n\n".encode()


# --- request tracking ----------------------------------------------------------------------------

_ids = count(1)


@dataclass
class Tracked:
    user: str
    path: str
    est_tokens: int
    id: int = field(default_factory=lambda: next(_ids))
    phase: str = "queued"          # queued -> upstream -> streaming
    t_start: float = field(default_factory=time.time)
    t_sent: float = 0.0
    last_byte: float = 0.0
    bytes: int = 0
    chars: int = 0                 # generated text seen by the loop detector
    engine_id: str | None = None
    tripped: str | None = None     # "stall" / "loop"

    def set_phase(self, phase: str):
        self.phase = phase
        if phase == "upstream":
            self.t_sent = time.time()


class RequestTracker:
    def __init__(self, tail: EngineLogTail | None):
        self.tail = tail
        self.live: dict[int, Tracked] = {}

    def add(self, user: str, path: str, est_tokens: int) -> Tracked:
        t = Tracked(user, path, est_tokens)
        self.live[t.id] = t
        return t

    def remove(self, t: Tracked):
        self.live.pop(t.id, None)

    def stall_age(self, t: Tracked, now: float | None = None) -> float | None:
        """How long neither this request nor the engine has shown progress; None = can't tell."""
        if self.tail is None:
            return None
        eng = self.tail.progress_age(now)
        if eng is None and not self.tail.available:
            return None
        now = time.time() if now is None else now
        mine = now - max(t.last_byte, t.t_start)
        return mine if eng is None else min(mine, eng)

    def snapshot(self) -> dict:
        now = time.time()
        tail = self.tail
        taken = {t.engine_id for t in self.live.values() if t.engine_id}
        reqs = []
        for t in self.live.values():
            if tail and not t.engine_id and t.t_sent:
                t.engine_id = tail.match(t.t_sent, t.est_tokens, taken)
                if t.engine_id:
                    taken.add(t.engine_id)
            eng = tail.requests.get(t.engine_id) if tail and t.engine_id else None
            reqs.append({
                "id": t.id, "user": t.user, "path": t.path, "phase": t.phase,
                "age_s": round(now - t.t_start, 1),
                "last_byte_age_s": round(now - t.last_byte, 1) if t.last_byte else None,
                "bytes": t.bytes, "generated_chars": t.chars, "est_prompt_tokens": t.est_tokens,
                "engine_id": t.engine_id, "engine": eng,
            })
        prefills = [{"engine_id": k, "done": v["done"], "total": v["prompt_tokens"],
                     "pct": round(100 * v["done"] / v["prompt_tokens"], 1) if v["prompt_tokens"] else None}
                    for k, v in (tail.requests.items() if tail else []) if v["phase"] == "prefill"]
        age = tail.progress_age(now) if tail else None
        return {
            "engine_log": tail.path if tail else None,
            "engine_log_available": bool(tail and tail.available),
            "engine_progress_age_s": round(age, 1) if age is not None else None,
            "prefilling": prefills,
            "requests": sorted(reqs, key=lambda r: r["id"]),
        }

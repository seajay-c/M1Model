#!/usr/bin/env python3
"""Tier-0 probes: tiny, fast API calls against the M1 gateway (stdlib only, runs on vm1).

Each probe records status, latency, time to first byte, and the error body if any.
Run standalone for a quick check:  python3 probe.py --once
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import time
import urllib.error
import urllib.request

URL = os.environ.get("M1_URL", "http://100.67.98.112:8080")
MODEL = os.environ.get("M1_MODEL", "mlx-community/Qwen3.8-27B-4bit")


def _key() -> str:
    k = os.environ.get("M1_CLAUDE_KEY", "")
    if not k:
        with open(os.path.expanduser("~/.config/m1model/claude-code.key")) as f:
            k = f.read().strip()
    return k


TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the weather for a city",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    },
}


def _probes() -> dict[str, tuple[str, dict, bool]]:
    """name -> (path, body, stream)"""
    msg = [{"role": "user", "content": "Reply with exactly: ok"}]
    return {
        "oai_chat": ("/v1/chat/completions", {"model": MODEL, "messages": msg, "max_tokens": 8}, False),
        "oai_stream": ("/v1/chat/completions", {"model": MODEL, "messages": msg, "max_tokens": 8, "stream": True}, True),
        "oai_tool": ("/v1/chat/completions", {
            "model": MODEL, "max_tokens": 200, "tools": [TOOL], "tool_choice": "auto",
            "messages": [{"role": "user", "content": "What's the weather in Austin? Use the tool."}]}, False),
        "anth_msg": ("/v1/messages", {"model": MODEL, "max_tokens": 8, "messages": msg}, False),
        "anth_stream": ("/v1/messages", {"model": MODEL, "max_tokens": 8, "messages": msg, "stream": True}, True),
        "anth_count": ("/v1/messages/count_tokens", {"model": MODEL, "messages": msg}, False),
        # Claude Code sends a stray haiku name for background work; the gateway must rewrite it.
        "anth_haiku_alias": ("/v1/messages", {"model": "claude-haiku-4-5", "max_tokens": 8, "messages": msg}, False),
    }


def run_probe(name: str, path: str, body: dict, stream: bool, timeout: float = 900) -> dict:
    req = urllib.request.Request(
        URL + path, data=json.dumps(body).encode(), method="POST",
        headers={"content-type": "application/json", "authorization": f"Bearer {_key()}",
                 "anthropic-version": "2023-06-01"})
    t0 = time.time()
    rec = {"probe": name, "ts": round(t0, 3), "status": None, "ok": False, "ttfb_s": None, "total_s": None, "err": None}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            rec["status"] = r.status
            first = r.read(1)
            rec["ttfb_s"] = round(time.time() - t0, 3)
            rest = r.read()
            data = (first + rest).decode("utf-8", "replace")
        rec["total_s"] = round(time.time() - t0, 3)
        rec["ok"], rec["err"] = _validate(name, data, stream)
    except urllib.error.HTTPError as e:
        rec["status"] = e.code
        rec["err"] = e.read().decode("utf-8", "replace")[:500]
        rec["total_s"] = round(time.time() - t0, 3)
    except Exception as e:  # timeouts, connection resets, DNS, ...
        rec["err"] = f"{type(e).__name__}: {e}"[:500]
        rec["total_s"] = round(time.time() - t0, 3)
    return rec


def _validate(name: str, data: str, stream: bool) -> tuple[bool, str | None]:
    try:
        if stream:
            # Must end properly: OpenAI [DONE], Anthropic message_stop. A truncated stream is the classic silent failure.
            if name.startswith("oai") and "[DONE]" not in data:
                return False, "stream ended without [DONE]: " + data[-300:]
            if name.startswith("anth") and "message_stop" not in data:
                return False, "stream ended without message_stop: " + data[-300:]
            if '"error"' in data:
                return False, "error event in stream: " + data[-300:]
            return True, None
        j = json.loads(data)
        if name == "oai_tool":
            calls = j["choices"][0]["message"].get("tool_calls") or []
            if not calls or calls[0]["function"]["name"] != "get_weather":
                return False, "no get_weather tool call: " + data[:300]
            json.loads(calls[0]["function"]["arguments"])
        elif name == "anth_count":
            if int(j.get("input_tokens", 0)) <= 0:
                return False, "bad count: " + data[:300]
        elif name.startswith("oai"):
            if not j["choices"][0]["message"].get("content"):
                return False, "empty content: " + data[:300]
        else:
            if not any(b.get("type") == "text" for b in j.get("content", [])):
                return False, "no text block: " + data[:300]
        return True, None
    except Exception as e:
        return False, f"invalid response ({type(e).__name__}: {e}): " + data[:300]


def probe_round() -> list[dict]:
    return [run_probe(n, *spec) for n, spec in _probes().items()]


def burst(n: int) -> list[dict]:
    """n concurrent small requests: exercises per-key cap and queueing."""
    path, body, stream = _probes()["anth_stream"]
    with cf.ThreadPoolExecutor(n) as ex:
        futs = [ex.submit(run_probe, f"burst{n}", path, body, stream) for _ in range(n)]
        return [f.result() for f in futs]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--burst", type=int, default=0)
    a = ap.parse_args()
    recs = burst(a.burst) if a.burst else probe_round()
    for r in recs:
        print(json.dumps(r))

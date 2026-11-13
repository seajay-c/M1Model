#!/usr/bin/env python3
"""Small quality check with machine-graded answers (plan.md Phase 8: is a "quality" model worth it?).

  python3 bench/quality.py --url http://127.0.0.1:8001 --model mlx-community/Qwen3.8-27B-4bit [--thinking]

Tasks (each run REPEAT times, temperature 0.6 so repeats differ):
  code    implement parse_duration(); graded by running hidden tests in a subprocess
  math    multi-step word problem with one numeric answer
  tool    pick the right tool and arguments from 4 tools
  needle  find one specific line in a ~25k-token log
Not a benchmark suite; a sanity check that a slower model actually answers better on this kind of work.
"""
import argparse, json, random, re, subprocess, sys, tempfile, time, urllib.request

REPEAT = 3

CODE_TASK = """Write a Python function parse_duration(s: str) -> int that returns the number of seconds in a
duration string. Units: w (weeks), d, h, m, s, ms (milliseconds, round the total DOWN to whole seconds).
Units may appear in any order, each at most once, with optional spaces between parts, e.g. "1h30m",
"2d 4h", "90s", "1w2d", "1m 500ms", "45m10s". Empty strings, unknown units, repeated units, missing numbers
or negative numbers must raise ValueError. Reply with only the code in one ```python block."""

CODE_TESTS = """
import pytest
def ok(s, v): assert parse_duration(s) == v, s
ok("1h30m", 5400); ok("2d 4h", 187200); ok("90s", 90); ok("1w2d", 777600)
ok("1m 500ms", 60); ok("45m10s", 2710); ok("1500ms", 1); ok("10s 999ms", 10); ok("30m1h", 5400)
for bad in ["", "5", "1x", "1h1h", "h", "-1h", "1h -5m", "abc"]:
    try:
        parse_duration(bad)
    except ValueError:
        continue
    raise AssertionError(f"no ValueError for {bad!r}")
print("PASS")
"""

MATH_TASK = """A warehouse has 3 loading docks. Dock A loads a truck every 18 minutes, dock B every 24 minutes
and dock C every 40 minutes. All three start loading at 06:00 and keep the same pace without breaks.
By 14:00 (exclusive: a truck that would finish exactly at 14:00 doesn't count), how many trucks have been
fully loaded in total? A truck finishes loading at the end of each interval. End your reply with
'ANSWER: <number>'."""
# A: finishes at 18,36,...<480 -> floor(479/18)=26; B: floor(479/24)=19; C: floor(479/40)=11 -> 56
MATH_ANSWER = 56

TOOLS = [
    {"type": "function", "function": {"name": "get_weather", "description": "Current weather for a city",
     "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}},
    {"type": "function", "function": {"name": "create_ticket", "description": "Open a support ticket",
     "parameters": {"type": "object", "properties": {"title": {"type": "string"},
     "priority": {"type": "string", "enum": ["low", "normal", "high", "urgent"]},
     "assignee": {"type": "string"}}, "required": ["title", "priority"]}}},
    {"type": "function", "function": {"name": "restart_service", "description": "Restart a service on a host",
     "parameters": {"type": "object", "properties": {"host": {"type": "string"}, "service": {"type": "string"}},
     "required": ["host", "service"]}}},
    {"type": "function", "function": {"name": "search_docs", "description": "Search internal documentation",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
]
TOOL_TASK = ("Sonarr on plutus keeps crashing and the downloads are stuck. Don't restart anything yet - "
             "just log it for Dana as an urgent issue.")


def tool_ok(msg):
    calls = msg.get("tool_calls") or []
    if len(calls) != 1 or calls[0]["function"]["name"] != "create_ticket":
        return False
    a = json.loads(calls[0]["function"]["arguments"] or "{}")
    return a.get("priority") == "urgent" and "dana" in str(a.get("assignee", "")).lower() \
        and "sonarr" in a.get("title", "").lower()


LINES = ["GET /api/orders 200 12ms", "POST /api/login 401 3ms", "GET /static/app.js 304 1ms",
         "worker-3 retry job 8812 after timeout", "db pool exhausted, waiting 50ms"]


def needle_task(seed):
    r = random.Random(seed)
    rows = [f"2026-11-13T{r.randint(0,23):02d}:{r.randint(0,59):02d}:{r.randint(0,59):02d} {r.choice(LINES)}"
            for _ in range(1500)]
    code = f"{r.randint(100000, 999999)}"
    rows.insert(r.randint(300, 1200), f"2026-11-13T03:17:44 billing: refund approved, confirmation {code}")
    q = "\n".join(rows) + "\n\nWhat confirmation number was given for the approved refund? Reply with just the number."
    return q, code


def chat(url, model, messages, thinking, tools=None, max_tokens=4000):
    body = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": 0.6,
            "enable_thinking": thinking}
    if tools:
        body["tools"] = tools
    req = urllib.request.Request(url + "/v1/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    t0 = time.monotonic()
    d = json.load(urllib.request.urlopen(req, timeout=1800))
    return d["choices"][0]["message"], time.monotonic() - t0


def grade_code(text):
    m = re.search(r"```(?:python)?\n(.*?)```", text or "", re.S)
    if not m:
        return False
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write(m.group(1) + "\n" + CODE_TESTS.replace("import pytest\n", ""))
    try:
        r = subprocess.run([sys.executable, "-I", f.name], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return False
    return "PASS" in r.stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--thinking", action="store_true")
    ap.add_argument("--out")
    a = ap.parse_args()
    res = {"model": a.model, "thinking": a.thinking, "tasks": {}}
    for task in ("code", "math", "tool", "needle"):
        passes, secs = 0, 0.0
        for i in range(REPEAT):
            if task == "code":
                msg, t = chat(a.url, a.model, [{"role": "user", "content": CODE_TASK}], a.thinking)
                ok = grade_code(msg.get("content"))
            elif task == "math":
                msg, t = chat(a.url, a.model, [{"role": "user", "content": MATH_TASK}], a.thinking)
                m = re.findall(r"ANSWER:\s*\**\s*(\d+)", msg.get("content") or "")
                ok = bool(m) and int(m[-1]) == MATH_ANSWER
            elif task == "tool":
                msg, t = chat(a.url, a.model, [{"role": "user", "content": TOOL_TASK}], a.thinking, tools=TOOLS)
                ok = tool_ok(msg)
            else:
                q, code = needle_task(500 + i)
                msg, t = chat(a.url, a.model, [{"role": "user", "content": q}], a.thinking, max_tokens=2000)
                ok = code in (msg.get("content") or "")
            passes += ok; secs += t
        res["tasks"][task] = {"pass": passes, "of": REPEAT, "avg_s": secs / REPEAT}
        print(f"{a.model.split('/')[-1]:26} think={int(a.thinking)} {task:6} {passes}/{REPEAT}  avg {secs/REPEAT:6.1f}s", flush=True)
    if a.out:
        json.dump(res, open(a.out, "w"), indent=1)


if __name__ == "__main__":
    main()

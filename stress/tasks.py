"""Task catalog for the long-run stress study.

Built from the corpus (a .git-free copy of ~/Repos/mine on vm1). Tiers grow in size so cheap
failures show up in minutes, not hours:

  t1  small   one file / one question / one tiny edit           target < 5 min, objective checks
  t2  medium  read master context + SRS, reason, no edits        10-30 min
  t3  long    implement the next increment prompt, in order      30-90 min, workspace kept per campaign

Every task has a `check(ws, result_text) -> (passed, detail)`; transport errors are recorded
separately by the driver, so "model answered wrong" and "server broke" never get mixed up.
"""
from __future__ import annotations

import os
import random
import re
from dataclasses import dataclass, field
from typing import Callable

# Projects that carry the user's real workflow artifacts. Paths are relative to the corpus root.
PROJECTS = {
    "Play":             {"root": "seajay-c/Play",                  "prompts": "prompts",     "srs": "srs.template.md"},
    "plutus-assistant": {"root": "seajay-c/plutus-assistant",      "prompts": "prompts",     "srs": "srs.template.md"},
    "ChromaSense":      {"root": "seajay-c/BlindSpot_ChromaSense", "prompts": "dev/prompts", "srs": "dev/srs.md"},
    "BID-TAB-BOT":      {"root": "seajay-c/BID-TAB-BOT",           "prompts": "DEV/prompts", "srs": "DEV/srs.template.md"},
    "studybuddy":       {"root": "seajay-c/studybuddy",            "prompts": "prompts",     "srs": None},
    "CookBook":         {"root": "seajay-c/CookBook",              "prompts": None,          "srs": "cursor1/SRS.md"},
    "agent-blueprint":  {"root": "seajay-c/agent-blueprint",       "prompts": None,          "srs": "project/srs.md"},
    "SE-PROJECT-TEMPLATE": {"root": "seajay-c/SE-PROJECT-TEMPLATE", "prompts": None,         "srs": "srs.md"},
}

SRC_EXT = {".py", ".ts", ".tsx", ".js", ".cs", ".dart", ".go", ".rs", ".java", ".sh"}
SKIP_DIRS = {"node_modules", ".venv", "venv", "__pycache__", "dist", "build", "archive", ".dart_tool", "bin", "obj"}
COMMENT = {".py": "#", ".sh": "#", ".ts": "//", ".tsx": "//", ".js": "//", ".cs": "//", ".dart": "//",
           ".go": "//", ".rs": "//", ".java": "//"}

PREAMBLE = ("You are running non-interactively: nobody can answer questions, so make reasonable choices and keep going. "
            "Work only inside the current directory. ")


@dataclass
class Task:
    tier: str
    kind: str
    project: str
    prompt: str
    check: Callable[[str, str], tuple[bool, str]]
    read_only: bool = False
    ref: str = ""                      # file / prompt / dir the task is about, for the report
    campaign: dict = field(default_factory=dict)


def _walk(base: str):
    for d, dirs, files in os.walk(base):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".")]
        for f in files:
            yield os.path.join(d, f)


def _src_files(proj_dir: str, lo=30, hi=400) -> list[str]:
    out = []
    for p in _walk(proj_dir):
        if os.path.splitext(p)[1] in SRC_EXT:
            try:
                with open(p, errors="replace") as fh:
                    n = sum(1 for _ in fh)
            except OSError:
                continue
            if lo <= n <= hi:
                out.append(os.path.relpath(p, proj_dir))
    return sorted(out)


def available(corpus: str) -> dict:
    out = {}
    for name, p in PROJECTS.items():
        root = os.path.join(corpus, p["root"])
        if not os.path.isdir(root):
            continue
        info = dict(p, abs=root)
        if p["prompts"]:
            pd = os.path.join(root, p["prompts"])
            info["increments"] = sorted(f for f in os.listdir(pd) if re.match(r"\d\d-.*\.md$", f) and not f.startswith("00")) \
                if os.path.isdir(pd) else []
            info["master"] = os.path.join(p["prompts"], "00-master-context.md") \
                if os.path.isfile(os.path.join(pd, "00-master-context.md")) else None
        else:
            info["increments"], info["master"] = [], None
        if p["srs"] and not os.path.isfile(os.path.join(root, p["srs"])):
            info["srs"] = None
        info["src"] = _src_files(root)
        out[name] = info
    return out


# ---------------------------------------------------------------- t1: small

def t1(proj: str, info: dict, rng: random.Random) -> Task:
    kinds = ["explain_file", "tiny_edit", "find_symbol", "count_files"]
    if not info["src"]:
        kinds = ["count_files"]
    kind = rng.choice(kinds)
    if kind == "explain_file":
        f = rng.choice(info["src"])
        return Task("t1", kind, proj, PREAMBLE + f"Read `{f}` and explain what it does in at most 5 bullets. "
                    "Do not edit anything. End your answer with the line DONE.",
                    lambda ws, r: (r.rstrip().endswith("DONE"), "ends with DONE"), read_only=True, ref=f)
    if kind == "tiny_edit":
        f = rng.choice(info["src"])
        tag = f"stress-probe-{rng.randrange(10**6):06d}"
        c = COMMENT[os.path.splitext(f)[1]]
        orig = open(os.path.join(info["abs"], f), errors="replace").read()

        def chk(ws, r, f=f, tag=tag, orig=orig):
            try:
                now = open(os.path.join(ws, f), errors="replace").read()
            except OSError as e:
                return False, f"file missing: {e}"
            lines = now.splitlines(keepends=True)
            hit = [i for i, l in enumerate(lines[:3]) if tag in l]
            if not hit:
                return False, "marker not in first 3 lines (model may have claimed an edit it did not make)"
            rest = "".join(l for i, l in enumerate(lines) if i != hit[0])
            # A UTF-8 BOM stays at byte 0, so it moves onto the marker line: compare without it.
            rest, base = rest.replace("﻿", ""), orig.replace("﻿", "")
            return (rest == base, "marker present, rest unchanged" if rest == base else "marker present but other content changed")
        line = f"{c} {tag}"
        prompt = (PREAMBLE + f"Add exactly this line as a new line near the top of `{f}` (line 1, or line 2 if line 1 is a "
                  f"shebang or encoding line): `{line}`. Make no other change to that file or any other file. "
                  "Then show the first 3 lines of the file.")
        return Task("t1", kind, proj, prompt, chk, ref=f)
    if kind == "find_symbol":
        f = rng.choice(info["src"])
        text = open(os.path.join(info["abs"], f), errors="replace").read()
        names = re.findall(r"^\s*(?:async\s+)?(?:def|class|function|func)\s+([A-Za-z_]\w{3,})", text, re.M)
        # Only names defined in exactly one file (no dunders), so the question has one right answer.
        names = [n for n in dict.fromkeys(names) if not n.startswith("__")]
        rng.shuffle(names)
        sym, defs = None, set()
        for cand in names[:8]:
            # all files (any size), not just the 30-400 line sample
            d = {os.path.relpath(p, info["abs"]) for p in _walk(info["abs"]) if os.path.splitext(p)[1] in SRC_EXT
                 and re.search(rf"(?:def|class|function|func)\s+{re.escape(cand)}\b",
                               open(p, errors="replace").read())}
            if len(d) == 1:
                sym, defs = cand, d
                break
        if not sym:
            return t1(proj, dict(info, src=[]), rng)

        def chk(ws, r, defs=defs):
            m = re.search(r"FILE:\s*`?([^\s`]+)`?", r)
            if not m:
                return False, "no FILE: line"
            got = m.group(1).lstrip("./")
            return (any(got.endswith(d) or d.endswith(got) for d in defs), f"answered {got}, valid {sorted(defs)[:3]}")
        return Task("t1", kind, proj, PREAMBLE + f"Which file in this project defines `{sym}`? Search with tools; do not "
                    "edit anything. Finish with one line exactly like: FILE: <path relative to the current directory>",
                    chk, read_only=True, ref=sym)
    # count_files: a directory with no hidden/skipped subdirs, so the true count is unambiguous
    cands = []
    for d, dirs, files in os.walk(info["abs"]):
        if any(x in SKIP_DIRS or x.startswith(".") for x in dirs):
            continue
        n_all = sum(1 for _d, _ds, fs in os.walk(d) for _f in fs)
        if 3 <= n_all <= 200:
            cands.append((os.path.relpath(d, info["abs"]), n_all))
    if not cands:
        cands = [(".", sum(1 for _ in _walk(info["abs"])))]
    rel, n = rng.choice(cands)

    def chk(ws, r, n=n):
        m = re.search(r"COUNT:\s*(\d+)", r)
        return (bool(m) and int(m.group(1)) == n, f"answered {m.group(1) if m else None}, true {n}")
    return Task("t1", kind, proj, PREAMBLE + f"How many files (any type, including in subdirectories) are under `{rel}`? "
                "Use tools to count; do not edit anything. Finish with one line exactly like: COUNT: <n>",
                chk, read_only=True, ref=rel)


# ---------------------------------------------------------------- t2: medium reasoning

def t2(proj: str, info: dict, rng: random.Random) -> Task:
    kinds = []
    if info["srs"] or info["master"]:
        kinds.append("srs_trace")
    if info["increments"]:
        kinds.append("increment_plan")
    if info["src"]:
        kinds.append("review")
    kind = rng.choice(kinds)
    ctx = info["master"] or info["srs"]
    if kind == "srs_trace":
        prompt = (PREAMBLE + f"Read `{ctx}`" + (f" and `{info['srs']}`" if info["srs"] and info["srs"] != ctx else "") +
                  ". Pick 5 concrete functional requirements. For each, find the code that implements it (cite "
                  "file:line) or state that none exists. Do not edit anything. Present a table, then finish with one "
                  "line `VERDICT: N/5`, where N is the digit 0-5 counting the implemented ones (e.g. VERDICT: 3/5)")
        return Task("t2", kind, proj, prompt,
                    lambda ws, r: (bool(re.search(r"VERDICT:\s*[0-5]\s*/\s*5", r)), "VERDICT line"), read_only=True, ref=ctx)
    if kind == "increment_plan":
        inc = rng.choice(info["increments"])
        p = os.path.join(info["prompts"], inc)
        prompt = (PREAMBLE + (f"Read `{info['master']}` first, then " if info["master"] else "Read ") +
                  f"`{p}`. Do not edit anything. Inspect the existing code and write a concrete implementation plan for "
                  "that increment: the files to create or change (paths), the tests to add, and the verification commands. "
                  "Finish with the line PLAN-END")

        def chk(ws, r):
            return (r.rstrip().endswith("PLAN-END") and bool(re.search(r"[\w/-]+\.\w{1,5}", r)), "PLAN-END + a path")
        return Task("t2", kind, proj, prompt, chk, read_only=True, ref=inc)
    dirs = sorted({os.path.dirname(s) or "." for s in info["src"]})
    d = rng.choice(dirs)
    prompt = (PREAMBLE + f"Review the source files in `{d}` for correctness bugs" +
              (f", using `{info['srs']}` as the specification" if info["srs"] else "") +
              ". Do not edit anything. Report at most 3 findings, each with file:line, the failure scenario, and a fix. "
              "Finish with one line exactly like: FINDINGS: <n>")
    return Task("t2", kind, proj, prompt,
                lambda ws, r: (bool(re.search(r"FINDINGS:\s*\d+", r)), "FINDINGS line"), read_only=True, ref=d)


# ---------------------------------------------------------------- t3: long agentic (increment campaigns)

def t3(proj: str, info: dict, step: int) -> Task:
    inc = info["increments"][step % len(info["increments"])]
    p = os.path.join(info["prompts"], inc)
    num = inc[:2]
    prompt = (PREAMBLE + f"Load `{info['master']}` and follow its rules. Then implement increment `{p}` exactly as written: "
              "write the code and tests it asks for, run its verification commands, and update the tracking file if the "
              "master context says to. Network access and git are unavailable; if something cannot be done, say why and "
              f"move on. Finish with one line: either INCREMENT-DONE {num} or INCREMENT-BLOCKED {num}: <reason>")

    def chk(ws, r, num=num):
        if re.search(rf"INCREMENT-DONE\s+{num}\b", r):
            return True, "done"
        if re.search(rf"INCREMENT-BLOCKED\s+{num}\b", r):
            return True, "blocked (protocol followed)"
        return False, "no INCREMENT-DONE/BLOCKED line"
    return Task("t3", "increment", proj, prompt, chk, ref=inc)


def t3_projects(avail: dict) -> list[str]:
    return [n for n, i in avail.items() if i["master"] and i["increments"]]

---
name: m1
description: Delegate a bounded coding subtask to the local M1 model (Qwen 27B running Claude Code via claude-m1) and get back its answer, changed files and transcript. Use when the user says "send this to the M1", "have the M1 do it", "/m1 <task>", or asks to offload mechanical work (fix failing tests, apply a known refactor across files, write boilerplate or tests to a spec, rename, reformat, summarise a codebase area) to the local model. Not for design decisions, security-sensitive changes, anything needing internet, secrets, git push or publishing.
---

# Delegating to the M1

The M1 runs Claude Code against a local 27B model through `m1-task`. It is slower and weaker
than you: give it well-specified, verifiable work and check what it did. You stay responsible for the result.

## Run it

```bash
m1-task --cwd <repo or folder> --max-turns 40 --timeout 60 "<self-contained task>"
```

- `--read-only`: no file edits (review, investigation, summaries).
- Prompt from a file or heredoc: `m1-task --cwd DIR - <<'EOF' ... EOF`.
- Expect minutes, not seconds: ~1-5 min for a small fix, 15+ min for large contexts (the first
  turn of a session prefills ~15-20k tokens). Run it with the Bash tool's `run_in_background`
  and keep working; you are notified when it exits. Set the Bash `timeout` above `--timeout`.
- At most **2 tasks at once** (the M1's `claude-code` key allows 3 concurrent requests and long
  prompts prefill one at a time). Never give two tasks the same files.
- Unattended: the claude-m1 guard refuses (never prompts) git push, publish, sudo, ssh, rm outside
  the folder, and reading credentials. Plan the task so it does not need them; do those steps yourself.

## Write the prompt for a weaker model

Self-contained: it does not see this conversation. Include the goal, the exact files or area,
constraints (don't touch X, keep the public API), how to verify (the test command to run), and
what to report back. One task per call. Say "do not commit" unless committing is the point.

## Check the result

`m1-task` prints status, turns, tools used, guard refusals, uncommitted changes, any new commits
(with their files), the transcript path and the M1's final message. Then:

1. Read the diff (`git diff`, or `git show` for its commits) yourself. The M1 sometimes claims work it did not do.
2. Re-run the verification command yourself.
3. Fix small issues directly; for a wrong approach, revert (`git checkout -- <files>` only
   on files it changed) and either redo it yourself or re-delegate with a sharper prompt.
4. Tell the user what was delegated, what the M1 changed, and what you verified or fixed.

Exit codes: 0 done, 1 error, 2 timed out, 3 could not start (claude-m1 missing or no key).
Transcripts: `~/.cache/claude-m1/tasks/`. Guard decisions: `~/.cache/claude-m1/guard.log`.

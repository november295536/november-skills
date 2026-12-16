---
name: delegate
description: Hand a task to a GitHub Copilot model (GPT, Gemini, Grok, Claude) for a second opinion, a multi-vendor review or delegated implementation. The copilot:delegate agent runs and supervises it and returns a verified report; you can send it follow-ups.
---

# delegate — run a task on a Copilot model

`copilot-delegate` (on PATH while this plugin is enabled) runs one task on one Copilot model in a headless session.
Prefer the **`copilot:delegate` agent**: it writes the brief, picks the model, launches and supervises the runs,
decides every tool call and question itself, verifies the result and returns a short report, so none of the run
reaches your context.

```
Agent({
  subagent_type: "copilot:delegate",
  description: "3-vendor review of the branch",
  prompt: "Goal: review `git diff main...` in /repo for correctness bugs. Deliverable: one merged list, most severe
           first, file:line + fix. Models: one per family. Level: read. Authority: none beyond reading."
})
```

## Writing the request

The agent sees only your prompt. State:

- **Goal** and **inputs**: paths, diff range, files to read.
- **Deliverable**: the shape of the result (a findings list, an answer, a patch).
- **cwd**: the directory to work in (default: the current one).
- **Level**: `read` (review, research, diagnosis; writes nothing) or `auto` (implementation).
- **Authority**: the outward actions the agent may take, explicitly: push, PR or comment, publish, deploy, cloud
  changes, applying a patch. The agent performs a granted one itself after verifying; Copilot never does. Anything
  not granted is denied, and the report lists every denial.
- **Models**: a model or family, "one per family", or nothing (it picks from models.md).
- Optional: a time budget, a test command to run as verification.

The agent never asks back: on an ambiguous request it takes the reasonable reading and states the assumption. A run
that would write while the tree has uncommitted changes, or several runs that write at once, work in a clone; the
report then hands back `diff_file` with `apply_cmd`, applied only when the request said so (an in-place run gives
`undo_cmd`).

One agent per request; a multi-vendor review is one request. Unrelated tasks get one agent each.

## The report

```
status: done | partial | failed
runs: <run_id> <model> <state> <premium_requests>
result: <findings, answer summary, or patch: diff_file + apply_cmd / undo_cmd, or "no patch">
verified: <what was checked; items dropped and why>
decisions: <n approved>; denied: <each, with reason; always complete>; answers: <each>
assumptions: <if any>
files: answer_file, diff_file
```

Copilot's output is checked by the agent, but it is still a second opinion: weigh it before acting on it.

## Follow-ups

Continue the same agent with `SendMessage({to: <agent id>, message: "..."})` ("dig deeper on #3", "apply the
patch", "also check X"); it keeps its runs and decisions. Use the agent id the spawn returned; don't spawn it with
`name:` (a named spawn can skip the agent's preloaded CLI reference).

## Permissions

In the default permission mode, allow `Bash(copilot-delegate:*)` so the agent's calls do not prompt you; auto mode
needs no rule.

Copilot's own tool calls go through your `permissions` lists in `~/.config/copilot-delegate/config.json` (`deny`,
`ask`, `allow`, all empty by default), then Copilot's judge, then the agent, which asks you when unsure. See the
`copilot:delegate-cli` skill for the matching.

## Direct use

To run `copilot-delegate` yourself (scripts, debugging, a decision you want to hold), load the
`copilot:delegate-cli` skill: the full command, option, result and models reference.

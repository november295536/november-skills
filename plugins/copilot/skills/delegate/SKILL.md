---
name: delegate
description: Hand a task to a GitHub Copilot model (GPT, Gemini, Grok, Claude) for a second opinion, a multi-vendor review or delegated implementation. The copilot:delegate agent runs and supervises it and returns a verified report; you can send it follow-ups.
---

# delegate — run a task on a Copilot model

Hand the task to the **`copilot:delegate` agent**. It writes the brief, picks the model, runs and supervises Copilot,
decides the tool calls and questions, checks the result and returns a short report; none of the run reaches your
context.

```
Agent({
  subagent_type: "copilot:delegate",
  description: "3-vendor review of the branch",
  prompt: "Goal: review `git diff main...` in /repo for correctness bugs. Deliverable: one merged list, most severe
           first, file:line + fix. Models: one per family. Level: read. Outward actions: none."
})
```

## Writing the request

The agent sees only your prompt. State:

- **Goal** and **inputs**: paths, diff range, files to read.
- **Deliverable**: the shape of the result (a findings list, an answer, a patch).
- **cwd**: the directory to work in (default: the current one).
- **Level**: `read` for review, research and diagnosis (changes no files); `auto` for implementation.
- **Outward actions**: each action outside this machine the task covers (push, PR or comment, publish, deploy,
  cloud changes, messages to others), with its target. Everything else is denied; the report lists each denial.
- **Models**: a model or family, "one per family", or nothing (it picks from models.md).
- Optional: a time budget, a test command to run as verification, "apply the patch".

On an ambiguous request the agent takes the reasonable reading and states it; it never asks back. One agent per
request; a multi-vendor review is one request, unrelated tasks get one agent each.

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

An implementation works in your tree and gives `undo_cmd`; when your tree has uncommitted changes it works in a
clone and hands back a patch (`diff_file`, `apply_cmd`), applied only when you ask. Weigh the result as a second
opinion before acting on it.

## Follow-ups

Continue the same agent with `SendMessage({to: <agent id>, message: "..."})`: "dig deeper on #3", "also check X",
"apply the patch". Use the agent id the spawn returned; don't spawn it with
`name:` (a named spawn can skip the agent's preloaded CLI reference).

## Permissions

In the default permission mode, allow `Bash(copilot-delegate:*)` so the agent's calls do not prompt you. Commands
that must always reach the agent go in the `ask` list of `~/.config/copilot-delegate/config.json` (README).

## Direct use

To run `copilot-delegate` yourself, load the `copilot:delegate-cli` skill: every command, option, output and exit
code, and the models reference.

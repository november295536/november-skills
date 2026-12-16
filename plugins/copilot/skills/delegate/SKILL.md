---
name: delegate
description: Hand a task to a GitHub Copilot model (GPT, Gemini, Grok, Claude) for a second opinion, a multi-vendor review or delegated implementation. The copilot:delegate agent runs and supervises it and returns a verified report; you can send it follow-ups.
---

# delegate — run a task on a Copilot model

Use this skill to hand a task to the `copilot:delegate` agent from your session. The `copilot:delegate-cli` skill is
the full command reference; the agent loads it itself, so load it only to run `copilot-delegate` directly.

The agent does the whole run and returns a short report; you never see the run itself, so put everything it needs
in the prompt.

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

A review takes 5–60 minutes, depending on the model. Wait for the agent's report; don't spawn a second agent for the
same request.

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

- `failed` because of the setup (the account, the Copilot runtime, `config.json`, the sandbox): tell the user and
  point them to the README's Troubleshooting section. Don't spawn the agent again.
- `partial`: the report says what is missing; send a follow-up to the same agent to finish it.

An implementation works in your tree and gives `undo_cmd`. When your tree has uncommitted changes, it works in a
clone and returns a patch (`diff_file`, `apply_cmd`). To apply it, send the agent "apply the patch" (it runs
`apply_cmd` and returns the undo command), or run `apply_cmd` yourself. Run `undo_cmd`, or `apply_cmd` with
`apply -R`, to reverse it. Several patches from follow-ups apply in the order given. Weigh the result as a second
opinion before acting on it.

## Follow-ups

Continue the same agent with `SendMessage({to: <agent id>, message: "..."})`: "dig deeper on #3", "also check X",
"apply the patch". Use the agent id the spawn returned; don't spawn it with
`name:`.

## Permissions

If the user is prompted for the agent's calls, point them to the README's Install section (allow rules such as
`Bash(copilot-delegate:*)`). Commands that must always be reviewed belong in the `ask` list of
`~/.config/copilot-delegate/config.json` (README, Settings). Suggest it; don't edit it.

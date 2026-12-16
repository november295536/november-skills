---
name: delegate
description: Hand a task to a GitHub Copilot model (GPT, Gemini, Grok, Claude) for a second opinion, a multi-vendor review or delegated implementation. The copilot:copilot-wrapper agent runs it and returns a report; you can send it follow-ups.
---

# delegate — run a task on a Copilot model

Use this skill to hand a task to the `copilot:copilot-wrapper` agent from your session.

The agent does the whole run and returns a short report; you never see the run itself, so put everything it needs
in the prompt.

```
Agent({
  subagent_type: "copilot:copilot-wrapper",
  description: "Copilot review",
  prompt: "<the task>. cwd: /repo. Level: read. Outward actions: none."
})
```

## What the agent takes from the request

- **cwd**: where it works (default: the current directory).
- **Level**: `read` (sandboxed, writes only temp files) or `auto` (can edit, build and test). Without one, the agent
  picks.
- **Models**: without them, the agent picks from the user's models.md, else the plugin's template.
- **Where**, only if you care (with `auto`): in place in your tree (the report gives `undo_cmd`) or in a clone (the
  report gives a patch). Otherwise the agent decides.
- **Outward actions**: each action outside this machine that the task covers (push, PR or comment, publish, deploy,
  cloud changes, messages to others), with its target. Everything else is denied, and the report lists each denial.

On an ambiguous request the agent takes the reasonable reading and states it; it never asks back. One agent can run
several models for one request.

## The report

```
status: done | partial | failed
runs: <run_id> <model> <state> <premium_requests>        (every run, so the main session can reopen it)
result: <the answer or its summary; patch: diff_file + apply_cmd, or undo_cmd; or "no patch">
details: <each run's summary.json path>
denied: <run_id: tool: target: reason> (each); answers: <question → answer> (each)
notes: <assumptions, what is missing for partial or failed>
```

- `failed` because of the setup (the account, the Copilot runtime, `config.json`, the sandbox): tell the user and
  point them to the README's Troubleshooting section. Don't spawn the agent again.
- `partial`: the report says what is missing; send a follow-up to the same agent to finish it.
- `denied:` holds an outward action the task needs: ask the user; with their consent, send a follow-up that names
  the action and its target.

An implementation in your tree gives `undo_cmd`; one in a clone returns a patch (`diff_file`, `apply_cmd`). To apply
it, send the agent "apply the patch", or run `apply_cmd` yourself. `undo_cmd`, or `apply_cmd` with `apply -R`,
reverses it. Several patches from follow-ups apply in the order given.

## Follow-ups

Continue the same agent with `SendMessage({to: <agent id or name>, message: "..."})`; "apply the patch" makes it
run `apply_cmd`. To reopen a run from the report's `runs:` ids, send it to the same agent, or dispatch a new
`copilot:copilot-wrapper` and ask it to continue run ID; both work.

## Permissions

If the user is prompted for the agent's calls, point them to the README's Install section (allow rules such as
`Bash(copilot-delegate:*)`). Commands that must always be reviewed belong in the `ask` list of
`~/.config/copilot-delegate/config.json` (README, Settings). Suggest it; don't edit it.

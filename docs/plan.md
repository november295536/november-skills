# Plan: CLI redesign (current)

Goal: replace the current surface (17 commands; `run` has 27 options, policy files, deny lists, three levels, two
engines) with the one in `design.md`. There are no other users, so there are no compatibility shims, no migration
code and no release until the owner says so. Work on branch p130, on top of 0d2231d.

## Phases

Each phase ends with the full suite on Python 3.15 and 3.11 and a three-vendor review (gpt-6.2-sol, gemini-4-neon,
Opus). Pushing and tagging wait for the owner.

### 0. Checks before coding
- Confirm that the SDK judge can be used at `read`, and how to tell it that known outward actions go to the caller.
  If it cannot, `read` uses rules → caller (the sandbox already blocks local writes).
- Confirm that token counts can be summed from the SDK's per-call `usage` events, and that this covers subagent
  calls.

### 1. Remove what is no longer offered
- The CLI engine and `--engine`, together with the code and tests that only it uses.
- Policy files (`policies/`, `--policy`), `--allow-shell`, `--deny-shell`, `--tools all`.
- `--wait`, `--session`, `--env`, `--sandbox`, `--deny-path`, `--long-context`, `--system-file`,
  `--instructions-dir`, `--no-instructions`, `--no-followup`, `--subagents`, `--ask`, `--ask-timeout`,
  `--approval-timeout`.
- `show`, `models --picks`, `doctor --set-account/--host/--adopt-state`, state migration code, and the automatic
  account recording.

### 2. New behaviour
- Approval chain: the user's `permissions` lists (deny/ask/allow, empty by default) → judge → caller, as in
  `design.md`. Remove the built-in rules: the outward-action classification (name matching, text backstop,
  remote-write tables, per-tool read allowlists), the shell read rules and the auto rule list, together with their
  tests and the differential test. Keep the sandbox-bypass refusal, the judge instructions (outward or unsure → caller)
  and the read sandbox. One fixed decision timeout, long enough for a supervising agent.
- Keep the non-rule fixes made during the phase 2 reviews: the token files dropped on every launch failure, the
  supervisor liveness check, the stop label, the GC lock tests and the shared stop timeout.
- Questions are always on. Subagents follow the `subagents` setting (default on).
- Environment: inherit by default. With `account` set, strip the four token variables from the runtime and restore
  the caller's full environment in the shells through the `COPILOT_BASH_PATH` wrapper.
- The owner's local config keeps its `account` as an explicit setting.
- PATH filter: at `auto`, keep entries inside the run's roots; still drop relative and scratch entries. At `read`, drop
  root entries as well.

### 3. New commands
- `status` absorbs `result`, `pending` and `tail`.
- `decide` replaces `approve`, `deny` and `answer`.
- `send` replaces `interrupt` (`--now`) and `resume`. An ID names a conversation and keeps working after the run
  ends.
- `wait ID…` always returns on the first run that ends or needs a decision, so `--any` goes away.
- The end report format from `design.md`, with token counts and the tool-call counts (allowed and denied). summary.json keeps
  everything.

### 4. Agent and docs
- Rewrite the agent (now `agents/copilot-wrapper.md`) for the new surface: no deny lists, no outward-action
  execution by the agent (it approves or denies them), and Read of answer and diff files.
- Rewrite the agent's command usage, the `delegate` skill and the README for the new surface. test_skill_doc stays
  strict: every command and option must appear in the agent's "Using copilot-delegate" part.
- Put `design.md` and this plan in `docs/` at the repo root.

### 5. Clean the repo
- Delete the 19 historical docs in `plugins/copilot/docs/`. Move a slimmed `upgrade-checklist.md` to `docs/`. List
  what was deleted and why in the commit message.
- Remove plan, review and acceptance codes from comments (`R5-13`, `AC-4`, `plan §3` and the like, about 400). Add a
  test that rejects them.
- CHANGELOG gets one entry describing the new surface.

## Done when
- The CLI matches `design.md`, and nothing outside it remains.
- The agent works end to end in auto mode on a real review and a real small implementation.
- The suite passes on 3.15 and 3.11, and the three reviews pass.
- When this plan is complete, it is deleted from `docs/` and `design.md` stays.

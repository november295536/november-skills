# Changelog

One heading per release. Every pull request that changes `plugins/copilot/` bumps `version` in
`.claude-plugin/plugin.json` and adds its heading here.

## 1.3.0

Fixes from a real multi-run review batch, where several runs were hard to supervise, and an agent that supervises
runs for you.

- `gc` leaves runs written by earlier versions (format 1, or the CLI engine) alone and names them in a warning
  on each pass; it never touches the old `sessions/`, `pruned-sessions/` and `session-locks/` directories. Remove
  them by hand when no longer needed: `rm -rf ~/.cache/copilot-delegate/runs/RUN_ID` for each run the warning names,
  and `rm -rf ~/.cache/copilot-delegate/{sessions,pruned-sessions,session-locks}`.

- The `copilot:delegate` agent takes a whole task from the main session: it writes the brief, picks the model,
  launches and supervises one or more runs (`wait --any`, `pending`), decides every tool call and question itself
  (every denial is listed), verifies the result and returns a short report. Copilot never acts outward; the agent
  performs exactly the outward action the request grants, after verifying. It continues through `SendMessage`. The
  `delegate` skill is now a short guide to calling the agent; the CLI reference is the `delegate-cli` skill, which the
  agent preloads.
- `show RUN_ID answer|diff [--max-bytes N]` prints a run's answer or patch, and `models --picks` prints the model
  picks in effect (yours, else the bundled template), so the agent needs only the `Bash(copilot-delegate:*)` rule.
- `read` with a shell (`--policy read-shell`) runs known local commands in any shell grammar without asking: loops,
  subshells, `VAR=val` prefixes, `sed`, `awk` without commands, pipes or redirects, reads outside the cwd. Inline
  code (`python3 -c`, `node -e`, a heredoc to an interpreter) always comes to you. The sandbox already blocks local writes. Known remote mutations (now also
  `curl`/`wget` with a body or a write method in any `--next` transfer, `gh api graphql -X POST`, `git send-email`,
  `helm upgrade`, `kubectl` and `helm` writes after global options, …) are denied wherever they appear (inside
  `sh -c`, `$(…)`, `xargs`, loops); remote reads of a known shape (`gh`, `aws`, `terraform`, `kubectl`, `helm`)
  run; every command not on the local list comes to you, as do words built at run time in remote tools (git's
  local reads excepted: `git show $sha` runs; a write stays denied when only an option's value is built,
  as in `terraform -chdir="$d" apply`), any `git -c`, programs fed to a shell on stdin with an expansion, `sed` and
  `awk` programs that run commands, write files or are built at run time, and `fd -x`/`rg --pre` commands that are
  not local.
- The default level is now `auto` (it was `all`): a run without `--tools` or a policy level gets the judge and your
  approvals instead of every permission. A `--session` turn without `--tools` keeps its last turn's level (only the
  level: repeat `--policy read-shell` for the shell), resolved under the session lock; `resume`
  keeps the recorded level, and the CLI engine (no `auto`) keeps `all` as its default; continuing an `auto` session
  there needs `--tools`. Pass `--tools all` for the old behaviour.
- `wait RUN_ID RUN_ID… [SECONDS]` (`--any` may be added anywhere, more than once) returns as soon as any of the runs
  ends or waits for you, a waiting run before an ended one, and adds `runs: [{run_id, state}]`. A number among the
  words is the timeout (negative or non-finite is a usage error); the single-run form is unchanged.
- A session turn whose supervisor never takes over leaves the session's level and last turn as they were; a turn
  that has started keeps its level, also when `run` then gives up on it (the error says so).
- `pending` prints every open question and approval across active runs; `status` and `pending` skip stray files in
  the state directory and runs removed while they list.
- `status` and `result` of an active run show `model` and `effort`.
- `tf-readonly validate` outside an initialised directory (`.terraform`, or `$TF_DATA_DIR`) says to run
  `terraform init` first; the read-shell brief line mentions it.
- At `auto`, reads of files inside the run's roots are approved by rule instead of the judge. With `--isolate` the
  cwd is the run's clone under the state directory, and the judge had sent reads of it to you as outside the
  repository. An `--isolate` run started in a subdirectory reads the whole clone this way.
- Setup builds the engine venv from the interpreter's real path: a relocatable Python reached through a symlink in
  another directory (`uv python install`'s `~/.local/bin/python3.11`) gave a venv that could not start without uv.
- Plan: the CLI-engine removal (phase 13) is now 1.4.0.

## 1.2.1

- README drops upgrade notes that belong in the CHANGELOG.

## 1.2.0

The skill is renamed from `copilot` to `delegate`; the plugin is still `copilot`. No code change.

- Type `/delegate`, or `/copilot:delegate` when another skill holds the name. `/copilot` no longer resolves.
- The template moved to `skills/delegate/models.example.md`; the README's copy command uses the new path.
- Your `~/.config/copilot-delegate/models.md` is unaffected, as are the `copilot-delegate` and `tf-readonly`
  commands and the state in `~/.cache/copilot-delegate`.
- Update any notes, memory files and skills that still say `/copilot`.
- Plan: phase 12 is done and the soak started 2026-12-11; the CLI-engine removal (phase 13) is now 1.3.0.

## 1.1.1

Doc fixes found during the cutover; no code change.

- The skill description now says what the skill is: a background subagent on a model of your choice through
  Copilot, which you can send follow-ups, answer, approve and resume.
- README Install: the copy step uses `[ -e … ] || cp …` (an existing `models.md` is kept and the command exits 0),
  creates the directory with mode 700 and honours `CLAUDE_CONFIG_DIR`.
- The `models.example.md` header reads true both as the template and as the user's copy.
- `SKILL.md` Models: the copy command for when the user wants their own picks, and a fallback when a pick is unknown
  (exit 3) or missing: check `copilot-delegate models`, use the template, and tell the user `models.md` may be out
  of date.
- `SKILL.md` examples whose brief is under `/tmp` pass `--add-dir /tmp`, so the read does not come to the caller as
  `waiting_approval`; substituted reviewer picks use an effort the model supports.
- The plugin and marketplace descriptions match: a subagent on a model of your choice, with the `copilot-delegate`
  and `tf-readonly` commands.
- Plan: rule 7 generalised (memory files found with grep; the `models.md` copy and its rollback; rehearse with a
  scratch `HOME`), and the phase 12 outcomes so far.

## 1.1.0

- The model picks (per-task table, not-recommended list, reviewer roster, per-model review timings) moved out of
  `SKILL.md` into the template `skills/copilot/models.example.md`, dated 2026-12. Copy it to
  `~/.config/copilot-delegate/models.md` and edit it (see the README's Install section); that copy is authoritative,
  and plugin updates never touch it. Without it the template is the default. No code change.
- The review procedure (one read-shell run per family, verifying Gemini's items, how long to wait) stays in
  `SKILL.md`.
- In the plan, the cutover patch releases (phase 12) are now 1.1.x and the CLI-engine removal (phase 13) is 1.2.0.

## 1.0.0

The SDK engine is the default. Runs drive the pinned Copilot runtime through the Copilot SDK; `--engine cli` (the old
`copilot -p` engine) stays as an emergency fallback until the soak ends. Design:
`docs/2026-12-10-sdk-engine-design.md`; upgrade procedure: `docs/upgrade-checklist.md`.

Parity changes (each is in SKILL.md and the design doc):

- **X1** `--allow-shell` is valid with `--tools read` (the shell is offered; the entries join the known reads, each
  keeping its built-in flag allowlist) and `--tools auto` (approved without the judge); it is a usage error with
  `--tools all`.
- **X2** The event stream is `events.jsonl`, compressed to `events.jsonl.xz` after the summary; runs of the CLI
  engine keep `stdout.raw(.xz)`.
- **X3** `models` reports `source: "sdk"`, `multiplier` as a number, and `"unpriced": true` for a model without
  billing data; `source: "cache"` is gone.
- **X4** `interrupt` without `--prompt-file` ends the run `aborted` / `interrupted`; continue it with `resume` or the
  session's next turn.
- **X5** `policies/read-shell.json` is `{"tools": "read", "allow_shell": ["tf-readonly"]}` (it was `tools: edit` plus a
  read-only allowlist). Read runs run in the macOS sandbox and write nothing; the answer is the handoff.
- **X8** `--tools edit` is removed and exits 3 on both engines ("`--tools edit` was removed; use `--tools auto`"),
  for `run`, policy files and `resume --tools`.
- **X9** `--tools all` no longer denies outward actions (`git push`, `gh`, `aws`, `terraform`, publishes) and
  approves every permission kind; only `--deny-shell` and the always-applied exclusions refuse calls. At `read` with a
  shell, the brief starts with the line "You may read with gh, aws and terraform. Do not push, publish, deploy,
  comment or change anything remote; leave that to the caller." A run the CLI engine recorded at `all` resumes at
  the SDK engine's `all` with a warning that outward actions are now allowed.
- **X10** `wait`, `run --wait` and `result` exit 124 on `waiting_input` and `waiting_approval`; `read` runs may pause
  for the caller.
- **X11** Legacy `tools: edit` records, including every old `--policy read-shell` run, resume at `auto` with their
  `allow_shell` as stage-0 approvals and a warning: **an old read-shell review resumes with write capability**.
  `resume --tools read` keeps it read-only. On the CLI engine such a record is refused.

Other changes:

- The default engine is `sdk` for `run`, `resume`, `models` and `doctor` (`--engine` or `COPILOT_DELEGATE_ENGINE`
  still choose). `doctor` now reports a missing or failed engine as a problem by default.
- `--engine cli` accepts `--tools read` (no shell) and `--tools all` only, with their old semantics, and every run on
  it, and its `models` and `doctor` output, carry a warning that it is an emergency fallback and narrower than the SDK engine (its `all` still denies
  outward actions). `--tools auto`, read-shell (`--allow-shell` at `read`) and the SDK-only options exit 3 there.
- `hooks/hooks.json` ships: a `SessionStart` hook runs `bin/copilot-delegate-setup`, which starts the engine install
  in the background when no engine exists, prints nothing and never fails the session.
- SKILL.md is rewritten for the SDK engine: the three levels, the new commands (`send`, `interrupt`, `answer`,
  `approve`, `deny`, `tail`, `doctor`), the waiting states, structured output and context control, and the
  provider strict-mode rules for `--schema`.
- New `tests/live/smoke.py`: the opt-in live smoke suite (`--all`, `--check NAME`, `--vendors M1,M2,…`), and
  `tests/test_skill_doc.py`, which checks SKILL.md against the CLI's options, its size and its examples.
- New `docs/upgrade-checklist.md` and `docs/2026-12-10-sdk-engine-design.md`.
- Fixed: GPT models send `apply_patch` arguments as raw patch text, which the `preToolUse` hook denied as a policy
  error, so they could not write at `auto` or `all`. The raw text is now read as the patch; other tools' non-JSON
  arguments are still denied.

What the rehearsal on a copied state showed (plan §2 rule 6): no record is lost. The release candidate refuses an
unadopted state until `doctor --adopt-state`, then reads, settles, resumes and prunes the old records; the old skill
reads, gc's and continues conversations after SDK turns. Two behaviours change: an old `tools: edit` run resumes at
`auto` (X11), and the old skill, if it resumes an SDK `auto` run (it does not know `auto`), offers only the read tools
and the run's `--allow-shell` list, so it is narrower, never wider. Known limitations stay as recorded in the design
doc.

## 0.11.0

SDK engine, phase 10: structured output and context control on `--engine sdk`. The CLI engine stays the default and
is unchanged; it refuses the three new options (exit 3).

- `--schema FILE` (also the policy-file field `schema`): a JSON Schema for the final answer, limited to `type`,
  `properties`, `required`, `items`, `enum` and `additionalProperties`. Any other keyword, a malformed schema or an
  unreadable file exits 3 before the run starts. The schema is kept in `run.json` and sent with the first message,
  every `send --mode enqueue` turn, the `interrupt --prompt-file` continuation, the follow-up and resumed turns, never
  with a `send --mode immediate` message.
- The last answer message is checked against the schema. A match fills `structured` (the parsed value) and
  `structured_file` (`structured.json` in the run directory). An answer that is not JSON, or does not match, ends
  the run `failed` / `schema_mismatch` (exit 2) with `answer.md` kept and the reason first in `error`.
- `--system-file FILE` (policy field `system_file`): its text is appended to the system message. An empty or
  unreadable file exits 3.
- `--instructions-dir DIR` (repeatable; policy field `instructions_dirs`, merged with the flags): extra
  custom-instruction directories, read in the `.github/instructions/*.instructions.md` format (a directory without
  such a file gets a warning). A path that is not a directory, an empty path, or the flag together with
  `--no-instructions` (the runtime then loads none) exits 3.
- With `--schema`, a blank final answer is `schema_mismatch`, and an empty first turn gets the follow-up (which
  carries the schema) also when it changed files. A schema with `NaN`/`Infinity`, or an answer number too large to
  represent, is refused (exit 3 and `schema_mismatch`).
- `resume` re-applies the recorded schema, system text, instruction directories and `--no-instructions`, also when
  the files have changed or gone since. Each `--session` turn takes its own.

## 0.10.0

SDK engine, phase 9: caller decisions and the `auto` level on `--engine sdk`. The CLI engine stays the default and
is unchanged.

- `--tools auto` on the SDK engine: the runtime's assisted mode. Our rules decide first (`--deny-shell`, the
  self-control deny, `--allow-shell`); the rest goes to the runtime's judge, and only its `approve` runs a call
  without the caller. Anything else (`requireApproval`, a failed, excluded, skipped or missing assessment) waits for
  the caller, with the judge's status and explanation in the pending record.
- **The temporary rule of 0.5.0 is gone:** a call the rules cannot decide at `read` (and one the judge does not
  approve at `auto`) now waits for the caller instead of being denied at once. The run's state is
  `waiting_approval`; the pending calls are listed in `approvals` (`id`, `tool_call_id`, `tool`, `target`,
  `command`, `detail`, `agent_id`, `stage`, `rule_reason`, `judge`, `deadline`).
- New `approve RUN_ID --id AID` and `deny RUN_ID [--id AID] [--reason T]`: print `{run_id, approval_id, verdict,
  state}`. `approve` needs `--id`; `deny` without `--id` acts on the only pending approval. The reason of a `deny`
  is the model's feedback. Exit 3 for an unknown id, nothing pending, several pending without `--id`, or an
  approval already resolved (also an answer after its deadline, which resolves it as a timeout).
- `--approval-timeout S` (default 600, never past the run's deadline minus 60 s; also a policy-file field): an
  approval with no answer by then is denied with feedback and recorded with `stage: "timeout"`. Each pending call
  waits its own timeout. With under 60 s of the run left a call is denied at once.
- New `--ask` (SDK engine only; exit 3 on the CLI engine): offers `ask_user` at every level. A question sets
  `waiting_input` and is shown as `question` (`id`, `text`, `choices`, `allow_freeform`, `deadline`). New
  `answer RUN_ID (--text T | --choice N | --prompt-file F) [--id QID]` prints `{run_id, answered, question_id,
  state}`; `--choice` counts from 1; a freeform answer is accepted also when the question offers choices. Exit 3
  for no pending question, an unknown id, an invalid choice or a question already resolved.
- `--ask-timeout S` (default 300, never past the run's deadline minus 60 s; also a policy-file field): an
  unanswered question gets the answer "No answer from the caller. Decide yourself, state the assumption in your
  final answer, and do not ask again." and a warning; after one such timeout, or after five questions, later
  questions get it at once. `summary.questions` lists each one with `answered_by` (`caller`, `timeout`, `auto`).
- `wait`, `run --wait` and `result` return at once (exit 124) while a run waits for the caller; `status` (exit 0)
  shows `question`, `approvals` and `pending_kinds`. With both pending the state is `waiting_approval`.
- `stop`, `interrupt` and the run deadline first resolve what is pending: the question gets the timeout answer and
  the pending approvals are denied ("run stopped", "run interrupted", "the run reached its deadline").
- `resume --tools LEVEL` may only narrow the recorded level (`all` → `auto` or `read`, `auto` → `read`); a wider
  level exits 3. A run recorded at the removed `--tools edit` (an old read-shell run) resumes on the SDK engine at
  `auto` with its `allow_shell` and a warning, or at `read` with `--tools read`.
- `--tools edit` on the SDK engine exits 3 and points at `--tools auto`.
- A write request that names its file twice is one target, so its verdict is reused for the same tool call.

## 0.9.0

SDK engine, phase 8: the control channel, `send` and `interrupt` on `--engine sdk`. The CLI engine stays the default
and is unchanged.

- New `send RUN_ID --prompt-file F [--mode immediate|enqueue] [--request-id ID]`: `immediate` (the default) steers
  the message into the running turn (or runs it as a turn of its own when the session is idle); `enqueue` runs it as
  the next turn once the current one is idle. Prints `{run_id, request_id, accepted, mode, message_id, queued,
  state}`.
- New `interrupt RUN_ID [--prompt-file F] [--request-id ID]`: aborts the running turn. With a message the run
  continues with it; without one it ends `aborted` / `interrupted` with the conversation saved, and `resume` or the
  session's next turn continues it. Queued messages are dropped and listed in `summary.control` with
  `dropped: true`, also on `stop`.
- A request id (1–64 of `A-Z a-z 0-9 . _ -`) makes a retry safe: the same request gets the stored reply, also after
  the run ended; another request under a used id exits 3. Exit 3 for a run that is not active, a CLI-engine run or
  an empty message; exit 1 when the run's supervisor does not reply within 15 s.
- A run ends only once every message sent to it has been confirmed by the runtime and answered.
- Still not on the SDK engine (exit 3): `--tools auto` (0.10.0).

## 0.8.0

SDK engine, phase 7: live progress on `--engine sdk`. The CLI engine stays the default and is unchanged.

- `status RUN_ID` on an active SDK-engine run adds `progress`: `phase` (`starting`, `model`, `tool`, `idle`),
  `turn`, `current_tool` (`name`, `target`, `since`), `tool_calls`, `text_tail` (the last streamed text), `queued`,
  `question`, `approvals` and `updated`. It is rewritten at most once a second and never lags the run by more.
- New `tail RUN_ID [--since N] [--wait S]`: the run's events from number `N` on, one line each (`n`, `at`, `kind`,
  `text`), with `next` for the following call and the current `progress`. `--wait S` waits up to `S` seconds for a
  new listed event while the run is active. SDK-engine runs only (exit 3 on a CLI-engine run).
- In `progress` and `tail`, an `apply_patch` call shows the files its patch names and a search shows its paths.
- Streaming deltas reach only `progress.json`, never `events.jsonl`.
- Still not on the SDK engine (exit 3): `--tools auto` (0.10.0).

## 0.7.0

SDK engine, phase 6: `--isolate` on `--engine sdk`, and gc of what the SDK engine leaves. The CLI engine stays the
default and is unchanged.

- `run --isolate`, `run --session NAME --isolate` and `resume` of an isolated run work on the SDK engine: the session
  works in the clone, `apply_cmd` (and `session_apply_cmd` for a session) brings the changes into your checkout. At
  `--tools read` the read sandbox and its git grants are taken for the clone.
- `gc` also trims the home shared by `models` and `doctor` (`models-home`: runtime logs and conversations) and the
  call directories a killed `models` or `doctor` call left in `sdk-calls/`, once past `--older-than` and never
  younger than an hour. This applies to both engines.
- A pruned SDK-engine run also loses `control/`, `progress.json` and `waiting.json`.
- With `--isolate`, a `--deny-path` inside your checkout is also denied at its copy in the clone (both engines), and
  an empty `--cwd` directory is created in the clone.
- Still not on the SDK engine (exit 3): `--tools auto` (0.10.0).

## 0.6.0

SDK engine, phase 5: follow-ups, `--session` and `resume` on `--engine sdk`. The CLI engine stays the default and is
unchanged.

- `run --session NAME` works on the SDK engine. Every turn after the first resumes the session's conversation in a
  new runtime with the turn's own options, all passed again (`context_tier` only with `--long-context`); the
  supervisor exits between turns. A turn that saved no conversation (a start-up gate, an unknown model, or a session
  created but never sent to) is not adopted, so the next turn starts a new one.
- `resume RUN_ID` works on the SDK engine (`--engine sdk` or `COPILOT_DELEGATE_ENGINE=sdk`) for runs of either engine,
  so a CLI-engine conversation can be continued on the SDK engine. Resume runs on the engine you choose, whatever
  engine recorded the run; options that engine cannot run are refused (exit 3): a `--tools edit` record on the SDK
  engine (until 0.10.0), `--isolate` on the SDK engine (until 0.7.0), and `--tools read` with `--allow-shell` on the
  CLI engine.
- On resume the permission mode a resumed history may restore (`allow-all`, `assisted`) is cleared and the level's
  mode is set again; the run fails with `engine_mismatch` (exit 2) if the runtime does not report it. Pending work of
  the last run is never continued.
- The automatic follow-up now runs on the SDK engine, in the same live session, under the CLI engine's rules (empty
  answer, no changed files, at least 60 s of the timeout left; `--no-followup` turns it off).
  A sandboxed run's check runs no git on the host: its changes count as unknown, and the follow-up is sent.
- A restored git config that the run replaced with a link is removed and written anew, never through the link.
- Usage is sampled after create or resume, at every idle, before the follow-up and before an abort; each run's
  `premium_requests` is its high-water mark minus its own baseline (the runtime's total includes earlier runs of the
  conversation). A session's `premium_total` adds each SDK turn's usage.
- Still not on the SDK engine (exit 3): `--tools auto` (0.10.0), `--isolate` (0.7.0).

## 0.5.0

SDK engine, phase 4b: one run end to end on `--engine sdk` (or `COPILOT_DELEGATE_ENGINE=sdk`) at `--tools read` and
`--tools all`. The CLI engine stays the default and is unchanged.

- `run`, `wait`, `result`, `status` and `stop` work on SDK-engine runs. The supervisor runs in the engine's Python,
  starts the pinned runtime, passes the start-up gates (versions, account, the model against the model list, and
  for a sandboxed run the host's sandbox support), creates the session with a fixed id and checks the permission
  mode the runtime applied, sends the brief, and records every session event (never a streaming delta) as it came
  off the wire in `events.jsonl` (compressed to `events.jsonl.xz` at the end), with our own decision, usage and
  error records. Every stage has a time limit; `stop`, the run's timeout and a crashed or hung runtime all end the
  run and stop the runtime's process group.
- `--tools read` runs inside the runtime's sandbox (every flag explicit: the cwd, `--add-dir`, the run's inputs,
  session state, git config and the plugin's `bin/` read-only, the run's `tmp/` writable, `--deny-path` denied,
  outbound network allowed). `sandbox_read_paths` in the user config (default `~/.config/gh`, `~/.aws`) widens what
  it may read; a relative entry, `/`, your home directory or one of its ancestors is an error (exit 3). Git data
  outside the roots (linked worktrees, submodules, alternates) is granted read-only. Git gets its own config file
  (`user.*`, `core.quotepath`, `core.autocrlf`, `diff.renames`, `log.*` except `log.showSignature`, `color.ui`) and
  command-scope hardening (`safe.bareRepository=explicit`, `core.fsmonitor=false`, `core.hooksPath=/dev/null`,
  `core.pager=cat`, `log.showSignature=false`, `format.pretty=medium`). With `--allow-shell` the shell is offered
  at `read`, and the brief starts with the read-only rule. The read sandbox supports macOS only; when the runtime
  reports it unsupported the run fails with `sandbox_unsupported` (exit 2) and never runs unsandboxed. `--sandbox`
  adds nothing at `read`.
- Tool calls are decided by `lib/policy.py` through the `preToolUse` hook and the permission handler. **Temporary
  rule: undecided calls at `read` (anything that would go to the caller) are denied with feedback to the model**,
  until caller approvals arrive in 0.10.0.
- New summary fields on SDK-engine runs: `engine`, `sdk_version`, `cli_version`, `account`, `turns`, `control`,
  `questions`, `auto_decisions`, `interrupted`, `structured`, `structured_file`, `events_file`, and at `read`
  `sandbox_read_paths` and `sandbox_git_grants`. `events_file` is the run's event stream; it is compressed right
  after the summary is written, and once that has happened it is at `events_file` + `.xz` if the named file is
  gone (summaries read afterwards name the `.xz` file; if compression fails the raw file stays and is named).
  `doctor` fills its `sandbox` section.
- Not yet on the SDK engine (exit 3): `--tools auto` (0.10.0), `--session` and `resume` (0.6.0), `--isolate`
  (0.7.0). `--tools edit` is not an SDK-engine level. No follow-up turn is sent yet (0.6.0).

## 0.4.1

Tests only: two flakes on the slow hosted runners.

- `test_policy_differential`: the two runs of a command (exit 0 and 1) run concurrently and share the stub
  directory. The second could find a stub the first had created but not yet written and made executable, skip
  creating it and run it, so bash ran nothing and the expected execution was missing. Stub creation is now
  serialized.
- `test_sdk_engine.Gates.test_hangs_are_bounded`: the bound was the whole subprocess's time, the timeout plus a
  fixed 2 s for the interpreter's start-up and the SDK import, which a loaded runner exceeds. The engine's `main()`
  is now timed inside its own process and must stay within the timeout plus 1 s; the subprocess timeout still
  catches a real hang.

## 0.4.0

SDK engine, phase 4a: the event analysis, not yet wired to any command (the CLI engine is unchanged).

- `lib/sdk_events.py` (stdlib only): `analyse_sdk` and `decide_state_sdk` derive every summary fact of an SDK-engine
  run from `events.jsonl` (answer, models, tool calls, commands, denials, decisions, subagents, disabled tools,
  premium requests as the high-water mark minus the baseline, interrupts, questions, control requests); the `tail`
  digest; the throttled, atomic `progress.json` writer.
- Synthetic SDK event fixtures (`tests/fixtures/sdk/`, built by `tests/tools/make_sdk_fixtures.py`) and
  `tests/test_sdk_events.py`, including a parity check against the CLI engine's analyser on the CLI fixtures.

## 0.3.0

Adds `lib/policy.py`, the tool-call policy the SDK engine will use (shell parser, decision functions, the
`preToolUse` hook, the permission handler and pending approvals). Nothing calls it yet: behaviour is unchanged.

## 0.2.0

`models` and `doctor` on the SDK engine (`--engine sdk`, or `COPILOT_DELEGATE_ENGINE=sdk`). Runs still use the CLI
engine.

- `models --engine sdk [--refresh]` starts the engine's pinned Copilot runtime (through `lib/runtime_shim.py`, in its
  own session, with a dedicated home under the state directory, never `~/.copilot`) and lists the models:
  `{models: [{id, name, multiplier, category}], cached_at, source: "sdk", cached}`. `multiplier` is a number; a model
  without billing data has no `multiplier` and `"unpriced": true` instead (never `0`, which is a real price). The
  list is cached for 24 hours per account and engine, and the cache is served only after the runtime has confirmed
  the account. The call is bounded at 30 s end to end, stopping the runtime included. A cache file that cannot be
  read is refetched.
- Before anything else, every SDK-engine call checks the SDK, runtime and protocol versions against the pin
  (`engine_mismatch`) and that Copilot is logged in as the expected account with a user login (`account_mismatch`);
  either failure exits 2 with `{error, failure_reason, kind: "engine"}`. No account recorded and no Copilot login to
  record it from exits 3. Without a complete engine the installer is started and the command exits 1 with
  `kind: "setup"`.
- The runtime gets a cleared environment: `HOME`, `USER`, `PATH` (the plugin's `bin/` first; relative entries and
  entries inside the run's roots or tmp dropped), `LANG`, `TERM`, `TMPDIR`, `COPILOT_HOME`,
  `NODE_DISABLE_COMPILE_CACHE=1`, the pager and prompt variables, `COPILOT_BASH_PATH=/bin/bash` and
  `COPILOT_DISABLE_LOGIN_SHELL_ENV=1`, plus what the SDK adds (`COPILOT_HOME`, `COPILOT_RUNTIME_PROCESS_FILE_LOGGING`).
  A token variable in it stops the call before the runtime starts.
- `doctor --engine sdk` also starts the runtime and runs the same checks (`runtime`: version, protocol and the login it
  reports). A missing account, or a last Copilot login that is not the expected account, is now a problem with
  `--engine sdk` (a warning with the CLI engine).
- `--env` and policy `env` take variable names only: an entry such as `NAME=value` is refused (exit 3) and never
  echoed or saved.
- `--env` and policy `env` refuse, on every engine, `COPILOT_SDK_AUTH_TOKEN` (like the other token variables), any
  other `COPILOT_*` or `GITHUB_COPILOT_*` name except the ones the wrapper sets itself (`COPILOT_HOME`,
  `COPILOT_BASH_PATH`, `COPILOT_DISABLE_LOGIN_SHELL_ENV`, `COPILOT_DELEGATE_RUN`; the wrapper's value, or on the
  CLI engine its absence, wins), and `CDPATH`, `BASH_ENV` and `ENV` (exit 3). `resume` checks a run's saved names
  again: a run recorded by 0.1.0 with a name now refused exits 3. The CLI engine's Copilot never gets a token
  variable, whatever was passed.
- `doctor` compares the last login's host with the account's ignoring case and a trailing `/`, as the gates do.

## 0.1.0

Engine cache and setup for the coming Copilot SDK engine. Runs still use the CLI engine; nothing is downloaded unless
you run the setup.

- `copilot-delegate-setup --wait` installs the SDK engine: a venv with the pinned `microsoft-copilot-sdk` 2.0.9
  (`requirements.lock`, every artifact hashed and checked) and the SDK's pinned Copilot runtime 1.0.122, whose
  manifest hash is checked against `lib/engine_pin.json`. It uses `uv` when it is on PATH, else `python -m venv` and
  pip. The engine lives in `~/.cache/copilot-delegate/engine/<hash>/` (`COPILOT_DELEGATE_ENGINE_DIR` overrides),
  never in the plugin directory; the hash covers both pin files, the Python version, the platform and the
  interpreter. One install runs at a time; an interrupted install is never taken as complete; a failed one writes
  `setup-failed.json` and is retried after 1 min, 10 min, then 1 h. Without arguments the command is the future
  SessionStart hook: it returns at once, prints nothing and never fails (no hook ships before 1.0.0).
- New `doctor [--engine cli|sdk] [--set-account LOGIN [--host H]] [--adopt-state]`: Python, plugin version, engine
  (complete, installing, failed setup with its log), SDK and runtime versions, the expected account and where it
  came from, token variables set in your shell (never passed on), and problems; exit 1 when there is a problem.
  `--adopt-state` adopts a state directory that already holds runs; it needs `COPILOT_DELEGATE_STATE` set to that
  directory explicitly.
- User config `~/.config/copilot-delegate/config.json` (`COPILOT_DELEGATE_CONFIG` overrides; file 0600): the expected
  Copilot account, recorded from Copilot's last login the first time `doctor` finds none and never overwritten
  (`doctor --set-account` changes it), and `sandbox_read_paths` (default `~/.config/gh`, `~/.aws`) for later
  releases.
- `gc` also removes engines of other pins or Pythons that nobody holds and nobody used for 14 days
  (`engines_removed`, present only when one was removed).

## 0.0.3

- Docs only: the plan's Release CI paragraph describes one suite job per event (3.11 on pull requests, 3.15 after a
  merge) and tagging by the Release workflow after CI succeeds.

## 0.0.2

- Tests only: the two leftover-cleanup tests no longer assume that `/bin/sleep` hides its environment from `ps -E`
  (it does locally, but the hosted macOS runner showed it). The sleeper now runs without the test directory in its
  environment, so the tests exercise discovery by descendant on every machine.
- Tests only: `Resumes.test_running_runs_and_a_second_resume_are_refused` waits until the resumed run's Copilot
  has started before stopping it. Under load the stop could land first, and that run then never reached Copilot.
- Docs: the plan's Release CI paragraph says which Python versions CI runs the suite on (3.11 on pull requests,
  3.11–3.15 after a merge).

## 0.0.1

First release as a plugin, on the existing Copilot CLI engine. Behaviour is unchanged apart from paths:

- `copilot-delegate` and `tf-readonly` are bare commands (the plugin's `bin/` is on PATH while it is enabled).
- `--policy NAME` without a `/` names a built-in policy (`--policy read-shell`); a policy file needs a path with a
  `/`. The `read-shell` policy no longer adds a directory: pass `--add-dir` for directories outside the cwd.
- The launcher picks a Python 3.11–3.15 and reports a JSON error (`kind: "setup"`) when there is none.
- `run.json` and `session.json` carry `format_version` (2; absent means 1) and `run.json` carries `engine`
  (`cli`). A record of a newer format or an unknown engine is still read when finished; an unfinished one is never
  settled (`result`, `wait` and `stop` exit 3; `status` shows `unknown`); no such record is modified (`resume` exits
  3, `stop` on a finished one does nothing, `gc` leaves it alone).
- The state directory must be adopted: a directory that already holds runs but no `state-adopted.json` is refused
  (exit 1, `kind: "state"`); an absent or unused one is adopted on first use.
- Licensed under AGPL-3.0-or-later.

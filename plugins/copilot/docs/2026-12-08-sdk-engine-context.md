# copilot-delegate on the Copilot SDK: context pack for planning

Date: 2026-12-08. This collects what the planner and the acceptance-criteria writer need. It is not a design:
the plan decides.

## Goal

Replace how `copilot-delegate` drives Copilot. Today each run launches `copilot -p … --output-format json` and parses
its JSONL output. The new engine drives a Copilot runtime through the **Copilot SDK** (`microsoft-copilot-sdk`, Python,
JSON-RPC over stdio). The aim is to keep everything the skill does today and add:

1. **Mid-run messages**: `send RUN_ID` to steer the running turn (`mode="immediate"`) or queue the next one
   (`mode="enqueue"`).
2. **Interrupt**: abort the current turn without killing the run; the session stays usable.
3. **Questions from the model**: Copilot's ask_user reaches the caller (Claude), who answers with
   `answer RUN_ID`, with a default or timeout so a run never hangs.
4. **Policy in code**: a `preToolUse` hook plus a permission handler replace `--allow-tool`/`--deny-tool` prefix
   rules. This covers `git -C`, `sh -c` wrapping, `>` redirection, and refusing edits in read-only runs. The
   `tf-readonly` wrapper and the "do not modify files" brief line may become unnecessary.
5. **Structured output**: an optional JSON Schema per run (`response_schema`), for reviews.
6. **Context control**: `system_message` append (maybe `customize`), `skip_custom_instructions`, and
   instruction directories.
7. **Live progress**: current tool and streamed text visible through `status` / a tail command.

## Decisions already made by the user

- **Use the SDK, not hand-rolled JSON-RPC.** The SDK is the supported contract, handles protocol details, and
  pins a matching CLI. The original "stdlib only" rule is dropped for the engine.
- **Keep using the user's own Copilot login** (account `<copilot-login>`). Never pass a token.
- **Verify with spikes before planning** (done; see the spike results doc).

## Evidence

- `docs/2026-12-08-rpc-engine-spike-results.md`: all checks, raw-RPC and SDK reruns, findings.
- `docs/spike-2026-12-08-rpc/` (not published): runnable spike scripts (`sdk_spike.py`, `sdk_rest.py`, `sdk_t9.py`, `hooks.py`, …)
  and JSON results. The SDK venv used was `pip install microsoft-copilot-sdk==2.0.9`, Python 3.15.
- SDK source: https://github.com/github/copilot-sdk (`python/copilot/client.py`, `session.py`,
  `_generated/rpc.py`, `_generated/session_events.py`).

## Current implementation (what must keep working)

Read `SKILL.md` (the user-facing contract) and `docs/2026-10-01-copilot-delegate-design.md` (the design), plus the
later designs in `docs/` (gc/prune, session continue, supervisor watchdog, run-end compression).

- **Code:** `lib/copilot_delegate.py` (~2,100 lines, stdlib); `bin/copilot-delegate`; `policies/read-shell.json`;
  `bin/tf-readonly`.
- **Tests:** `tests/` (~4,500 lines, unittest). They use `tests/fake_copilot.py` (a fake CLI that replays the JSONL
  fixtures in `tests/fixtures/`) and run supervisors for real.

Behaviour to keep (feature inventory):

- **Commands:** `run`, `run --session`, `resume`, `wait`, `result`, `status`, `stop`, `models`, `gc`. Each prints
  one JSON object.
- **Exit codes:** `0`, `1`, `2`, `3`, `124`.
- **Options:** `--model`, `--effort`, `--tools read|edit|all`, `--allow-shell`, `--deny-shell`, `--cwd`,
  `--add-dir`, `--isolate`, `--session`, `--env`, `--subagents on|off`, `--long-context`, `--no-instructions`,
  `--timeout`, `--no-followup`, `--sandbox` (with `--deny-path`), `--policy FILE.json`. Flags win over the policy
  file; lists merge.
- **Always applied:**
  - cleared environment (`env -i` plus allowlisted names) and a dedicated `COPILOT_HOME` per run/session, made
    by `prepare_home` (identity copied, no trusted folders);
  - `includeCoAuthoredBy: false`;
  - repo hooks, workspace MCP servers and skills not loaded;
  - built-in MCPs disabled;
  - no ask_user;
  - outward commands denied (`git push`, `gh`, `aws`, `terraform`, `kubectl`, `npm publish`, `yarn npm`);
  - the outward-action line prepended to the brief.
- **Run lifecycle:**
  - a detached `_supervise` process per run (`start_new_session`);
  - a run marker in the environment of everything Copilot starts, used to stop all of it at the end;
  - the six-hour supervisor watchdog;
  - the lost-supervisor settle path, run by `status` / `wait` / `result` / `gc`.
- **Results:**
  - `summary.json` with `state` (`done` / `failed` / `aborted` / `timeout`), `failure_reason`, `warnings`,
    `denied`, `model_fallback`, `subagents`, `commands`, `files_changed`, `diff_file`, `answer_file`,
    `messages_file`, `premium_requests`, `followup`, `undo_cmd`, `apply_cmd`, `session_patch`;
  - the raw event stream kept and compressed (`stdout.raw.xz`).
- **Git snapshots:** before and after a run (in place), or in an `--isolate` clone that returns a patch.
  Submodule warning.
- **Follow-up:** one follow-up asking for the final answer when a run ends with no answer, while at least 60 s
  of the timeout are left.
- **Content-filter detection** and **invalid model/effort detection** (exit 3).
- **Sessions:** multi-turn `--session NAME`; `resume RUN_ID`; continuing after an interrupted turn.
- **gc:** prune after 7 days, purge after 180; archived sessions.

## Spike findings the plan must respect

- **Runtime:**
  - `RuntimeConnection.for_spawned_stdio(path=None|"copilot", env=<cleared env>, working_directory=…,
    base_directory=<dedicated COPILOT_HOME>)`.
  - `CopilotClient(mode="coding-agent", github={"use_logged_in_user": True})`. Never `mode="empty"`: it sets
    `COPILOT_DISABLE_KEYTAR=1` and loses the login. Never in-process: it has no crash isolation.
  - `path=None` uses the SDK's pinned CLI (2.0.9 pins **1.0.122**, cached under
    `~/Library/Caches/copilot-sdk/cli/`); the installed CLI is 1.0.114.
- **Auto-approval changes between CLI versions:** under 1.0.114, `ls`, `echo` and `date` were auto-approved;
  under 1.0.122 they reach the permission handler. Pin the CLI, and do not depend on which calls it auto-approves.
- **Hooks:**
  - `preToolUse` sees every tool call, auto-approved ones included. It can `deny` (the model sees the reason),
    rewrite arguments (`modifiedArgs`) and add context.
  - **A hook `allow` bypasses the permission handler entirely.** Return `allow` only on purpose.
  - A hook that raises returns no output: the call falls through to the permission handler.
  - `postToolUse` `modifiedResult` replaces what the model sees.
- **Shell permission requests:**
  - Use `commands[].identifier` (normalised: `git -C . log` → `git log`; `sh -c …` → `sh`), `commands[].read_only`,
    `has_write_file_redirection`, `possible_paths`.
  - The top-level `read_only` is always null.
- **File reads** in an untrusted working directory send `read` permission requests.
- **Steering:** `session.send(prompt, mode="immediate")` during a tool call is obeyed in the same turn.
- **Abort:** `session.abort()` ends the turn (events `abort`, `model.turn_failed`, `session.idle`); later turns work.
- **Resume:** `client.resume_session(id, …)` in a new runtime continues a conversation created by
  `copilot -p --session-id`, so old sessions and runs stay resumable. **Instruction and permission settings must
  be passed again on resume.**
- **Premium requests:** `session.rpc.usage.get_metrics()` → `totalPremiumRequestCost`. The event field is private
  in 2.0.9; do not use it.
- **ask_user:** `interaction={"on_user_input_request": fn}` receives `{question, choices, allowFreeform,
  requestId}` and returns `{answer, wasFreeform}`.
- **Structured output:** `send(..., response_schema=schema)` returned schema-valid JSON.
- **Context:**
  - `instructions={"skip_custom_instructions": True}` replaces `--no-custom-instructions`.
  - `system_message={"mode": "append", "content": …}` works.
  - `customize` has sections (`identity`, `tone`, `code_change_rules`, `safety`, `custom_instructions`,
    `last_instructions`, …); it is untested.
- **Errors the SDK handles:**
  - an unknown server→client request gets `-32601`;
  - a permission handler that raises answers `user-not-available`;
  - unknown event types parse as `UNKNOWN`.
- **CLI flags that map to SDK options:**
  - `--available-tools` / `--excluded-tools` → `tools.available_tools` / `tools.excluded_tools`;
  - `--add-dir` → `filesystem.additional_directories`;
  - `--reasoning-effort` → `inference.reasoning_effort`;
  - `--context long_context` → `inference.context_tier`;
  - `--disable-builtin-mcps` → `mcp.disabled_servers`, to be confirmed by R6;
  - co-author trailer → `git.coauthor_enabled=False`;
  - repo hooks → `hooks.enable_repository_hooks=False`;
  - sandbox → `permissions.sandbox` (`SandboxConfig`);
  - `--allow-tool` / `--deny-tool` → our hook and handler.

## Remaining verification (R1–R7, `sdk_rest.py`)

| # | Check | Result |
|---|---|---|
| R1 | `write` permission requests (create/edit tool) | PASS (the test flagged its own untracked `secret.txt`). Fields: `fileName`, `diff`, `fileEdits` (before/after), `newFileContents`, `intention`, `canOfferSessionApproval`. Reject leaves the tree unchanged; approve writes both files |
| R2 | Hook `permissionDecision: "ask"` | PASS: the permission handler gets a `kind: "hook"` request (`tool_name`, `tool_args`, `hook_message`) and decides. A reject there refused both `git status` and `view` |
| R3 | Subagents | PASS: `subagent.started` reports `agent_name: explore`, `model: claude-haiku-4.5`, `model_selection_source: SESSION_INHERITANCE` (the home's `subagents.agents.<name>: inherit` from `build_settings`). `preToolUse` fires inside the subagent with `agentId` and `agentType`, and a hook `deny` stopped the subagent's `bash`. Its file read reached the permission handler |
| R4 | `permissions.sandbox` (`SandboxConfig`: enabled, `allowBypass: false`, `deniedPaths: [secret.txt]`) | PASS: `cat secret.txt` was refused, `touch` outside cwd got "Operation not permitted", `touch` inside cwd worked |
| R5 | `tools.available_tools = READ_TOOLS` | PASS: no shell tool offered; the model answered NO-SHELL |
| R6 | MCP servers in an SDK session | Info: `servers: []`, no built-in MCP loaded by default (`mcp3pEnabled: true`). Keep `mcp.disabled_servers` as a guard anyway |
| R7 | Invalid model / effort | An unsupported effort fails `create_session` with JSON-RPC -32603 and a clear message. An **unknown model is accepted by `create_session`**; the turn then emits `session.error` ("Model … is not available", `error_type: query`) and goes idle with no answer. Validate the model against `models.list` before creating the session, and map `session.error` to exit 3 |

## Open questions for the plan

- **Packaging:** venv inside the skill (`~/.claude/skills/copilot/.venv`) vs `uv run --with`. How `bin/copilot-delegate`
  finds it. Pinning the SDK version, and the upgrade procedure (rerun the spike as a regression check).
- **CLI version:** use the SDK's pinned CLI or the installed one; what happens when they differ; what `models` uses.
- **Migration:** a flag (`--engine sdk|cli`) with the old engine kept until the new one passes everything, or a
  direct switch. Compatibility of existing runs, sessions and gc records.
- **Supervisor:** becomes an asyncio SDK client. Control channel for `send` / `interrupt` / `answer` (per-run unix
  socket vs inbox directory). What a `--session` supervisor does between turns (exit, and resume next turn).
- **Policy model:**
  - how `--tools read|edit|all`, `--allow-shell`, `--deny-shell`, `read-shell.json` and `tf-readonly` map onto
    the hook and handler;
  - the default for unlisted shell commands at each level;
  - how refusals still appear in `denied`.
- **What replaces JSONL parsing:** `analyse()`, `decide_state()`, content-filter and no-answer detection,
  `commands`, `subagents`, `model_fallback`, all fed from SDK events; and what is stored in place of `stdout.raw`.
- **ask_user:**
  - today it is disabled (`--no-ask-user`); should it be on by default;
  - what happens with no caller: a timeout, then a default answer or "decide yourself";
  - how Claude learns a run is waiting (state `waiting_input` in `status` / `wait`).
- **Tests:** replacing `fake_copilot.py`; options are a fake JSON-RPC runtime via `path=`, or the SDK's replay
  proxy (`python/test_replay_proxy.py` in the SDK repo). Plus a small live smoke suite with a cheap model.
- **SKILL.md changes**, and keeping it short.
- **Account safety:** fail closed if the runtime's login is not the expected user.

## Decisions after planning (2026-12-08)

This pack was the input to the plan; the items below were decided afterwards and take precedence over it.

- **Plan:** `2026-12-08-sdk-engine-plan.md` answers every open question above (section 1) and lists the two still
  open for the user (section 10: the `models` multiplier type, and the soak rule).
- **Acceptance criteria:** `2026-12-08-sdk-engine-acceptance.md` (sections A–I); cross-check in
  `2026-12-08-sdk-engine-crosscheck.md`. Parity changes X1–X5 are accepted and documented in the plan (section 6).
- **Distribution** (`2026-12-08-plugin-distribution.md`): the tool ships as a Claude Code plugin from a public
  marketplace monorepo `november-skills` (`plugins/copilot/`), AGPL-3.0, semver per plugin with `copilot-vX.Y.Z`
  tags and a changelog. This replaces the "venv inside the skill" packaging question.
- **Engine location:** `~/.cache/copilot-delegate/engine/<lock-hash>/`, installed by an idempotent `SessionStart`
  hook and lazily by the launcher; no dependency on `uv`; Python ≥ 3.11.
- **Multi-user:** no login, path or directory is hard-coded; the expected login is recorded per user at setup and
  checked strictly on every run. Read "<copilot-login>" above as "the recorded expected login".
- **Installed skill keeps working:** development follows the binding rules in the plan (section 2), with a
  reversible cutover as the last step before the CLI engine is removed.
- **Record format:** `run.json` and `session.json` carry `format_version`.
- **Before the first commit:** personal data is scrubbed and the git history starts fresh.

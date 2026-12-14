# copilot-delegate on the Copilot SDK: design (1.0.0)

From 1.0.0 the SDK engine is the default. It drives the pinned Copilot runtime through the Copilot SDK instead of
`copilot -p`. This document describes the engine as built. The decisions and their history are in
`2026-12-08-sdk-engine-plan.md`, the criteria in `2026-12-08-sdk-engine-acceptance.md`, and the CLI engine (now an
emergency fallback) in `2026-10-01-copilot-delegate-design.md`.

## Components

| Part | Role |
|---|---|
| `bin/copilot-delegate` | Launcher. Picks the first Python 3.11–3.15 and runs `lib/copilot_delegate.py`. |
| `lib/copilot_delegate.py` | The CLI (stdlib only, system Python). Options, run bookkeeping, snapshots, sessions, resume, gc, watchdog, settle, state guard, user config. It spawns one detached supervisor per run with the engine's venv Python. |
| `lib/sdk_engine.py` | The supervisor's SDK side. Start-up gates, session options, the raw event recorder, policy adapters, control channel, metrics. The only module that imports `copilot`. |
| `lib/policy.py` | Shell parser, known-read and remote-write tables, the `Policy` object (hook and permission decisions, pending approvals, decision log). Stdlib only. |
| `lib/control.py`, `lib/sdk_events.py`, `lib/structured.py`, `lib/sandbox_config.py` | Control inbox, event reading and summary analysis, the schema subset, the per-platform read sandbox builder. |
| `lib/engine_setup.py`, `bin/copilot-delegate-setup`, `hooks/hooks.json` | Engine install. The `SessionStart` hook starts it in the background; an SDK command without an engine starts it lazily and exits 1 with `kind: "setup"`. |
| `lib/runtime_shim.py` | Execs the pinned runtime with exactly the environment the engine built (`setsid`, pid file, stderr log). |

The engine lives in `~/.cache/copilot-delegate/engine/<hash>/` (venv, runtime, `engine.json`); the hash covers both
pin files, the Python `major.minor`, the platform and the interpreter. The state directory
(`$COPILOT_DELEGATE_STATE`, default `~/.cache/copilot-delegate`) and the engine sit outside the plugin directory, so
a plugin update never touches a live run. The user config (`~/.config/copilot-delegate/config.json`) holds the
expected Copilot account and `sandbox_read_paths`.

## A run

1. `run` resolves options (flags over the policy file; lists merge), checks the engine and the account, writes
   `run.json` and starts the supervisor.
2. The supervisor starts the runtime through the shim with a cleared environment (no tokens; plugin `bin/` first on
   `PATH`; `COPILOT_DISABLE_LOGIN_SHELL_ENV=1`; at `read`, git hardening through `GIT_CONFIG_*`). Gates run before
   any session exists: the SDK and runtime versions and the protocol must equal the pin (`engine_mismatch`), the
   login must be the expected account (`account_mismatch`), and a sandboxed run needs the host's sandbox support
   (`sandbox_unsupported`). A failed gate costs no premium request.
3. The session is created (or resumed) with options built by one function, `session_options(meta)`, so create and
   resume pass the same instructions, tools, permission mode, hooks, sandbox and schema.
4. A raw tap writes every wire event to `events.jsonl` before the SDK parses it, so nothing is lost. Our own records
   (`copilot_delegate.decision`, `.usage`, `.send`, `.control`, `.question`, `.approval`, …) go to the same file.
5. When the session is idle, the queue is empty and every sent message is confirmed, the supervisor samples usage,
   stops the runtime, takes the post-run snapshot and writes `summary.json`; then it compresses the stream to
   `events.jsonl.xz`.

Between `--session` turns the supervisor exits and the next turn resumes the conversation in a new runtime. While a
caller decision is pending the supervisor stays alive.

## Tool levels and the policy

The level is `--tools` (or the policy's `tools`); without one a run is at `auto`, and a `--session` turn keeps the level
of the turn it continues, resolved under the session lock (only the level: a `--policy read-shell` turn's shell is not
carried over). `resume` keeps the run's recorded level. The CLI engine has no `auto`; its default is `all`, and a
session whose last turn ran at `auto` needs an explicit `--tools` there.

| Level | Mode | Tools | Who decides |
|---|---|---|---|
| `read` | `manual` | view, grep, rg, glob, web tools; shell only with `--allow-shell` (`--policy read-shell`); no write tools | The OS sandbox (macOS) makes every local write outside the run's tmp fail, so known local commands run; known remote mutations are denied, known remote reads approved, every other command goes to the caller. Path tools outside the run's roots go to the caller. |
| `auto` | `assisted` | everything but the always-excluded tools | Rules first (`--deny-shell`, the self-control deny, `--allow-shell`, and file reads inside the run's roots: the cwd, the whole clone with `--isolate`, `--add-dir` directories and the run's own files), then the runtime's judge; only its `approve` runs a call, anything else goes to the caller. |
| `all` | `manual` | everything but the always-excluded tools | Every permission is approved; only `--deny-shell` and the exclusions refuse calls. |

Two places enforce it, with the same parser and decision functions:

- The `preToolUse` hook sees every call. It returns `deny`, no decision, or `ask` (route to the handler), never
  `allow`. An exception in the hook is a deny.
- The permission handler decides each permission request again from the raw command text, never from the
  runtime's `read_only` hints. A disagreement with the hook is a `policy_mismatch` warning.

One lexer reads shell text for every level. At `read`, a permissive extractor built on it finds every simple
command: through pipelines, lists, subshells, groups, loops, `if`/`case` (a case pattern's `)` inside `$(…)` closes
nothing), functions, `VAR=val` prefixes, redirections, `$(…)`, backticks, `<(…)`, heredocs, and what `sh -c` (after
its options), `eval`, `trap`, `env` (`-S` asks), `timeout`, `arch`, `xargs` (stdin's words count as words built at
run time), `find -exec`, `fd -x` and the other wrappers run. Each command is classified, and the text takes the
worst verdict. A rule approval is final, so it is kept simple and certain; when a rule is unsure, the caller decides.

- deny: a known remote mutation (`git push`, `gh pr merge`, `gh api -X POST` or with fields, `gh api graphql` with
  an explicit non-GET method, `aws … delete-*`, `terraform apply`, `kubectl apply` and `helm upgrade` after any
  global options, publishes, `curl -X POST`/`-d`/`-F`/`--json` in any `--next` transfer, …), with or without a
  `--deny-shell` rule, also when a word built at run time stands elsewhere in the command;
- approve: a name on the local command list (coreutils and text tools, `jq`, `yq`, `rg`, `tf-readonly`, shell
  builtins such as `cd`, `export`, `read`, `set`, …; one sorted table, `LOCAL_TOOLS`); a function the text defines; a
  read of an exact known shape on the `gh`, `aws`, `terraform`/`tofu`, `kubectl` and `helm` tables; a known local git
  subcommand; a package manager's local subcommands; an interpreter's version or help (literal words only); `sed`
  whose script has no `e` or `w` command (the script is parsed, filenames never; a script that is all expansion, an
  option after the operand or a separate BSD `-i` suffix that hides the script asks); `awk` whose literal program
  text has no `system`, `getline`, `|` or `>` after `print`/`printf` (an option that might supply a program asks);
  an `--allow-shell` match (never for a known remote write, a secret read or what a wrapper runs);
- caller: every other name (deploy and forge CLIs, environment runners such as `aws-vault exec` or `mise exec`,
  network, database and container tools, task runners, scripts); inline code (`python3 -c`, `node -e`, a heredoc or
  here-string to an interpreter), whatever it does; a secret read; any other use of a table tool; a git subcommand
  that reaches a remote, runs hooks, an editor or a command of its own (`commit`, `rebase`, aliases, …) and any
  `git -c`; a word built at run time in `gh`, `aws`, `terraform`, `kubectl`, `helm` or a package manager, and in git
  except as a double-quoted positional word of a local read other than `grep` or a double-quoted
  `-C`/`--git-dir`/`--work-tree` value (`git show "$sha"` runs; an unquoted `$x` may split, so it asks;
  `git "$op"` and `gh pr view "$n"` ask); a program fed to a shell on stdin that contains an expansion; an
  assignment to a variable that makes a command load code or run a program (`GIT_*`, `PATH`, a pager other than
  `cat`, `LD_*`, …); `printf -v` or `%n`; `rg --pre`, `split --filter`, `sort --compress-program`; a command name
  assembled at run time; `/dev/tcp`; text that is not shell.

At `auto`, only commands in a closed grammar (simple commands joined by separators, plain words, plain redirections)
are approved by an `--allow-shell` rule, each with its built-in flag allowlist; a `cd`, `pushd` or `popd` the
extractor finds outside a tracked `cd P &&` prefix sends the text to the judge. `--deny-shell` matches every command
the extractor finds (its leading words, tool options skipped) and the raw text. Every decision is logged as
`copilot_delegate.decision` and summarised in `auto_decisions`; every deny is in `denied`.

## Caller decisions

A call that needs the caller sets `waiting_approval` and is published in `waiting.json` with an id, the tool, the
target and command, the stage (`rule`, `judge`), the judge's verdict, the agent id and a deadline. `approve --id` and
`deny [--id] [--reason]` resolve it through the control channel; `--approval-timeout` (default 600 s) denies an
unanswered one. With `--ask`, `ask_user` questions set `waiting_input`; `answer` replies, and `--ask-timeout`
(default 300 s) answers for the caller and tells the model to decide. `wait`, `result` and `run --wait` return at
once (exit 124) on either state. `stop`, `interrupt` and the run deadline resolve pending items first.

## Control channel

`send`, `interrupt`, `answer`, `approve` and `deny` write a request file into `<run_dir>/control/`; the supervisor
polls it every 0.25 s, acts, and writes a receipt to `control/done/<request_id>.json`. `send` and `interrupt` are
idempotent by `--request-id`. A command waits up to 15 s for its receipt; an ended run gives exit 3, a run that is
still starting gives exit 1 (retry with the same request id). `send --mode immediate` steers the running turn;
`--mode enqueue` queues a turn that runs after the current one and carries the schema. `interrupt` aborts the turn:
with `--prompt-file` the run continues with that message, without it the run ends `aborted` / `interrupted` and the
conversation stays resumable.

## Accounting and results

`premium_requests` is the high-water mark of the metrics samples (`totalPremiumRequestCost`, taken at the baseline,
every idle, before a follow-up and before an abort) minus the baseline. It is `0` when no message was sent and
`null` with a warning when it cannot be measured. Judge calls at `auto` are not visible in the metrics.

The summary keeps every CLI-engine field and adds `turns`, `control`, `questions`, `auto_decisions`, `interrupted`,
`structured`, `structured_file`, `events_file` and `sandbox_git_grants`. `--schema` checks the turn's last answer
against a small JSON Schema subset; a mismatch is `schema_mismatch`.

## Parity changes in 1.0.0

| # | Change |
|---|---|
| X1 | `--allow-shell` works with `--tools read` (shell offered; entries are approved, except for a known remote write, a secret read or what a wrapper runs) and `auto`; it is a usage error with `all`. |
| X2 | The event stream is `events.jsonl(.xz)`; CLI-engine runs keep `stdout.raw(.xz)`. |
| X3 | `models` reports `source: "sdk"` and `multiplier` as a number; a model without billing data has `"unpriced": true`. |
| X4 | `interrupt` without `--prompt-file` ends the run (`aborted` / `interrupted`); continue it with `resume`. |
| X5 | `policies/read-shell.json` is `{"tools": "read", "allow_shell": ["tf-readonly"]}`; read runs write nothing. |
| X8 | `--tools edit` is removed and exits 3 on both engines, pointing at `--tools auto`. |
| X9 | `all` no longer denies outward actions; the outward constraint line is added to the brief at `read` when a shell is offered. |
| X10 | `wait`, `run --wait` and `result` exit 124 on `waiting_input` and `waiting_approval`; `read` runs in the OS sandbox and may pause for the caller. |
| X11 | Legacy `tools: edit` records (every old read-shell run) resume at `auto`, which can write; `resume --tools read` keeps them read-only. |

`--engine cli` stays as an emergency fallback until the soak ends: `read` without a shell and `all` with their old
semantics (its `all` still denies outward actions; `all` is also its default level), no `auto`, no read-shell, no
SDK-only options, and a warning on every run.

## Known limitations and residuals

- macOS only. `read` and `--sandbox` refuse to start where the host sandbox is missing; Linux is a later milestone.
- `web_fetch` at `read` is not reviewed (accepted caveat). The Keychain stays reachable from sandboxed commands.
- `--deny-shell` is best effort against words a command builds at run time (`$(printf 'g%s' it) push`) at `all`, and
  applies to the
  commands the model submits, not the processes they start.
- At `auto` the judge approves what the brief names: name only what you mean, or use `--deny-shell` for hard limits.
- The runtime appends its own `GIT_CONFIG_*` entries after ours (same values today); a later runtime could override
  them. The upgrade checklist re-checks this.
- A `send` right after `run` can exit 1 while the runtime is still starting (over 15 s); retry with the printed
  request id.
- A model-made `.git` swap or symlink in a sandboxed run can redirect the post-run git steps; the delegated model is
  trusted not to attack the host, so this is recorded, not fixed.
- If `session.detach` stalls during shutdown after the answer arrived, teardown can run past `--timeout` and the run
  still reports `done`.
- A continuation the runtime rejects before its message arrives is reported `aborted`, not `failed`. Request ids can
  collide on case-insensitive volumes. A bare interrupt racing an in-flight send can end the run `done`. A failed
  abort still drops the queue.

## Upgrading the SDK or runtime

Follow `upgrade-checklist.md`: update both pin files, set the engine up, run the offline suite and the contract
test, run `tests/live/smoke.py --all` and the per-vendor checks, re-run the judge spike and the auto-approval
coverage check, re-check the permission kinds and judge statuses, run the git diagnostic script, record the host
sandbox answer, then release.

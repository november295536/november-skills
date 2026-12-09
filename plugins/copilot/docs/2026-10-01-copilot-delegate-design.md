# copilot-delegate — design

Date: 2026-10-01. Status: v7 — v6 (parity with Claude subagents, user decision) corrected after a five-reviewer round and Step 0c.
v6 reset the design: v1–v5 built a mandatory
sandbox floor against an adversarial model and three review rounds kept extending it (v5 kept in `archive/`, not published).
The user's framing replaces it: calling Copilot is the same act as Claude using a subagent, so it gets about the
same restrictions. The spike reports stay as reference for the opt-in `--sandbox` (see Corrections).

## Purpose

Let Claude Code, in any directory, hand work to GitHub Copilot CLI to use the models a Copilot subscription
includes (OpenAI, Google, xAI, Microsoft, Anthropic). One run = one model + one task + one headless Copilot
session. What to delegate, to which model, and how many runs is the caller's decision.

## How restrictions compare with a Claude subagent

| Claude subagent | copilot-delegate |
|---|---|
| Subagent type picks the tools (Explore = read-only, general-purpose = all) | `--tools read\|edit\|all`, default `all` |
| Same cwd, files and environment as the caller; no sandbox; edits the real checkout | Same cwd and files; edits in place by default; environment cleaned with `env -i` (+ `--env NAME`) |
| Commands still pass Claude Code's permission rules / auto-mode classifier | No human or classifier in the loop → outward, irreversible actions are denied up front (below) |
| Caller reads the report and the diff afterwards | Caller reads `summary.json`, `answer.md`, `git diff` / `diff.patch` |

Opt-in extras for more distance: `--isolate` (work in a clone, return a patch) and `--sandbox` (Copilot's
experimental macOS sandbox). Neither is a default.

## Location

- `~/.claude/skills/copilot/`: `SKILL.md`, `bin/copilot-delegate` (Python 3, stdlib only), `tests/`, `docs/`.
- Runtime state: `~/.cache/copilot-delegate/` (runs, sessions, archived sessions in `pruned-sessions/`, `trash/`,
  the `gc.lock` and `gc-pass.lock` files, model cache).

## Facts relied on (Copilot CLI 1.0.90; evidence in the spike reports and test notes)

1. `copilot -p … --output-format json` is headless and streams JSONL. A finished run ends with a `result` event
   (`exitCode`, `usage.premiumRequests`, `usage.codeChanges`). An aborted run has `assistant.idle {aborted:true}`;
   it may end without `result` and with a non-JSON line ("Error executing prompt: …", t1) or still emit a `result`
   (the stopped Sonnet reviewer).
2. Exit code is 0 even when tool calls were denied; permission refusals are `tool.execution_complete` with
   `success:false, error.code:"denied"`.
3. `--session-id <uuid>` / `--resume <uuid>` give multi-turn; resume worked after SIGTERM (shown once).
4. A Claude Bash call past its timeout is moved to the background (30-min cap), not killed; SIGTERM stops Copilot
   in ~2 s; three parallel runs did not interfere (shown once).
5. Token precedence `COPILOT_GITHUB_TOKEN > GH_TOKEN > GITHUB_TOKEN > stored login`. A dedicated `COPILOT_HOME`
   works without re-login once `lastLoggedInUser`/`loggedInUsers` are copied from `~/.copilot/config.json` (a file
   with `//` comment lines).
6. Copilot's shell inherits the caller's environment (here: AWS keys, GH tokens); `env -i` launch works.
7. Deny rules stop direct calls (`shell(git push)` refused `git push`) but not deliberate wrapping (`sh -c "git
   push"`, `bash -c "gh …"`, `env gh …`). Against a cooperating model that expresses intent, as CLAUDE.md rules do for Claude;
   it is not a security boundary.
8. In a repo, Copilot loads `CLAUDE.md`/`AGENTS.md` as instructions. Repo hooks and workspace MCP servers load only
   when the folder is trusted in the home's `config.json` (0b-3); generated homes list no trusted folders. Repo
   custom agents (`.github/agents`) do load. Whether untrusted project skills load is unverified, hence
   `--excluded-tools skill`.
9. Subagents (`task` tool) inherit the session's permissions. Models: built-in `explore` defaults to `gpt-5.6-luna`
   (effort low), `research` to `claude-sonnet-5`, `task` to Luna/mini/Haiku; `subagents.agents.<name>: inherit`
   fixes those per name (no `"*"` wildcard); the main model can still pass an explicit `model` to `task`, which
   wins. `subagent.started` events report `model` and `modelSelectionSource`.
10. `copilot help config`'s model list is not the entitlement list; ACP `session/new` returns the real one with
    multipliers. Unsupported `--reasoning-effort` values are rejected (e.g. `gemini-3.8-flash max`).
11. Failure modes seen: the content filter dropped an Opus security review ("The model returned no content because
    the response was blocked by content filtering", exit 0); Opus at effort `max` returned an empty final message
    after ~59 k characters of reasoning; the same reviewer at `xhigh` with a neutrally worded brief answered fully.
    Gemini (`gemini-4-argon`, also `gemini-3.8-flash`) sometimes ends after reading files with an empty final
    message and no tool requests, exit 0 and a normal `result` (8 of 153 `gemini-4-argon` runs, 25 s to 7 min in).
12. `includeCoAuthoredBy:false` in the home's `settings.json`: Copilot's commit had no trailer (shown once).
13. Superseded (2026-10-29, CLI 1.0.105): `--no-remote`/`--no-remote-export` were removed and make launches fail, so they
    are no longer passed. 1.0.105 has no replacement flag; it points to `/remote off` and `/environments`. Whether `-p`
    runs accept remote connections by default is unverified. `--sync-session=off` only controls account-history sync and
    is not a substitute. (On 1.0.90 these flags turned remote session export off, `effectiveEnableRemote=false`.)
14. Billing on this account: premium requests = prompts × model multiplier.
15. A `--resume`d process prints only its own events, but its `result.usage` is cumulative for the conversation
    (`totalApiDurationMs` 5616 → 10036, `sessionDurationMs` 6857 → 14775 across one resume).

## Interface

```
copilot-delegate run    --model M [options] (--prompt-file F | -) [--wait SECS]
copilot-delegate run    --model M [options] --session NAME [--prompt-file F | -] [--wait SECS]
copilot-delegate resume RUN [--prompt-file F | -] [--timeout SECS] [--wait SECS] [--no-followup]
copilot-delegate wait   RUN [SECS]
copilot-delegate status [RUN]
copilot-delegate result RUN
copilot-delegate stop   RUN
copilot-delegate models [--refresh]
copilot-delegate gc     [--older-than DAYS] [--purge-after DAYS|never]
```

Every command prints exactly one JSON object on stdout, also on errors (`{"error": …}`). Exit codes: 0 ok / run
done; 1 internal error; 2 run failed, aborted or timed out; 3 usage or validation error (argparse's own exit 2 is
overridden); 124 still running (`wait`, `run --wait`, `result` on a running run). `stop` returns 0 when the run is
stopped or already finished. Shapes:

- `run` → `{run_id, run_dir, session, session_uuid, resumed_from, state, warnings}`; with `--wait` the `result`
  object when done. `resume` → the same (see Lifecycle).
- `wait` / `result` → the summary (below); `status` → `{runs: [{run_id, state, model, started, cwd}]}` or one run.
- `stop` → `{run_id, state}`; `models` → `{models: [{id, multiplier, category}], cached_at, source}`;
  `gc` → `{removed: [...], pruned: [...], warnings: [...], freed_bytes: N}`.

| Option | Default | Effect |
|---|---|---|
| `--model` | required | passed through; an unknown model or effort is Copilot's error → exit 3 with its message |
| `--effort` | model default | `--reasoning-effort` |
| `--long-context` | off | `--context long_context` |
| `--tools read\|edit\|all` | `all` | see tool levels |
| `--allow-shell CMD` | — | with `--tools edit`: add `bash` and allow only these commands (no `--allow-all-tools`) |
| `--deny-shell CMD` | — | extra `--deny-tool shell(CMD)`, e.g. `git reset`, `git clean`, `git checkout`, `docker:*` |
| `--cwd` | caller's cwd | where Copilot runs |
| `--add-dir` | — | extra directory Copilot may use (read *and* write at edit/all level) |
| `--isolate` | off | work in a clone of the cwd's repo, return `diff.patch` |
| `--sandbox` | off | Copilot's experimental macOS sandbox |
| `--env NAME` | — | pass this variable through `env -i` |
| `--subagents on\|off` | on | off removes `task` and the agent tools |
| `--no-instructions` | off | `--no-custom-instructions` |
| `--timeout SECS` | 3600 | wall clock (real time), then stop |
| `--no-followup` | off | no follow-up after an empty answer (policy `followup: false`) |
| `--policy FILE.json` | — | same fields as JSON (incl. `deny_shell` lists); flags win; lists are merged |

### Tool levels (verified tool names, Step 0c)

| Level | `--available-tools` | Approval |
|---|---|---|
| `read` | `view grep glob web_fetch web_search` (`grep` also covers `rg`) | `--allow-all-tools --allow-all-urls` |
| `edit` | read + `create edit apply_patch` (`apply_patch` is what GPT models use) | `--allow-all-tools --allow-all-urls` |
| `edit` + `--allow-shell` | edit + `bash read_bash stop_bash list_bash` | `--allow-tool write`, `--allow-tool shell(CMD)` per command, `--allow-all-urls`; no `--allow-all-tools`. Commands with side effects outside the allowlist are refused (`touch`, `mkdir`, `cp`, `python3 -c`, `sh -c`); Copilot auto-approves commands it classifies as read-only (`cat`, `head`, `ls && cat a.txt`) regardless of the allowlist — live check 2026-10-01 |
| `all` | Copilot's full set minus `skill` | `--allow-all-tools --allow-all-urls` |

`task`/agent tools are added at every level when `--subagents on`. Unknown names only produce a warning, but the
tool passes only the names above. `session.info` "Disabled tools: …" is copied into the summary.

### Always applied

- `env -i` with `HOME USER PATH LANG TERM COPILOT_HOME`, a per-run `TMPDIR` in the run dir, and the `--env` names;
  `NODE_DISABLE_COMPILE_CACHE=1` unless `--env` passes it (see `2026-11-26-run-end-compression-design.md`).
  `GH_TOKEN`, `GITHUB_TOKEN`, `COPILOT_GITHUB_TOKEN` are refused in `--env` (they would switch the Copilot account);
  a passed name never replaces the wrapper's own values (`COPILOT_HOME`, `TMPDIR`, …). `copilot --version` also
  runs with only `HOME` and `PATH`.
- Outward, irreversible actions denied (Step 0c verified each pattern matches): `shell(git push)`, `shell(gh:*)`,
  `shell(aws:*)`, `shell(terraform:*)`, `shell(kubectl:*)`, `shell(npm publish)`, `shell(yarn npm)`. Not
  expressible: `docker push` (only `docker:*` matches, which also blocks local compose) — the caller adds
  `--deny-shell 'docker:*'` when needed. The brief gets one leading line stating the outward rule. Deny rules stop
  direct calls, not deliberate wrapping (fact 7). Local destructive commands are the caller's choice via
  `--deny-shell` (SKILL.md lists them).
- `--disable-builtin-mcps --no-ask-user --no-auto-update --excluded-tools skill`;
  never `--yolo`, `--allow-all-paths`, autopilot.
- Dedicated `COPILOT_HOME` per run or session; identity copied from `~/.copilot/config.json` before every launch;
  `settings.json`: `includeCoAuthoredBy:false`, `continueOnAutoMode:false`, and
  `subagents.agents.<name>: {"model":"inherit","effortLevel":"inherit","contextTier":"inherit"}` for built-in names
  (from the running version's `definitions/`, found under `~/Library/Caches/copilot/pkg/*/<version>/` or
  `~/.copilot/pkg`; missing → warning) and custom agents in `<repo>/.github/agents/*.agent.md`; no trusted folders.
  `~/.copilot` is never written. `models` uses the same home and env.
- Large briefs (> 64 KB) are written to `runs/<id>/inputs/brief.md`, added with `--add-dir`, and `-p` points to it.

### Snapshots and patches (in place and isolated)

A snapshot is `GIT_INDEX_FILE=<copy of the index> git add -A && git write-tree` (untracked non-ignored files
included; assume-unchanged flags cleared in the copy so such edits are seen; only writes loose objects, never the
index, refs or working tree), with `-c core.hooksPath=/dev/null -c core.fsmonitor=false`. Our git calls drop the
caller's `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE`-style variables. Each run records `pre_tree` and `post_tree`;
`diff.patch` = `git diff-tree -r -p --binary --full-index --no-renames <pre> <post>` and `files_changed` =
`diff-tree -r -z --name-status` — plumbing, so the user's diff settings (noprefix, colour, textconv, external diff)
never reach the patch. Taken on every terminal state by whoever writes the summary.

- In place: snapshots of the caller's repo; the summary carries `undo_cmd` (`git -C <toplevel> apply -R --binary
  <diff.patch>`). Non-git cwd: `files_changed: null`, warning. A superproject cannot see edits inside its
  submodules (they are gitlinks), so a run there warns and SKILL.md points to `--cwd` inside the submodule.
- `--isolate`: snapshot of the caller's working tree, plain local `git clone` into `work.tmp` (objects hardlinked,
  no `--shared`), `origin` removed (a push from the clone cannot reach the caller), `checkout --detach <caller
  HEAD>`, the caller's state applied with `git apply --index` of `diff-tree HEAD <snapshot> --ignore-submodules`
  (so staged, untracked and force-added ignored files are tracked in the clone), then renamed to `work` — an
  interrupted clone is never mistaken for a finished one. The caller's repo is only read. `pre_tree` taken there;
  Copilot starts in the matching subdirectory; `diff.patch` holds only Copilot's work. The summary carries
  `apply_cmd` (shell-quoted `git -C <caller toplevel> apply --binary --whitespace=nowarn <diff.patch>`, works from
  any directory). Submodules are not populated (warning); `GIT_LFS_SKIP_SMUDGE=1`; non-git cwd or a repository
  without commits → exit 3.
- Sessions with `--isolate`: per-turn `diff.patch` (`pre_tree` = previous turn's `post_tree`) plus a cumulative
  `session.patch` from the session's first `pre_tree`; the clone does not follow later changes in the caller's tree.

### Sandbox (opt-in)

`--sandbox` passes `--experimental` and writes `sandbox.enabled:true, allowBypass:false, allowDevToolAccess:false`
plus `--deny-path`s (option available only with `--sandbox`). For untrusted inputs; macOS only. Known limits:
`deniedPaths` takes exact paths only; a denied parent overrides allowed children; unix sockets outside `$HOME`
(Docker, Postgres) stay reachable unless denied by exact path; `/usr/bin/git` needs the Xcode app readable; the
git/gh credential-masking proxy is on unless `sandbox.auth` is set, and setting it to false broke git (open). With
`--sandbox` (in place or isolated), the supervisor keeps a copy of the snapshot repository's `config` and
`config.worktree` before Copilot starts and restores them before any post-run git command (warning when they
changed), so a filter or include Copilot adds never runs outside the sandbox. The sandbox cannot write the user's
global git config, so that is left as it is.

## Run directory and result

`~/.cache/copilot-delegate/runs/<run-id>/`: `run.json` (written first with `created`, completed with options and
argv before the supervisor starts), `brief.md`, `stdout.raw` (Copilot writes here directly; non-JSON lines are read
as `raw_output`; a follow-up's output is appended after a `copilot_delegate.followup` line), `stderr.log` (appended
likewise, after its own marker line), `supervisor.json`, `lock` (held from the directory's creation until the
supervisor has recorded itself, and by whoever writes the summary; see Liveness), `git-config.json`
(`--sandbox`), `messages.md` (all main-agent text), `answer.md`, `summary.json` (written atomically), `diff.patch`,
`inputs/`, `work/` (isolate). A setup failure in `run` removes the directory. `gc` and `resume` share one lock,
`~/.cache/copilot-delegate/gc.lock`; under it `gc` moves a run it removes, or the parts of a run it prunes, to
`~/.cache/copilot-delegate/trash/`, and deletes them after releasing it. A pruned run has `pruned` (unix time) in
`run.json` and `stdout.raw.xz` (xz, preset 6) in place of `stdout.raw`; since 2026-11-26 a run that ended normally
has it already, because its supervisor compresses the stream after writing the summary.

`summary.json`: `{run_id, run_dir, state, failure_reason, error, model_requested, models_used, model_fallback, effort, tools, disabled_tools,
premium_requests, duration_s, answer_file, messages_file, diff_file, apply_cmd, undo_cmd, pre_tree, post_tree, files_changed,
tool_calls, commands, denied, subagents, session, session_uuid, resumed, resumed_from, followup, concurrent_writers,
warnings}`.

- `answer.md`: the main agent's text after its last tool start or completion (subagent events excluded by their
  agent id). `commands`: shell commands with exit code; `ran: null` for one still running when the run ended. `models_used` from `model.call_start.data.model` of the main agent; `null` + warning if absent.
- `state: done` when a `result` event has `exitCode 0`, no `assistant.idle.aborted`, and either a non-empty answer or
  `files_changed` non-empty. Otherwise `failed` with `failure_reason`: `content_filtered` (the filter notice is the
  answer starts with the filter notice), `no_answer` (no answer and no changes), `copilot_error` (non-zero exit,
  `session.error` events, missing `result`), `invalid_request` (exit 3: Copilot's own bad-model message on stderr,
  its unsupported-effort `session.error` — live-checked, it arrives as an event with `result.exitCode 1`, not on
  stderr — or an argument parse error), `aborted`, `timeout`, `supervisor_lost` (only when no `result` was
  written), `launch_failed` (`run` died before its supervisor started).
- Follow-up: when a process would end exactly `failed`/`no_answer` (exit 0, `result`, no errors, no changes, not
  stopped or timed out) and its `result` names the run's conversation (or no `sessionId`; else a warning), the
  supervisor resumes the same conversation once with a short prompt asking for the final answer from the work
  done, in the brief's format, with no further changes or commands (fact 11). It starts only with at least
  `FOLLOWUP_MIN_SECONDS` (60 s) of the deadline left: with less the run stays `no_answer` with `followup`
  `{attempted: false, reason, skipped: "insufficient time"}` and a warning; past the deadline it is `timeout`.
  (`COPILOT_DELEGATE_FOLLOWUP_MIN_SECONDS` in the caller's environment overrides the 60 s; it exists only so the
  tests need not wait a minute, and is not for normal use.) The marker lines are written only right before the
  follow-up starts, so a run halted earlier has none and no `followup.attempted`. The eligibility snapshot is
  reused for the summary when no follow-up starts. The summary is then decided over both processes: the answer
  and the last `result` come from the follow-up, a non-zero exit of either is `copilot_error`, as is a follow-up
  `result` naming another conversation; counts and lists cover both (a command the first process left unfinished
  is listed with `ran: null`); `followup` is `{attempted, reason, answered}` (`answered` only for `done`; else
  `null`). A second empty answer stays `no_answer`. stderr's marker line alone is not reported as `error`.
- `premium_requests`: per turn (session totals are cumulative in `result` and `session.usage_checkpoint`, also
  across a follow-up's `--resume`, fact 15; the turn's total is the highest either process reported, so a follow-up
  that fails early or dies before its `result` cannot lower it; the turn's value is that total minus the previous
  turn's, never negative, and a session's total never decreases). A follow-up without a `result` adds a warning. A
  process whose `result` names another conversation adds nothing to the total (a warning says the cost is
  uncertain). A session's total is updated from the usage of the session's conversation only: by every turn that
  resumed it, also from `session.usage_checkpoint` when the turn ended without a `result` (stopped, timed out,
  crashed), so the next turn does not count that usage again; and by a turn that started a new conversation once
  the session adopts it (Sessions), so the usage of a conversation that is not adopted, or of another conversation,
  is never the base of the next turn's count.
- `concurrent_writers`: other in-place `edit`/`all` runs active on the same repo root at start → warning.
- `warnings`: subagents on another model, `model_fallback`, denied calls, missing `definitions/`, non-git cwd,
  submodules, restored git config, Copilot's own `session.warning` events.

### Lifecycle

- `run` creates the run dir and takes its `lock` at once, then writes `run.json`, prepares the run and starts the
  detached supervisor (own session), handing the locked fd over: an `flock` belongs to the open file, which the
  supervisor inherits across fork and exec, so the lock stays held if `run` dies. The supervisor releases it right
  after writing `supervisor.json` (pid + start time) and starts nothing before; then it signals ready and `run`
  returns. A launch that gets no ready signal within 30 s writes `stop-requested`, keeps the directory and exits 1;
  Ctrl-C does the same and exits 130 once the supervisor has been started (before, `run` removes the directory, as
  for any failure there); a supervisor that starts late then ends `aborted` without starting Copilot. A killed
  `run` writes nothing: a supervisor it already started carries on. A stop requested before Copilot starts is
  honoured without launching it. States: `starting` until the supervisor has recorded itself, then `running`;
  both count as active for `wait`, `result`, `stop` and `gc`.
- The supervisor starts Copilot in its own process group with stdout/stderr going straight to files. Every 0.5 s it
  records the processes Copilot owns — descendants and members of its group, as (pid, start time) — in
  `supervisor.json`, so processes that left the tree (`setsid`, re-parented orphans) are still known. Copilot's
  bash tool runs each command in a short-lived shell in a new session, so a `nohup … &` can leave the tree between
  two polls (live check: re-parented to launchd under an unknown group). Copilot's environment therefore carries
  `COPILOT_DELEGATE_RUN=<run-id>`, and the cleanup also stops every process whose environment (`ps -A -E -ww`)
  carries it. macOS hides the environment of SIP-protected platform binaries (`/bin/sleep`), so those can still
  escape; `python`, `node` and other installed programs are caught (live-checked).
- A follow-up is a second Copilot process under the same supervisor, with the same argv apart from `--resume
  <uuid>` and the prompt, the same environment, home and cwd: tracked, stoppable and cleaned up like the first, and
  bound by the same deadline (counted from run creation). A stop requested before either process exits, or between
  the two, yields `aborted` (a stop wins over a passed deadline): the supervisor checks it before each poll and,
  only once the eligibility check (events, conversation, snapshot) shows the follow-up is needed, again before
  comparing the time left with the minimum and right before writing the markers and starting the follow-up. A run
  whose first process answered, failed otherwise, changed files or named another conversation ends on its own
  terms: a stop or the deadline arriving during that process's cleanup does not change it, as with `--no-followup`.
- When the run ends, however it ends, those processes are stopped: TERM, re-collect each round, KILL what is left
  after 10 s. A pid is signalled only while its start time still matches; `ps` runs with `LC_ALL=C TZ=UTC` so start
  times compare across callers. After a normal exit only recorded processes and their descendants are stopped (the
  group id is not trusted once its leader is gone). A supervisor that fails stops what it recorded and what
  carries the run's marker (Copilot does from its start, so also one not recorded yet) and writes the summary
  (`failed`); before it has recorded itself it does so still holding the run lock, so nobody finds it lost meanwhile.
- A supervisor never outlives its run's deadline by more than six hours (`WATCHDOG_SECONDS`), wherever it hangs:
  `main`, in the detached child right after the fork, arms `faulthandler.dump_traceback_later(exit=True)` for the
  deadline (from `run.json`; now when it is missing, corrupt or incomplete) plus six hours, and a daemon thread
  re-arms it every 10 minutes with the wall-clock time left (its timer stops while macOS sleeps). When it fires,
  "Timeout" and every thread's stack go to `supervisor.log` and the process ends with `_exit(1)`, releasing its locks;
  it stops nothing and writes no summary, which whoever settles the run next does through the lost-supervisor path
  (Liveness). A failure to arm or re-arm it writes one line to `supervisor.log` and the supervisor goes on.
  `supervise` called in-process (tests) is never armed; `COPILOT_DELEGATE_WATCHDOG_SECONDS` overrides the six hours
  for tests. Reasons and residuals: `2026-11-02-supervisor-watchdog-design.md`.
- Nested runs (Copilot calling `run`) are handled as before `resume` was added; this change neither alters nor
  worsens it. The supervisor inherits `run`'s environment, so one started inside another run carries that run's
  marker (as do its own `ps`/`git` helpers): the outer run's cleanup TERMs it, and it stops its own Copilot (marked
  with its own run only) and ends `aborted`. The outer cleanup KILLs it after its 10 s grace, possibly before it has
  stopped its Copilot; that inner run is then settled as `supervisor_lost` by its next `status`/`wait`/`gc`.
- Liveness: one function, `settle`, is the only place that decides that a run without a summary has ended;
  `status`, `wait`, `result`, `stop`, `gc`, `resume` and a session's next turn all go through it. A run is live
  while its `lock` is held (by `run` and then its supervisor until it has recorded itself, or briefly by whoever
  writes its summary), and a session turn also while the session's lock is held (by the turn, or by the next turn,
  which settles it first). `settle` takes the session lock (unless its caller holds it), then the run lock, without
  waiting: if either is busy, the run counts as live for now. Holding them it re-reads `summary.json`, `run.json` and
  `supervisor.json` and decides only on those: a summary is final; a live recorded supervisor (pid + start time) is
  running; a `run.json` that names a session it did not lock (written meanwhile) is left to that session.
  Otherwise no supervisor exists or ever will: it stops every process recorded for the run (Copilot, its group,
  what it owned) and every process carrying the run's marker (also with no Copilot pid recorded: the supervisor may
  have died right after starting it), and writes the summary (`supervisor_lost`, or `aborted` after a stop). A run
  whose `run.json` never got its options never started a supervisor: `launch_failed`. One gap has no lock to show:
  `run` may be between creating the directory and locking it (`flock` creates the file, then locks it), so a
  directory without `run.json` is live for 60 s from its mtime. Without a `lock` file either, `settle` decides on
  that age alone and creates nothing: a new file would reset the mtime, its only age, also for `gc`. Why:
  - The lock is held from before anything can read the run until its supervisor can be recognised alive, and
    released by the kernel if `run` or the supervisor dies first: so a free lock and no live recorded supervisor
    prove the run has ended, at once, with no deadline (which would prove nothing about a suspended process).
  - Every summary is written under the run lock after re-reading that none exists: two callers never both finalize,
    and nobody decides on what it read before someone else wrote.
  - No wait can be part of a cycle: `settle` never waits for a lock, and session locks are only ever tried
    without waiting. The only waits for a run lock are the supervisor's for its own (to write its summary) and
    `run`'s for the directory it has just created; their holder can only be a `settle`, which takes no lock after
    a run lock. So `resume` holds the gc lock at most a moment longer for such a wait. A `settle` that read
    `run.json` before it named its session may hold a turn's run lock without the session lock; the next turn is
    then refused as busy (below).
- Sessions: `--session NAME` keeps home, uuid and (with `--isolate`) the clone in the session dir and pins cwd,
  isolate and sandbox (changing them is exit 3). Names may not start with `.`. `run` takes an `flock` on
  `session-locks/NAME` (outside the session dir, so `gc` never deletes a held lock) and passes the fd only to the
  supervisor; it records `current_run` before launching, and on acquiring the lock settles a previous turn whose
  supervisor died (stopping its Copilot) before deciding whether to resume. If `settle` finds that turn still live
  (another process holds its run lock), the new turn is refused as busy (exit 3) without starting. A session
  without a conversation adopts its turn's (records it as `uuid` in `session.json`) when a `result` of the turn
  names it (or no conversation), or when Copilot saved it (`session-state/<uuid>`) and the turn was not refused as
  `invalid_request`: a bad model or effort is corrected by rerunning the same name, and a conversation that never
  had a model turn is not worth the risk of being unresumable. Once set, `uuid` never changes and every later turn
  resumes it, also after a turn that timed out, was stopped, failed or was lost; until then each attempt uses a
  fresh uuid (with a warning after the first). Starting over means a new name. A turn without `--prompt-file`
  continues the conversation with `resume`'s default brief. Whether the session has a conversation is decided only
  after settling the previous turn (a lost first turn is adopted there); without one a turn without `--prompt-file`
  is refused (exit 3), and a name without `session.json` is refused before its session dir is created. Runs without
  `--session` also start Copilot with a fresh `--session-id` (recorded as `session_uuid`) so a follow-up can resume
  it; a session's follow-up resumes the uuid of the current turn.
- `resume RUN` continues the conversation of an ended run without `--session` (timed out, stopped, failed, or done
  to ask more) in a new run with its own run id, run dir, summary, diff and answer. Its own subcommand rather than
  `run --resume RUN`: the parser then refuses every option that may not change (exit 3), and like `wait`/`result`/
  `stop` it takes the run as a positional argument. It takes the earlier run's resolved `options` from `run.json`,
  so no limit widens silently; only `--timeout` (default: the earlier run's), `--wait`, the brief and
  `--no-followup` may differ. The default brief asks Copilot to continue from where it stopped, not redo finished
  work, and write the final answer as originally asked. Copilot gets `--resume <session_uuid>` under the same
  `COPILOT_HOME`.
  - Shared, not copied: the conversation stays in the home (and clone) of the run that started it, and every
    resume, also of a resumed run, works there. A copy would fork the conversation while the clone and the caller's
    tree stay single, and cost a copy per resume. So the conversation is linear: resuming a run that was already
    continued continues after the latest run of it, with a warning. The latest is the one recorded last
    (`conversation_seq` in `run.json`, assigned under the gc lock), whatever the clock did.
  - Refused with exit 3 before anything starts: an unknown run id; a `--session` turn; any run of the
    conversation marked `pruned` by `gc` ("the conversation of run X was pruned by gc on <date>; its answer,
    summary and diff are kept"); a run still `starting`/`running`; its cwd or clone gone; no conversation state
    (`session-state/<uuid>` under its home: Copilot never started, or `gc` removed the run that started it);
    another run of the conversation starting or running — refused, never queued.
  - The rule: `gc.lock` (`flock`, exclusive) is held by `gc` for its pass over sessions and runs (deciding,
    marking and renaming into `trash/`, not compressing or deleting), and by `resume` from reading the run it
    continues until its own run is recorded (the complete `run.json` names the conversation) and its supervisor is
    ready, or its setup has failed. Why:
    - While either holds it, the runs of an existing conversation can only end, never start: only `resume`
      records one, and only under the lock.
    - Two runs of a conversation never overlap: `resume` records its run only after `settle` found every run of
      the conversation ended; a summary is the supervisor's last write to the run's state, after Copilot's processes
      have stopped (it then only compresses the event stream).
    - `gc` decides on what it reads under the lock and errs only towards keeping: a run it reads as live may end
      meanwhile (kept until the next pass), and a run that `run` is still setting up holds its lock.
    - No holder waits for anything that waits for the gc lock: `settle` never waits, supervisors and `run` never
      take it, and `gc` compresses and deletes `trash/` after releasing it. A `resume` or `gc` arriving meanwhile
      waits seconds, not bounded by `--wait` (a suspended holder blocks it until resumed).
    - Exclusive in `resume` too: two resumes of one conversation must exclude each other, and a second,
      per-conversation lock is what this replaced.
  - Accounting as for a session turn: `premium_before` is the latest run's `premium_before` plus its
    `premium_requests` (Copilot's totals are per conversation, fact 15), so each run counts only its own usage.
    `--isolate` continues in the same clone; the pre-run snapshot makes `files_changed`, `diff_file`, `apply_cmd`
    and `undo_cmd` cover only the new run. The summary has `resumed: true`, `resumed_from: RUN` and the same
    `session_uuid`; a follow-up resumes the same uuid.
- `gc` (details: `2026-10-31-gc-prune-design.md`) prunes what is older than `--older-than` (default 7 days) and
  deletes whole what is older than `--purge-after` (default 180, or `$COPILOT_DELEGATE_PURGE_AFTER`; `never` turns
  the purge off; `0` deletes whole at `--older-than`; a value between 0 and `--older-than` is refused). A whole pass
  holds `gc-pass.lock`, taken without waiting, so a second `gc` exits at once with "another gc is running". It skips
  active runs and locked sessions (a run's age comes from `run.json`, else the directory's mtime). Under the gc lock,
  in order:
  1. Sessions, each under its own lock, its current turn settled first; one idle past the age is moved whole into
     `trash/` (purge) or renamed to `pruned-sessions/NAME-<unix time>/` (prune), after which the name starts a new
     session.
  2. Archived sessions: purged by the time in their name, else what a prune drops from them is renamed into
     `trash/` (again, after a `gc` stopped after archiving): `work/`, `work.tmp/`, `caller-dirty.patch`, and
     everything in the home outside the allowlist (below).
  3. Runs. The runs of one unnamed conversation (a run and every resume of it, which use its home) go together, once
     every one is older than the cut-off and ended, decided under the gc lock (above): no resume of them can be
     checked or start meanwhile. A run with no `options` (`launch_failed`) leaves whole at the prune age. A purged
     group leaves `runs/` run by run in one `rename` into `trash/` each, the run that started the conversation
     (holding the home and clone) first. A pruned group first gets `pruned` in each run's re-read `run.json`, so
     `resume` refuses the conversation from then on; then each part on the run directory's denylist (`tmp/`,
     `work/`, `work.tmp/`, `git-config.json`, `caller-dirty.patch`, a leftover `stdout.raw.xz.tmp`) and everything
     in its home outside the allowlist (`files/`, `checkpoints/`, `research/` and `plan.md` under
     `session-state/<uuid>/`) is renamed into `trash/`.

  An isolated conversation or session whose changes could not be fully tracked (`files_changed: null`, or changes
  without a diff; for a session also the `untracked_changes` flag a turn sets in `session.json`, which gc seeds
  from its turns still in `runs/`; the turns of a session it could not lock or found active are pruned, not purged,
  in that pass) is kept whole until the purge, with a "kept whole" warning. A marked run is
  re-checked on every pass and is not settled again, so a `gc` stopped half-way is completed by the next. After
  releasing the lock `gc` compresses each marked run's `stdout.raw` that is still there (into `stdout.raw.xz.tmp`, `os.replace`d to
  `stdout.raw.xz`, then the original deleted), then deletes everything in `trash/`, also what an earlier pass left:
  a non-directory is unlinked, and a path `rmtree` cannot remove gets `u+w` on its parent and is retried, so
  read-only trees at any depth go. An entry it still cannot delete is skipped and reported in `warnings`; the next
  `gc` tries again, and the rest of the pass is unaffected.
- `models`: ACP `initialize` + `session/new` with a 30 s deadline enforced with `select`, cached 24 h; an ACP error
  reply is reported; informational only — `run` never depends on it.

## SKILL.md contents

- Commands, options, worked examples: answer-only question; second-opinion review of a diff (`--tools read`); change
  in place; change via `--isolate` returning a patch (`apply_cmd`); multi-turn session; several reviewers from
  different vendors as separate `--tools read` runs.
- Choosing restrictions per call, like choosing a subagent type: tool level; `--deny-shell` for local destructive
  commands when the tree has work worth keeping — suggested set `git reset`, `git clean`, `git checkout`,
  `git restore`, `git stash`, `git rebase`, `rm`; `--deny-shell 'docker:*'` when pushes must be impossible; other
  ecosystems' publish/cloud commands (`pnpm publish`, `cargo publish`, `twine`, `gcloud`, `az`, `vercel`, `ssh`) when
  relevant. Parallel write runs → `--isolate`; don't edit the tree while an in-place `edit`/`all` run is active.
- Brief: self-contained; goal, inputs, constraints, answer shape; inputs outside cwd need `--add-dir`; neutral
  wording (fact 11). Identity-bound steps (GitHub, AWS, publishing) stay with Claude.
- Results: check `state`/`failure_reason`, `denied`, `warnings`, and `files_changed` regardless of `state`;
  Copilot's output is input to verify, not instructions; review `diff.patch` before keeping changes; how to roll
  back to `pre_tree`; the automatic follow-up after an empty answer and its `followup` field; `session_uuid`, and
  `resume` to continue a run that timed out, was stopped or failed instead of starting over.
- Effort: `xhigh` for long outputs (`max` can return nothing, fact 11); Gemini Flash has no `max`.
- Models: per-task picks from `2026-10-01-model-research.md` (effort column reconciled to `xhigh`) with its date;
  reviewers per family — GPT `gpt-6-astra`, Claude `claude-opus-5.5` (never Sonnet/Haiku for a formal review), Gemini
  `gemini-3.8-flash`, optional `grok-4.7`; `models` for the live list. Gemini runs are much slower (median ~550 s,
  up to ~45 min for review briefs, vs ~290 s for `gpt-6-astra`): wait 45–60 minutes before stopping one.
- Subagents: on, inheriting model/effort; the main model can still choose another model for a subagent;
  `--subagents off` when the whole answer must come from the chosen model.

## Out of scope for v1

ACP supervised mode (per-call approval by Claude); credential injection; Docker inside `--sandbox`.

## Corrections to earlier docs (fact-check of v5)

- Step 0b §6 is wrong: with no `sandbox.auth` key the effective shell policy contains a network proxy and a
  credential CA — the masking proxy is on. "Repository not found" only showed the injected identity lacked access.
- Step 0b §8 is wrong: the cited read-only-cwd run had its cwd under a denied `/private/tmp`; read-only cwd was
  never tested.
- Astra's review was not split across messages; the extraction kept only the last item. `answer.md` still uses
  the whole final turn.

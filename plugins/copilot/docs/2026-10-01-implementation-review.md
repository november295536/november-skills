# copilot-delegate implementation review — 2026-10-01

Five reviewers read the same brief against the first implementation (60 tests):
- two Claude Opus subagents, one on correctness and one on complexity;
- three Copilot runs started through the tool itself (`--tools read --subagents off`): `gpt-6-astra` xhigh (24
  findings, 1 premium request, 533 s), `claude-opus-5.5` xhigh (23, 15 requests, 887 s) and `gemini-3.8-flash` high
  (13, 14 requests, 529 s).

The Claude subagents could run code and reproduced most of their findings; the Copilot runs traced code only.
Almost every finding below was reported independently by two to four reviewers.

## Fixed

| Finding | Reported by | Fix |
|---|---|---|
| Patches built with porcelain `git diff` follow the user's `diff.noprefix`, colour, textconv and external diff, so `apply_cmd`, the undo and the isolate baseline fail | Opus, Astra, Copilot-Opus | `diff-tree` plumbing for patches and file lists (`-z`, which also fixes quoted non-ASCII paths); test with a hostile `GIT_CONFIG_GLOBAL` |
| Processes Copilot started survive a normal exit; TERM-ignoring orphans in its group survive a stop; descendants signalled without a start-time check (pid reuse) | all five | supervisor records owned (pid, start) every 0.5 s; every ending stops them (TERM, re-collect, KILL after 10 s), signalling only matching start times |
| Live re-check: a `nohup … &` from Copilot's bash tool survived the run (its shell exits before the next 0.5 s poll) | live check | environment marker `COPILOT_DELEGATE_RUN` + `ps -E` in every cleanup; platform binaries such as `/bin/sleep` hide their environment and can still escape (documented) |
| `ps lstart` depends on the caller's TZ/locale; `alive(pid, None)` true for a missing pid | Copilot-Opus, Astra | `ps` with `LC_ALL=C TZ=UTC`; `None` start never alive. The new TZ test also caught `ps -A` padding the last column, which made root start times never match |
| Session turn whose supervisor died is not recovered by the next turn (`last_run` only written at the end) | Astra, Copilot-Opus, Gemini | `current_run` recorded before launch; the next turn finalizes it under the session lock |
| Two callers can finalize the same run; lost-path session update without the lock | Astra, Copilot-Opus | per-run lock + re-check; lock order session → run |
| 2 s "lost supervisor" grace far shorter than launch; `gc` deletes runs still being set up; `starting` treated as finished | all five | `run.json` written first with the launcher's pid; launcher liveness decides; `starting` is active everywhere |
| `--sandbox` (+`--isolate`) git-config safeguard from the design missing | all five | config saved before Copilot, restored before any post-run git (in place too), warning |
| Interrupted isolated-session clone poisons the session (`KeyError`) | Opus, Astra, Copilot-Opus | clone into `work.tmp`, rename on success; session keyed on `isolate_source` |
| `--policy` values not type-checked (`"off"` truthy, strings split into characters, `add_dirs: "/data"` → `--add-dir /`) | all five | per-field type check; `"on"/"off"` accepted for `subagents` |
| `apply_cmd` / `session_apply_cmd` not shell-quoted | four | `shlex.join`, `--whitespace=nowarn` |
| Caller `GIT_INDEX_FILE` / `GIT_DIR` reach our git calls | Astra, Copilot-Opus | location variables stripped |
| Isolate dirty-state read can refresh the caller's index; force-added ignored files untracked in the clone; assume-unchanged hides edits | Astra | baseline from a private-index snapshot, `git apply --index`; assume-unchanged cleared in the private index |
| `--session .`/`..` | Opus, Astra | names may not start with `.` |
| `models` 30 s deadline not enforced; ACP error reply → `KeyError`; zombie | Opus, Astra, Copilot-Opus, Gemini | `select` with deadline, error message reported, `wait()` |
| `invalid_request` regex matched any "is not available" | Opus, Copilot-Opus | anchored to Copilot's messages; **live check** showed an unsupported effort arrives as `session.error` + `result.exitCode 1`, not on stderr — now detected there |
| `session.error` ignored when the result says 0 | Astra | error events → `copilot_error` (design rule) |
| Lost supervisor overrides a complete `result`; `stopped` set when stop arrived after a normal exit | Copilot-Opus | lost only without a result; stopped only when the stop branch ran |
| Answer boundary at tool start lets progress text become the answer | Astra | boundary also at main-agent tool completion |
| Content-filter substring match | Copilot-Opus | answer must start with the notice |
| `--env COPILOT_HOME/TMPDIR` replaces the wrapper's values; `copilot --version` with full env | Astra, Copilot-Opus | wrapper values applied last; version with HOME+PATH |
| Clone's `origin` is the caller repo (a wrapped push changes caller refs) | Copilot-Opus | `origin` removed |
| Empty repo with `--isolate` → exit 1 | Gemini | exit 3 |
| `run --wait 0` ignored; 124 output lacks launch fields; stop could report success while running | Gemini, Opus, Astra | `is not None`; `run_dir`/`warnings` in running state; `stop` exits 124 while still active |
| stale `session.patch`; stderr tail cut from `error`; `status` oldest first | Gemini, Opus, (live) | fixed |
| Dead code: lock-fd env var, `copilot_pgid`, `last_post_tree`, `isinstance(str)` branches, `events.jsonl`/`cmd.txt` duplicates | Opus, Copilot-Opus, Gemini | removed; isolate branches and previous-turn recovery unified |
| Tests: tautological constant checks, weak premium test, missing policy/gc/models/run --wait coverage | Opus, Copilot-Opus | literal expectations; two-total premium test; tests added (88 total) |
| SKILL.md: policy schema, undo needing the toplevel, exit 3 timing, session pinning/busy, submodules | Opus, Copilot-Opus | `undo_cmd` in the summary; sections added |

## Not changed

- Superproject snapshots cannot see edits inside submodules (Opus): warned in the summary and SKILL.md instead of
  snapshotting each submodule.
- "Best overall" column mostly naming Claude models (Opus complexity review): kept — the user asked for the best
  model per task type.
- A pre-run snapshot blocked in a slow clean filter is not cancellable (Astra): `stop` now reports 124 while the run
  is still active; making git subprocesses cancellable was judged not worth the code.

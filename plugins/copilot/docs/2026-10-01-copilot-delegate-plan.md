# copilot-delegate — implementation plan

Design: `2026-10-01-copilot-delegate-design.md` (v7). Python 3 stdlib, one executable `bin/copilot-delegate`,
tests in `tests/` (`python3 -m unittest`). Every step ends with its tests green. Earlier plans in `archive/` (not published).

## Steps

1. **Fixtures** (scrubbed of scratchpad paths and login names): normal answer (`t2`), denied tools (`t5`), aborted
   without `result` + non-JSON line (`t1`), aborted *with* `result` (stopped Sonnet reviewer), subagent events
   (`sub2`, `sub3`), empty final answer after reasoning (Opus v3-review turn 1), content-filter notice (turn 2), full
   review answer (Astra), bad-model stderr (a captured `.err` file), deny-rule refusal (Step 0c `d1`),
   "Disabled tools" info (Step 0c).
2. **CLI contract**: argparse with `error()` overridden (exit 3 + JSON), `main` wrapper (exit 1 + JSON), one JSON
   object per command. Tests per command and per exit code.
3. **Options → argv/env/settings** (pure functions): tool levels table, `--allow-shell` (no `--allow-all-tools`),
   `--deny-shell`, outward deny list, always-applied flags, refused env names, `env -i` set, per-run TMPDIR,
   settings (`includeCoAuthoredBy`, `continueOnAutoMode`, subagent inherit objects for definitions + repo agents),
   identity merge from comment-tolerant `config.json`, large-brief redirection, `--policy` merge. One test per rule;
   mutate each rule.
4. **Fake Copilot**: `COPILOT_DELEGATE_BIN` override → script that replays a fixture, sleeps, ignores SIGTERM,
   crashes, prints non-JSON, or starts a `setsid` grandchild.
5. **Lifecycle**: ready handshake, Copilot output straight to files, pid/start-time/pgid records, wall-clock
   timeout (real time), process-tree termination, lost-supervisor recovery writing the summary, atomic summary,
   `wait`/`status`/`result`/`stop`/`gc`. Tests: stop right after run; grandchild in its own session dies on stop,
   timeout and recovery; output survives supervisor death; SIGTERM-ignoring child gets KILL.
6. **Snapshots and summary**: pre/post `write-tree` snapshots (no index/ref/worktree writes), `diff.patch`,
   `files_changed` on every terminal state, non-git cwd → `null`; `answer.md` from the main agent only, `models_used`
   from events, state rules (`exitCode`, `aborted`, answer-or-changes), `content_filtered`, `copilot_error`,
   per-turn `premium_requests`, `concurrent_writers`, warnings. Tests: second edit to an already-dirty file detected;
   new/deleted/renamed/mode/symlink/binary files in the patch; subagent text not in `answer.md`; every fixture.
7. **Isolate**: local clone, detached at caller HEAD (incl. linked worktree, detached HEAD, submodule
   subdirectory), dirty state reproduced (`--ignore-submodules`), subdirectory start, `apply_cmd` that works from a
   subdirectory, `--sandbox` extra hardening. Tests: clean, dirty, untracked, binary, commit inside clone, patch
   applied from a subdirectory touching files outside it.
8. **Sessions**: pinned options, `flock` fd to supervisor only, orphan termination on lock, resume once any turn
   produced a `result`, per-turn and cumulative patches. Tests: concurrent turn refused; failed first turn then
   retry; turn 1 ok → turn 2 stopped → turn 3 resumes; option change refused.
9. **Sandbox (opt-in)** settings and `--deny-path`; labelled experimental.
10. **models**: ACP exchange, 30 s deadline, 24 h cache; informational.
11. **SKILL.md** per the design.
12. **Live checks** (real Copilot, mostly the 0x model): `read` refuses an edit; `edit` without `--allow-shell`
    has no shell; `edit --allow-shell 'ls'` runs `ls`, refuses `cat`, refuses a compound command; `git push` and a
    `--deny-shell 'git reset'` both appear in `denied`; answer-only run with a non-Anthropic model; in-place edit with
    correct `files_changed`; `--isolate` patch applies via `apply_cmd` from a subdirectory; two-turn session; run longer
    than the Bash timeout collected with `wait`; `stop`; three runs with different models collected; env inside shows
    no `*TOKEN*`/`AWS_*`; `~/.copilot/settings.json` and `config.json` byte-identical before/after.
13. **Review**: code review by two Claude (Opus) reviewers plus Copilot runs of `gpt-6-astra`, `gemini-3.8-flash`,
    `claude-opus-5.5` (`xhigh`, neutral brief, `--tools read`) started through the tool itself.

## Verification

`python3 -m unittest discover tests` green with the mutation pass; Step 12 live checks all pass; review findings
resolved or explicitly deferred.

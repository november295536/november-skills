# copilot-delegate — gc prune and session continuation: implementation plan

Status: v2.2, 2026-11-01 (plan review rounds 1–3 folded in). Execution 2026-11-02: steps 0–12 done in
`a separate dev checkout` (Part A and Part B each one commit, docs follow-up after it; 237 tests OK; mutation
passes recorded below; live checks passed; final review: install). Step 13 installed and step 14 run on
2026-11-02 (Decisions log): 12.73 GB freed, 25.05 → 12.25 GB. Plan complete.

Designs: `2026-11-01-session-continue-design.md` (v2.1) and `2026-10-31-gc-prune-design.md` (v4.1). The design
docs are the contract; this plan only orders the work and fixes how each step is checked. Python 3 stdlib, one
module `lib/copilot_delegate.py`, tests in `tests/` (`python3 -m unittest discover tests`; 173 tests green on
2026-11-01 before any change).

## Where the work happens

The installed skill (`~/.claude/skills/copilot`) stays untouched until step 13: other sessions use it while this is
built, and a half-edited module would break every call.

- Step 0: copy the skill to `a separate dev checkout/`, `git init` there, add a `.gitignore` for `__pycache__/`, and commit the copy as the baseline. All
  steps work and commit there; reviews diff against the baseline commit. `bin/copilot-delegate` and
  `tests/helpers.py` resolve `lib/` relative to themselves, so the copy runs and tests on its own.
- Live checks (step 11) run the copy's `bin/copilot-delegate` with a throwaway `$COPILOT_DELEGATE_STATE`.
- No backup inside `~/.claude/skills/` (it would be loaded as a second `copilot` skill).

## Rules for every step

- The step's tests are written with its code, existing tests the step invalidates are updated in the same step, and
  the full suite is green at the end of the step.
- Mutation pass at the end of each part: flip each new condition (both adoption branches, the `invalid_request`
  exclusion, `sess["uuid"] == meta["session_uuid"]` and `total is not None` in the accounting, the `uuid` check for
  the default brief, every prune/keep decision, each denylist and allowlist entry, the purge and prune boundaries,
  the pruned check in `resume_source`, the `gc-pass.lock` refusal). Every mutant fails a test, or is recorded as
  equivalent with the reason.
- Comments say what the code does now; nothing about what it used to do.

## Part A: session continuation (design `2026-11-01-session-continue-design.md`)

Done first: smaller, and it reshapes `finish_session`, which part B also edits.

1. **Fake Copilot modes** (`tests/fake_copilot.py`): `checkpoint_hang` (replay through the fixture's last
   `session.usage_checkpoint`, flush, block until killed; `fixture_with_total(N, result=False)` supplies the
   fixture) and `nostate` (replay without creating `session-state/<uuid>`). Both documented in the module
   docstring with the other modes.
2. **Adoption and accounting** (`finish_session`, `:808`): the two-branch rule; `completed` dropped; after the
   adoption decision, `premium_total = max(total, premium_before or 0)` only when `total is not None` and
   `sess["uuid"] == meta["session_uuid"]`; the reworded warning in `prepare_run` (`:1150-1153`), which now tests
   `sess.get("uuid")`. Tests: design cases 1–6, 9 and 10 (10 includes `test_failed_first_turn_gets_a_fresh_uuid`,
   `:700`).
3. **Default brief** (`cmd_run`, `read_brief`, `prepare_run`, `start_run`): an absent `--prompt-file` with
   `--session` passes "none" through; the "no `session.json`" refusal before `makedirs` (`:1136`); after `settle`
   (`:1146`), `RESUME_PROMPT` when `uuid` is set, else the refusal; `brief.md` written after the decision. An
   explicit file or stdin is still read before any lock, and an empty brief is still refused. Tests: design cases 7
   and 8, asserting on the argv and prompt the fake recorded.
4. **Docs**: SKILL.md (`run` synopsis `:23`, `--session` row, "Continuing a session" paragraph) and the design
   doc (Interface `:78`, Sessions bullet, `premium_requests` paragraph).

## Part B: gc prune (design `2026-10-31-gc-prune-design.md`)

Each step carries its own tests from the gc design's Tests section; the last bullet of step 9 is only a coverage
audit.

5. **`untracked_changes`** in `finish_session`, in the same `session.json` write as part A's adoption: set when the
   session is isolated and the turn's summary has `files_changed: null`, or changes with `diff_file: null`; never
   cleared. Tests: a turn that sets it; a later clean turn does not clear it.
6. **Marking and its guard together.** Marking `pruned` in a freshly re-read `run.json`, and in the same step
   `resume_source` (`:993`) refusing, right after it refuses a session turn, when any run of the conversation is
   marked, with the dated message (a session's turns share the session's uuid and its conversation lives in the
   session directory, so a pruned old turn says nothing about it: such a turn gets the session-turn refusal), and
   `status` adding `"pruned": true`. So no state exists in which a run is marked but its conversation can still be
   resumed. Tests: resume refused for a marked run and for another run of its conversation; stale enumeration
   (`run.json` read before its full record is written) is not overwritten.
7. **Prune primitives**, each tested alone:
   - Grouping (today inline in `gc_runs`: an unnamed conversation's runs together, a session turn alone) becomes a
     pure function, so the gc pass and the preview group identically.
   - A pure classifier over already-read data, deciding per group and per session: purge / prune / launch-failed /
     leave / kept whole by the isolated rule / unresolved. Inputs: `run.json`, presence of `summary.json`, the
     summary's `files_changed`/`diff_file`, mtimes, each run's liveness, and for a session its `session.json` plus
     the summaries of its turns still in `runs/` (kept whole when the flag is set **or** any turn is untracked; the
     gc pass's seeding writes the flag from this same rule). Liveness is what the caller knows: the gc pass passes
     the state `current_state` found after settling (ended or active, so a still-launching run is never taken for
     `launch_failed`); the preview, which settles nothing, passes "unknown" for a run without `summary.json`, and
     the classifier calls that unresolved, except a run without `options` older than the prune age, which is
     launch-failed. It never settles, locks or writes; the gc pass (step 8) settles first and then calls it, and
     step 14's preview calls it alone.
   - The run-dir denylist and home allowlist as data, applied by renaming each part straight to `trash/<uuid>`.
   - Compress: `.xz.tmp` → `os.replace` → unlink `stdout.raw`, tolerant of a missing file or run dir.
   - `empty_trash` with non-directory unlink and the `u+w` retry handler.
     `test_what_gc_cannot_delete_is_reported_and_left_for_the_next` (`:1776`) relies on a 0o500 directory the new
     handler now deletes: its undeletable entry is made to fail through a patched `shutil.rmtree` instead.
8. **`gc` pass** (`cmd_gc` `:1272`, `gc_due` `:1297`, `gc_runs` `:1302`, `empty_trash` `:1322`): the `gc-pass.lock`
   non-blocking guard; under `gc.lock` steps 1–3 (sessions with the settle and the `untracked_changes` seeding from
   turns still in `runs/`, then archived sessions, then run groups); compression and `empty_trash` after releasing
   it; `--older-than`, `--purge-after DAYS|never`, `$COPILOT_DELEGATE_PURGE_AFTER`, the 0 < purge < older-than
   refusal; output `{removed, pruned, warnings, freed_bytes}`. Existing tests updated here:
   - Exact-output assertions (`{removed, warnings}`) in `test_a_turn_whose_launcher_died…`,
     `test_gc_waits_for_a_resume_to_check_and_record_its_run` (`:1654`),
     `test_gc_deletes_what_it_removes_after_releasing_its_lock` (`:1758`) and `test_what_gc_cannot_delete…`.
   - Tests about today's whole removal (`test_launch_failed_and_gc` `:216`, the last part of
     `test_gc_keeps_a_conversation_while_a_resume_of_it_is_running_or_recent` `:1635`, the locking tests above)
     pass `--purge-after 0`, so they keep testing whole removal and its locking; new tests cover the prune path.
   - New tests: the gc design's Tests bullets on prune, kept-whole, `gc-pass.lock`, interruption (after marking some
     runs, after renaming some parts, a leftover `.xz.tmp`, a session archived but not yet trimmed — each followed
     by a second `gc` that completes the work, with `resume` refused meanwhile), pruned and archived sessions, lost
     runs settled before anything is dropped, `launch_failed`, `--purge-after`.
9. **Scans and audit**: `concurrent_writers` (`:885`) skips runs that have `summary.json` (observable result
   unchanged, tested). Then walk the gc design's Tests section bullet by bullet and name the test covering each;
   add any missing.
10. **Docs**: SKILL.md (the `gc` line and options, the resume refusal list, what a pruned run still offers,
    `pruned-sessions/` and old session patches) and the design doc: state layout, Interface `gc` line (`:85`) and
    its output (`:97`), the resume refusal bullet (`:331-334`, which today says "or `gc` removed the home"), and the
    gc lock paragraph whose read-only-directory sentence (`:361`) the new `empty_trash` makes false.

## Part C: live checks, review, install, first pass

11. **Live checks** with the copy's `bin/`, a throwaway `$COPILOT_DELEGATE_STATE` and a throwaway cwd:
    - **Session continuation.** A fresh session name; turn 1 with a short `--timeout` on a task that takes longer.
      The check counts only if turn 1's `stdout.raw` has **no** `result` event; if it has one, the old rule
      adopted it, so repeat with a shorter timeout. Then `run --session NAME --model M` without `--prompt-file`.
      Required: turn 2 ends `done`; Copilot's `result` names turn 1's `session_uuid` and there is no
      foreign-conversation warning; `home/session-state/` holds exactly one directory; the answer refers to what
      turn 1 read.
    - **gc on copied state**, with `COPILOT_DELEGATE_BIN=/usr/bin/false`, so nothing can start a real Copilot.
      The sample: only runs that have `summary.json`, and sessions whose `current_run` has a summary; a session is
      copied with its turns from `runs/`, a conversation with all its runs. It includes an isolated run with
      `work/`, a resumed conversation (two or more runs), a session with several turns, a run with
      `git-config.json`, and homes that together hold every allowlisted entry the real state has (`files/`,
      `checkpoints/`, `research/`, `plan.md`); entries found nowhere are recorded as untested. Before running
      anything, every absolute path in the copied `run.json`, `summary.json`, `session.json` and `git-config.json`
      files is rewritten: paths into the real state dir into the throwaway root, every other path (`cwd`,
      `copilot_cwd`, `snapshot_root`, `isolate_source`, a backup's restore target) to a path that does not exist.
      Only then is the comparison baseline taken, so no code path can reach real state or a real repository even if
      the code under test is wrong. The `resume` check requires exit 3 with the pruned message and no new run
      directory. Run
      `gc --older-than 0 --purge-after never`. Check under the throwaway root only, never via paths in the copied
      summaries: kept files are byte-identical, `stdout.raw.xz` decompresses to the original, `resume` of a pruned
      run is refused, `result` works, and the session is in `pruned-sessions/` with its `session.patch` intact.
12. **Review** of the diff against the baseline commit: two Opus reviewers (correctness and engineering) and a
    `gpt-6-astra` run (`--tools read --subagents off --effort xhigh`, one `--session` per reviewer) on the same
    brief, each given both designs. Findings are verified against the code, fixed (by the implementer or a fixer), and re-reviewed by
    the same reviewers. Stop when no verified finding is of medium severity or higher; lower ones are fixed or
    recorded as not changed with the reason. After the last fix, re-run the suite and step 11's gc check.
13. **Install** while no delegate run is active. `status` cannot show that (it lists the newest 50 runs and settles
    what it reads), so the user pauses the other sessions' delegations and
    `pgrep -fl copilot_delegate.py` must list nothing (launchers still preparing a run, and supervisors).
    Then move the current `~/.claude/skills/copilot` to
    a backup directory under `~/.cache/` and copy the dev tree (without `.git`) into place; run the suite from
    the installed path.
14. **First gc pass on the real state dir** (≈ 23 GB), by hand, **only after an explicit go from the user**. It drops
    the resumable conversation state of every run whose whole conversation has been idle for more than 7 days, and
    that cannot be undone.
    - Preview first, read-only: a one-off script reads every run and session and calls step 7's classifier alone
      (no `--dry-run` flag is added; nothing is settled, locked or written). Report: the effective
      `--older-than`/`--purge-after`, counts per outcome (purge, prune, archive session, kept whole by the isolated
      rule, launch-failed), bytes expected to be freed, the current size of `~/.cache/copilot-delegate`, and,
      separately, every unresolved run (no `summary.json`). Unresolved runs that have `git-config.json` are listed
      with their repo: settling them restores an old `.git/config` (the late-finalization problem the gc design
      leaves out of scope), so the user decides about each before the go.
    - The pass runs while no delegate run is active, checked as in step 13 (it holds `gc.lock`, which every `resume`
      waits on; an ordinary `run` does not take it). After it,
      report `freed_bytes`, warnings and the new size.

## Verification

- `python3 -m unittest discover tests` green; mutation pass with every mutant failing a test or recorded as
  equivalent.
- Step 11 live checks pass, the second one again after the last review fix.
- Review stopped at its stated criterion; lower findings fixed or recorded.
- Installed copy passes the suite; step 14 done on the user's go, with before/after sizes reported.

## Out of scope (from the designs)

Automatic gc (phase 2), the late-finalization `.git/config` fix (separately, before phase 2), filtering streaming
deltas, a size cap on `files/`, `--fresh`, repairing sessions that already abandoned a conversation.

## Decisions log

- Where the work is reviewed · git copy at `a separate dev checkout`, a baseline commit · plan "Where the work happens".
- Old `session.json` files with `completed` · left as they are, never read · design: they also carry `uuid`.
- Where an absent brief becomes "none" · `cmd_run` for a session turn, `cmd_resume` always; `RESUME_PROMPT` is chosen only in `prepare_run` · a `session` from a policy file gets the default brief too; one place picks the default (Part A review).
- `nostate` fake mode · also skips the `events.jsonl` append · there is no directory to append to.
- `checkpoint_hang` on a fixture without a checkpoint · raises · a silent hang would hide a broken test.
- Design case 1 · keeps the replaced test's crash-after-checkpoint variant next to timeout and stop · existing coverage stays.
- Mutant "uuid never changes once set" · equivalent · after adoption every turn resumes `uuid`, so the value written is the same.
- Part A review (2 Opus lenses + GPT): 3 medium test gaps (follow-up adoption independent of the follow-up's own result, foreign result without saved state, patch content) and 10 lows, all fixed; 187 tests.
- Live session check: interrupted with SIGKILL of the run's Copilot process (exact PID), not a timeout · a timed-out turn got SIGTERM and Copilot still wrote a `result` (run `<run-id>`), so it would have passed under the old rule; repeating with a shorter timeout cannot change that.
- Live results (claude-haiku-4.5, throwaway state): turn 1 `<run-id>` read f01–f05, killed, `copilot_error`, no `result`, state saved, adopted; turn 2 `<run-id>` without `--prompt-file`: `--resume` of the same uuid, no `--session-id`, brief = RESUME_PROMPT, `result` names the uuid, one `session-state` dir, read f06–f40 and reported all 40 words correctly, no warnings. New session without a brief: exit 3, no session dir, no run dir. Misspelled model: real Copilot saved state but no `result` → not adopted; the next turn started a new conversation with the warning.
- resume_source order · the session-turn refusal first, then `pruned`, then the other checks · a session's turns share its uuid and its conversation lives in the session dir, so "pruned" would be false for an old turn of a live session (all three Part B reviewers agreed); gc design and plan step 6 amended.
- gc output · `pruned` lists newly marked runs and `session:NAME`; `removed` lists sessions, archives, runs; `freed_bytes` = trash bytes deleted (files with one hard link only, since local clones hardlink `.git/objects`) + bytes compression saved; a busy gc exits 0 with `freed_bytes: 0`.
- `pruned` value · integer unix seconds taken when the pass starts.
- Settling in gc · only groups past the prune age; a young lost run is left to `status`/`wait` · the classifier calls unknown liveness "unresolved" at any age (except launch-failed), so the preview reports it.
- Busy sessions · the turns of a session gc could not lock or found active are pruned, never purged, that pass, so the evidence for `untracked_changes` survives until it is seeded.
- Turn matching for the seeding · session name and `isolate_source`, not the adopted uuid · sessions from before Part A can hold an abandoned conversation in the same clone; over-keeping is the safe side (the uuid filter was tried and reverted after the fix confirmation found this).
- Symlinked `home/` or `session-state` · never followed; a symlinked home is kept, a symlinked session-state dropped as one entry.
- A marked run whose `summary.json` is missing · treated as ended and tracked · gc otherwise crashed on it.
- Compression failure · partial `.xz.tmp` deleted, warning, trash still emptied, `stdout.raw` kept for the next pass.
- Equivalent mutants (Part B) · seeding without the "ended" check (D3: the flag comes from ended turns, the next pass seeds anyway); archive purge `<` vs `<=` (int name time never equals a float purge time).
- Not handled · two archives of one name in the same second (prunes of a name are at least 7 days apart); a stray file in `sessions/` still aborts gc, as before this change.
- Live gc check on copied state (11 runs: an isolated run with `work/`, a 5-run resumed conversation, a 4-turn session, a home with `files/`, `checkpoints/`, `research/`; paths rewritten, `COPILOT_DELEGATE_BIN=/usr/bin/false`): 46.5 MB → 2.9 MB, `freed_bytes` 44,425,474; 107 kept files byte-identical, 11 `run.json` differ only by the added `pruned`; 11 `stdout.raw.xz` decompress to the original; the 4 allowlisted entries kept; dropped: home outside the allowlist (60 files), `tmp/` (21), `work/` (36); `trash/` empty; session archived to `pruned-sessions/<session>-<t>/` with `session.json` and the home allowlist; resume of a pruned run → exit 3 with the pruned message, of a session turn → exit 3 pointing to `run --session`, no new run dir; `result` exit 0; `status` `pruned: true`; a second gc changed nothing. Not in the real state, so not exercised live: `git-config.json`, `plan.md`, isolated sessions (`session.patch`), symlinks; unit tests cover them. The 2026-10-01 isolated run predates `session_uuid` in `run.json`, so its resume is refused as having no conversation (also exit 3).
- Step 12 review · per part (Part A and Part B each by two Opus lenses and GPT, with fix confirmations), then one GPT pass over the whole diff against the baseline · later-round policy: GPT only.
- Live: a timeout without `result` cannot be produced on demand with the installed Copilot: four attempts (two plain timeouts; a TERM-ignoring shell command running at the timeout; a launcher ignoring TERM) all ended with Copilot writing a `result` within the 10 s grace. The no-`result` interruption was exercised live with SIGKILL (see above); the historical no-`result` timeouts (earlier sessions of another project) are the case the state branch exists for. The timed-out session `<session-1>` was continued with the one-line command (no brief): `<run-id>` done, `resumed`, same uuid, all 40 rows, one `session-state` dir.
- Live isolated session (`<session-6>`, real Copilot, two turns with `--isolate`): gc archived it with `session.patch` byte-identical (same sha256), `work/` dropped; the archived patch applied to a fresh clone of the caller repo gives both turns' files; the caller repo untouched.
- Step 13 done 2026-11-02 on the user's word that the other sessions were paused: `pgrep` showed two orphan supervisors from 2026-10-24 (mutants of an earlier run's mutation pass; SIGTERM ignored), stopped by exact PID with SIGKILL on the user's OK; old skill moved to a backup directory under `~/.cache/`, dev tree copied in; 237 tests OK from the installed path.
- Step 14 done 2026-11-02 on the user's "gc go" with the defaults (7 / 180 days), `pgrep` empty: 6 min 34 s; `pruned` 1,571 (1,502 runs + 69 sessions), `removed` 0, `warnings` none, `freed_bytes` 12,727,237,999 (preview estimate 12,708,676,847); state dir 25,050,752 KB → 12,246,796 KB; `trash/` empty. Spot check `<run-id>`: 130 MB → 21 MB, `result` done, `stdout.raw.xz` decompresses (76.6 MB), resume refused with the pruned message (exit 3).
- Follow-up (2026-11-02, the user): a supervisor never outlives its run's deadline by more than six hours — design `2026-11-02-supervisor-watchdog-design.md` (three review rounds; root cause of the 8-day orphans: mutants of a mutation pass, one dropping the run marker, plus a SIGTERM-only test `tearDown`). Reviewed by an Opus correctness reviewer, an Opus engineering reviewer (added after the first install; its first run timed out and was continued with `run --session` without a brief, the new behaviour's first real use) and GPT, plus Opus acceptance (PASS). Fixed: GPT's medium (setup containment), a regression found in its confirmation (orphan identity in the kill helper), and the engineering review's medium (the TIMEOUT_MAX test arms the real faulthandler) with its six lows; each fix confirmed by the reviewer who found it. Not changed: zombies keep `stop_leftovers` waiting the full grace when a test leaves its own child unreaped — only test time, never a leak.
- Leaked fakes from this work's own mutation passes (Part A and Part B; six processes, 3–4.5 h old) were found by the watchdog implementer and stopped by exact PID; the new kill helper matches the environment too; `pkill -f` matched only command lines, which is why they were missed.
- Live check, timeout without `result` (installed version): the run's Copilot was frozen with SIGSTOP (exact PID) after 6 completed reads, so it could not answer the timeout's SIGTERM and was killed after the 10 s grace — the "Copilot hung at the deadline" case of those earlier sessions. Turn 1 `<run-id>`: `timeout`, no `result` event, state saved, adopted (`uuid` set; only the state branch can have done it). Turn 2 `<run-id>` without `--prompt-file`: `--resume` of that uuid, no `--session-id`, brief = RESUME_PROMPT, `result` names the uuid, `done`, no warnings, one `session-state` dir; it read f07–f40 only (turn 1 had read f01–f06) and reported all 40 words correctly.
- Live premium reconciliation (installed version, five live sessions): in each, the turns' `premium_requests` add up to Copilot's own final cumulative total — `<session-1>` (turn 1 timed out with a `result` at 0.33, turn 2 resumed from `premium_before` 0.33 to 0.66: 0.33 + 0.33), `<session-2>` (SIGKILL, no usage reported: turn 2 counts 0.66 from 0), `<session-3>` and `<session-4>` (frozen timeout, no usage reported: 0.33 and 0.66 from 0), `<session-5>` (misspelled model, not adopted, `resumed` false: the new conversation's own 0.33).
- Part A re-acceptance (Opus, after the one-line docstring fix): PASS on all four items against the Part A commit.

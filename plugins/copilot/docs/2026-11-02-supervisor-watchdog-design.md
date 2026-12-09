# copilot-delegate: a supervisor never outlives its run by more than six hours

Status: v3.1, implemented 2026-11-02 (review rounds 1–3 folded in).

## Problem

Two `_supervise` processes were found still running 8 days 21 hours after they started. Both ran a copy of the module under `runs/<run-id>/tmp/tmp*/repo/lib/` and
supervised fake runs in test state dirs (`tmp/cd-test-*/state/`) that no longer existed. That run was an
implementation run whose messages say it ran a mutation pass over the lease, sweep and re-check code; the copies
are its mutants. They had no children, did not exit on SIGTERM, and were removed with SIGKILL.

Its mutation script lists a mutant named "supervisor without run marker" (`env=dict(os.environ, …)` dropping
`COPILOT_DELEGATE_RUN` when the supervisor is launched). That is why the run's own cleanup at its end, which stops
every process carrying its marker, did not reach them. So the leak came from the test harness under mutation, not
from a production run:

- a mutant can make a supervisor hang (that is what a mutation pass provokes);
- the tests' `tearDown` (`tests/helpers.py`) ends leftover processes with `pkill -f <test tmp dir>`, which sends
  SIGTERM only; the supervisor's SIGTERM handler only sets a stop flag, so a supervisor hung outside its main loop
  ignores it, and `tearDown` then deletes the state dir.

No production supervisor has been seen hanging. Still, nothing bounds a supervisor's lifetime: work before and after
its main loop (the pre-run snapshot, `stop_processes` and `ps` calls without a timeout, `finalize_once` waiting for
the run lock) can block, and a hung supervisor keeps its session lock and makes `resume` and `gc` treat the run as
live indefinitely. The user decided: a supervisor never outlives its run's deadline by more than six hours, and
`--timeout` keeps its meaning.

## Decision

1. **Tests stop what they leak.** A helper used by `tearDown` finds every process whose command line **or
   environment** (`ps -A -E -ww`) holds the test's tmp dir: supervisors (their run dir is in argv), fake Copilots and
   their sleepers and grandchildren (they carry `TMPDIR` and `COPILOT_HOME` under it), plus the descendants of all of
   these found before signalling (a macOS system binary such as the fake's `/bin/sleep` grandchild hides its
   environment; one already orphaned that way is a residual). It sends them SIGTERM, waits up to 15 s (longer than a
   supervisor's own 10 s stop grace, so a supervisor stopping its children finishes first), SIGKILLs what is left,
   then the dir is deleted.
2. **A hard limit per supervisor.** In `main`'s `_supervise` branch, in the detached child after the fork and before
   `supervise` runs, the supervisor arms `faulthandler.dump_traceback_later(limit, exit=True)` on its stderr
   (`supervisor.log`, an fd it already holds), where `limit` is the run's deadline (`created + options.timeout`
   from `run.json`) plus six hours, minus now. When `run.json` is unreadable there, `limit` is six hours. When the
   limit passes, CPython's own watchdog thread (native, independent of the GIL and of whatever the main thread is
   blocked in) writes "Timeout" and the stacks of all threads, then ends the process with `_exit(1)`. Ending the
   process closes its fds, which releases the session lock and the run lock it holds. A supervisor that ends
   normally ends the watchdog with it.
   - Wall-clock time. `dump_traceback_later` counts a relative interval that does not advance while macOS sleeps,
     so the supervisor also starts a daemon thread that re-arms it every 10 minutes with the wall-clock time left
     (`max(1, cutoff - time.time())`). Re-arming replaces the previous timer; if that thread is ever starved, the
     last arming still fires. After a long sleep the process ends within 10 minutes of waking.
   - Arming never fails the supervisor: an unreadable or incomplete `run.json` (missing, corrupt, no `options`) gives
     a cutoff of now + six hours; a cutoff already past arms 1 s. A failure to arm it, or to start or run the
     re-arming thread, writes one line to `supervisor.log`, and the supervisor goes on with whatever timer is already
     armed.
   - Armed in `main` only: tests that call `supervise` in-process never arm it.
   - The six hours are a module constant; `$COPILOT_DELEGATE_WATCHDOG_SECONDS` overrides them for tests (the
     supervisor inherits the launcher's environment). Not a user option, not in SKILL.md.
   - The watchdog stops no processes and writes no summary. Copilot and what it started carry the run marker; the run
     is finalized by whoever settles it next (`status`, `wait`, `result`, the session's next turn, `gc`), through the
     existing lost-supervisor path, which also stops the marked processes. Existing summaries and the existing outcome
     precedence (`decide_state`) are kept. Stopping processes from the watchdog was rejected: Copilot's process group
     id is no longer trustworthy hours after Copilot was reaped, and the stop itself calls `ps`, which may be what
     hung.
   - If the run directory was deleted, `supervisor.log` is gone with it and the stacks are lost; the process still
     ends.
   - Residuals, unbounded before as well: when the hang was in the poll loop, Copilot keeps running until someone
     settles the run; a hung `git` or `ps` helper of the supervisor carries no marker and stays orphaned.

## Not changed

`--timeout` and its default, the follow-up's deadline, the main loop, stop and cleanup rules, settling and outcomes.

## Tests

`Env.setUp` pops `COPILOT_DELEGATE_WATCHDOG_SECONDS`.

- Watchdog fires at the right time: a `--session` turn through `run` (a real detached supervisor),
  `$COPILOT_DELEGATE_WATCHDOG_SECONDS=3`, a short `--timeout`, a sleeping fake, and the test holding the run lock so
  `finalize_once` blocks after the deadline. The supervisor is still alive shortly before deadline + 3 s and gone
  shortly after (stated allowance), checked before any settling command; `supervisor.log` holds "Timeout" and a
  stack. After the test releases the run lock, `status` settles the run as `supervisor_lost` (the fake was killed at
  the deadline and wrote no result) and the session's next turn (a fake that does not sleep) starts.
- The cutoff is computed from `run.json`: a unit test of the cutoff function with an old `created` (setup time does
  not reset the budget), an unreadable or incomplete `run.json` (now + margin), and a past cutoff (1 s).
- Re-arming: a unit test that the re-arm step arms the wall-clock time left.
- Containment: through `main`'s `_supervise` branch in-process (its fork patched), arming that fails, and a
  re-arming thread that cannot start, each leave one line on stderr and a run that ends `done`, the timer
  already armed kept; a re-arming that fails ends its thread with one line and keeps the last arming.
- Normal end: with the override at 3 s, a session turn whose fake sleeps 5 s and whose `--timeout` is long ends
  `done`; its supervisor process is gone within about 2 s of the summary, `supervisor.log` has no "Timeout", and the
  next turn of the session starts at once (the re-arm thread must not keep the process alive).
- The kill helper: a process started under a test tmp dir that ignores SIGTERM and has the dir only in its
  environment is gone after the helper runs, and so is the fake's `/bin/sleep` grandchild while its parent lives.

## Docs

- Design doc, Lifecycle: the six-hour limit, wall-clock re-arming, containment, what it leaves to settling, and a
  pointer here for the reasons and residuals.
- SKILL.md, where `supervisor_lost` is listed: a supervisor still running six hours after its run's deadline is
  ended (within 10 minutes of waking, if the machine slept past it); the run is then settled like one whose
  supervisor died.

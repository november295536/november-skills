# copilot-delegate — gc keeps the record, drops the bulk

Date: 2026-10-31. Status: v4.1, after review rounds 1–4 (two independent reviewers each). Phase 1 only: `gc` stays
manual; automatic gc is a separate later change.

v3 simplifies the two areas round 2 still found holes in, instead of adding machinery to them:
- An isolated conversation or session whose changes could not be fully tracked is not pruned at all (it waits for
  the purge), so no clone-retention bookkeeping is needed.
- A pruned session is moved out of `sessions/` into an archive, so the name is simply free again and the next
  `run --session NAME` is an ordinary new session; no reset of session fields.

## Problem

`~/.cache/copilot-delegate` (or `$COPILOT_DELEGATE_STATE`) grows without bound. On one workstation, three weeks of
use left 2,160 runs and 259 sessions taking 23 GB. `gc` exists but nobody runs it, and when it runs it deletes a run
or a session whole, so the small records and the model's files go with the bulk.

Measured on that machine (2026-10-31):

| Part | Size | What it is |
|---|---|---|
| `runs/*/stdout.raw` | 7.5 GB | Copilot's JSON event stream as received. In a 300-run sample, 40% of its bytes are `*_delta` streaming fragments, 33% full tool outputs, 16% `assistant.message` |
| `runs/*/home/` | 6.2 GB | the run's `COPILOT_HOME`: Copilot's conversation state (`session-state/<uuid>/events.jsonl`, `session.db`, `rewind-file-snapshots`, `session-store.db`, `logs`, …) and the model's own files (`session-state/<uuid>/files/`, `checkpoints/`) |
| `runs/*/tmp/` | 5.9 GB | the run's `TMPDIR`; contents depend on the project (here mostly Node's compile cache) |
| `sessions/*/home/` | 4.1 GB | the same as `home/` above, for named sessions |
| `session-state/*/files/` (inside the homes above) | 2.9 GB | screenshots, logs, build output the model saved |
| everything else | ≈ 120 MB | `run.json`, `summary.json`, `brief.md`, `inputs/`, `answer.md`, `messages.md`, `diff.patch`, logs |

`stdout.raw` compresses to 14.8% with xz (`lzma` preset 6) and 20.7% with gzip, measured on 151 runs (520 MB).

## Goal

1. Keep, until the purge age (default 180 days), everything the skill wrote about a run, the model's files at their
   original paths, and the full event stream in compressed form.
2. Drop, once a run is past the prune age (default 7 days), what serves only a live run or resuming it: Copilot's
   internal conversation state, `TMPDIR`, the `--isolate` clone and the caller's `.git/config` backup.
3. Past the purge age, delete the run or session whole.

The skill is used from any project, so every rule keys on a path's role in the skill's layout, never on what a
project puts there. No rule names a language, a tool or a project.

Not a storage bound: kept model files have no size cap, and a conversation stays whole while any of its runs is
recent. At the measured rate the 180-day steady state is about 25 GB of model files, 9.5 GB of compressed streams
and 1 GB of records.

## What is kept and what is dropped

A prune touches only directories the pruned object **owns**: `<run_dir>/` for a run, the session's own directory for
a session. It never follows `meta["home"]` or `snapshot_root`, which for a resumed run point at the first run's home
and clone, and for a session turn at the session directory. A session turn's `<run_dir>` has no `home/` or `work/`.

### In a run directory: a denylist (anything not listed is kept)

The skill owns this layout, so an unknown file is one it wrote on purpose and stays.

| Dropped | Why it is safe |
|---|---|
| `stdout.raw` → replaced by `stdout.raw.xz` | lossless; nothing reads `stdout.raw` once `summary.json` exists (`finalize` reads it, and during a live run `without_answer`; `finalize_once` and `settle` return an existing summary first) |
| `stdout.raw.xz.tmp` | the compression scratch file (below) |
| `home/`, except what the home allowlist keeps | used only by a live run, its follow-up, `resume` and the next turn |
| `tmp/` | the run's `TMPDIR` |
| `work/`, `work.tmp/` | the `--isolate` clone; its tracked changes are in `diff.patch`, which `apply_cmd` applies. Gitignored files in the clone are not in the patch and are lost |
| `git-config.json` | the caller's `.git/config` backup, needed only until the summary is written; it can contain remote URLs with tokens |
| `caller-dirty.patch` | used only while creating the clone |

Kept, among others: `run.json`, `summary.json`, `supervisor.json`, `brief.md`, `inputs/`, `answer.md`,
`messages.md`, `diff.patch`, `stderr.log`, `supervisor.log`, the marker files (`lock` may be held; they are empty).

### In a home: an allowlist (anything not listed is dropped)

Copilot owns this layout and may add new internal state at any version, so only what the model itself wrote is kept:

- `session-state/<uuid>/files/`
- `session-state/<uuid>/checkpoints/`, `session-state/<uuid>/research/`, `session-state/<uuid>/plan.md`

Everything in a run directory stays at its path, so absolute paths in `answer.md` and `messages.md` remain valid.
Nothing is merged. The one move is a pruned session's directory (below), whose files keep their relative paths.

### When nothing is pruned

Only a clone can hold the only copy of a run's changes; an in-place run's changes are in the caller's tree, which
gc never touches. So the rule applies only to isolated work:

- An unnamed conversation whose runs have `isolate_source` is **not pruned** while any of its runs has a summary that
  could not fully track its changes: `files_changed` is `null`, or `files_changed` is non-empty and `diff_file` is
  `null`.
- A session with `isolate_source` is not pruned while its `session.json` has `"untracked_changes": true`. A turn
  sets this flag when it ends (in `finish_session`, under the session lock) if its summary meets the condition above,
  and nothing clears it, so the evidence survives when old turns are purged before the session. `gc` also sets it,
  under the session lock in step 1, when any of the session's turns still in `runs/` meets the condition: that
  covers sessions whose turns ended before this change (the first pass over an existing state directory) with the
  same rule, without a separate migration step. A turn counts for its session when it has the session's name and
  `isolate_source`, whatever its conversation: a session's directory and clone can hold more than one (a first turn
  that saved none, then the one the session adopted), and a turn of an earlier session of the name counts too, which
  keeps a session whole rather than lose a clone. The turns of a session that gc could not lock or found active in
  step 1 are pruned, not purged, in that pass: they may be the only evidence until a pass sets the flag.

Such a conversation or session stays whole until the purge age, and `gc` lists it under `warnings` ("kept whole:
isolated changes not fully tracked"). In-place runs, including runs outside a git repository (always
`files_changed: null`), are pruned normally.

## Caller-visible behaviour

- **Runs.** Pruning writes `"pruned": <unix time>` into `run.json`. It means "no longer continuable", not "cleanup
  finished". `resume RUN_ID` checks this right after refusing a session turn (a session's turns share the session's
  uuid and its conversation lives in the session directory, so a pruned old turn says nothing about it; `run
  --session` continues it) and is refused with exit 3 when any run of the conversation
  (`conversation_runs`) is pruned: "the conversation of run X was pruned by gc on <date>; its answer, summary and
  diff are kept". `status` adds `"pruned": true`. `summary.json` is not changed. `result`, `answer_file`,
  `messages_file`, `diff_file`, `apply_cmd` and `undo_cmd` work as before.
- **Sessions.** A pruned session is moved from `sessions/NAME/` to `pruned-sessions/NAME-<unix seconds>/` (outside
  `sessions/`, so it is never taken for a live session; the time is the digits after the last `-`). The name is free
  again: the next `run --session NAME` starts an ordinary new session, exactly as after today's gc. The archived
  directory keeps `session.json`, `session.patch` and the home allowlist at the same relative paths.
  Paths the old turns recorded under `sessions/NAME/` — in `answer.md`, `messages.md` and `session_patch` /
  `session_apply_cmd` — then point at nothing, or at a new session of the same name. SKILL.md says so: an old
  session's files and patch are in the first `pruned-sessions/NAME-<t>/` whose `<t>` is after the turn's `created`.

## `gc` command

```
gc [--older-than DAYS] [--purge-after DAYS|never]
```

- `--older-than` (default 7): prune due runs and idle sessions.
- `--purge-after` (default 180, or `$COPILOT_DELEGATE_PURGE_AFTER`; `never` disables the purge, not the prune):
  delete due run groups, sessions and archived sessions whole, pruned or not. `--purge-after 0` deletes everything
  due under `--older-than`, which is today's behaviour. Refused when greater than 0 and less than `--older-than`.
- Output: `{removed: [...], pruned: [...], warnings: [...], freed_bytes: N}`.

## How a gc pass runs

Each object is classified first, then handled once: purge, prune, or leave. Nothing due for purge is compressed.

A whole pass, including compression and `empty_trash`, holds a second lock, `gc-pass.lock`, taken without waiting;
if another gc holds it, `gc` exits at once with `{removed: [], pruned: [], warnings: ["another gc is running"]}`.
So two passes never touch the same run, scratch file or trash entry. `gc.lock` keeps its role (`resume` against gc)
and is held only for steps 1–3.

**Under `gc.lock`:**

1. **Sessions first**, so their runs are still there. For each session in `sessions/` whose lock gc gets without
   waiting: if `current_run` exists, settle it with `session_locked=True` and skip the session if it is still active
   (a missing `current_run` counts as ended). Re-read `session.json`. Due when the existing idle rule holds (the
   directory and its entries older than the age). Purge-due → move whole into `trash/`. Prune-due and not held by
   `untracked_changes` → rename the directory to `pruned-sessions/NAME-<now>/`. The session lock is held from the
   settle through the rename; from then on the session no longer exists for `run --session`.
2. **Archived sessions.** For each `pruned-sessions/*`: purge-due by the time in its name → `trash/`. Otherwise drop
   whatever its home has outside the allowlist, plus `work/`, `work.tmp/` and `caller-dirty.patch` (renamed into
   `trash/`). A gc interrupted after step 1 finishes this next time.
3. **Runs.** Group as today (an unnamed conversation's runs together, due only when all are due under `gc_due`; a
   session turn is its own group). Runs already marked `pruned` are not settled again (they ended before being
   marked). For a group:
   - Purge-due → move whole into `trash/` as today.
   - A run with no `options` in `run.json` (`launch_failed`, Copilot never ran) → move whole into `trash/` at the
     prune age, as today: nothing in it is worth keeping, and marking it would reset its only age (the directory
     mtime).
   - Prune-due and not held by the isolated-tracking rule → re-read each run's `run.json` (never write from the enumeration snapshot), mark
     every run `pruned` (atomic write; any order, since `resume` checks the whole conversation), then rename each
     denylisted part except `stdout.raw` into `trash/`.
   - A marked run is re-checked on every pass, so an interrupted prune is completed by the next gc.

**After releasing `gc.lock`:**

4. **Compress** the `stdout.raw` of every marked run that still has one: write `stdout.raw.xz.tmp`, close it,
   `os.replace` it to `stdout.raw.xz`, then delete `stdout.raw`. A leftover `.xz.tmp` is overwritten on retry; a
   missing `stdout.raw` or run directory is skipped; a write that fails (a full disk) deletes its `.xz.tmp`, keeps
   `stdout.raw` and is reported in `warnings`. Done outside `gc.lock` because it is slow (single-threaded xz)
   and a marked run's `stdout.raw` has no reader or writer, so `resume` never waits for it; `gc-pass.lock` keeps
   other gc passes away.
5. **`empty_trash`**, as today, with two changes: it unlinks entries that are not directories, and `rmtree` gets an
   error handler that adds `u+w` to the parent of a failing path and retries that path, so read-only trees at any
   depth are removed.

Each dropped part is renamed straight to `trash/<uuid>` (a file or a directory), so trash entries are complete when
they appear.

## Smaller changes that keep scans cheap

With 180 days of runs kept (about 18,500 at the measured rate), the scans over `runs/` must not parse ended runs:

- `concurrent_writers` skips a run that has `summary.json` (one `stat`) before reading its `run.json`.
- `gc` does not settle runs already marked `pruned`.

`conversation_runs` keeps scanning every run: run ids carry a wall-clock time and a random suffix, so they are not a
safe lower bound for a conversation's members.

## First run on an existing state directory

The first pass over a large state directory may settle many lost runs while holding `gc.lock`, and then compress
gigabytes. It is run by hand, once, as part of rolling this out.

## Tests

In `tests/test_lifecycle.py`, with the existing fake Copilot:

- A due run is pruned: kept files byte-identical, `stdout.raw.xz` decompresses to the original, dropped parts gone,
  the home allowlist kept at the original paths, `pruned` set; a second gc changes nothing.
- An isolated conversation with a run whose summary has `files_changed: null` (or changes without a diff) is left
  whole, with the warning, until purge; an isolated session with `untracked_changes` likewise, also after the turn
  that set it was purged; an isolated session with such a turn but no flag (ended before this change) gets the flag
  from gc and is kept. A non-git run and an in-place run with `files_changed: null` are pruned.
- A second `gc` while one is running exits at once with the warning; a pass interrupted during compression is
  completed by the next one.
- Interruption: after marking some runs of a group; after renaming some parts; with a leftover `.xz.tmp`; after a
  session was archived but before its parts were dropped → `resume` of any run in the conversation is refused, and
  the next gc completes the work.
- `resume` of a pruned run, including an isolated one whose cwd was in the dropped clone → exit 3 with the pruned
  message; `result`/`status` still work; `apply_cmd`/`undo_cmd` still apply.
- A pruned session: archived under `pruned-sessions/`, then `run --session NAME` starts a new session; the archive's
  `session.patch` is intact.
- Pruning an old turn of a live session leaves the session directory untouched.
- A session whose current turn's supervisor died while Copilot still runs → not pruned; a session whose
  `current_run` was already purged → handled as ended.
- A conversation with one due run and one not due → nothing pruned.
- A lost run past the age → summary written from `stdout.raw` before anything is dropped.
- Stale enumeration: `run.json` read before its full record is written → marking does not overwrite it.
- `launch_failed` runs are removed whole at the prune age.
- `--purge-after`: 180 default; `never`; `0` = today's behaviour; the env variable; a value between 0 and
  `--older-than` refused; archived sessions purged by their name's time.
- `empty_trash` removes single files and nested read-only directories.
- `concurrent_writers` skips ended runs (observable result unchanged).

## Not in scope

- Automatic gc (phase 2, its own spec): needs a detached spawn after `resume` releases the gc lock, no inherited
  stdout or run marker, `gc-last` written under the lock, and an opt-out in the test helpers.
- Late finalization of a lost in-place run restores a stale `.git/config` backup and snapshots the caller's later
  edits into the run's diff. This exists today (`settle` → `finalize`, reached from `status`, `wait` and
  `concurrent_writers`, not only `gc`), so it is fixed on its own, before phase 2 makes gc routine.
- Filtering streaming deltas when the supervisor writes `stdout.raw`: the file is handed to Copilot directly so that
  Copilot survives a supervisor death; a pipe would change that.
- A size cap on `files/`.

## Docs to update

`SKILL.md` (the `gc` line and options, the resume refusal list, what a pruned run still offers, `pruned-sessions/`
and old session patches) and `docs/2026-10-01-copilot-delegate-design.md` (state layout, gc).

# copilot-delegate: a session continues its conversation after an interrupted turn

Status: v2.1, 2026-11-01 (two review rounds folded in; round 2: ready to plan). Ships in the same plan as `2026-10-31-gc-prune-design.md`;
reviewed separately.

## Problem

`run --session NAME` is meant to be one conversation across turns. Today a turn becomes the session's conversation
only when a `result` event from either of its processes names that conversation or no conversation
(`finish_session`, `lib/copilot_delegate.py:808-819`). A turn killed before Copilot writes a `result` (a timeout
is the usual case; a stop sometimes still gets one, `tests/fixtures/aborted_with_result.jsonl`) therefore leaves the
session without a conversation when it was the first turn, and the next turn starts a new one with only a warning
(`prepare_run`, `:1150-1153`). The model loses everything it read and did.

Evidence from the state dir (2026-11-01):

- Session A: conversation 1 ran for 2 h until the timeout, ended `abort`,
  `usage_checkpoint` 15, `session.shutdown`, no `result`. The next turn started conversation 2 from scratch
  ("checkpoints: 0") and that is `session.json`'s `uuid`. Sessions B and C show the same
  pattern: two conversations in `home/session-state/`, the first abandoned.
- Across all runs whose home still exists, Copilot saved the conversation state (`session-state/<uuid>`) in every
  `timeout` (10), `aborted` (33) and `invalid_request` (1) run, and in 8 of 12 `copilot_error` runs.
- A timed-out conversation resumes: `resume` continued two runs that hit the 2 h timeout
  (each `<run-id>` → a new `<run-id>`);
  both ended `done` in the same conversation (one `session-state` dir, `result` naming it, no foreign-conversation
  warning). The stale `inuse.*.lock` a killed process leaves behind did not get in the way.

## Decision

A session continues its conversation whenever Copilot saved it (except after a turn refused as `invalid_request`);
a `result` is no longer required.

1. **Adopting the conversation.** At the end of a turn (`finish_session`, under the session lock), when the session
   has no `uuid` yet, record `uuid = meta["session_uuid"]` if either:
   - a `result` from this turn names this conversation or none (today's rule, kept so a change in Copilot's state
     layout cannot silently stop sessions from continuing), or
   - `conversation_state(meta)` exists and the turn's `failure_reason` is not `invalid_request`.

   `invalid_request` (bad model or effort) without such a `result` is not adopted: the natural next step is to
   rerun the same session name with a corrected option, and a conversation that never had a model turn is not worth
   the risk of being unresumable. The exclusion sits on the second branch only. The first branch keeps today's
   behaviour, which also adopts an unsupported-effort turn whose `result` names the conversation, and it must: a
   turn whose first process ran and whose follow-up was refused is `invalid_request` too, and its first process's
   `result` is what keeps the conversation.

   - `completed` is dropped; "the session has a conversation" is `uuid` being set. Existing `session.json` files
     with `completed: true` also have `uuid` (both are written together at `:817-819`).
   - Once set, `uuid` never changes. Starting over means a new session name; there is no `--fresh`.
   - The warning for a turn that starts a new conversation becomes "this session has no conversation to continue
     yet: this turn starts a new conversation".
2. **Usage accounting.** `premium_total` stays the base the next turn's `premium_requests` is counted from, under
   the existing rule: only usage of the conversation the next turn resumes. `analyse` is unchanged: `total` is the
   highest cumulative figure any of the turn's own-conversation processes reported in a `result` or a
   `session.usage_checkpoint`, or `None` when there was none. After this turn's adoption decision,
   `finish_session` sets `premium_total = max(total, meta["premium_before"] or 0)` when `total is not None` and
   `sess["uuid"] == meta["session_uuid"]`; otherwise it leaves `premium_total` as it is. A conversation adopted
   with no usage reported leaves `premium_total` unset, and the next turn counts from 0, as for a new conversation.
   Usage an interrupted turn spent after its last checkpoint shows up in the next turn's cumulative total, as it
   already does for resumed turns.
3. **Default brief.** `run --session NAME` without `--prompt-file` continues with `RESUME_PROMPT` (`:60`, the
   brief `resume` already uses). An explicit `--prompt-file F` or `-` is read before any lock as today, and an empty
   brief is still refused; an absent one is passed on as "none" and resolved in `prepare_run` after the previous
   turn is settled (`:1146`), because only then is `uuid` final (a lost first turn is finalized there).
   - `brief.md` is written after that decision (it is written first today, `:1123`).
   - When the session has no conversation to continue, the run is refused with exit 3, "session NAME has no
     conversation to continue: --prompt-file is required". Two checks: no `session.json` is refused before the
     session dir is created (`:1136`), so a mistyped name leaves no session dir; a `session.json` without `uuid`
     is refused only after `settle` (`:1146`), never earlier, or a lost first turn would never be adopted in time.
     The run dir is removed as for any refusal before launch; the `session-locks/NAME` file `start_run` created
     stays, as it does for every session.
   - `run` without `--session` still requires `--prompt-file`. `--model` is still required on every turn.

Recovering from an interrupted turn is then one command:

```bash
$CD run --model M --session NAME [same options] --wait 100
```

## Not changed

- `resume RUN_ID` still refuses a session turn and points to `run --session NAME`.
- Pinned options, the busy check and settling the previous turn are unchanged.
- An isolated session keeps its clone and `session.patch` across the interrupted turn, as today.
- `resumed: true` and the unchanged `session_uuid` in the summary are how the caller sees a continuation; the
  previous turn's own summary already told it how that turn ended. No extra warning.
- gc: a session idle past `--older-than` is pruned whole (gc-prune design) and its name freed, so a later turn with
  that name starts a new conversation. Both changes edit `finish_session`; the gc-prune `untracked_changes` flag is
  written in the same `session.json` write.
- Existing sessions are not repaired: their abandoned first conversations stay abandoned.

## Accepted limits

- A conversation whose state exists but cannot be resumed (corrupt, or a later Copilot version refuses it) leaves
  the session failing on every turn, with Copilot's error in `error`. The way out is a new session name. Not seen
  so far.

## Tests

In `tests/test_lifecycle.py`. Two fake Copilot modes are added in `tests/fake_copilot.py`:

- `checkpoint_hang`: replays the fixture up to and including its last `session.usage_checkpoint`, flushes, then
  blocks until killed, so a timed-out or stopped turn has a checkpoint and no `result`.
- `nostate`: replays the fixture without creating `session-state/<uuid>`, so events (including a checkpoint) exist
  without saved state.

Cases. Each continuation case asserts on the argv the fake recorded (`--resume UUID`, no `--session-id`, the same
`COPILOT_HOME`) and on the prompt it received, not only on the summary:

1. First turn `checkpoint_hang` with a short `--timeout`, state saved: the next turn has `resumed: true`, the same
   `session_uuid`, `--resume`, and `premium_requests` counted from the first turn's checkpoint. Same for a first
   turn that is stopped. Replaces `test_usage_of_a_turn_without_result_is_not_the_sessions_total`.
2. First turn interrupted before any checkpoint (the existing sleep mode), state saved: adopted; `premium_total`
   unset; the next turn counts from 0.
3. First turn `nostate` without `result`: not adopted; the next turn starts a new conversation with the reworded
   warning. A checkpoint alone does not adopt. First turn `nostate` with a normal own `result`: adopted, with its
   total recorded (the first branch does not depend on the state on disk).
4. First turn `effort_unsupported.jsonl` (state saved, `invalid_request`): adopted by the first branch, because its
   `result` names the conversation (today's behaviour). First turn `invalid_request` with state saved and no
   `result`: not adopted.
5. `test_followup_reporting_less_premium_does_not_lower_the_total` additionally asserts the session's `uuid` is the
   first process's conversation and the next turn resumes it.
6. A first turn whose `result` names another conversation and whose own state exists: adopted (replaces the
   expectation in `test_first_result_in_another_conversation_does_not_complete_the_session`); the foreign process's
   usage is still left out.
7. Default brief after a lost first turn: turn 1 in `checkpoint_hang`, its supervisor killed (as in
   `test_next_turn_recovers…`), then `run --session` without `--prompt-file` and without an intervening
   `status`/`result`: turn 1's Copilot is stopped, the new turn resumes its uuid, and the recorded prompt carries
   `RESUME_PROMPT`.
8. `run --session NEW` without `--prompt-file`: exit 3 with the reason, no `sessions/NEW/` and no run dir left.
   A session whose only turn was `nostate` without `result`, then `run --session` without `--prompt-file`: exit 3
   after settling, run dir removed.
   `run` without `--session` and without `--prompt-file`: exit 3 as today. `--prompt-file` of an empty file: exit
   3 as today.
9. An isolated session whose first turn is interrupted after editing: the next turn resumes, works in the same
   clone, and `session_patch` covers both turns.
10. Existing `completed` assertions (`:799`, `:806`, `:1149`, `:1162`, `:1169`, `:1176`) become `uuid` assertions;
    `test_failed_first_turn_gets_a_fresh_uuid` (`:707`) is rechecked against the adoption rule and the warning text.

## Docs

- SKILL.md: the `run` synopsis (`:23`) shows `--prompt-file` as optional with `--session`; the `--session` row says
  later runs continue the conversation also after an interrupted turn and that a new name starts over; a short
  "Continuing a session" paragraph next to "Continuing a run" with the one-command recovery and the default brief.
- Design doc: the Interface line (`:78`), the Sessions bullet, and the `premium_requests` paragraph (the "new
  conversation only once a `result` names it" clause becomes "once adopted").

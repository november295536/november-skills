# Cross-check: SDK engine plan vs acceptance criteria

Date: 2026-12-08. Compares `2026-12-08-sdk-engine-plan.md` (written by Fable) with
`2026-12-08-sdk-engine-acceptance.md` (written by gemini-4-neon). The two were written independently from
`2026-12-08-sdk-engine-context.md`.

The plan covers almost every criterion. Below are the places where the two disagree, or where one side is missing
something.

## Errors in the acceptance criteria

- **AC-A2 lists exit code `130`** (Ctrl-C during `run`). The current code has no such exit code (`grep 130
  lib/copilot_delegate.py` finds nothing), and SKILL.md documents `0 1 2 3 124`. Remove it.

## Deliberate behaviour changes in the plan that the criteria treat as parity failures

The criteria allow a deliberate change only when it is documented ("Parity exception"). Each of these needs a line
in SKILL.md and the design doc, and an amended criterion.

| # | Plan change | Criterion it breaks | Proposed resolution |
|---|---|---|---|
| X1 | `--allow-shell` becomes valid with `--tools read` (a restricted read-only shell) | AC-A3: `--allow-shell` outside `edit` → exit 3 (today `resolve_options`: "only valid with --tools edit") | Accept the change. It is what makes `read-shell.json` truly read-only. Amend AC-A3 |
| X2 | The event stream is stored as `events.jsonl(.xz)`, not `stdout.raw(.xz)` | AC-A10 | Accept: SDK events are not Copilot's stdout. Amend AC-A10 to name `events.jsonl(.xz)`; old runs keep `stdout.raw.xz` |
| X3 | `models`: `multiplier` changes from a string ("1x") to a number, `source: "sdk"`, and `name` is added | AC-A11 | Accept (it is informational), or keep the string for strict parity. **Small decision** |
| X4 | `interrupt` without `--prompt-file` ends the run (`aborted` / `interrupted`, conversation saved) | AC-B2 says the supervisor keeps running and `send` stays possible | Accept the plan's version (continue with `resume`), and amend AC-B2. The two agree that `interrupt --prompt-file` continues the run |
| X5 | `policies/read-shell.json` becomes `tools: read` + allowlist | — (AC-C1 requires the result) | No conflict; listed because it changes existing callers' behaviour |

## Criteria the plan does not yet meet

| # | Gap | Criterion | Fix in the plan |
|---|---|---|---|
| G1 | `runtime_shim.py` gets `COPILOT_DELEGATE_PIDFILE` through the environment and would pass it on to Copilot and everything it starts | AC-C9 (exact environment) | The shim removes the variable before `exec` (phase 2 test) |
| G2 | The plan does not say which `COPILOT_HOME` `models` and `doctor` use | AC-A11, AC-C10 (never write `~/.copilot`) | Give both a dedicated home made by `prepare_home`, as the ACP code does today (phase 2) |
| G3 | No test that runs the same calls with and without CLI auto-approval | AC-C6 | A fake-runtime scenario pair, "hook only" (1.0.114-like) and "hook + permission request" (1.0.122-like), with identical decisions (phase 4) |
| G4 | The pins must live in "a version-controlled specification", but the skill directory is not a git repository | AC-F1 | **User decision**: put `~/.claude/skills/copilot` under git, or drop "version-controlled" from the criterion |
| G5 | The upgrade procedure is described in the plan but not delivered as a document | AC-F4 | Phase 11 adds `docs/upgrade-checklist.md` with the exact commands and the current pins |
| G6 | The offline suite is not required to run with an empty `HOME` | AC-H1 | Phase 4 runs the suite with `HOME` pointing at a temp directory, and asserts no network and no tokens |
| G7 | Unknown-model zero-cost path when `list_models()` fails | AC-E9 | Already covered: `session.error` arrives before a model call. Add it to the phase 4 live check |

## Items both documents agree on

- Hook-first policy: the hook never returns `allow`, and a hook exception means deny.
- The handler re-checks shell requests with `commands[].identifier`.
- Pinned SDK 2.0.9 + CLI 1.0.122, with a protocol gate.
- Fail-closed account check against `<copilot-login>`.
- ask_user off by default, with a timeout and a fallback answer.
- Premium requests from `get_metrics()` deltas.
- Resume of old-engine conversations, with the options passed again.
- Unknown model → `session.error` → exit 3.
- Offline default suite, plus a live haiku smoke budget (plan: about 8 across phases; criteria: ≤ 5 per full
  smoke run).

## Decisions needed from the user

1. X3: `models` multiplier as a number (plan) or a string (parity).
2. G4: version the skill directory with git.
3. Soak rule before deleting the CLI engine: the plan proposes 14 days and 30 real runs.

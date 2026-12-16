# copilot-delegate design

copilot-delegate lets a Claude Code session hand work to a GitHub Copilot model (GPT, Gemini, Claude) and get the
answer back. The `copilot:copilot-wrapper` agent is the normal caller: the main session gives it a request (as the
`copilot:delegate` skill describes), and the agent runs and supervises the Copilot runs, then returns one report.
The CLI can also be used directly.

## Shape

```
main session ── Agent(copilot:copilot-wrapper) ──▶ agent ── Bash ──▶ copilot-delegate (short commands)
                                                                        │
                                                              detached supervisor per run
                                                                        │
                                                               Copilot SDK runtime ──▶ model
```

- Claude Code's Bash tool holds a command for at most 10 minutes, and a run can take an hour. So each run has a
  detached supervisor, and the caller talks to it with short commands. This is the same model as a Claude Code
  background subagent: start, wait for a notification, send follow-ups, stop.
- The engine is the Copilot SDK (JSON-RPC to the Copilot runtime), pinned in `requirements.lock` and
  `engine_pin.json`. ACP (`copilot --acp`) was considered and not used: it needs a live stdio connection, and Copilot's
  ACP mode does not send permission requests.

## Commands

| Command | Does |
|---|---|
| `run` | start a run; prints its `run_id` and returns at once |
| `wait ID… [SECS]` | returns when any listed run ends or needs a decision |
| `status ID` | progress and recent events while running; pending decisions; the end report once ended |
| `decide ID QID approve\|deny\|answer [TEXT]` | resolve a pending permission or question |
| `send ID` | message a run: queued while it runs (`--now` interrupts), continues the conversation once it ended |
| `stop ID` | stop a run |
| `models` | the models the account can use |
| `gc` | remove old runs (manual) |
| `doctor` | check the setup; shows the Copilot account in use |

An ID names a conversation, like a Claude Code agent id: `send` to an ended run continues it under the same ID.
Each turn is a run directory of its own (the first turn's is the ID's); any turn's id resolves to the conversation,
and `status`, `wait`, `send` and `stop` act on its latest turn. The run's options carry over to every turn.

Output: the end report is text, everything else one JSON object. `status` exits like `wait`: 0 done, 2 failed,
3 invalid or unknown, 124 still active; JSON while active, with the question and approvals to decide.

## Run options

`--prompt-file F|-`, `--model`, `--effort`, `--tools read|auto`, `--cwd`, `--add-dir`, `--isolate`, `--timeout`,
`--schema`.

- `read`: Copilot can read and run read-only commands. An OS sandbox blocks every local write except to the run's
  own scratch directory and the user's temp directory (`getconf DARWIN_USER_TEMP_DIR`, under `/var/folders`). The
  runtime's seatbelt profile allows that one whatever the config says; putting it in `deniedPaths` also denies
  reads, so a run whose cwd is inside it cannot work.
- `auto` (default): Copilot can also edit files, build, test and install inside its working tree.
- `--isolate`: work in a clone and return a patch; the caller's checkout is untouched.
- `--schema`: always sent with `strict: true`, so each provider's strict-mode rules apply on top of the schema.

Settings (`~/.config/copilot-delegate/config.json`), not flags: `subagents` (default on), `account` (see Environment),
`permissions` (see Approvals).

## Approvals

Every tool call Copilot makes goes through one chain:

1. **The user's lists** in `config.json` `permissions`, all empty by default:
   - `deny`: refused, no one is asked;
   - `ask`: goes to the caller; the runtime may still assess it, and that assessment is ignored;
   - `allow`: approved.

   Precedence is deny > ask > allow, as in Claude Code.
2. **The judge** (Copilot's built-in assessor) decides everything the lists do not match. Its instructions say that
   anything that acts outside this machine, and anything it is unsure of, goes to the caller.
3. **The caller** decides what the judge passes on, through `wait` → `status` → `decide`.

```json
{"permissions": {"deny": [], "ask": ["git push", "gh pr merge"], "allow": ["npm run test:*"]}}
```

Matching is deliberately simple:
- A command line is split into commands on `&&`, `||`, `;`, `|`, a single `&` and newlines, and each command into
  words with shell quoting. An entry must itself be one command.
- An entry matches when its words are the leading words of a command. A trailing `*` on the last word matches any
  suffix, so `test:*` matches `test:unit`.
- Variables are not expanded, and `sh -c`, `eval` and script files are not looked into.
- A line that cannot be split matches nothing, so it goes to the judge.
- For a whole line: deny if any command matches `deny`; else caller if any matches `ask`; else approved only if every
  command matches `allow`; otherwise the judge. `allow` never approves a line that contains a command or process
  substitution (`$(…)`, backticks, `<(…)`, `>(…)`), since it runs commands no entry was checked against.
- A call the lists do not decide always reaches the judge: the hook asks for every such call, so no tool is left to
  the runtime's own defaults. An `ask` match still lets the runtime run its assessment; the caller decides and the
  assessment is ignored.
- summary.json keeps one decision per call, its final verdict; a refusal is final. The event log is append-only and can
  also hold a verdict that a later refusal of the same call replaced.

The lists make common forms take a fixed route; they do not promise to catch every variant. The judge and the caller
are the backstop. The `copilot:copilot-wrapper` agent approves an action that leaves the machine only when its
request granted that exact action.

There are no built-in allow or ask rules and no level above `auto`. Two things are fixed:
- At `read`, the OS sandbox blocks every local write except to the run's scratch directory and the user's temp
  directory.
- A request to run outside the sandbox is refused.

Copilot also cannot drive its own run: a command whose first word is this CLI (by its basename) followed by one of
its control verbs is refused before the lists.

A test run on 2026-12-16 compared the two set-ups on the same review task with gpt-6.2-sol at `auto`: the built-in
rules, against everything going to the judge. With no rules the judge approved 24 of 25 calls and passed one
out-of-scope read to the caller. Wall time (94 s and 90 s) and premium requests (1.0 each) were the same.

## Environment

- Default: the Copilot runtime and the shells it starts inherit the caller's environment unchanged, as a Claude Code
  subagent does. Copilot then authenticates the way it normally does (a token in the environment first, else the
  `copilot login` account).
- With `account` set: the runtime gets no `GH_TOKEN`, `GITHUB_TOKEN`, `COPILOT_GITHUB_TOKEN` or
  `COPILOT_SDK_AUTH_TOKEN`, so it uses the `copilot login` account, which is checked against the setting. The shells
  still get the caller's full environment, tokens included.
- Pagers are always set to `cat` so no command waits on a key press.
- Three exceptions to "unchanged": Copilot's own settings (`COPILOT_*`, `GITHUB_COPILOT_*`) are not passed, so a
  caller setting such as `COPILOT_ALLOW_ALL` cannot change the run's permissions; at `read` the caller's `GIT_*` are
  dropped, so git uses only the run's hardened config; `PATH` loses relative entries and entries in the scratch
  directory, and at `read` also entries inside the run's roots, where the model could place a binary. At `auto`,
  root entries such as a repo's `.venv/bin` or `node_modules/.bin` stay, so the project's own tools work.

## End report

When a run ends, `wait` and `status` print what a Claude Code subagent notification carries, plus two lines:

```
run_id: 20261215-…   state: done            (failure_reason: … when it failed)
usage: 494k in (384k cached) · 16k out · 312 s
tool calls: 41 allowed, 3 denied
patch: …/diff.patch                          (--isolate only)
details: …/summary.json
---
<the answer>
```

`usage` sums `assistant.usage` over every agent, subagents included; `in` counts cached tokens too.
`tool calls` counts every tool call Copilot made, once per tool call id, by its final verdict from any stage (list,
judge or caller): denied if any of its records is a denial. A record without a call id is not counted; it stays in
summary.json's decisions.
`summary.json` keeps the full record: every decision, warnings, files changed, premium requests and token counts
(`usage`, `tool_call_verdicts`). There is one per turn, covering that turn only, with its `turn` number and
`conversation_id`; the report shows the latest turn.

## Files

- State: `~/.cache/copilot-delegate/runs/TURN_ID/` (summary.json, answer.md, events, diff.patch), one per turn.
  A turn's summary also records `resumed_from` and the conversation's `session_uuid`. The event stream is
  `events.jsonl` while the turn runs and `events.jsonl.xz` after it ends.
- `gc` prunes a conversation's turns together. A pruned run keeps its summary, answer, messages, diff, brief, the
  model's files under `home/session-state/<uuid>/` and the compressed events; only one `gc` runs at a time.
- `$COPILOT_DELEGATE_STATE` moves the state directory; `$COPILOT_DELEGATE_PURGE_AFTER` sets the default of `gc
  --purge-after`.
- Settings and model picks: `~/.config/copilot-delegate/` (`config.json`, `models.md`).
- Repo: the plugin is `plugins/copilot/` (installed by users). This design, the plan and the SDK upgrade checklist
  (`upgrade-checklist.md`) live in `docs/` at the repo root, which is not installed.

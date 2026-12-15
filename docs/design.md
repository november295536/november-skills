# copilot-delegate design

copilot-delegate lets a Claude Code session hand work to a GitHub Copilot model (GPT, Gemini, Claude) and get the
answer back. The `copilot:delegate` agent is the normal caller: the main session gives it a request, and the agent
runs, supervises and verifies the Copilot runs, then returns one report. The CLI can also be used directly.

## Shape

```
main session ── Agent(copilot:delegate) ──▶ agent ── Bash ──▶ copilot-delegate (short commands)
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

## Run options

`--prompt-file F|-`, `--model`, `--effort`, `--tools read|auto`, `--cwd`, `--add-dir`, `--isolate`, `--timeout`,
`--schema`.

- `read`: Copilot can read and run read-only commands. An OS sandbox blocks every local write except to the run's
  own scratch directory.
- `auto` (default): Copilot can also edit files, build, test and install inside its working tree.
- `--isolate`: work in a clone and return a patch; the caller's checkout is untouched.

Settings (`~/.config/copilot-delegate/config.json`), not flags: `subagents` (default on), `account` (see Environment).

## Approvals

Every tool call Copilot makes goes through one chain:

1. **Rules** approve simple, certain cases: known read-only commands and reads inside the run's roots.
2. **The judge** (Copilot's built-in assessor) decides anything slightly complex.
3. **The caller** decides what the judge cannot, through `wait` → `status` → `decide`.

A command line that names a tool or action able to act outside the machine (git's remote verbs, cloud, cluster,
container and deploy CLIs, package managers, HTTP and remote-shell clients, and words such as publish, deploy and
release) skips the judge and goes to the caller, at both levels, unless it is one plain command on a short allowlist
of reads. The `copilot:delegate` agent approves an outward action only when its request granted that exact action.
Outward actions hidden inside script files are left to the judge, which is told to pass them to the caller; this
part is best-effort.

There are no policy files, no allow or deny lists, and no level above `auto`.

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
  dropped, so git uses only the run's hardened config; `PATH` loses relative entries and entries inside the run's
  roots or scratch directory, where the model could place a binary.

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

`tool calls` counts every tool call Copilot made, by its final verdict from any stage (rule, judge or caller).
`summary.json` keeps the full record: every decision, warnings, files changed, premium requests and token counts.

## Files

- State: `~/.cache/copilot-delegate/runs/ID/` (summary.json, answer.md, events, diff.patch).
- Settings and model picks: `~/.config/copilot-delegate/` (`config.json`, `models.md`).
- Repo: the plugin is `plugins/copilot/` (installed by users). Design and plans live in `docs/` at the repo root,
  which is not installed.

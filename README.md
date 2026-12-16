# november-skills

A Claude Code plugin marketplace: one plugin per tool, under `plugins/`.

| Plugin | What it does |
|---|---|
| [`copilot`](plugins/copilot/) | A subagent that runs on a model of your choice through GitHub Copilot (GPT, Gemini, Grok, Claude), with the copilot-delegate command. |

## What the copilot plugin does

It hands a task from Claude Code to a GitHub Copilot model and returns the answer. Claude gives the request to the
`copilot:delegate` agent, which writes the brief, picks the model, runs and supervises Copilot, decides the tool
calls and questions that reach it, checks the result and returns one short report. Follow-ups go to the same agent.
The agent allows an action outside your machine (push, PR, publish, deploy) only when the request names it.

```
Agent({subagent_type: "copilot:delegate", description: "GPT review", prompt: "Goal: review `git diff main...` in /repo for correctness bugs. Level: read. Outward actions: none."})
```

Each run works at one tool level: `read` runs in the macOS sandbox and changes no files; `auto` can edit, build and
test in your tree, or in a clone that returns a patch.

The plugin's parts:
- the `copilot:delegate` agent, which does the work above;
- the `delegate` skill: hand a task to the `copilot:delegate` agent from your session;
- the `copilot-delegate` skill: the full command reference, at `plugins/copilot/skills/copilot-delegate/SKILL.md`. The
  agent loads it itself; read it to run `copilot-delegate` yourself;
- the `copilot-delegate` command, on the PATH of Claude's Bash tool.

## Requirements

- macOS.
- Python 3.11–3.15 on PATH (`python3.15` … `python3.11` or `python3`).
- The GitHub Copilot CLI (`copilot`), only to sign in once with `copilot login`, on an account whose Copilot plan
  allows the CLI. copilot-delegate uses that login. Exception: if `GH_TOKEN` or `GITHUB_TOKEN` is set in your
  environment, Copilot uses that token's account instead; set `account` (Settings) to always use the `copilot login`
  account.

copilot-delegate downloads its own Copilot runtime in the background when a Claude Code session starts, into
`~/.cache/copilot-delegate/engine/`. You don't install or update it. Commands report "setup in progress" until it is
done.

## Install

```bash
claude plugin marketplace add november295536/november-skills
claude plugin install copilot@november-skills
```

Install the GitHub Copilot CLI (see GitHub's Copilot CLI docs) and sign in once with `copilot login`.

Start a new Claude Code session, or run `/reload-plugins`. That puts `copilot-delegate` on the PATH of Claude's Bash
tool (not your terminal's) and starts the Copilot runtime download. Then check the setup from Claude Code; it also
shows the Copilot account in use:

```
! copilot-delegate doctor
```

If it reports setup in progress, run `! copilot-delegate-setup --wait` and check again.

In the default permission mode, add `Bash(copilot-delegate:*)` and `Bash(copilot-delegate-setup:*)` to
`permissions.allow` in your Claude Code settings. The agent also runs `git status`, `mktemp -d` and, when you ask it
to apply a patch, `git -C … apply`: allow those too, or expect a prompt. Auto mode needs none of this.

## Model picks

The plugin ships its picks per task as a template. To choose your own models, copy it and edit the copy; the command
takes the newest installed version and keeps a copy you already have:

```bash
mkdir -p -m 700 ~/.config/copilot-delegate
[ -e ~/.config/copilot-delegate/models.md ] ||
  cp "$(ls -d "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"/plugins/cache/november-skills/copilot/*/skills/delegate/models.example.md \
    | sort -V | tail -1)" ~/.config/copilot-delegate/models.md
```

`copilot-delegate models` lists the models your account can use.

## Settings

`~/.config/copilot-delegate/config.json` is optional. Plugin updates never touch `~/.config/copilot-delegate/`.

```json
{
  "account": {"host": "https://github.com", "login": "YOUR-LOGIN"},
  "permissions": {"deny": [], "ask": ["git push", "gh pr merge"], "allow": ["npm run test:*"]}
}
```

- `account`: runs must use this Copilot login; a run under another login fails with `account_mismatch`.
- `permissions`: your rules for Copilot's shell commands, all empty by default.
  - `deny`: commands Copilot must never run.
  - `ask`: commands the agent must decide. A model decides any command not on a list, and it can approve one
    without asking, so list here every command that must be reviewed (for example `git push`).
  - `allow`: commands that run without a check.

  Deny wins over ask, ask over allow. An entry matches the leading words of a command; a `*` at the end of its last
  word matches the rest of that word, and a lone final `*` any further words. `copilot-delegate doctor` shows the
  lists and rejects an invalid one.

The full reference (every command, option, output and exit code, and the matching rules) is the
`copilot:copilot-delegate` skill (`plugins/copilot/skills/copilot-delegate/SKILL.md`).

## Updates

`claude plugin marketplace update november-skills` and `claude plugin update copilot@november-skills`. To receive
them automatically, set `extraKnownMarketplaces.november-skills.autoUpdate: true` in your Claude Code settings;
Claude Code then updates in interactive sessions and loads the new version after `/reload-plugins` or at the next
start.

## Troubleshooting

Run these commands from Claude Code with a `! ` prefix (or ask Claude to run them); they are not on your terminal's
PATH.

- **`doctor` exits 1**: its `problems` list says what is wrong (the Copilot runtime, the login, the account, the
  sandbox); fix that and run it again. An invalid `config.json` exits 3 and names the problem.
- **`account_mismatch`**: Copilot is logged in as another account. Run `copilot login` with the account in
  `config.json`, or change `account`.
- **Setup in progress**: the Copilot runtime is still downloading. `copilot-delegate-setup --wait` waits for it;
  then repeat the command.
- **A run waits for a decision**: `copilot-delegate status ID` shows the approval or question;
  `copilot-delegate decide` answers it. Left alone, an approval is denied and a question is left to Copilot after
  600 s.
- **Disk space**: runs are kept in `~/.cache/copilot-delegate`; `copilot-delegate gc` prunes old ones.

## Other agents

Untested outside Claude Code. The `copilot-delegate` command runs on its own, so any agent that can run shell
commands (Codex or Antigravity, for example) can use it: clone this repository and symlink
`plugins/copilot/bin/copilot-delegate` and `plugins/copilot/bin/copilot-delegate-setup` into a directory on PATH.
Point the agent at `plugins/copilot/skills/copilot-delegate/SKILL.md` as its reference, with the model picks in
`plugins/copilot/skills/delegate/models.example.md`; the loop of `run`, `wait`, `decide` and `send` is then that
agent's job. Not available there: the `copilot:delegate` agent, the skills' loading, and the runtime download at
session start. The runtime instead downloads on first use (commands report "setup in progress" until it is done),
or run `copilot-delegate-setup --wait`.

## Development

Run the offline suite with `(cd plugins/copilot && python3 -m unittest discover -s tests)`, on Python 3.11 and 3.15.
Try a working copy with `claude --plugin-dir plugins/copilot`, with `COPILOT_DELEGATE_STATE`,
`COPILOT_DELEGATE_CONFIG` and `COPILOT_DELEGATE_ENGINE_DIR` each pointing at a scratch path, so the installed copy is
never touched.

## License

GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`); the full text is in [LICENSE](LICENSE).
Each plugin carries the same license in its own directory. Running a plugin on your code does not put that code
under the AGPL.

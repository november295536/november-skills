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
- the `delegate-cli` skill: the full command reference. The agent loads it itself; load it only to run
  `copilot-delegate` directly;
- the `copilot-delegate` command, on the PATH of Claude's Bash tool.

## Requirements

- macOS.
- Python 3.11–3.15 on PATH (`python3.15` … `python3.11` or `python3`).
- The GitHub Copilot CLI (`copilot`), only to sign in once with `copilot login`. copilot-delegate reuses that login.

copilot-delegate downloads its own Copilot runtime on first use, into `~/.cache/copilot-delegate/engine/`; you
don't install or update it.

## Install

```bash
claude plugin marketplace add november295536/november-skills
claude plugin install copilot@november-skills
```

Check the setup; it also shows the Copilot account in use:

```bash
copilot-delegate doctor
```

In the default permission mode, add the allow rule `Bash(copilot-delegate:*)` (in `permissions.allow` of your
Claude Code settings) so the agent's calls do not prompt you; auto mode does not need it.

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
  - `ask`: commands the agent must decide. Copilot's judge, a model, decides what the lists leave and is told to pass
    outward or unclear calls to the agent, but it can miss one: put anything that must be reviewed here.
  - `allow`: commands that run without a check.

  Deny wins over ask, ask over allow. An entry matches the leading words of a command; a `*` at the end of its last
  word matches the rest of that word, and a lone final `*` any further words. `copilot-delegate doctor` shows the
  lists and rejects an invalid one.

The full reference (every command, option, output and exit code, and the matching rules) is the
`copilot:delegate-cli` skill (`plugins/copilot/skills/delegate-cli/SKILL.md`).

## Updates

`claude plugin marketplace update november-skills` and `claude plugin update copilot@november-skills`. To receive
them automatically, set `extraKnownMarketplaces.november-skills.autoUpdate: true` in your Claude Code settings;
Claude Code then updates in interactive sessions and loads the new version after `/reload-plugins` or at the next
start.

## Troubleshooting

- **`doctor` exits 1**: its `problems` list says what is wrong (the Copilot runtime, the login, the account, the sandbox);
  fix that and run it again. An invalid `config.json` exits 3 and names the problem.
- **`account_mismatch`**: Copilot is logged in as another account. Run `copilot login` with the account in
  `config.json`, or change `account`.
- **Setup in progress**: the Copilot runtime is still downloading on first use. `copilot-delegate-setup --wait` waits for it;
  then repeat the command.
- **A run waits for a decision**: `copilot-delegate status ID` shows the approval or question;
  `copilot-delegate decide` answers it. Left alone, an approval is denied and a question is left to Copilot after
  600 s.
- **Disk space**: runs are kept in `~/.cache/copilot-delegate`; `copilot-delegate gc` prunes old ones.

## Development

```bash
cd plugins/copilot
python3 -m unittest discover -s tests      # offline: empty HOME, no tokens, no network
cd ../..
python3 .github/scripts/validate.py . plugins/copilot   # claude plugin validate --strict, with one accepted warning
```

The accepted warning is that claude.ai refuses plugins with a `bin/` folder, which the plugin needs for its commands.
Run the suite on Python 3.11 and 3.15 before a change. Try a working copy without installing it with
`claude --plugin-dir plugins/copilot`, with `COPILOT_DELEGATE_STATE`, `COPILOT_DELEGATE_CONFIG` and
`COPILOT_DELEGATE_ENGINE_DIR` each pointing at a scratch path, so the installed copy is never touched. Every change
under `plugins/copilot/` bumps `version` in `plugins/copilot/.claude-plugin/plugin.json` and adds the matching
heading to `plugins/copilot/CHANGELOG.md`.

## License

GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`); the full text is in [LICENSE](LICENSE).
Each plugin carries the same license in its own directory. Running a plugin on your code does not put that code
under the AGPL.

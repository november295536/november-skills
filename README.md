# november-skills

A Claude Code plugin marketplace: one plugin per tool, under `plugins/`.

| Plugin | What it does |
|---|---|
| [`copilot`](plugins/copilot/) | A subagent that runs on a model of your choice through GitHub Copilot (GPT, Gemini, Grok, Claude), with the copilot-delegate command. |

## What the copilot plugin does

It hands a task from Claude Code to a GitHub Copilot model and returns the answer. The main session gives a request
to the `copilot:delegate` agent, which writes the brief, picks the model, starts and supervises the runs, decides
the tool calls and questions that reach it, verifies the result and returns one short report. Follow-ups go to the
same agent with `SendMessage`. The agent approves an action outside the machine (push, PR, publish, deploy) only
when the request names it, and never runs one itself.

```
Agent({subagent_type: "copilot:delegate", description: "GPT review", prompt: "Goal: review `git diff main...` in /repo for correctness bugs. Level: read. Outward actions: none."})
```

Each run works at one tool level: `read` runs in the macOS sandbox and changes no files; `auto` can edit, build and
test in its working tree, or in a clone with `--isolate`.

## Requirements

- macOS.
- Python 3.11–3.15 on PATH (`python3.15` … `python3.11` or `python3`); the launcher says so when none fits.
- GitHub Copilot CLI (`copilot`), logged in once with `copilot login`.

The Copilot SDK and its pinned runtime install themselves into `~/.cache/copilot-delegate/engine/` on first use;
they are not part of this repository and are not redistributed. Runs are kept in `~/.cache/copilot-delegate`
(override: `COPILOT_DELEGATE_STATE`).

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

Make your own copy of the model picks and edit it to choose your models. The command copies the template from the
newest installed version; if you already have a copy, it keeps it and still exits 0:

```bash
mkdir -p -m 700 ~/.config/copilot-delegate
[ -e ~/.config/copilot-delegate/models.md ] ||
  cp "$(ls -d "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"/plugins/cache/november-skills/copilot/*/skills/delegate/models.example.md \
    | sort -V | tail -1)" ~/.config/copilot-delegate/models.md
```

## Settings

`~/.config/copilot-delegate/config.json` is optional. Plugin updates never touch `~/.config/copilot-delegate/`.

```json
{
  "account": {"host": "https://github.com", "login": "YOUR-LOGIN"},
  "permissions": {"deny": [], "ask": ["git push", "gh pr merge"], "allow": ["npm run test:*"]}
}
```

- `account`: runs must use this Copilot login; a run under another login fails with `account_mismatch`.
- `permissions`: your rules for Copilot's shell commands, all empty by default. `deny` refuses, `ask` sends the call
  to the agent, `allow` runs it; deny wins over ask, ask over allow. An entry matches the leading words of a command;
  a `*` at the end of its last word matches the rest of that word, and a lone final `*` any further words.
  `copilot-delegate doctor` shows the lists and rejects an invalid one.

Each of Copilot's tool calls goes through your lists, then Copilot's judge, then the agent. The judge is told to
pass anything that acts outside the machine, and anything it is unsure of, to the agent; it is a model, not a
guaranteed gate. If a run warns that the judge's instructions could not be set, the judge may approve such a call
on its own; if it warns that the judge is off, every call the lists leave goes to the agent. Put commands that must
always reach the agent in `ask`.

While the plugin is enabled, `copilot-delegate` is on the PATH of Claude's Bash tool, the `copilot:delegate` agent
is available, and the skill loads as `/copilot:delegate` (also `/delegate` when no other skill holds the name). The
full command reference, with every option, output, exit code and the matching rules, is the `copilot:delegate-cli`
skill (`plugins/copilot/skills/delegate-cli/SKILL.md`), which Claude loads itself.

Updates: `claude plugin marketplace update november-skills` and `claude plugin update copilot@november-skills`. To
receive them automatically, set `extraKnownMarketplaces.november-skills.autoUpdate: true` in your Claude Code
settings; Claude Code then updates in interactive sessions and loads the new version after `/reload-plugins` or at
the next start.

## Development

```bash
cd plugins/copilot
python3 -m unittest discover -s tests      # offline: empty HOME, no tokens, no network
cd ../..
python3 .github/scripts/validate.py . plugins/copilot   # claude plugin validate --strict, with one accepted warning
```

`claude plugin validate --strict plugins/copilot` exits 1 on a single warning: claude.ai refuses plugins with a `bin/`
folder. The plugin needs `bin/` to put its commands on PATH in Claude Code, so CI accepts exactly that warning and
fails on any other finding.

Try a working copy without installing it: `claude --plugin-dir plugins/copilot`, with `COPILOT_DELEGATE_STATE`,
`COPILOT_DELEGATE_CONFIG` and `COPILOT_DELEGATE_ENGINE_DIR` each pointing at a scratch path of its own, so the
installed copy's runs, settings and engine are never touched. Every change under `plugins/copilot/` bumps `version`
in `plugins/copilot/.claude-plugin/plugin.json` and adds the matching heading to `plugins/copilot/CHANGELOG.md`; CI
checks this on every pull request and tags `copilot-vX.Y.Z` after the merge. Pull requests are squash-merged (one
commit per pull request on `main`), which the tagging relies on. CI runs the offline suite on one Python version per
event: 3.11 on a pull request, 3.15 after the merge. When that run passes, it tags every version still missing a tag
in its history, so a back-filled version's commit need not have passed its own run. Run the suite locally on a
version in between too, e.g. `(cd plugins/copilot && python3.13 -m unittest discover -s tests)` from the repository
root.

## License

GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`); the full text is in [LICENSE](LICENSE).
Each plugin carries the same license in its own directory. Running a plugin on your code does not put that code
under the AGPL.

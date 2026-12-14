# november-skills

A Claude Code plugin marketplace: one plugin per tool, under `plugins/`.

| Plugin | What it does |
|---|---|
| [`copilot`](plugins/copilot/) | A subagent that runs on a model of your choice through GitHub Copilot (GPT, Gemini, Grok, Claude), with the copilot-delegate and tf-readonly commands. |

## Install

```bash
claude plugin marketplace add november295536/november-skills
claude plugin install copilot@november-skills
```

Then make your own copy of the model picks and edit it to choose your models. The command copies the template from
the newest installed version; if you already have a copy, it keeps it and still exits 0:

```bash
mkdir -p -m 700 ~/.config/copilot-delegate
[ -e ~/.config/copilot-delegate/models.md ] ||
  cp "$(ls -d "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"/plugins/cache/november-skills/copilot/*/skills/delegate/models.example.md \
    | sort -V | tail -1)" ~/.config/copilot-delegate/models.md
```

Plugin updates replace the plugin directory but never touch `~/.config/copilot-delegate/models.md`.

While the plugin is enabled, `copilot-delegate` and `tf-readonly` are on the PATH of Claude's Bash tool, the
`copilot:delegate` agent is available, and the skill loads as `/copilot:delegate` (also `/delegate` when no other
skill holds the name). The CLI reference is the `copilot:delegate-cli` skill, which Claude loads itself.

### The `copilot:delegate` agent

The main session hands a whole task to the agent, which writes the brief, picks the model, launches and supervises the
runs, decides every tool call and question itself, verifies the result and returns a short report. Copilot never acts
outward (push, PR, publish, deploy, cloud); the agent itself performs exactly what the request grants. Follow-ups go
to the same agent with `SendMessage`.

The agent's launch denies are text matches, best effort: they catch the common outward commands but cannot see
inside scripts. The tool level is the real boundary: `read-shell` enforces it, at `auto` Copilot's judge is the last
check, and `all` has nothing beyond the denies, so the agent uses `all` only when the request asks for it.

```
Agent({subagent_type: "copilot:delegate", description: "GPT review", prompt: "Goal: review `git diff main...` in /repo for correctness bugs. Level: read-shell. Authority: none."})
```

In the default permission mode, add the allow rule `Bash(copilot-delegate:*)` (in `permissions.allow` of your
Claude Code settings) so the agent's calls do not prompt you; auto mode does not need it.

Updates: `claude plugin marketplace update november-skills` and `claude plugin update copilot@november-skills`. To
receive them automatically, set `extraKnownMarketplaces.november-skills.autoUpdate: true` in your Claude Code
settings; Claude Code then updates in interactive sessions and loads the new version after `/reload-plugins` or at
the next start.

## Requirements (copilot)

- macOS.
- Python 3.11–3.15 on PATH (`python3.15` … `python3.11` or `python3`); the launcher says so when none fits.
- GitHub Copilot CLI (`copilot`), logged in once with `copilot login`. Runs use that login; token variables
  such as `GH_TOKEN` are never passed to Copilot.

Runs and sessions are kept in `~/.cache/copilot-delegate` (override: `COPILOT_DELEGATE_STATE`). A state directory
that already holds runs from another copy of the tool is refused until it is adopted.

Runs use the Copilot SDK. The SDK and its pinned Copilot runtime install themselves into
`~/.cache/copilot-delegate/engine/` on first use; they are not part of this repository and are not redistributed.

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

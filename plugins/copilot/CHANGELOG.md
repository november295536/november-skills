# Changelog

One heading per release. Every pull request that changes `plugins/copilot/` bumps `version` in
`.claude-plugin/plugin.json` and adds its heading here.

## 0.0.1

First release as a plugin, on the existing Copilot CLI engine. Behaviour is unchanged apart from paths:

- `copilot-delegate` and `tf-readonly` are bare commands (the plugin's `bin/` is on PATH while it is enabled).
- `--policy NAME` without a `/` names a built-in policy (`--policy read-shell`); a policy file needs a path with a
  `/`. The `read-shell` policy no longer adds a directory: pass `--add-dir` for directories outside the cwd.
- The launcher picks a Python 3.11–3.15 and reports a JSON error (`kind: "setup"`) when there is none.
- `run.json` and `session.json` carry `format_version` (2; absent means 1) and `run.json` carries `engine`
  (`cli`). A record of a newer format or an unknown engine is still read when finished; an unfinished one is never
  settled (`result`, `wait` and `stop` exit 3; `status` shows `unknown`); no such record is modified (`resume` exits
  3, `stop` on a finished one does nothing, `gc` leaves it alone).
- The state directory must be adopted: a directory that already holds runs but no `state-adopted.json` is refused
  (exit 1, `kind: "state"`); an absent or unused one is adopted on first use.
- Licensed under AGPL-3.0-or-later.

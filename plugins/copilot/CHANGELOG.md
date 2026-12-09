# Changelog

One heading per release. Every pull request that changes `plugins/copilot/` bumps `version` in
`.claude-plugin/plugin.json` and adds its heading here.

## 0.0.3

- Docs only: the plan's Release CI paragraph describes one suite job per event (3.11 on pull requests, 3.15 after a
  merge) and tagging by the Release workflow after CI succeeds.

## 0.0.2

- Tests only: the two leftover-cleanup tests no longer assume that `/bin/sleep` hides its environment from `ps -E`
  (it does locally, but the hosted macOS runner showed it). The sleeper now runs without the test directory in its
  environment, so the tests exercise discovery by descendant on every machine.
- Tests only: `Resumes.test_running_runs_and_a_second_resume_are_refused` waits until the resumed run's Copilot
  has started before stopping it. Under load the stop could land first, and that run then never reached Copilot.
- Docs: the plan's Release CI paragraph says which Python versions CI runs the suite on (3.11 on pull requests,
  3.11–3.15 after a merge).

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

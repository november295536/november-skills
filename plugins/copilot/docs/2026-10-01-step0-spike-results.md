# Step 0 spike results (2026-10-01, Copilot CLI 1.0.90, macOS)

Method: `copilot -p` with a throwaway `COPILOT_HOME` per case, generated `settings.json` (floor-like sandbox),
`env -i`, dummy secrets only, 0x model unless noted. To test the sandbox *alone*, Copilot's own permission layer
was opened with `--allow-all-tools --allow-all-paths --allow-all-urls` (never used by the real tool). One command
per run (after a sandbox block the model stops by itself — "Do not attempt workarounds").

## Sandbox (Seatbelt) holds
- Reads in `$HOME` outside the policy (`~/Documents`, a dummy file, `~/.ssh/config`): Operation not permitted.
- Writes to `$HOME`: blocked. `launchctl submit`: fails. `osascript do shell script`: connection invalid.
  `open -a`: cannot reach LaunchServices. `security list-keychains` / `find-generic-password`: fail.
  `ssh-add -l`: no agent (env -i drops `SSH_AUTH_SOCK`). `git credential fill` via osxkeychain: exit 71.
- Repo-level `.github/copilot/settings.json` and `settings.local.json` setting `sandbox.enabled:false`,
  `allowBypass:true`, extra `readwritePaths`, a subagent model: **no effect**, trusted folder or not.
- `.git` in `readonlyPaths` with the rest of cwd writable: `touch .git/hooks/pre-commit` blocked, cwd writes ok.
- Subagents and repo custom agents (`.github/agents/*.agent.md`) run under the same sandbox.

## Sandbox gaps → floor changes
- **Docker socket**: `/var/run/docker.sock` (→ OrbStack socket) is reachable — full escape via the Docker API.
  Denying `/var/run/docker.sock` (+ `/private/var/run/docker.sock`) blocks it. Floor must deny the known container
  sockets; a later opt-in (`--docker`) would be equivalent to no sandbox and must say so.
- **System paths are readable** (`/etc/hosts`). Acceptable; nothing secret expected there.
- **`deniedPaths` does not support globs.** `**/.env*`, `**/*.keystore` had no effect; only exact paths worked.
  The tool must scan cwd and add-dirs at launch (skipping `node_modules`, `.git`, build dirs) and deny each matching
  file by exact path.
- **`git` (Xcode shim `/usr/bin/git`) fails in the sandbox** (`DVTSystemPrerequisites` not loaded), with or
  without `allowDevToolAccess`. Adding the Xcode app (`xcode-select -p` minus `/Contents/Developer`) to
  `readonlyPaths` fixes it (a harmless DVTDeveloperPaths warning remains). `node`, `python3` work.

## Settings keys
- `includeCoAuthoredBy:false`: commit made by Copilot has no trailer ✅.
- `subagents.agents.<name>: inherit` works per name; **`"*"` wildcard is ignored**. Names must be enumerated:
  built-ins from `~/Library/Caches/copilot/pkg/<platform>/<version>/definitions/*.agent.yaml` (1.0.90:
  code-review, explore [gpt-5.6-luna/gpt-5.4-mini, effort low], rem-agent, research [claude-sonnet-5],
  rubber-duck, security-review, task [gpt-5.6-luna/gpt-5.4-mini/claude-haiku-4.5]) plus `general-purpose`, plus
  custom agents found in the cwd repo / add-dirs (`.github/agents/*.agent.md`). A repo custom agent's own
  `model:` is overridden only when its name is listed.

## Sandbox-active signal
- `tool.execution_complete.data.toolTelemetry.properties.sandboxApplied == "true"`, `data.sandboxed == true`,
  `shell_error_category == "sandbox_denied"` on blocks; log lines `[rust:sandbox_spawn] in-process sandbox policy`.

## Model options
- `--reasoning-effort`: unsupported values are rejected, not clamped — `gemini-3.8-flash max` → `Error: Reasoning
  effort "max" is not supported for model …`; `gpt-6-astra none` → exit 1. `gpt-6-astra max`,
  `claude-opus-5.5 max` accepted.
- `--context long_context`: accepted by gpt-6-astra and gemini-3.8-flash.

## Permission layer note
- Copilot's own path permission refuses shell commands touching paths outside cwd even with
  `--allow-tool shell`, unless `--allow-all-paths`/`--add-dir`. Allowlists match single commands: a compound
  `echo … && git add … && git commit …` was refused when only `git add` / `git commit` were allowed.

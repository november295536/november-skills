# Distributing copilot-delegate as a Claude Code plugin with auto-update

Date: 2026-12-08. Requirement from the user: the skill goes into a git repository, can be installed from a plugin
marketplace, and pulls updates automatically. Facts below are from code.claude.com/docs/en/plugins/* (components,
manifest-reference, install, publish, loading, host-marketplace, org) and the skills page, checked today by a
claude-code-guide agent. "Unconfirmed" means the docs do not say.

## Platform facts that shape the work

- **Layout.** `.claude-plugin/plugin.json` (`name` required, kebab-case) plus `.claude-plugin/marketplace.json` can
  live in the same repository, with one entry `{"name": "copilot", "source": "./"}`. The skill goes in
  `skills/copilot/SKILL.md`. `lib/`, `policies/`, `tests/` and `docs/` sit at the plugin root. A root `CLAUDE.md`
  is not loaded.
- **`bin/` is on PATH.** While the plugin is enabled, the plugin's `bin/` is on the Bash tool's PATH, after the
  user's own entries. `copilot-delegate` and `tf-readonly` become bare commands, and the
  `~/.local/bin/tf-readonly` symlink goes away. (claude.ai/Cowork distribution refuses plugins with a top-level
  `bin/`; not relevant here.)
- **Path variables.**
  - `${CLAUDE_PLUGIN_ROOT}` is the installed version directory, `~/.claude/plugins/cache/<mkt>/copilot/<version>/`.
    It **changes on every update**; old directories are deleted 14 days after being orphaned.
  - `${CLAUDE_PLUGIN_DATA}` is `~/.claude/plugins/data/copilot-<mkt>/`. It persists across updates and is deleted
    on uninstall unless `--keep-data` is given.
  - Both are substituted inline in SKILL.md text, but they are **not in the environment of Bash tool commands**.
    Hook processes do get them.
- **Updates.**
  - A plugin updates only when its computed version changes. The order is: `version` in plugin.json, then
    `version` in the marketplace entry, then the commit SHA. Set the version in only one place.
  - Auto-update is **off by default for third-party marketplaces**. It is turned on per marketplace with
    `extraKnownMarketplaces.<mkt>.autoUpdate: true` in settings, or with the `/plugin` toggle.
  - It runs only in interactive sessions, at a random delay of up to 10 minutes after the first message. The new
    version loads after `/reload-plugins` or at the next launch.
  - `DISABLE_AUTOUPDATER` (and similar variables) turn it off unless `FORCE_AUTOUPDATE_PLUGINS=1` is set.
- **Private GitHub repository.** Works through the system `git` with prompts disabled: an existing credential
  helper (`gh auth setup-git`, the Keychain) or a passphrase-less ssh-agent. A failed background update leaves the
  old version silently. `GH_TOKEN` alone does not authenticate.
- **No post-install hook.** The documented pattern is an idempotent `SessionStart` hook that installs dependencies
  into `${CLAUDE_PLUGIN_DATA}`, keyed on a manifest hash. Hook timeout and async behaviour for a large download:
  unconfirmed.
- **Naming.** A plugin skill is `/copilot:copilot`. The bare `/copilot` works when nothing else holds the name, so
  the personal `~/.claude/skills/copilot` must be removed at cutover.
- **Tools.** `claude plugin validate [--strict] .` checks both manifests. `claude plugin eval` can test skill
  triggering.
- **Local development.** A marketplace added from a local path loads in place: no copy, and no version bump
  needed.

## Extra work, beyond the SDK engine plan

1. **Repository and plugin skeleton.**
   - Create the repository: owner, name and private/public to be decided.
   - Add `plugin.json` and `marketplace.json`, move `SKILL.md` to `skills/copilot/`, and add `.gitignore` (venv,
     runtime, `__pycache__`, local files).
   - `claude plugin validate --strict` must pass in CI, except for the single accepted claude.ai `bin/` warning on the
  plugin (claude.ai refuses plugins with a `bin/` folder; Claude Code loads them).
2. **Remove machine-specific paths.**
   - SKILL.md: `~/.claude/skills/copilot/...` → bare `copilot-delegate` (on PATH) and
     `${CLAUDE_PLUGIN_ROOT}/policies/read-shell.json`.
   - `policies/read-shell.json` hard-codes `add_dirs: ["<a personal work directory>"]`. Move it out: the caller passes
     `--add-dir`, or a user-level policy file in the data directory adds it.
   - Remove the `~/.local/bin/tf-readonly` note.
   - Scripts find their own files through `$0` / `__file__`, never a fixed path.
3. **Dependencies (changes the plan's packaging decision).**
   - The venv and the pinned runtime cannot live in the plugin directory. Put them in a persistent directory keyed
     by the lock hash.
   - Decide between `${CLAUDE_PLUGIN_DATA}` (cleaned on uninstall, but Bash commands cannot see the variable, so
     the launcher must compute the path) and a fixed `~/.cache/copilot-delegate/engine/<lockhash>/` (simple and
     visible to all commands, but never cleaned by uninstall).
   - Setup runs from a `SessionStart` hook, fast and idempotent: it starts a background install when the hash
     changed. The launcher also installs lazily (or reports "setup in progress") when the environment is missing.
     The setup must not depend on `uv` being installed: use `python3 -m venv` plus
     `pip install --require-hashes`, and use `uv` when present.
   - Requirement: Python ≥ 3.11 on the machine; the launcher reports a clear error otherwise.
4. **Account configuration.** Nothing personal is hard-coded. Setup records the expected login from
   `~/.copilot/config.json` (`lastLoggedInUser`) in the data directory. A user can override it.
5. **Version and state compatibility across plugin updates.**
   - A running supervisor keeps running from the old version directory (deleted 14 days later; the watchdog limits
     a run to its timeout plus six hours).
   - Later commands from the new version must settle, resume and gc runs written by the old version. Add
     `format_version` to `run.json` and `session.json`, and write tests that read the previous version's records.
6. **Release process.**
   - Choose semver `version` in plugin.json, bumped on release; or no version, so every commit to the default
     branch auto-updates every machine.
   - Recommended: semver plus a protected default branch, so that only reviewed, tested releases reach machines.
   - CI on macOS: offline test suite, `claude plugin validate`, and a contract test of the SDK pins. Changelog.
7. **Auto-update settings.**
   - Each machine needs `extraKnownMarketplaces.<mkt>: {source: github <repo>, autoUpdate: true}` and
     `enabledPlugins: {"copilot@<mkt>": true}` in `~/.claude/settings.json`, plus non-prompting git credentials
     (`gh auth setup-git` or ssh-agent).
   - Note: on the user's machine `gh` holds two accounts (`<login>`, `<second-login>`); the git credential helper
     must use one that can read the repository.
8. **Cutover.**
   - Install the plugin and confirm `/copilot` resolves to it.
   - Remove `~/.claude/skills/copilot` (its state in `~/.cache/copilot-delegate` stays).
   - Update the user's local notes that cite the old paths.
9. **Optional.** `claude plugin eval` cases for the skill triggering on "second opinion / review with GPT".

## Order

Do the packaging first, as phase 0 of the SDK engine plan, on the current CLI engine: repository, plugin layout,
path cleanup, release CI and cutover. The SDK plan's phase 1 (packaging and pins) is then rewritten around the
plugin data directory and the `SessionStart` setup, and every later phase ships as a plugin release.

## Decisions needed

1. Repository owner and visibility: a personal account (`<login>`) or a work organisation; private or public.
2. Release model: semver releases (recommended) or every commit.
3. Location of the venv and runtime: `${CLAUDE_PLUGIN_DATA}` or `~/.cache/copilot-delegate/engine/`.
4. Who installs it: only the user's machines, or teammates too (then the account check and policies must work for
   any user).

## Verified on this machine (2026-12-08, Claude Code with a probe plugin)

The probe plugin had a SessionStart hook dumping its environment, a `bin/showenv` script, and a skill printing
`${CLAUDE_PLUGIN_DATA}` / `${CLAUDE_PLUGIN_ROOT}` / `${CLAUDE_SKILL_DIR}`.

- **Data directory path:** `CLAUDE_PLUGIN_DATA = $CLAUDE_CONFIG_DIR/plugins/data/<id>` (default
  `~/.claude/plugins/data/<id>`). The `<id>` depends on how the plugin was loaded:
  - `<plugin>-<marketplace>` for a marketplace install (`datatest-probe-mkt`);
  - `<plugin>-inline` for `--plugin-dir` (`datatest-inline`).
  - So the same plugin installed from a differently named marketplace, or run from a dev checkout, gets a
    different data directory.
- **Root for a local-path marketplace:** `CLAUDE_PLUGIN_ROOT` was the source repository itself, although a copy
  also appeared under `plugins/cache/probe-mkt/datatest/0.1.0/`. A launcher therefore cannot derive the data
  directory from its own location.
- **Hooks:** a SessionStart hook received `CLAUDE_PLUGIN_ROOT`, `CLAUDE_PLUGIN_DATA`, `CLAUDE_PROJECT_DIR` (and
  `CLAUDE_CONFIG_DIR` when set).
- **Bash tool:** a plugin `bin/` script runs as a bare command (on PATH). Both `$CLAUDE_PLUGIN_ROOT` and
  `$CLAUDE_PLUGIN_DATA` were **unset** in its environment, and `echo $CLAUDE_PLUGIN_DATA` printed nothing.
- **Skill text:** `${CLAUDE_SKILL_DIR}` (and the other variables) were substituted in the skill text.
- **Test leftovers:** none. The marketplace install ran with `CLAUDE_CONFIG_DIR` pointing at a scratch directory,
  and the one data directory created in `~/.claude/plugins/data/` was removed.

Consequence: for the venv and the runtime, prefer a fixed per-user path keyed by the lock hash
(`~/.cache/copilot-delegate/engine/<hash>/`). It is the same for every command, install mode and marketplace name,
and sits next to the existing state directory. The cost is that uninstall does not clean it: a `gc` rule removes
engine directories whose hash is not the current one, and the README documents a manual removal.

## User decisions so far (2026-12-08)

- **Repository:** public, on the user's personal account. Name still open.
  - The user wants **one repository for several skills**, i.e. a marketplace monorepo with one plugin per tool,
    rather than a repository for copilot alone.
  - Scrub all personal data first, and start a fresh git history.
  - Planning only for now: nothing is created yet.
- **Releases:** semver, bumped per plugin.
- **Engine location:** `~/.cache/copilot-delegate/engine/<lock-hash>/` (venv and pinned runtime), not
  `${CLAUDE_PLUGIN_DATA}`.
- **License:** "stricter than MIT, still open source". The choice between Apache-2.0, MPL-2.0 and GPL-3.0 is
  pending.

## Prior art (checked 2026-12-08)

Similar Claude Code skills and plugins exist; all found are thin wrappers or review scripts.

| Repo | Stars | Last push | License | What it does |
|---|---|---|---|---|
| bendrucker/claude (`github:copilot`) | 18 | 2026-12-07 | MIT | Most advanced Copilot one: diff review through Copilot CLI (bun/TS), credit-tier gating, angles, an agentic mode |
| hiroro-work/claude-plugins (ask-copilot, ask-gemini, ask-codex) | 47 | 2026-12-02 | none | A SKILL.md telling Claude to run `copilot -p … --allow-all-tools` |
| juanmhidalgo/claude-plugins (`/second-opinion --backend`) | 8 | 2026-12-07 | MIT | Review via Codex / Gemini / Copilot / Claude CLIs |
| trailofbits/skills (second-opinion) | 8.7k | 2026-12-02 | CC-BY-SA-4.0 | Codex + Gemini CLI reviews side by side |
| srwbsw/second-agent-skill | 0 | 2026-10-30 | MIT | Multi-engine (Gemini, Codex, Copilot, …) delegation |
| giuseppe-trisciuoglio/developer-kit (copilot-cli) | 375 | 2026-09-10 | MIT | Copilot CLI skill with model choice |
| DantesPeak85/the-council | 3 | 2026-12-01 | MIT | Codex + Gemini in read-only sandboxes, synthesis |

None of them has background runs with a supervisor, sessions and resume, layered policy, isolated clones with
patches, snapshot diffs, gc, or the SDK features (steer, interrupt, ask_user, hooks).

Idea worth borrowing: bendrucker's credit awareness. A free `--status` call reports the premium-request
entitlement, and runs that would exceed it are refused.

## Decisions (2026-12-08, continued)

- **Repository:** `november-skills` (public, the user's personal account), as a marketplace monorepo with one
  plugin per tool: `plugins/copilot/` first.
- **License:** AGPL-3.0. The SDK and other dependencies use permissive licenses, compatible with it. Running the
  tool on someone's code does not put that code under the AGPL.

## Rule: the installed skill keeps working throughout development

The installed skill at `~/.claude/skills/copilot` stays in use by other sessions and agents until a reversible
cutover at the very end. The same pattern was used by `2026-11-01-gc-and-session-continue-plan.md` ("stays
untouched until step 13").

1. **No edits to the installed skill.** Development happens in a separate checkout of `november-skills` (for
   example `~/code/november-skills/plugins/copilot/`). No file under `~/.claude/skills/copilot/` changes until
   cutover. The planning docs written there today are inert (SKILL.md does not load them); they are copied,
   scrubbed, into the repository later.
2. **Separate state directory.**
   - Every dev and test command runs with `COPILOT_DELEGATE_STATE=~/.cache/copilot-delegate-dev`. The
     `state_dir()` override already exists, and the test suite already uses temp state directories.
   - The installed skill's `~/.cache/copilot-delegate/{runs,sessions,pruned-sessions,trash}` is never written by
     new code before cutover, so its `gc`, `status` and `settle` never meet a new-format run.
   - The engine cache `~/.cache/copilot-delegate/engine/<hash>/` is safe to create early: the installed `gc` only
     touches `runs/`, `sessions/`, `pruned-sessions/` and `trash/` (`gc_records`, `gc_sessions`, `gc_archives`,
     `empty_trash`).
3. **No plugin install in the user scope before cutover.**
   - Plugin behaviour is tested with `claude -p --plugin-dir <checkout>/plugins/copilot` (loads in place,
     settings untouched).
   - Marketplace install and update flows are tested with `CLAUDE_CONFIG_DIR=<scratch>`, as the 2026-12-08
     probe did.
   - The installed `/copilot` skill therefore never shares a name or a description with a second copy during
     development.
4. **No PATH collisions.**
   - Callers of the installed skill use the full path `~/.claude/skills/copilot/bin/copilot-delegate`.
   - `~/.local/bin/tf-readonly` stays, and it comes before a plugin `bin/` on PATH.
5. **Live checks** use scratch repositories and the dev state directory only.
6. **Reversible cutover at the end.**
   1. Wait until `status` on the installed skill shows no active run.
   2. Copy `~/.claude/skills/copilot` to `~/.cache/copilot-delegate/skill-backup-<date>` (the existing pattern).
   3. Install the plugin in the user scope, with auto-update on.
   4. Move the old skill directory away.
   5. Check that `/copilot` resolves to the plugin and that the new code reads the old runs and sessions (the CLI
      engine path is kept until phase 12).
   6. Update the user's local notes that cite the old paths.

   Rollback: disable the plugin and move the backup back.
7. **Compatibility after cutover.** The new code must settle, resume and gc everything in the existing state
   directory: runs and sessions written by the old skill, including CLI-engine conversations (resume verified by
   T9). This is tested against a copy of the real state directory before cutover.

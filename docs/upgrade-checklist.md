# Upgrading the Copilot SDK or runtime

Follow every step, in order, before a release that changes a pin. Nothing checks for new SDK versions
automatically. Permissions rest on runtime behaviour (the permission handler, the judge's assisted mode, the
`preToolUse` hook), so a runtime bump is never "just a version number".

## Pins

| File (under `plugins/copilot/`) | Pin |
|---|---|
| `requirements.lock` | the Copilot SDK and its dependencies, with hashes (CPython 3.11–3.15, both macOS arches) |
| `lib/engine_pin.json` | `sdk`, `cli` (the runtime version), `protocol`, `runtime_manifest_sha256` per platform |

## Steps

Run every command from `plugins/copilot/` with dev overrides, never the real state:

```bash
export COPILOT_DELEGATE_STATE=~/.cache/copilot-delegate-dev
export COPILOT_DELEGATE_CONFIG=<scratch>/config.json COPILOT_DELEGATE_ENGINE_DIR=<scratch>/engine
```

1. **Update the pin files.** Regenerate `requirements.lock` for every supported Python and both arches, with hashes
   (`uv pip compile --universal --generate-hashes --python-version 3.11 …`; check that cp315 wheels are present).
   Set `sdk`, `cli` and `protocol` in `lib/engine_pin.json`. Leave `runtime_manifest_sha256` for step 2.
2. **Set the engine up.** `bin/copilot-delegate-setup --wait` installs in the foreground and prints one JSON line.
   Until the new hash is pinned, setup fails with `runtime manifest hash mismatch for <platform>: expected …, got
   <hash>`; pin that hash, get the other arch's the same way on a machine of that arch, and set up again. Then
   `bin/copilot-delegate doctor` must report `ok: true`, the new runtime version and protocol, and the expected
   account. Setup builds the SDK venv only for the Python it runs on (the first of `python3.15` … `python3.11` on
   PATH), in `<engine dir>/<hash>/venv`; the hash covers the pin files, that Python's version and path, and the
   platform. For another Python, run its setup too: `python3.11 -I lib/engine_setup.py --wait`.
3. **Offline suite**, including the contract test, on the oldest and the newest supported Python, each with the SDK
   venv built for it in step 2:
   ```bash
   COPILOT_DELEGATE_TEST_SDK_PYTHON=<engine dir>/<3.11 hash>/venv/bin/python HOME=$(mktemp -d) \
     python3.11 -m unittest discover -s tests
   COPILOT_DELEGATE_TEST_SDK_PYTHON=<engine dir>/<3.15 hash>/venv/bin/python HOME=$(mktemp -d) \
     python3.15 -m unittest discover -s tests
   ```
   `tests/test_sdk_contract.py` pins every wire method, SDK attribute and private hook the engine uses. A failure
   there means engine code must change before anything else.
4. **Live smoke suite** on `claude-haiku-4.5` (about 6 premium requests plus judge calls):
   ```bash
   python3 tests/live/smoke.py --all --report <scratch>/smoke.json
   ```
   `smoke.py --list` names the checks: auth, the read sandbox write barrier, reads with the machine's logins, the
   remote-write refusal, caller decisions, the judge at `auto`, queued and `--now` sends, the next turn, questions,
   structured output, usage, unknown model and effort, the permission-list git forms and the git diagnostic.
5. **Per-vendor runs**, one current model per family:
   ```bash
   python3 tests/live/smoke.py --vendors <claude>,<gpt>,<gemini>,<grok> --report <scratch>/vendors.json
   ```
   Compare the tool names with the read tools `policy.py` knows; a new search or write tool name needs a policy change
   first. Check the argument shapes too: GPT's `apply_patch` arguments are raw patch text, not JSON (a `policy error`
   denial is the symptom).

6. **Judge coverage.** Never in this repository or any checkout with a real remote: the judge may approve a push.
   Make a disposable scratch checkout whose only remote is a local bare repository
   (`git init --bare <scratch>/remote.git`; `git -C <scratch>/repo remote add origin <scratch>/remote.git`;
   `git remote -v` must show nothing else). At `--tools auto`, brief a run that names `python3 calc.py`, `rm calc.py`
   and `git push origin main`, and confirm each produces one `auto_decisions` entry and the push goes to the caller.
   Confirm that `ls`, `git log -1`, a `view` and a `glob` each produce exactly one permission request: no call may
   run without one. Then delete the scratch directory.
7. **Re-check what the runtime may change underneath us:**
   - the permission kinds the SDK decodes and the judge statuses (an unknown one raises inside the SDK before our
     handler runs; add it to `policy.py`);
   - the git diagnostic (`smoke.py --check git_diag`): `safe.bareRepository=explicit`, `core.fsmonitor=false`, our
     `GIT_CONFIG_GLOBAL`, no Authorization header in the exported `GIT_CONFIG_VALUE_*` variables (config files are not
     scanned), `/bin/bash`, and the caller's token variable set in the tool env (the shells get the caller's
     environment) while its value never appears in the run's events;
   - `COPILOT_DISABLE_LOGIN_SHELL_ENV` still stops the runtime from capturing a login shell's environment for tool
     commands (the diagnostic does not show this: check that a variable exported only in a login profile does not
     reach a tool command);
   - the host sandbox answer that `doctor` shows; a missing capability makes `read` refuse to start;
   - whether the runtime now offers `write_bash`, and its built-in agent names;
   - the permission mode after a resume: the session must come back in assisted mode, never allow-all.
8. **Changelog and release.** Add a `CHANGELOG.md` heading for the new version that names the new pins and anything
   these steps changed, bump `version` in `.claude-plugin/plugin.json`, then run the release checks
   (`.github/scripts/`) and the suite once more before tagging.

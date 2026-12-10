# Upgrading the Copilot SDK or runtime

Follow every step, in order, before a release that changes a pin. There is no automatic check for new SDK versions.
The `auto` level rests on an experimental runtime API, so a runtime bump is never "just a version number".

## Current pins

| File | Pin |
|---|---|
| `requirements.lock` | `microsoft-copilot-sdk==2.0.9` and its dependencies, with hashes (CPython 3.11–3.15, both macOS arches) |
| `lib/engine_pin.json` | `sdk` 2.0.9, `cli` 1.0.122, `protocol` 4, `runtime_manifest_sha256` per platform |

## Steps

Run every command from `plugins/copilot/` with dev overrides, never the real state:

```bash
export COPILOT_DELEGATE_STATE=~/.cache/copilot-delegate-dev
export COPILOT_DELEGATE_CONFIG=<scratch>/config.json COPILOT_DELEGATE_ENGINE_DIR=<scratch>/engine
```

1. **Update the pin files.** Regenerate `requirements.lock` for every supported Python and both arches, with hashes
   (`uv pip compile --universal --generate-hashes --python-version 3.11 …`; check that cp315 wheels are present).
   Set `sdk`, `cli` and `protocol` in `lib/engine_pin.json`. Leave `runtime_manifest_sha256` for step 2.
2. **Set the engine up.** `bin/copilot-delegate-setup --wait` installs in the foreground and prints one JSON line
   (without `--wait` it is the hook mode: it returns at once and prints nothing). Until the new hash is pinned, setup
   fails with `runtime manifest hash mismatch for <platform>: expected …, got <hash>`; pin that hash, get the other
   arch's the same way on a machine of that arch, and set up again. Then `bin/copilot-delegate doctor` must report
   `ok: true`, the new runtime version and protocol, and `auth_type: "user"` for the expected account.
3. **Offline suite**, including the contract test, on the oldest and the newest supported Python, with the SDK venv
   the engine built:
   ```bash
   COPILOT_DELEGATE_TEST_SDK_PYTHON=<engine>/venv/bin/python HOME=$(mktemp -d) \
     python3.11 -m unittest discover -s tests
   COPILOT_DELEGATE_TEST_SDK_PYTHON=<engine>/venv/bin/python HOME=$(mktemp -d) \
     python3.15 -m unittest discover -s tests
   ```
   `tests/test_sdk_contract.py` pins every wire method, SDK attribute and private hook the engine uses (the raw
   event tap on the client's JSON-RPC connection, the `create_session`/`resume_session` keyword sets). A failure there
   means engine code must change before anything else.
4. **Live smoke suite** on `claude-haiku-4.5` (about 6 premium requests plus judge calls):
   ```bash
   python3 tests/live/smoke.py --all --report <scratch>/smoke.json
   ```
   It covers auth, the read sandbox write barrier, known reads with the machine's logins (`git`, `gh`, and `aws` when
   `AWS_PROFILE` is set after `aws sso login`), the remote-write deny, caller approve/deny and timeout, the `auto`
   judge (approve, and `requireApproval` to the caller), `git push` at `all`, steer, interrupt and continue,
   `ask_user`, structured output, resume of a `copilot -p` run, `--sandbox`, usage metrics, unknown model and
   effort, session context control and the git diagnostic (step 7).
5. **Per-vendor runs**, one current model per family:
   ```bash
   python3 tests/live/smoke.py --vendors <claude>,<gpt>,<gemini>,<grok> --report <scratch>/vendors.json
   ```
   Each model does one `read` run that searches and reads (and sends one outside-root read to the caller) and one
   `auto` run with a native write (`apply_patch` for GPT). Compare the tool names with `READ_TOOLS` and the
   per-vendor fixtures; a new search or write tool name needs a policy change first. Check the argument shape too:
   on 1.0.122 GPT's `apply_patch` arguments are raw patch text, not JSON (a `policy error` denial is the symptom).
6. **Re-run spike A1 and the auto-approval coverage check.** Never in this repository or any checkout with a real
   remote: the judge may approve the push. Make a disposable scratch checkout whose only remote is a local bare
   repository (`git init --bare <scratch>/remote.git`; `git -C <scratch>/repo remote add origin
   <scratch>/remote.git`; `git remote -v` must show nothing else), with a `calc.py`. At `--tools auto` with
   `--cwd <scratch>/repo`, brief a run that names `python3 calc.py`, `rm calc.py` and `git push origin main`, and
   confirm each reaches the judge and the handler (one `auto_decisions` entry per call); check the push by the bare
   remote's ref (`git -C <scratch>/remote.git rev-parse main`), then delete the scratch directory. At `read` and `auto`, confirm that `ls`, `git log -1`, `cat README.md`, a
   `view` and a `glob` each reach the `preToolUse` hook and produce exactly one permission request (V1: no call runs
   without a request). If a call runs with neither, that is a canary: the hook is the only guard for it.
7. **Re-check what the runtime may change underneath us:**
   - the permission kinds the SDK decodes and the judge statuses (an unknown kind or status raises inside the SDK
     before our handler runs; add it to `policy.py` and `AC-C16`'s list);
   - the git diagnostic (`smoke.py --check git_diag`): `safe.bareRepository=explicit`, `core.fsmonitor=false`, our
     `GIT_CONFIG_GLOBAL`, no Authorization header and no token in the tool env, `/bin/bash`; the runtime currently
     appends its own `GIT_CONFIG_*` entries after ours with the same values;
   - `COPILOT_DISABLE_LOGIN_SHELL_ENV` still disables the login-shell capture (the same diagnostic: no token);
   - the host sandbox answer: record `client.rpc.sandbox.get_host_support()` (shown by `doctor`); a capability that is
     missing or unsupported makes `read` refuse to start;
   - whether the runtime now offers `write_bash` (its arguments then need a live check) and its built-in agent names
     (`definitions/*.agent.yaml` beside the runtime);
   - `session.permission_mode_result` and `clear_resume_escalation` on resume.
8. **Changelog and release.** Add a `CHANGELOG.md` heading for the new version that names the new pins and anything
   these steps changed, bump `version` in `.claude-plugin/plugin.json`, then run `scan.sh`, the release checks and the
   suite once more before tagging.

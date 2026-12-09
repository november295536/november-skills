# Step 0b spike results (2026-10-01, Copilot CLI 1.0.90, macOS)

Same method as Step 0 (throwaway homes, `env -i`, dummy secrets, 0x model), with a v4-like settings builder.
Every case has a control run where it matters.

> **Corrections (fact-check, 2026-10-01):** §6 is wrong — without a `sandbox.auth` key the effective shell policy
> has a network proxy and a credential CA, i.e. the git/gh masking proxy is ON. §8 is wrong — b1v's cwd sat under a
> denied `/private/tmp`; read-only cwd was never tested. §5 is untested (b7 excluded the skill tool).

1. **Deny beats allow.** A denied parent overrides a read-write grant for its child: with `~/.cache/cp-spike-parent`
   denied and its `child/` as cwd + `readwritePaths`, reading and writing in the child failed; the sibling stayed
   unreadable. Denying `/private/tmp` also made a cwd under it unreadable. → Never deny a parent of the cwd, the
   clone or the run's TMPDIR. `$HOME` is not readable by default anyway, so `~/.cache/copilot-delegate` needs no
   explicit deny; `/tmp` must not be denied wholesale (Claude's scratchpad lives there).
2. **Sockets by exact path work.** `/tmp/.s.PGSQL.5432` (Homebrew Postgres) was connectable from the sandbox
   (control: `CONNECTED`) and refused once its exact path was denied. Sockets present on this machine under temp:
   MySQL (`/tmp/mysql.sock`, `mysqlx.sock`), Postgres, a VS Code IPC socket, an unnamed one. → Enumerate sockets
   (`find -type s`) under `/tmp`, `/private/tmp`, `DARWIN_USER_TEMP_DIR`, `/var/run`, `/private/var/run` at launch
   and deny each; sockets created after launch are not covered.
3. **Repo hooks and workspace MCP load only in trusted folders.** Log: "Loading repo hooks in prompt mode (folder is
   trusted or opt-in set)". Untrusted: no hook lines, `.mcp.json` servers not loaded (only the disabled built-ins).
   Trusted: the hook ran (inside the sandbox — its write outside cwd was blocked) and the workspace stdio MCP server
   was started (its marker file appeared). → Generated homes never list trusted folders.
4. **`disableAllHooks:true` did not stop repo hooks** in a trusted folder (they fired with it set). Not relied on.
5. **Project skills (`.claude/skills`) are not loaded in an untrusted folder**; `CLAUDE.md` still is (desired).
6. **No credential injection by default.** With no `sandbox.auth` key, `git ls-remote` of a private repo the user can
   read failed ("Repository not found") inside the sandbox while it succeeded outside (control). Setting
   `auth.git:false` explicitly made git fail on `~/.gitconfig` access. The effective policy file
   (`<home>/session-state/<id>/policies/*.json`) has no proxy/credential section by default. → Omit `auth`;
   `selftest` asserts the effective policy has no credential section.
7. **Built-in create into a read-only path is blocked**: `create .git/hooks/pre-commit` with `.git` read-only and a
   matching `write()` permission → "Outside the sandbox's writable paths"; file not created.
8. **Read-only cwd works for built-in reads** (`view ok.txt` ok in b1v) and every tool completion carried
   `data.sandboxed: true`.
9. **Effective policy is inspectable**: `session-state/<id>/policies/*.json` lists readonly / readwrite / denied paths
   and network egress as enforced — `selftest` and the supervisor can verify the floor deterministically from it
   instead of relying on model behaviour.

## Step 0c (v6 review follow-up, `--allow-all-tools` + deny rules, gpt-5-mini)
- Deny patterns that matched (command refused, "denied due to the following rules"): `shell(gh:*)` (`gh --version`,
  `gh api`), `shell(aws:*)`, `shell(terraform:*)`, `shell(kubectl:*)`, `shell(npm publish)`, `shell(yarn npm)`,
  `shell(git push)`, `shell(git reset)`, `shell(git clean)`, `shell(git checkout)`.
- `shell(docker push)` did **not** match: `docker push` ran (failed only because the image did not exist). Docker has
  no subcommand matching; only `shell(docker:*)` would block it, which also blocks local `docker compose`.
- Tool names: `--available-tools view grep glob` → gpt-6-astra used `rg` (the `grep` entry covers it); edits are
  `create`/`edit` for most models and `apply_patch` for GPT models; `str_replace` is unknown ("Unknown tool name in the
  tool allowlist"). `session.info` "Disabled tools: …" lists what a run cannot use.

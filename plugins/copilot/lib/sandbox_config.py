"""The `read` sandbox (plan §1 Read level, §4 git hardening): the per-platform SandboxConfig builder, the host-support
check, `sandbox_read_paths` validation and the git grants. Stdlib only; the SDK engine turns the plain dict built
here into the SDK's SandboxConfig."""
import os
import subprocess
import sys

DEFAULT_READ_PATHS = ["~/.config/gh", "~/.aws"]
# Variables that would point a git call at another repository or index (copilot_delegate.GIT_LOCATION_VARS).
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX")
# Command-scope git config for every git the model runs at `read` (and for the grants probe). It outranks repository
# config. No `diff.external=`: git 2.50 then fails every `git diff` with a change ("cannot run"); a committed bare
# repository, where that entry mattered (V3), is refused by safe.bareRepository=explicit. log.showSignature and a
# format.pretty with %G? would run gpg.program on a plain `git log`.
GIT_HARDENING = (("safe.bareRepository", "explicit"), ("core.fsmonitor", "false"), ("core.hooksPath", "/dev/null"),
                 ("core.pager", "cat"), ("log.showSignature", "false"), ("format.pretty", "medium"))
# The user's git keys copied into the run's git config (R3-21); log.showSignature would run gpg on `git log`.
GITCONFIG_KEYS = ("user.name", "user.email", "core.quotepath", "core.autocrlf", "diff.renames", "color.ui")
GITCONFIG_PREFIXES = ("log.",)
GITCONFIG_EXCLUDED = ("log.showsignature",)
# Capabilities every sandboxed run needs (plus denied_paths with --deny-path).
REQUIRED_CAPABILITIES = ("shell", "network")
# A required capability missing from get_host_support() refuses the run (R8-05, decided): fail closed. The pinned
# 1.0.122 runtime lists every capability on macOS.
ABSENT_CAPABILITY_REFUSES = True
GIT_PROBE_TIMEOUT = 30
MAX_ALTERNATES = 64


class ConfigError(Exception):
    """A hard `sandbox_read_paths` error: `doctor` reports it, a `read` run exits 3."""


class Unsupported(Exception):
    """The host cannot run the sandbox this run needs (failure_reason sandbox_unsupported)."""


def platform_supported(system=None):
    return (system or sys.platform) == "darwin"


def expand(path, home):
    """A leading `~` or `~/` is HOME (from build_env), once; `~user` stays as written (relative, so refused)."""
    if path == "~" or path.startswith("~/"):
        return home + path[1:]
    return path


def forbidden(real, home):
    """`/`, HOME or an ancestor of HOME."""
    h = os.path.realpath(home)
    return real == "/" or real == h or h.startswith(real.rstrip("/") + "/")


def read_paths(configured, home):
    """The effective `sandbox_read_paths` (UD-7, R7-02, R8-09): (realpaths, warnings). `configured`: the user
    config's list, or None for the defaults. A missing default is skipped silently; a missing user entry or a
    non-directory is skipped with a warning. ConfigError for a relative entry, or a realpath that is `/`, HOME or an
    ancestor of HOME."""
    user = configured is not None
    entries = configured if user else DEFAULT_READ_PATHS
    if not isinstance(entries, list) or not all(isinstance(e, str) and e for e in entries):
        raise ConfigError("sandbox_read_paths must be a list of non-empty strings")
    out, warnings = [], []
    for entry in entries:
        path = expand(entry, home)
        if not os.path.isabs(path):
            raise ConfigError(f"sandbox_read_paths entry {entry!r} is not an absolute path or ~/…")
        real = os.path.realpath(path)
        if forbidden(real, home):
            raise ConfigError(f"sandbox_read_paths entry {entry!r} resolves to {real}: `/`, your home directory and "
                              "its ancestors are refused")
        if not os.path.exists(real):
            if user:
                warnings.append(f"sandbox_read_paths entry {entry} does not exist; skipped")
            continue
        if not os.path.isdir(real):
            warnings.append(f"sandbox_read_paths entry {entry} is not a directory; skipped")
            continue
        if real not in out:
            out.append(real)
    return out, warnings


def hardening_env():
    env = {"GIT_CONFIG_COUNT": str(len(GIT_HARDENING))}
    for i, (k, v) in enumerate(GIT_HARDENING):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def _probe_env(env=None):
    base = {k: v for k, v in (os.environ if env is None else env).items()
            if k not in GIT_LOCATION_VARS and not k.startswith("GIT_CONFIG")}
    base.update(hardening_env())
    return base


def _git(directory, *args, env=None):
    try:
        res = subprocess.run(["git", "-C", directory, *args], capture_output=True, text=True, env=_probe_env(env),
                             timeout=GIT_PROBE_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def _alternates(objects, seen, warnings):
    """Object directories listed by `objects`/info/alternates, recursively: relative entries resolve against
    `objects`, blank and `#` lines are skipped, and `seen` stops cycles."""
    out = []
    pending = [objects]
    while pending and len(seen) < MAX_ALTERNATES:
        current = pending.pop(0)
        try:
            with open(os.path.join(current, "info", "alternates"), errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            real = os.path.realpath(line if os.path.isabs(line) else os.path.join(current, line))
            if real in seen:
                continue
            seen.add(real)
            out.append(real)
            pending.append(real)
    if pending:
        warnings.append(f"more than {MAX_ALTERNATES} git alternates; the rest are not granted")
    return out


def git_grants(directories, roots, home, env=None):
    """Host-side git grants (R6-02, R7-06): for each directory, its toplevel, git dir and common dir and the
    alternates' object directories, as realpaths outside `roots`. A grant at `/`, HOME or an ancestor of HOME is
    skipped with a warning. Returns (grants, warnings)."""
    real_roots = [os.path.realpath(r) for r in roots]
    grants, warnings = [], []

    def inside(p):
        return any(p == r or p.startswith(r.rstrip("/") + "/") for r in real_roots)

    for d in directories:
        out = _git(d, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir",
                   env=env)
        if out is None:
            continue
        lines = [line for line in out.splitlines() if line]
        if len(lines) != 3:
            continue
        found = [os.path.realpath(p) for p in lines]
        if forbidden(found[0], home):
            # A repository at HOME (dotfiles): its git data would expose the whole home directory.
            warnings.append(f"git grants for the repository at {found[0]} skipped: `/`, your home directory and its "
                            "ancestors are never granted")
            continue
        objects = os.path.join(found[2], "objects")
        found += _alternates(os.path.realpath(objects), {os.path.realpath(objects)}, warnings)
        for p in found:
            if forbidden(p, home):
                warnings.append(f"git grant {p} skipped: `/`, your home directory and its ancestors are never granted")
            elif not inside(p) and p not in grants:
                grants.append(p)
    # A grant inside another adds nothing.
    return [g for g in grants if not any(g != o and g.startswith(o.rstrip("/") + "/") for o in grants)], warnings


def read_config(*, cwd, add_dirs, readonly, readwrite, denied):
    """The `read` sandbox (R2-02, AC-C14), every flag explicit; the seatbelt block only on darwin."""
    cfg = {"enabled": True, "allowBypass": False, "allowDevToolAccess": False, "addCurrentWorkingDirectory": False,
           "allowTempStorage": False,
           "userPolicy": {"filesystem": {"readonlyPaths": _unique([cwd, *add_dirs, *readonly]),
                                         "readwritePaths": _unique(readwrite), "deniedPaths": list(denied)},
                          "network": {"allowOutbound": True}}}
    if sys.platform == "darwin":
        cfg["userPolicy"]["seatbelt"] = {"keychainAccess": True}
    return cfg


def opt_in_config(denied):
    """`--sandbox` at `all` (and later `auto`): the fields build_settings writes for the CLI engine, plus --deny-path."""
    return {"enabled": True, "allowBypass": False, "allowDevToolAccess": False,
            "userPolicy": {"filesystem": {"deniedPaths": list(denied)}}}


def _unique(paths):
    out = []
    for p in paths:
        if p and p not in out:
            out.append(p)
    return out


def required_capabilities(deny_paths):
    return REQUIRED_CAPABILITIES + (("denied_paths",) if deny_paths else ())


def check_host_support(answer, deny_paths):
    """Raises Unsupported unless `answer` ({supported, capabilities: [{name, supported, reason}]}, wire names) allows
    a sandboxed run (UD-6, R7-11, R8-05). Unknown capability names are ignored."""
    if not isinstance(answer, dict) or answer.get("supported") is not True:
        why = answer.get("reason") if isinstance(answer, dict) else None
        raise Unsupported(f"the Copilot runtime cannot run its sandbox on this host{f' ({why})' if why else ''}; a "
                          "sandboxed run never starts unsandboxed")
    caps = {c.get("name"): c for c in answer.get("capabilities") or [] if isinstance(c, dict)}
    for name in required_capabilities(deny_paths):
        cap = caps.get(name)
        if cap is None:
            if ABSENT_CAPABILITY_REFUSES:
                raise Unsupported(f"the Copilot runtime does not report the sandbox capability {name!r}; a sandboxed "
                                  "run never starts unsandboxed")
            continue
        if cap.get("supported") is not True:
            why = cap.get("reason")
            raise Unsupported(f"the Copilot runtime's sandbox lacks {name!r} on this host{f' ({why})' if why else ''}"
                              "; a sandboxed run never starts unsandboxed")


def run_gitconfig(source_values):
    """The run's git config text from the user's values: `source_values` is [(key, value)] as `git config --global
    --list` gives them (keys lower-cased by git). Only the allowlisted keys."""
    lines = []
    for key, value in source_values:
        k = key.lower()
        if k in GITCONFIG_EXCLUDED:
            continue
        if k in GITCONFIG_KEYS or any(k.startswith(p) for p in GITCONFIG_PREFIXES):
            section, _, name = k.rpartition(".")
            if not section or "\n" in value or "\n" in name:
                continue
            esc = value.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'[{_section(section)}]\n\t{name} = "{esc}"\n')
    return "".join(lines)


def _section(section):
    head, dot, sub = section.partition(".")
    if not dot:
        return head
    return f'{head} "{sub}"'


def user_git_values(home, env=None):
    """The user's global git values ([(key, value)]), read on the host; [] when there are none."""
    base = _probe_env(env)
    base["HOME"] = home
    try:
        res = subprocess.run(["git", "config", "--global", "--list", "-z"], capture_output=True, text=True,
                             env=base, timeout=GIT_PROBE_TIMEOUT, stdin=subprocess.DEVNULL, cwd="/")
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0:
        return []
    out = []
    for entry in res.stdout.split("\0"):
        if entry:
            key, _, value = entry.partition("\n")
            out.append((key, value))
    return out

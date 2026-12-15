"""copilot-delegate: start one headless GitHub Copilot CLI session (one model, one task) in the background and
collect its result as files. Design: ../docs/2026-10-01-copilot-delegate-design.md."""

import argparse
import faulthandler
import fcntl
import glob
import json
import lzma
import os
import platform
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime

sys.dont_write_bytecode = True  # nothing may be written under the plugin directory (lib/__pycache__)
# The SDK engine's supervisor runs this file under `python -I`, which leaves the script's directory off sys.path.
if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import control  # noqa: E402
import engine_setup  # noqa: E402 (stdlib only, beside this file)
import policy  # noqa: E402
import sandbox_config  # noqa: E402
import sdk_events  # noqa: E402
import structured  # noqa: E402

# --- environment-overridable locations (tests point these at temp dirs) -------------------------------------------

def state_dir():
    return os.environ.get("COPILOT_DELEGATE_STATE", os.path.expanduser("~/.cache/copilot-delegate"))


def copilot_bin():
    return os.environ.get("COPILOT_DELEGATE_BIN", "copilot")


def user_copilot_home():
    return os.environ.get("COPILOT_DELEGATE_USER_HOME", os.path.expanduser("~/.copilot"))


def config_path():
    return os.environ.get("COPILOT_DELEGATE_CONFIG", os.path.expanduser("~/.config/copilot-delegate/config.json"))


def followup_min_seconds():
    """FOLLOWUP_MIN_SECONDS; tests lower it through the supervisor's environment."""
    return float(os.environ.get("COPILOT_DELEGATE_FOLLOWUP_MIN_SECONDS", FOLLOWUP_MIN_SECONDS))


def control_timeout():
    """control.REPLY_TIMEOUT, how long `send` and `interrupt` wait for the supervisor; tests lower it."""
    return float(os.environ.get("COPILOT_DELEGATE_CONTROL_TIMEOUT", control.REPLY_TIMEOUT))


def watchdog_seconds():
    """WATCHDOG_SECONDS; tests lower it through the supervisor's environment."""
    return float(os.environ.get("COPILOT_DELEGATE_WATCHDOG_SECONDS", WATCHDOG_SECONDS))


# --- constants ----------------------------------------------------------------------------------------------------

READ_TOOLS = ["view", "grep", "glob", "web_fetch", "web_search"]
EDIT_TOOLS = ["create", "edit", "apply_patch"]
SHELL_TOOLS = ["bash", "read_bash", "stop_bash", "list_bash"]
AGENT_TOOLS = ["task", "read_agent", "write_agent", "list_agents"]
OUTWARD_DENY = ["git push", "gh:*", "aws:*", "terraform:*", "kubectl:*", "npm publish", "yarn npm"]
ALWAYS_FLAGS = ["--disable-builtin-mcps", "--no-ask-user", "--no-auto-update"]
# Each replaces Copilot's stored login when set, so none may reach the runtime.
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_SDK_AUTH_TOKEN")
# The COPILOT_* names the wrapper decides itself: --env may name them, but the wrapper's value (or absence) wins.
OWN_COPILOT_VARS = ("COPILOT_HOME", "COPILOT_BASH_PATH", "COPILOT_DISABLE_LOGIN_SHELL_ENV", "COPILOT_DELEGATE_RUN")
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Non-interactive bash sources $BASH_ENV (and sh $ENV); CDPATH would break the policy's tracking of `cd`.
SHELL_STARTUP_VARS = ("CDPATH", "BASH_ENV", "ENV")
LARGE_BRIEF = 64 * 1024
CONTENT_FILTER = "The model returned no content because the response was blocked by content filtering"
INVALID_REQUEST = re.compile(r'Model "[^"]*" from --model flag is not available'
                             r"|Reasoning effort \S+ is not supported for model"
                             r"|invalid value \S+ for '--", re.I)
INHERIT = {"model": "inherit", "effortLevel": "inherit", "contextTier": "inherit"}
OUTWARD_LINE = ("Constraint from the caller: do not push, publish, deploy, or use cloud or GitHub CLIs "
                "(git push, gh, aws, terraform, kubectl, npm/yarn publish); leave those to the caller.")
# The SDK engine's line at `read` when shell is offered (X9, R2-13); `all` has none.
READ_SHELL_LINE = ("You may read with gh, aws and terraform. Do not push, publish, deploy, comment or change anything "
                   "remote; leave that to the caller.")
TF_READONLY_LINE = ("tf-readonly validate needs a directory where terraform init has run; it cannot initialise one, so "
                    "skip validation where there is no .terraform (or no $TF_DATA_DIR when that is set).")
FOLLOWUP_PROMPT = ("Your previous turn ended without a final answer. Do not start over, make no further changes and "
                   "run no commands: only write your complete final answer now, in your final message, from the work "
                   "you have already done, in the format the original instructions asked for.")
# The brief of a `resume`, and of a `run --session` turn, without --prompt-file.
RESUME_PROMPT = ("Continue the task from where your previous turn stopped: do not redo work that is already done, "
                 "finish whatever is left, then write your complete final answer in your final message, in the format "
                 "the original instructions asked for.")
# Written by the supervisor into stdout.raw and stderr.log before a follow-up's output: everything after it is the
# follow-up's.
FOLLOWUP_EVENT = "copilot_delegate.followup"
# A follow-up starts only while at least this many seconds of the run's timeout are left.
FOLLOWUP_MIN_SECONDS = 60
# Variables that would point our own git calls at another repository or index.
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX")
# Alive (stop, settle, gc and the session lock treat it as running); `wait` loops only while WAITABLE: a run waiting
# for the caller's answer or approval returns at once (plan §1 Caller decisions).
ACTIVE = ("starting", "running", "waiting_input", "waiting_approval")
WAITABLE = ("starting", "running")
RUN_MARKER = "COPILOT_DELEGATE_RUN"
ACP_TIMEOUT = 30
LAUNCH_TIMEOUT = 30
# A supervisor still running this long after its run's deadline is ended by its watchdog (start_watchdog).
WATCHDOG_SECONDS = 6 * 3600
# The watchdog's timer stops while the machine sleeps: it is re-armed this often with the wall-clock time left.
WATCHDOG_REARM_SECONDS = 600

EXIT_OK, EXIT_INTERNAL, EXIT_RUN_FAILED, EXIT_USAGE, EXIT_RUNNING = 0, 1, 2, 3, 124

# Version of run.json and session.json this code writes; it reads every version up to it (absent = 1).
FORMAT_VERSION = 2
KNOWN_ENGINES = ("cli", "sdk")  # absent = cli
# Located through this file, never a fixed path: the plugin directory changes on every update.
POLICY_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "policies")
ADOPTED = "state-adopted.json"


class UsageError(Exception):
    pass


class StateError(Exception):
    pass


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def write_json_atomic(path, obj):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def load_commented_json(path):
    """~/.copilot/config.json starts with // comment lines."""
    with open(path) as f:
        text = f.read()
    return json.loads(re.sub(r"^\s*//.*$", "", text, flags=re.M))


def unknown_format(record):
    """Why this code must not settle or modify a run.json or session.json (a newer format, or an engine it does not
    know), else None. Reading it is fine."""
    version = record.get("format_version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version > FORMAT_VERSION:
        return (f"written by a newer copilot-delegate (format_version {version!r}, this one reads up to "
                f"{FORMAT_VERSION}): update the plugin")
    engine = record.get("engine", "cli")
    if engine not in KNOWN_ENGINES:
        return f"written by a copilot-delegate with the {engine!r} engine, unknown to this one: update the plugin"
    return None


def stamped(record):
    """`record` (a run.json or session.json) with the format this code writes."""
    return dict(record, format_version=FORMAT_VERSION)


def flock(path, blocking=True):
    """Open and lock `path`; returns the fd, or None when non-blocking and already locked."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


# --- options -------------------------------------------------------------------------------------------------------

LIST_FIELDS = ("allow_shell", "deny_shell", "add_dirs", "env", "deny_paths", "instructions_dirs")
BOOL_FIELDS = ("long_context", "isolate", "sandbox", "instructions", "subagents", "followup", "ask")
INT_FIELDS = ("timeout", "ask_timeout", "approval_timeout")
STR_FIELDS = ("model", "effort", "tools", "cwd", "session", "schema", "system_file")
# `tools`: None until resolved by default_level.
DEFAULTS = {"model": None, "effort": None, "long_context": False, "tools": None, "allow_shell": [],
            "deny_shell": [], "cwd": None, "add_dirs": [], "isolate": False, "sandbox": False, "deny_paths": [],
            "env": [], "subagents": True, "instructions": True, "timeout": 3600, "session": None,
            "followup": True, "ask": False, "ask_timeout": 300, "approval_timeout": 600, "schema": None,
            "system_file": None, "instructions_dirs": []}
SDK_ONLY = ("ask", "schema", "system_file", "instructions_dirs")
EDIT_REMOVED = "--tools edit was removed; use --tools auto"
# The CLI engine is chosen by --engine cli or by COPILOT_DELEGATE_ENGINE=cli: the way back names both.
TO_SDK = "drop --engine cli, or unset COPILOT_DELEGATE_ENGINE if it is cli"
ALL_WIDER = ("run {run} ran at the CLI engine's --tools all, which denied outward actions (git push, gh, aws, "
             "terraform, publishes); it resumes at the SDK engine's --tools all, which allows them")
CLI_FALLBACK = ("--engine cli is an emergency fallback, removed after the soak: it has no --tools auto and no shell "
                "at --tools read, and its --tools all still denies outward actions, so it is narrower than the SDK "
                "engine's")
# Options recorded by older versions read as their defaults. `system_append` is the --system-file text as applied.
CALLER_DEFAULTS = dict({k: DEFAULTS[k] for k in ("ask", "ask_timeout", "approval_timeout", "schema", "system_file",
                                                 "instructions_dirs")}, system_append=None)


def check_policy(policy):
    if not isinstance(policy, dict):
        raise UsageError("--policy must hold a JSON object")
    unknown = set(policy) - set(DEFAULTS)
    if unknown:
        raise UsageError(f"unknown --policy fields: {sorted(unknown)}")
    policy = dict(policy)
    if policy.get("subagents") in ("on", "off"):
        policy["subagents"] = policy["subagents"] == "on"
    for key, value in policy.items():
        ok = (isinstance(value, list) and all(isinstance(x, str) for x in value) if key in LIST_FIELDS else
              isinstance(value, bool) if key in BOOL_FIELDS else
              isinstance(value, int) and not isinstance(value, bool) if key in INT_FIELDS else
              value is None or isinstance(value, str))
        if not ok:
            kind = ("a list of strings" if key in LIST_FIELDS else "true or false" if key in BOOL_FIELDS else
                    "an integer" if key in INT_FIELDS else "a string")
            raise UsageError(f"--policy field {key} must be {kind}")
    return policy


def policy_path(value):
    """A name without a slash is one of the tool's own policies (`read-shell`); anything else is a file."""
    if "/" in value:
        return value
    path = os.path.join(POLICY_DIR, (value[:-5] if value.endswith(".json") else value) + ".json")
    if not os.path.isfile(path):
        names = sorted(f[:-5] for f in os.listdir(POLICY_DIR) if f.endswith(".json"))
        raise UsageError(f"unknown --policy {value!r}: the built-in policies are {names}; give a policy file as a "
                         f"path with a '/' (for example ./{value})")
    return path


def check_env_names(names):
    """--env and policy `env`: names that would switch the account or change how the runtime or its shell behaves."""
    malformed = [n for n in names if not (isinstance(n, str) and ENV_NAME_RE.fullmatch(n))]
    if malformed:
        # Never echoed: `NAME=value` may carry a secret.
        raise UsageError(f"--env and policy `env` take variable names, not NAME=value or other text "
                         f"({len(malformed)} entr{'y' if len(malformed) == 1 else 'ies'} refused)")
    tokens = sorted({n for n in names if n in TOKEN_VARS})
    if tokens:
        raise UsageError(f"--env may not pass {tokens} (they would switch the Copilot account)")
    runtime = sorted({n for n in names if n.startswith(("COPILOT_", "GITHUB_COPILOT_")) and n not in OWN_COPILOT_VARS})
    if runtime:
        raise UsageError(f"--env may not pass {runtime} (COPILOT_* and GITHUB_COPILOT_* variables change the Copilot "
                         "runtime itself)")
    shell = sorted({n for n in names if n in SHELL_STARTUP_VARS})
    if shell:
        raise UsageError(f"--env may not pass {shell} (they change what the runtime's shell runs)")


def resolve_options(args, engine="sdk", resolved=None):
    """Merge --policy JSON with flags (flags win, lists merge) and validate for `engine`. `resolved["inherited"]` is
    set when a session turn's level comes from its last turn: start_run resolves it again under the session lock."""
    opts = dict(DEFAULTS)
    if args.policy:
        try:
            policy = read_json(policy_path(args.policy))
        except json.JSONDecodeError as e:
            raise UsageError(f"--policy is not valid JSON: {e}")
        if policy is None:
            raise UsageError(f"--policy file not found: {args.policy}")
        opts.update(check_policy(policy))
    for key in DEFAULTS:
        value = getattr(args, key, None)
        if key in LIST_FIELDS:
            opts[key] = list(opts[key]) + list(value or [])
        elif value is not None:
            opts[key] = value
    inherited = opts["tools"] is None and bool(opts["session"]) and resolved is not None
    if opts["tools"] is None:
        try:
            opts["tools"] = default_level(opts["session"], engine)
        except UsageError:
            if not inherited:
                raise
            opts["tools"] = "auto"
        if inherited:
            resolved["inherited"] = True
    if not opts["model"]:
        raise UsageError("--model is required")
    opts["system_append"] = None  # recorded on every engine, so a resumed run records the same options
    try:
        (check_sdk_options if engine == "sdk" else check_cli_options)(opts)
    except UsageError:
        # an inherited level is resolved and checked again under the session lock, after the brief is read
        if not inherited:
            raise
    if engine == "sdk":
        resolve_context(opts)
    check_env_names(opts["env"])
    opts["cwd"] = os.path.realpath(opts["cwd"] or os.getcwd())
    if not os.path.isdir(opts["cwd"]):
        raise UsageError(f"--cwd is not a directory: {opts['cwd']}")
    opts["add_dirs"] = [os.path.realpath(d) for d in opts["add_dirs"]]
    for key in INT_FIELDS:
        if opts[key] <= 0:
            raise UsageError(f"--{key.replace('_', '-')} must be positive")
    return opts


def default_level(session, engine, sess=None):
    """The level when neither --tools nor --policy names one: a session's next turn keeps its last turn's level (a
    session started before the default changed stays at its recorded level; only the level, not a policy's shell);
    otherwise `auto`. The CLI engine has no `auto` and keeps its own default, `all`. `sess`: the session record when
    the caller has read it."""
    if session:
        if sess is None:
            sess = read_json(os.path.join(session_dir(session), "session.json"), {}) or {}
        level = None
        if isinstance(sess, dict):
            meta = read_json(os.path.join(runs_dir(), str(sess.get("current_run")), "run.json")) or {} \
                if sess.get("current_run") else {}
            level = (meta.get("options") or {}).get("tools") if isinstance(meta, dict) else None
            level = level or sess.get("last_tools")  # the last turn may have been purged
        if level in ("read", "auto", "all", "edit"):
            level = "auto" if level == "edit" else level
            if engine == "cli" and level == "auto":
                raise UsageError(f"session {session}'s last turn ran at --tools auto, which the CLI engine does not "
                                 "have: pass --tools read or --tools all")
            return level
    return "auto" if engine == "sdk" else "all"


def check_cli_options(opts):
    """The CLI engine, an emergency fallback from 1.0.0: `read` without shell and `all`, with their old semantics
    (plan §1 Migration)."""
    if opts["tools"] == "edit":
        raise UsageError(EDIT_REMOVED)
    if opts["tools"] not in ("read", "auto", "all"):
        raise UsageError("--tools must be read, auto or all")
    if opts["tools"] == "auto":
        raise UsageError(f"--tools auto needs the SDK engine ({TO_SDK})")
    if opts["allow_shell"] and opts["tools"] == "all":
        raise UsageError("--allow-shell is not valid with --tools all (every command may run there)")
    if opts["allow_shell"]:
        raise UsageError(f"read-shell needs the SDK engine: --allow-shell with --tools read ({TO_SDK})")
    if opts["deny_paths"] and not opts["sandbox"]:
        raise UsageError("--deny-path is only valid with --sandbox")
    for key in SDK_ONLY:
        # A `{}` schema or an empty path is still given: refused, never dropped.
        if opts.get(key) is not None if key in ("schema", "system_file") else opts.get(key):
            raise UsageError(f"--{key.replace('_', '-').removesuffix('s')} needs the SDK engine ({TO_SDK})")


def resolve_context(opts):
    """--schema, --system-file and --instructions-dir, read and checked once: run.json keeps what was applied, so a
    resume re-applies the same even if the files changed since."""
    for key in ("schema", "system_file"):
        if opts[key] == "":
            raise UsageError(f"--{key.replace('_', '-')} needs a file, not an empty path")
    if opts["schema"] is not None:
        try:
            opts["schema"] = structured.load_schema(opts["schema"])
        except structured.SchemaError as e:
            raise UsageError(f"--schema: {e}") from None
    opts["system_append"] = None
    if opts["system_file"] is not None:
        path = os.path.realpath(opts["system_file"])
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError) as e:
            raise UsageError(f"--system-file: cannot read {opts['system_file']}: {e}") from None
        if not text.strip():
            raise UsageError(f"--system-file {opts['system_file']} is empty")
        opts["system_file"], opts["system_append"] = path, text
    if opts["instructions_dirs"] and not opts["instructions"]:
        # The runtime then loads no custom instructions at all, the directories' included.
        raise UsageError("--instructions-dir has no effect with --no-instructions (the runtime then loads no custom "
                         "instructions); drop one of them")
    dirs = []
    for d in opts["instructions_dirs"]:
        if not d:
            raise UsageError("--instructions-dir needs a directory, not an empty path")
        real = os.path.realpath(d)
        if not os.path.isdir(real):
            raise UsageError(f"--instructions-dir is not a directory: {d}")
        if real not in dirs:
            dirs.append(real)
    opts["instructions_dirs"] = dirs


def read_sandboxed(meta):
    """An SDK-engine `read` run: its own read sandbox applies and the recorded --sandbox adds nothing."""
    return meta.get("engine") == "sdk" and meta["options"]["tools"] == "read"


def check_sdk_options(opts):
    """The SDK engine's levels and the options this release supports on it (plan §1 Migration)."""
    tools = opts["tools"]
    if tools == "edit":
        raise UsageError(EDIT_REMOVED)
    if tools not in ("read", "auto", "all"):
        raise UsageError("--tools must be read, auto or all")
    if opts["allow_shell"] and tools == "all":
        raise UsageError("--allow-shell is not valid with --tools all (every command may run there)")
    if opts["deny_paths"] and not (opts["sandbox"] or tools == "read"):
        raise UsageError("--deny-path is only valid with --sandbox or --tools read")


# --- Copilot argv / env / settings ---------------------------------------------------------------------------------

def tool_args(opts):
    """Tool level → --available-tools / --excluded-tools / approvals (design: Tool levels)."""
    agents = AGENT_TOOLS if opts["subagents"] else []
    if opts["tools"] == "all":
        return ["--excluded-tools", "skill", *([] if opts["subagents"] else AGENT_TOOLS),
                "--allow-all-tools", "--allow-all-urls"]
    available = READ_TOOLS + (EDIT_TOOLS if opts["tools"] == "edit" else [])
    if not opts["allow_shell"]:
        return ["--available-tools", *available, *agents, "--allow-all-tools", "--allow-all-urls"]
    approvals = ["--allow-tool", "write"]
    for cmd in opts["allow_shell"]:
        approvals += ["--allow-tool", f"shell({cmd})"]
    return ["--available-tools", *available, *SHELL_TOOLS, *agents, *approvals, "--allow-all-urls"]


def deny_args(opts):
    args = []
    for cmd in OUTWARD_DENY + opts["deny_shell"]:
        args += ["--deny-tool", f"shell({cmd})"]
    return args


def build_argv(opts, prompt, session_args):
    argv = [copilot_bin(), *ALWAYS_FLAGS, "--output-format", "json", "--model", opts["model"]]
    if opts["effort"]:
        argv += ["--reasoning-effort", opts["effort"]]
    if opts["long_context"]:
        argv += ["--context", "long_context"]
    argv += tool_args(opts) + deny_args(opts)
    for d in opts["add_dirs"]:
        argv += ["--add-dir", d]
    if opts["sandbox"]:
        argv.append("--experimental")
    if not opts["instructions"]:
        argv.append("--no-custom-instructions")
    return argv + session_args + ["-p", prompt]


def compose_prompt(opts, brief, run_dir, engine="cli"):
    """Prefix the outward rule; redirect very large briefs to a file Copilot reads."""
    if engine == "sdk":
        lines = [READ_SHELL_LINE] if opts["tools"] == "read" and opts["allow_shell"] else []
        if lines and "tf-readonly" in opts["allow_shell"]:
            lines.append(TF_READONLY_LINE)
    else:
        lines = [OUTWARD_LINE]
    if opts["deny_shell"]:
        lines.append("Also do not run: " + ", ".join(opts["deny_shell"]) + ".")
    head = "\n".join(lines) + "\n\n" if lines else ""
    text = head + brief
    if len(text.encode()) <= LARGE_BRIEF:
        return text, None
    inputs = os.path.join(run_dir, "inputs")
    os.makedirs(inputs, exist_ok=True)
    path = os.path.join(inputs, "brief.md")
    with open(path, "w") as f:
        f.write(brief)
    short = head + f"Your full task is in the file {path}. Read it completely, then do it."
    return short, inputs


def build_env(opts, home, tmpdir, run_id=None):
    """Cleared environment: defaults, then passed-through names, then the wrapper's own values, which a passed name
    can never replace. The run marker is inherited by everything Copilot starts, which is how the cleanup finds
    detached processes."""
    # Node would otherwise write a fresh V8 compile cache into every run's own TMPDIR (about 2 MB a run, most of a
    # short run's size) that no later run can use. A default: `--env NODE_DISABLE_COMPILE_CACHE` passes the caller's.
    env = {"NODE_DISABLE_COMPILE_CACHE": "1"}
    env.update({name: os.environ[name] for name in opts["env"] if name in os.environ})
    env.update({"HOME": os.environ["HOME"], "USER": os.environ.get("USER", ""), "PATH": os.environ.get("PATH", ""),
                "LANG": os.environ.get("LANG", "en_US.UTF-8"), "TERM": "xterm", "TMPDIR": tmpdir,
                "COPILOT_HOME": home})
    # The CLI engine leaves the CLI's own shell settings; a token would replace the login.
    for name in (*TOKEN_VARS, "COPILOT_BASH_PATH", "COPILOT_DISABLE_LOGIN_SHELL_ENV", RUN_MARKER):
        env.pop(name, None)
    if run_id:
        env[RUN_MARKER] = run_id
    return env


# The SDK engine's runtime environment (AC-C9): the wrapper's values, which no --env name replaces.
RUNTIME_FIXED = {"AWS_PAGER": "", "GH_PAGER": "cat", "PAGER": "cat", "GH_PROMPT_DISABLED": "1",
                 "GH_NO_UPDATE_NOTIFIER": "1", "COPILOT_BASH_PATH": "/bin/bash",
                 # The runtime otherwise captures a login shell's environment for tool commands: a profile could
                 # export a token or change PATH.
                 "COPILOT_DISABLE_LOGIN_SHELL_ENV": "1"}


def inside(path, roots):
    return any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def runtime_path(roots):
    """The plugin's bin/ first, then the caller's PATH without relative entries and entries inside `roots` (the
    read roots and the run's tmp), where the model could place a binary."""
    real_roots = [os.path.realpath(r) for r in roots]
    keep = [e for e in os.environ.get("PATH", "").split(os.pathsep)
            if e and os.path.isabs(e) and not inside(os.path.realpath(e), real_roots)]
    return os.pathsep.join([os.path.join(engine_setup.PLUGIN, "bin"), *keep])


def build_runtime_env(passed, home, tmpdir, run_id=None, roots=(), git=None):
    """The SDK engine's cleared environment: defaults, then the names passed with --env or policy `env` (checked by
    check_env_names), then the wrapper's own values. The SDK adds COPILOT_HOME (the same home) and
    COPILOT_RUNTIME_PROCESS_FILE_LOGGING. `git`: the run's git config file at `read`, which also turns on the
    command-scope git hardening (plan §4)."""
    env = {"NODE_DISABLE_COMPILE_CACHE": "1"}
    env.update({name: os.environ[name] for name in passed if name in os.environ})
    if git:
        for name in [n for n in env if n.startswith("GIT_CONFIG") or n in GIT_LOCATION_VARS]:
            del env[name]
        env.update(sandbox_config.hardening_env(), GIT_CONFIG_GLOBAL=git)
    env.update({"HOME": os.environ["HOME"], "USER": os.environ.get("USER", ""), "PATH": runtime_path([*roots, tmpdir]),
                "LANG": os.environ.get("LANG", "en_US.UTF-8"), "TERM": "xterm", "TMPDIR": tmpdir,
                "COPILOT_HOME": home, **RUNTIME_FIXED})
    if run_id:
        env[RUN_MARKER] = run_id
    else:
        env.pop(RUN_MARKER, None)
    assert_runtime_env(env)
    return env


class TokenInEnv(Exception):
    pass


def assert_runtime_env(env):
    leaked = [name for name in TOKEN_VARS if name in env]
    if leaked:
        raise TokenInEnv(f"the runtime environment holds {', '.join(leaked)}; refusing to start the runtime (a token "
                         "would replace the Copilot login)")


def copilot_version():
    env = {"HOME": os.environ["HOME"], "PATH": os.environ.get("PATH", "")}
    try:
        out = subprocess.run([copilot_bin(), "--version"], capture_output=True, text=True, timeout=30,
                             env=env).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+\.\d+\.\d+)", out)
    return m.group(1) if m else None


def runtime_agent_names(runtime):
    """Built-in agent names of the SDK engine's pinned runtime (definitions/ beside its binary)."""
    d = os.path.join(os.path.dirname(runtime), "definitions")
    names = set()
    for fn in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if fn.endswith(".agent.yaml"):
            with open(os.path.join(d, fn)) as f:
                m = re.search(r"^name:\s*(\S+)", f.read(), re.M)
            if m:
                names.add(m.group(1))
    return sorted(names)


def builtin_agent_names(version):
    """Names of the installed version's built-in agents; [] if the package dir is not found."""
    if not version:
        return []
    roots = [os.path.expanduser("~/Library/Caches/copilot/pkg"), os.path.join(user_copilot_home(), "pkg")]
    names = set()
    for root in roots:
        if not os.path.isdir(root):
            continue
        for platform in os.listdir(root):
            d = os.path.join(root, platform, version, "definitions")
            if not os.path.isdir(d):
                continue
            for fn in os.listdir(d):
                if fn.endswith(".agent.yaml"):
                    with open(os.path.join(d, fn)) as f:
                        m = re.search(r"^name:\s*(\S+)", f.read(), re.M)
                    if m:
                        names.add(m.group(1))
    return sorted(names)


def repo_agent_names(directory):
    top = git_toplevel(directory)
    if not top:
        return []
    d = os.path.join(top, ".github", "agents")
    if not os.path.isdir(d):
        return []
    names = []
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".agent.md"):
            continue
        with open(os.path.join(d, fn), errors="ignore") as f:
            m = re.search(r"^name:\s*(\S+)", f.read(), re.M)
        names.append(m.group(1) if m else fn[: -len(".agent.md")])
    return names


def build_settings(opts, agent_names):
    settings = {"includeCoAuthoredBy": False, "continueOnAutoMode": False, "autoUpdate": False}
    if agent_names:
        settings["subagents"] = {"agents": {n: dict(INHERIT) for n in agent_names}}
    if opts["sandbox"]:
        settings["experimental"] = True
        settings["sandbox"] = {"enabled": True, "allowBypass": False, "allowDevToolAccess": False,
                               "userPolicy": {"filesystem": {"deniedPaths": list(opts["deny_paths"])}}}
    return settings


def prepare_home(home, settings):
    """Dedicated COPILOT_HOME: identity copied from the user's ~/.copilot, never trusted folders."""
    os.makedirs(home, exist_ok=True)
    src = os.path.join(user_copilot_home(), "config.json")
    try:
        user_cfg = load_commented_json(src)
    except FileNotFoundError:
        raise UsageError(f"no Copilot login found ({src}); run `copilot login` once")
    cfg_path = os.path.join(home, "config.json")
    cfg = load_commented_json(cfg_path) if os.path.exists(cfg_path) else {}
    for key in ("lastLoggedInUser", "loggedInUsers"):
        if key in user_cfg:
            cfg[key] = user_cfg[key]
    cfg.pop("trustedFolders", None)
    write_json_atomic(cfg_path, cfg)
    write_json_atomic(os.path.join(home, "settings.json"), settings)


# --- git snapshots -------------------------------------------------------------------------------------------------

GIT_SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]


def git_env(extra=None):
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION_VARS}
    env.update(extra or {})
    return env


def git(directory, *args, env=None, check=True, binary=False, stdin=None):
    res = subprocess.run(["git", "-C", directory, *GIT_SAFE, *args], capture_output=True, env=git_env(env),
                         text=not binary, input=stdin)
    if check and res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr}")
    return res


def git_toplevel(directory):
    res = git(directory, "rev-parse", "--show-toplevel", check=False)
    return os.path.realpath(res.stdout.strip()) if res.returncode == 0 else None


def snapshot(toplevel):
    """Tree SHA of the working tree incl. untracked non-ignored files. Uses a private copy of the index, so the
    repository's index, refs and working tree are untouched; only loose objects are written."""
    index = git(toplevel, "rev-parse", "--git-path", "index").stdout.strip()
    if not os.path.isabs(index):
        index = os.path.join(toplevel, index)
    fd, tmp_index = tempfile.mkstemp(prefix="cd-index-")
    os.close(fd)
    try:
        if os.path.exists(index):
            shutil.copyfile(index, tmp_index)
        else:
            os.unlink(tmp_index)
        env = {"GIT_INDEX_FILE": tmp_index}
        listed = git(toplevel, "ls-files", "-v", "-z", env=env).stdout.split("\0")
        assumed = [e[2:] for e in listed if e[:1].islower()]  # assume-unchanged entries would hide edits
        if assumed:
            git(toplevel, "update-index", "--no-assume-unchanged", "-z", "--stdin", env=env,
                stdin="\0".join(assumed) + "\0")
        git(toplevel, "add", "-A", env=env)
        return git(toplevel, "write-tree", env=env).stdout.strip()
    finally:
        if os.path.exists(tmp_index):
            os.unlink(tmp_index)


# Plumbing diff-tree ignores the user's diff settings (noprefix, colour, textconv, external diff), so patches
# always apply with `git apply`.
def tree_changes(toplevel, pre, post):
    fields = git(toplevel, "diff-tree", "-r", "-z", "--name-status", "--no-renames", pre, post).stdout.split("\0")
    return [{"status": s, "path": p} for s, p in zip(fields[0::2], fields[1::2]) if s]


def tree_patch(toplevel, pre, post, *extra):
    return git(toplevel, "diff-tree", "-r", "-p", "--binary", "--full-index", "--no-renames", *extra, pre, post,
               binary=True).stdout


def has_submodules(toplevel):
    return os.path.exists(os.path.join(toplevel, ".gitmodules"))


def git_config_files(toplevel):
    paths = []
    for name in ("config", "config.worktree"):
        p = git(toplevel, "rev-parse", "--git-path", name).stdout.strip()
        paths.append(p if os.path.isabs(p) else os.path.join(toplevel, p))
    return paths


def save_git_config(toplevel, backup):
    """Sandboxed runs: keep the repo's git config so post-run git never runs filters Copilot added."""
    saved = {}
    for p in git_config_files(toplevel):
        if os.path.exists(p):
            with open(p, "rb") as f:
                saved[p] = f.read().decode("latin-1")
        else:
            saved[p] = None
    write_json_atomic(backup, saved)


def restore_git_config(backup):
    """Put back each saved config file; returns the warnings. A path the run replaced with a link or a non-file is
    removed and written anew, never through the link."""
    warnings = []
    for p, text in (read_json(backup) or {}).items():
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            st = None
        regular = st is not None and stat.S_ISREG(st.st_mode)
        if regular:
            with open(p, "rb") as f:
                if f.read().decode("latin-1") == text:
                    continue
        elif st is None and text is None:
            continue
        if st is not None and not regular:
            if stat.S_ISDIR(st.st_mode):
                warnings.append(f"Copilot replaced {p} with a directory; could not restore it")
                continue
            os.unlink(p)
            warnings.append(f"Copilot replaced {p} with a link or special file; removed it before reading the result")
        if text is not None:
            if regular:
                os.unlink(p)
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "wb") as f:
                f.write(text.encode("latin-1"))
        elif regular:
            os.unlink(p)
        warnings.append(f"Copilot changed {p}; restored it before reading the result")
    return warnings


# --- processes -----------------------------------------------------------------------------------------------------

PS_ENV = {"LC_ALL": "C", "TZ": "UTC"}  # lstart text must not depend on the caller's locale or time zone


def ps_table():
    """pid → (ppid, pgid, start) for every live, non-zombie process."""
    res = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,stat=,lstart="], capture_output=True, text=True,
                         env=dict(os.environ, **PS_ENV))
    table = {}
    for line in res.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) == 5 and not parts[3].startswith("Z"):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[4].strip())
    return table


def proc_start(pid):
    """Start time of a live (non-zombie) process, else None."""
    res = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True,
                         env=dict(os.environ, **PS_ENV))
    parts = res.stdout.strip().split(None, 1)
    if len(parts) != 2 or parts[0].startswith("Z"):
        return None
    return parts[1]


def alive(pid, start):
    return bool(pid) and start is not None and proc_start(pid) == start


def owned_processes(table, roots, groups=()):
    """(pid, start) of each root still alive with the same start time, every member of `groups`, and all their
    descendants."""
    found = {pid for pid, start in roots if pid in table and table[pid][2] == start}
    found |= {pid for pid, (_, pgid, _) in table.items() if pgid in groups}
    children = {}
    for pid, (ppid, _, _) in table.items():
        children.setdefault(ppid, []).append(pid)
    stack = list(found)
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in found:
                found.add(child)
                stack.append(child)
    return {(pid, table[pid][2]) for pid in found}


def marked_processes(table, run_id):
    """(pid, start) of processes whose environment still carries this run's marker — e.g. a `nohup … &` whose
    short-lived shell exited between two polls, leaving it outside Copilot's tree and group."""
    tag = f"{RUN_MARKER}={run_id}"
    res = subprocess.run(["ps", "-A", "-E", "-ww", "-o", "pid=,command="], capture_output=True, text=True,
                         env=dict(os.environ, **PS_ENV))
    found = set()
    for line in res.stdout.splitlines():
        pid, _, rest = line.strip().partition(" ")
        if pid.isdigit() and int(pid) in table and tag in rest.split():
            found.add((int(pid), table[int(pid)][2]))
    return found


def stop_processes(collect, grace=10):
    """TERM what collect(table) returns (re-collected each round, so late children are caught), KILL whatever is
    left after `grace` seconds. A pid is signalled only while its start time still matches."""
    signalled = set()
    deadline = time.time() + grace
    while True:
        table = ps_table()
        live = {(p, s) for p, s in collect(table) | signalled if p in table and table[p][2] == s}
        if not live:
            return
        final = time.time() >= deadline
        for pid, _ in (live if final else live - signalled):
            try:
                os.kill(pid, signal.SIGKILL if final else signal.SIGTERM)
            except ProcessLookupError:  # exited since the table was read
                continue
        if final:
            return
        signalled |= live
        time.sleep(0.2)


# --- event parsing / summary ---------------------------------------------------------------------------------------

def parse_events(raw_path):
    """The events in `raw_path`, or in its `.xz` archive once the stream was compressed (a run whose summary is
    written again, after it went missing)."""
    events = []
    try:
        with open_stream(raw_path) as f:
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    obj = None
                events.append(obj if isinstance(obj, dict) else {"type": "raw_output", "data": line})
    except FileNotFoundError:
        return []
    return events


def open_stream(raw_path):
    try:
        return open(raw_path, errors="replace")
    except FileNotFoundError:
        return lzma.open(raw_path + ".xz", "rt", errors="replace")


def tool_target(args):
    if not isinstance(args, dict):
        return None
    for key in ("command", "path", "url", "pattern", "prompt"):
        if args.get(key):
            return str(args[key])[:300]
    return None


def analyse(events, session_uuid=None):
    """Facts from the event stream; main agent = events without a top-level agentId. After a follow-up marker,
    `result` and `answer` are the follow-up process's; earlier results are kept in `earlier_results`. With
    `session_uuid`, a process whose result names another conversation adds no usage to `premium_total`; its
    conversation is listed in `foreign_sessions` instead."""
    a = {"result": None, "earlier_results": [], "premium_total": None, "foreign_sessions": [], "followup": None,
         "aborted": False, "messages": [], "answer": "", "models": [], "tool_calls": 0, "commands": [],
         "denied": [], "subagents": {}, "disabled_tools": [], "errors": [], "raw": [], "session_warnings": []}
    starts = {}
    last_main_tool = -1
    procs = [{"result": None, "premium": None}]  # one per Copilot process, split at the follow-up marker

    def flush_unfinished():
        for s in starts.values():
            if s.get("toolName") == "bash":
                a["commands"].append({"command": tool_target(s.get("arguments")), "exit": None, "ran": None})
        starts.clear()

    def count_premium(total):
        # Copilot's totals are cumulative over a resumed conversation; a process that fails early reports less.
        if total is not None:
            p = procs[-1]
            p["premium"] = total if p["premium"] is None else max(p["premium"], total)

    for i, e in enumerate(events):
        t, d, main = e.get("type"), e.get("data"), not e.get("agentId")
        if not isinstance(d, dict):
            d = {}
        if t == FOLLOWUP_EVENT:
            if a["result"] is not None:
                a["earlier_results"].append(a["result"])
            flush_unfinished()  # the first process's unfinished commands, before the follow-up's
            a["result"], a["followup"], last_main_tool = None, d, i
            procs.append({"result": None, "premium": None})
        elif t == "result":
            a["result"] = procs[-1]["result"] = e
            count_premium((e.get("usage") or {}).get("premiumRequests"))
        elif t == "session.usage_checkpoint":
            count_premium(d.get("totalPremiumRequests"))
        elif t == "assistant.idle" and d.get("aborted"):
            a["aborted"] = True
        elif t == "assistant.message" and main:
            a["messages"].append((i, d.get("content") or ""))
            if d.get("model") and d["model"] not in a["models"]:
                a["models"].append(d["model"])
        elif t == "model.call_start" and main and d.get("model") and d["model"] not in a["models"]:
            a["models"].append(d["model"])
        elif t == "tool.execution_start":
            starts[d.get("toolCallId")] = d
            a["tool_calls"] += 1
            if main:
                last_main_tool = i
        elif t == "tool.execution_complete":
            if main:
                last_main_tool = i
            s = starts.pop(d.get("toolCallId"), {})
            name, target = s.get("toolName"), tool_target(s.get("arguments"))
            err = d.get("error") or {}
            if not d.get("success") and err.get("code") == "denied":
                a["denied"].append({"tool": name, "target": target, "reason": err.get("message")})
            if name == "bash":
                exit_code = (d.get("shellExecution") or {}).get("exitCode")
                a["commands"].append({"command": target, "exit": exit_code, "ran": bool(d.get("success"))})
        elif t == "subagent.started":
            a["subagents"][e.get("agentId")] = {"agent_type": d.get("agentType"), "model": d.get("model"),
                                                "source": d.get("modelSelectionSource"), "tool_calls": None}
        elif t == "subagent.completed" and e.get("agentId") in a["subagents"]:
            a["subagents"][e["agentId"]]["tool_calls"] = d.get("totalToolCalls")
        elif t == "session.info" and str(d.get("message", "")).startswith("Disabled tools:"):
            a["disabled_tools"] = [x.strip() for x in d["message"].split(":", 1)[1].split(",") if x.strip()]
        elif t == "session.warning":
            a["session_warnings"].append(str(d.get("message") or d)[:300])
        elif t in ("session.error", "error"):
            a["errors"].append(str(d.get("message") or d)[:300])
        elif t == "raw_output":
            a["raw"].append(str(e.get("data"))[:300])
    flush_unfinished()
    for p in procs:
        sid = (p["result"] or {}).get("sessionId")
        if session_uuid and sid not in (None, session_uuid):
            a["foreign_sessions"].append(sid)
        elif p["premium"] is not None:
            a["premium_total"] = p["premium"] if a["premium_total"] is None else max(a["premium_total"], p["premium"])
    a["answer"] = "\n\n".join(c for i, c in a["messages"] if i > last_main_tool and c.strip())
    return a


def decide_state(a, files_changed, proc_exit, stderr_text, stopped, timed_out, lost):
    if timed_out:
        return "timeout", "timeout"
    if stopped:
        return "aborted", "aborted"
    if any(INVALID_REQUEST.search(text) for text in [stderr_text or ""] + a["errors"]):
        return "failed", "invalid_request"
    result = a["result"]
    if lost and not result:
        return "failed", "supervisor_lost"
    if a["aborted"]:
        return "aborted", "aborted"
    exits = [r.get("exitCode") for r in a["earlier_results"]] + [result.get("exitCode") if result else None]
    if not result or any(x not in (0, None) for x in exits) or proc_exit not in (0, None) or a["errors"]:
        return "failed", "copilot_error"
    if a["answer"].strip().startswith(CONTENT_FILTER):
        return "failed", "content_filtered"
    if not a["answer"].strip() and not files_changed:
        return "failed", "no_answer"
    return "done", None


def read_text(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def restore_config_warnings(run_dir):
    """Sandboxed runs: undo Copilot's changes to the repo's git config before any of our git calls."""
    backup = os.path.join(run_dir, "git-config.json")
    if not os.path.exists(backup):
        return []
    return restore_git_config(backup)


def finalize(run_dir, stopped=False, timed_out=False, lost=False, proc_exit=None, followup_skipped=None,
             post_tree=None):
    """Write messages/answer, the post-run snapshot and summary.json. Callers hold the run lock (finalize_once,
    settle), and for a session run also the session lock. `post_tree`: a snapshot the supervisor took after the last
    Copilot process, reused instead of scanning the tree again."""
    meta = read_json(os.path.join(run_dir, "run.json"))
    sup = read_json(os.path.join(run_dir, "supervisor.json"), {})
    if meta.get("engine") == "sdk":
        return finalize_sdk(run_dir, meta, sup, stopped, timed_out, lost, post_tree)
    a = analyse(parse_events(os.path.join(run_dir, "stdout.raw")), meta.get("session_uuid"))
    if a["followup"] is not None and (a["result"] or {}).get("sessionId") not in (None, meta.get("session_uuid")):
        a["errors"].append("follow-up did not resume the same conversation")
    with open(os.path.join(run_dir, "messages.md"), "w") as f:
        f.write("\n\n".join(c for _, c in a["messages"] if c.strip()))
    with open(os.path.join(run_dir, "answer.md"), "w") as f:
        f.write(a["answer"])
    stderr_text = read_text(os.path.join(run_dir, "stderr.log"))

    warnings = list(meta.get("warnings", [])) + a["session_warnings"]
    top, pre = meta.get("snapshot_root"), sup.get("pre_tree")
    files_changed, diff_file, post_tree = tree_result(run_dir, top, pre, post_tree, warnings)

    state, reason = decide_state(a, files_changed, proc_exit, stderr_text, stopped, timed_out, lost)
    requested = meta["options"]["model"]
    fallback = any(m != requested for m in a["models"])
    if not a["models"]:
        warnings.append("no model recorded in events")
    if fallback:
        warnings.append(f"main agent used {a['models']} instead of {requested}")
    subagents = list(a["subagents"].values())
    for s in subagents:
        if s["model"] and s["model"] != requested:
            warnings.append(f"subagent {s['agent_type']} ran on {s['model']} ({s['source']})")
    if a["denied"]:
        warnings.append(f"{len(a['denied'])} tool call(s) denied")

    total = a["premium_total"]
    if a["followup"] is not None and a["result"] is None:
        warnings.append("the follow-up ended without a result: premium_requests may not include it")
    for sid in a["foreign_sessions"]:
        warnings.append(f"Copilot's result names conversation {sid}, not {meta['session_uuid']}: its premium "
                        "requests are not counted, so the cost is uncertain")
    session = meta.get("session")
    # The follow-up marker alone is no error output; next to other lines it shows which process wrote them.
    own_stderr = any(line.strip() and FOLLOWUP_EVENT not in line for line in stderr_text.splitlines())
    stderr_tail = [stderr_text.strip()[-800:]] if own_stderr else []
    followup = None
    if a["followup"] is not None:
        followup = {"attempted": True, "reason": a["followup"].get("reason"),
                    "answered": state == "done" and bool(a["answer"].strip())}
    elif followup_skipped:
        followup = {"attempted": False, "reason": "no_answer", "skipped": followup_skipped}
        warnings.append(f"no follow-up after the empty answer: {followup_skipped} (less than "
                        f"{followup_min_seconds():g} s of the timeout left)")
    summary = {
        "run_id": meta["run_id"], "run_dir": run_dir, "state": state, "failure_reason": reason,
        "followup": followup, "error": (stderr_tail + a["errors"] + a["raw"])[:5] or None,
        "model_requested": requested, "models_used": a["models"] or None, "model_fallback": fallback,
        "effort": meta["options"]["effort"], "tools": meta["options"]["tools"],
        "disabled_tools": a["disabled_tools"],
        "premium_requests": round(max(0, total - (meta.get("premium_before") or 0)), 6) if total is not None else None,
        "duration_s": round(time.time() - meta["created"], 1),
        "answer_file": os.path.join(run_dir, "answer.md"), "messages_file": os.path.join(run_dir, "messages.md"),
        "diff_file": diff_file, "apply_cmd": None, "undo_cmd": None, "pre_tree": pre, "post_tree": post_tree,
        "files_changed": files_changed, "tool_calls": a["tool_calls"], "commands": a["commands"],
        "denied": a["denied"], "subagents": subagents, "session": session, "session_uuid": meta.get("session_uuid"),
        "resumed": meta.get("resumed", False), "resumed_from": meta.get("resumed_from"),
        "concurrent_writers": meta.get("concurrent_writers", []),
        "cwd": meta["copilot_cwd"], "warnings": warnings,
    }
    if diff_file and meta.get("isolate_source"):
        summary["apply_cmd"] = apply_cmd(meta["isolate_source"], diff_file)
    elif diff_file:
        summary["undo_cmd"] = apply_cmd(top, diff_file, reverse=True)
    if session:
        summary.update(finish_session(meta, summary, a, total))
    write_json_atomic(os.path.join(run_dir, "summary.json"), summary)
    return summary


def tree_result(run_dir, top, pre, post_tree, warnings):
    """(files_changed, diff_file, post_tree) from the pre-run snapshot; problems go to `warnings`."""
    warnings += restore_config_warnings(run_dir)
    files_changed, diff_file = None, None
    if top and pre:
        try:
            post_tree = post_tree or snapshot(top)
            files_changed = tree_changes(top, pre, post_tree)
            patch = tree_patch(top, pre, post_tree)
            if patch:
                diff_file = os.path.join(run_dir, "diff.patch")
                with open(diff_file, "wb") as f:
                    f.write(patch)
        except RuntimeError as e:
            warnings.append(f"snapshot failed: {e}")
    elif not top:
        warnings.append("cwd is not a git repository: files_changed cannot be determined")
    return files_changed, diff_file, post_tree


def finalize_sdk(run_dir, meta, sup, stopped, timed_out, lost, post_tree):
    """finalize() for an SDK-engine run, from events.jsonl (plan §1 What replaces JSONL parsing)."""
    o = meta["options"]
    try:
        os.unlink(os.path.join(run_dir, RUNTIME_ENV))  # every terminal path ends here; it holds the --env values
    except OSError:
        pass
    events_file = os.path.join(run_dir, "events.jsonl")
    if not os.path.exists(events_file) and os.path.exists(events_file + ".xz"):
        events_file += ".xz"
    events = sdk_events.read_events(os.path.join(run_dir, "events.jsonl"))
    a = sdk_events.analyse_sdk(events, o["tools"], policy.removed_tools(o["tools"], o["subagents"],
                                                                       o["allow_shell"], o.get("ask", False)))
    with open(os.path.join(run_dir, "messages.md"), "w") as f:
        f.write("\n\n".join(c for c in a["messages"] if c.strip()))
    with open(os.path.join(run_dir, "answer.md"), "w") as f:
        f.write(a["answer"])
    warnings = list(meta.get("warnings", []))
    top, pre = meta.get("snapshot_root"), sup.get("pre_tree")
    files_changed, diff_file, post_tree = tree_result(run_dir, top, pre, post_tree, warnings)
    parsed = schema_error = None
    if o.get("schema") is not None:
        parsed, schema_error = structured.check_answer(a["final_message"], o["schema"])
    state, reason = sdk_events.decide_state_sdk(a, files_changed, stopped, timed_out, lost, schema_error)
    structured_file = None
    if state == "done" and o.get("schema") is not None:
        structured_file = os.path.join(run_dir, "structured.json")
        write_json_atomic(structured_file, parsed)
    warnings += a["warnings"]
    requested = o["model"]
    fallback = any(m != requested for m in a["models"])
    if fallback:
        warnings.append(f"main agent used {a['models']} instead of {requested}")
    for s in a["subagents"]:
        if s["model"] and s["model"] != requested:
            warnings.append(f"subagent {s['agent_type']} ran on {s['model']} ({s['source']})")
    if a["denied"]:
        warnings.append(f"{len(a['denied'])} tool call(s) denied")
    stderr_text = read_text(os.path.join(run_dir, "stderr.log")).strip()
    errors = a["errors"] + ([f"runtime stderr: {stderr_text[-800:]}"] if stderr_text and state != "done" else [])
    if reason == "schema_mismatch":
        errors.insert(0, schema_error)
    followup = None
    if a["followup"] is not None:
        followup = {"attempted": True, "reason": a["followup"].get("reason"),
                    "answered": state == "done" and bool(a["answer"].strip())}
    elif a["followup_skipped"]:
        followup = {"attempted": False, "reason": "no_answer", "skipped": a["followup_skipped"]}
        warnings.append(f"no follow-up after the empty answer: {a['followup_skipped']} (less than "
                        f"{followup_min_seconds():g} s of the timeout left)")
    summary = {
        "run_id": meta["run_id"], "run_dir": run_dir, "state": state, "failure_reason": reason, "followup": followup,
        "error": errors[:5] or None, "model_requested": requested, "models_used": a["models"] or None,
        "model_fallback": fallback, "effort": o["effort"], "tools": o["tools"], "disabled_tools": a["disabled_tools"],
        "premium_requests": a["premium_total"], "duration_s": round(time.time() - meta["created"], 1),
        "answer_file": os.path.join(run_dir, "answer.md"), "messages_file": os.path.join(run_dir, "messages.md"),
        "diff_file": diff_file, "apply_cmd": None, "undo_cmd": None, "pre_tree": pre, "post_tree": post_tree,
        "files_changed": files_changed, "tool_calls": a["tool_calls"], "commands": a["commands"],
        "denied": a["denied"], "subagents": a["subagents"], "session": meta.get("session"),
        "session_uuid": meta.get("session_uuid"), "resumed": meta.get("resumed", False),
        "resumed_from": meta.get("resumed_from"), "concurrent_writers": meta.get("concurrent_writers", []),
        "cwd": meta["copilot_cwd"], "warnings": warnings,
        "engine": "sdk", "sdk_version": meta.get("sdk_version"), "cli_version": meta.get("cli_version"),
        "account": meta.get("account"), "turns": a["turns"], "control": a["control"], "questions": a["questions"],
        "auto_decisions": a["auto_decisions"], "interrupted": a["interrupted"],
        "structured": parsed if structured_file else None, "structured_file": structured_file,
        "events_file": events_file,
    }
    if o["tools"] == "read":
        summary.update(sandbox_read_paths=meta.get("sandbox_read_paths"),
                       sandbox_git_grants=meta.get("sandbox_git_grants"))
    if diff_file and meta.get("isolate_source"):
        summary["apply_cmd"] = apply_cmd(meta["isolate_source"], diff_file)
    elif diff_file:
        summary["undo_cmd"] = apply_cmd(top, diff_file, reverse=True)
    if meta.get("session"):
        summary.update(finish_session(meta, summary, a, a["premium_total"]))
    # The supervisor closed the channel at run end; a lost supervisor's requests are answered here.
    control.close(run_dir)
    write_json_atomic(os.path.join(run_dir, "summary.json"), summary)
    return summary


def apply_cmd(repo, patch, reverse=False):
    return shlex.join(["git", "-C", repo, "apply", *(["-R"] if reverse else []), "--binary",
                       "--whitespace=nowarn", patch])


def finalize_once(run_dir, held=False, **kw):
    """finalize() unless some other process already did; serialised by the run lock (`held`: the caller has it)."""
    fd = None if held else flock(os.path.join(run_dir, "lock"))
    try:
        summary = read_json(os.path.join(run_dir, "summary.json"))
        return summary or finalize(run_dir, **kw)
    finally:
        if fd is not None:
            os.close(fd)


# --- sessions ------------------------------------------------------------------------------------------------------

def check_session_name(name):
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", name):
        raise UsageError("--session NAME may contain only letters, digits, '.', '_' and '-', and may not start "
                         "with '.'")
    return name


def session_dir(name):
    return os.path.join(state_dir(), "sessions", check_session_name(name))


def session_lock_path(name):
    """Lock files live apart from the session dirs, so gc never deletes a lock someone may hold."""
    d = os.path.join(state_dir(), "session-locks")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, check_session_name(name))


def finish_session(meta, summary, a, total):
    """Record this turn in session.json; the caller holds the session lock."""
    sdir = session_dir(meta["session"])
    sess = read_json(os.path.join(sdir, "session.json"), {})
    why = unknown_format(sess)
    if why:  # a newer copilot-delegate took the session over during this turn
        summary["warnings"].append(f"session.json left alone, {why}")
        return {}
    extra = {}
    # A session without a conversation adopts this turn's when a result from either process names it (or no
    # conversation; a result naming another conversation proves nothing about this one), or when Copilot saved it and
    # the turn was not refused as invalid_request (a bad model or effort, which the next turn corrects). Once set,
    # uuid never changes, and every later turn resumes it.
    # An SDK-engine turn has no result line: its saved conversation decides (the engine fails a run whose session id
    # differs from the one it asked for).
    own = [r for r in a.get("earlier_results", []) + [a.get("result")] if r is not None
           and r.get("sessionId") in (None, meta["session_uuid"])]
    saved = summary["failure_reason"] != "invalid_request" and conversation_saved(meta)
    if not sess.get("uuid") and (own or saved):
        sess["uuid"] = meta["session_uuid"]
    # Only the session's conversation's usage (analyse leaves out other conversations'), also from usage checkpoints
    # without a result, so the next turn does not count it again. Never below the total this turn resumed from. An
    # SDK-engine turn measures its own usage, which adds to the total.
    if total is not None and meta.get("engine") == "sdk":
        total = round(total + (meta.get("premium_before") or 0), 6)
    if total is not None and sess.get("uuid") == meta["session_uuid"]:
        sess["premium_total"] = max(total, meta.get("premium_before") or 0)
    if meta.get("isolate_source") and summary["post_tree"]:
        first = sess.setdefault("first_pre_tree", summary["pre_tree"])
        path = os.path.join(sdir, "session.patch")
        patch = tree_patch(meta["snapshot_root"], first, summary["post_tree"]) if first else b""
        if patch:
            with open(path, "wb") as f:
                f.write(patch)
            extra["session_patch"] = path
            extra["session_apply_cmd"] = apply_cmd(meta["isolate_source"], path)
        elif os.path.exists(path):
            os.unlink(path)
    # The clone may hold the only copy of this turn's changes: gc keeps the session whole. Never cleared.
    if meta.get("isolate_source") and untracked(summary):
        sess["untracked_changes"] = True
    write_json_atomic(os.path.join(sdir, "session.json"), stamped(sess))
    return extra


def untracked(summary):
    """Whether a run's changes may be missing from its patches: they could not be determined, or there are changes
    without a diff."""
    return summary["files_changed"] is None or (bool(summary["files_changed"]) and summary["diff_file"] is None)


# --- isolate -------------------------------------------------------------------------------------------------------

def make_clone(cwd, work):
    """Clone the repository at cwd into `work`, reproducing its current working tree (tracked edits, staged files,
    untracked non-ignored files). Returns (toplevel, cwd relative to it). The caller's repo is only read."""
    top = git_toplevel(cwd)
    if not top:
        raise UsageError("--isolate needs the cwd to be inside a git repository")
    head = git(top, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False).stdout.strip()
    if not head:
        raise UsageError("--isolate needs a repository with at least one commit")
    current = snapshot(top)
    tmp = work + ".tmp"
    for d in (tmp, work):
        shutil.rmtree(d, ignore_errors=True)
    lfs = {"GIT_LFS_SKIP_SMUDGE": "1"}
    subprocess.run(["git", *GIT_SAFE, "clone", "--quiet", "--no-checkout", top, tmp], check=True,
                   env=git_env(lfs), capture_output=True)
    git(tmp, "remote", "remove", "origin")  # a push from the clone must not reach the caller's repository
    git(tmp, "checkout", "--quiet", "--detach", head, env=lfs)
    dirty = tree_patch(top, head, current, "--ignore-submodules")
    if dirty:
        patch_file = os.path.join(os.path.dirname(work), "caller-dirty.patch")
        with open(patch_file, "wb") as f:
            f.write(dirty)
        git(tmp, "apply", "--binary", "--index", "--whitespace=nowarn", patch_file)
    os.rename(tmp, work)
    return top, os.path.relpath(cwd, top)


# --- run bookkeeping -----------------------------------------------------------------------------------------------

def runs_dir():
    return os.path.join(state_dir(), "runs")


RUN_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")


def run_path(run_id):
    if not RUN_ID.fullmatch(run_id or ""):
        raise UsageError(f"not a run id: {run_id}")
    path = os.path.join(runs_dir(), run_id)
    if not os.path.isdir(path):
        raise UsageError(f"unknown run: {run_id}")
    return path


def concurrent_writers(top, own_run):
    """Other in-place, writing runs active on the same repository. A run with a summary has ended and is not read."""
    found = []
    for rid in os.listdir(runs_dir()):
        rdir = os.path.join(runs_dir(), rid)
        if os.path.exists(os.path.join(rdir, "summary.json")):
            continue
        meta = read_json(os.path.join(rdir, "run.json")) or {}
        if rid == own_run or "options" not in meta or meta.get("isolate_source") \
                or meta["options"]["tools"] == "read" or meta.get("snapshot_root") != top:
            continue
        if current_state(rdir)["state"] in ACTIVE:
            found.append(rid)
    return found


def current_state(run_dir, session_locked=False):
    """The summary once the run has ended (settle decides), else `running` once its supervisor has recorded itself
    (`waiting_input` / `waiting_approval` with the pending question and approvals while the run waits for the caller),
    `starting` before."""
    summary = settle(run_dir, session_locked)
    if summary:
        return summary
    meta = read_json(os.path.join(run_dir, "run.json")) or {}
    rid = os.path.basename(run_dir)
    if unknown_format(meta):
        return {"run_id": rid, "run_dir": run_dir, "state": "unknown",
                "error": f"run {rid} was {unknown_format(meta)}"}
    if "options" not in meta or not read_json(os.path.join(run_dir, "supervisor.json"), {}).get("pid"):
        return {"run_id": rid, "run_dir": run_dir, "state": "starting"}
    st = {"run_id": rid, "run_dir": run_dir, "state": "running", "model": meta["options"]["model"],
          "effort": meta["options"].get("effort"), "model_requested": meta["options"]["model"],
          "session_uuid": meta.get("session_uuid"), "resumed_from": meta.get("resumed_from"),
          "warnings": meta.get("warnings", [])}
    waiting = read_json(os.path.join(run_dir, "waiting.json"))
    if isinstance(waiting, dict) and waiting.get("state") in ("waiting_input", "waiting_approval"):
        st.update(state=waiting["state"], question=waiting.get("question"), approvals=waiting.get("approvals") or [],
                  pending_kinds=waiting.get("pending_kinds") or [])
    return st


def settle(run_dir, session_locked=False):
    """The only place that decides that a run without a summary has ended; returns its summary, or None while it may
    be live. It is live while its lock is held - by its launcher from its creation until its supervisor has recorded
    itself (start_run hands the lock over), or by whoever writes its summary - and a session turn also while the
    session lock is (its launcher or supervisor, or the next turn, which settles it first). Holding both, it re-reads
    the run's files: no summary and no live recorded supervisor means none exists or ever will, so it stops what the
    run may have left running and writes the summary. It never waits for a lock, so gc and resume can call it under
    the gc lock. `session_locked`: the caller holds the session lock."""
    path = os.path.join(run_dir, "summary.json")
    summary = read_json(path)
    if summary:
        return summary
    meta = read_json(os.path.join(run_dir, "run.json"))
    if meta is not None and unknown_format(meta):
        return None  # its own version settles it
    launch_failed = {"run_id": os.path.basename(run_dir), "run_dir": run_dir, "state": "failed",
                     "failure_reason": "launch_failed"}
    if meta is None and not os.path.exists(os.path.join(run_dir, "lock")):
        # `run` locks its directory right after creating it, then writes run.json; before (for good, if it died)
        # there is nothing to lock or stop. Creating the lock here would reset the directory's mtime, its only age.
        return None if time.time() - os.path.getmtime(run_dir) < 60 else launch_failed
    session = (meta or {}).get("session")
    locks = []
    try:
        for lock in ([session_lock_path(session)] if session and not session_locked else []) \
                + [os.path.join(run_dir, "lock")]:
            locks.append(flock(lock, blocking=False))
            if locks[-1] is None:
                return read_json(path)
        summary = read_json(path)
        meta = read_json(os.path.join(run_dir, "run.json"))
        sup = read_json(os.path.join(run_dir, "supervisor.json"), {})
        if summary or alive(sup.get("pid"), sup.get("start")) or (meta or {}).get("session") != session:
            return summary  # (a session: run.json was written since the first read, so its lock is not held)
        rid = os.path.basename(run_dir)
        if meta is None and time.time() - os.path.getmtime(run_dir) < 60:
            return None  # `run` has created its lock but not taken it yet (flock opens the file, then locks it)
        if "options" not in (meta or {}):  # it never started a supervisor: nothing to stop or record
            return launch_failed
        # Also when no Copilot pid was recorded: the supervisor may have died right after starting it.
        root = (sup.get("copilot_pid"), sup.get("copilot_start"))
        groups = {root[0]} if alive(*root) else set()
        owned = {tuple(x) for x in sup.get("owned", [])} | {root}
        stop_processes(lambda table: owned_processes(table, owned, groups) | marked_processes(table, rid))
        stopped = os.path.exists(os.path.join(run_dir, "stop-requested"))
        return finalize(run_dir, stopped=stopped, lost=not stopped)
    finally:
        for fd in locks:
            if fd is not None:
                os.close(fd)


# --- resume --------------------------------------------------------------------------------------------------------
# An unnamed run's conversation stays in the home (and, with --isolate, the clone) of the run that started it. Every
# resume of it - also of a resumed run, whose run.json points there too - continues it in place, so the conversation
# stays linear like the clone and the caller's tree. One lock keeps resumes and gc apart: a resume holds the gc lock
# from reading the run it continues until its own run is recorded and launched, gc for steps 1-3 of its pass
# (sessions, archived sessions, runs), not while it compresses streams or empties the trash. Whichever holds it sees
# every run of the conversation, and none can start meanwhile, only end.

def gc_lock_path():
    os.makedirs(state_dir(), exist_ok=True)
    return os.path.join(state_dir(), "gc.lock")


def state_in_use(root):
    return any(os.path.isdir(p) and os.listdir(p)
               for p in (os.path.join(root, d) for d in ("runs", "sessions", "pruned-sessions", "trash")))


def guard_state():
    """Refuse a state directory that another copilot-delegate already uses (it holds runs but no adoption marker),
    so development and tests never touch an installed copy's runs; adopt an absent or unused one."""
    root = state_dir()
    marker = os.path.join(root, ADOPTED)
    refused = StateError(f"the state directory {root} holds runs but no {ADOPTED}: another copilot-delegate uses it. "
                         "Point COPILOT_DELEGATE_STATE at a directory of its own")
    if os.path.exists(marker):
        return
    if state_in_use(root):
        raise refused
    held = flock(gc_lock_path())  # creates the directory
    try:
        if not os.path.exists(marker):
            if state_in_use(root):
                raise refused
            write_json_atomic(marker, {"format_version": FORMAT_VERSION, "adopted": time.time(), "how": "fresh"})
    finally:
        os.close(held)


def conversation_state(meta):
    """Copilot's own state for the run's conversation, under its COPILOT_HOME."""
    return os.path.join(meta["home"], "session-state", meta["session_uuid"])


def conversation_saved(meta):
    """Whether the run's conversation can be continued. The SDK runtime makes the state directory when it creates the
    session and writes events.jsonl there only once a message was sent; resuming it before fails ("Session not
    found", phase 5)."""
    path = conversation_state(meta)
    return os.path.exists(os.path.join(path, "events.jsonl") if meta.get("engine") == "sdk" else path)


def conversation_runs(uuid):
    """(run dir, run.json) of every run of an unnamed conversation: the run that started it and its resumes. A run.json
    names its conversation from its complete write on, and a session's turns never share an unnamed run's uuid."""
    runs = []
    for rid in sorted(os.listdir(runs_dir())):
        rdir = os.path.join(runs_dir(), rid)
        m = read_json(os.path.join(rdir, "run.json")) or {}
        if m.get("session_uuid") == uuid:
            runs.append((rdir, m))
    return runs


def resume_source(run_id):
    """run.json of the run to resume, checked under the gc lock, plus what prepare_run needs: the accounting and order
    after the conversation's latest run (the one recorded last). Every run of the conversation must have ended; a lost
    one is finalized here, stopping its Copilot. None may be pruned: gc dropped the conversation's state."""
    rdir = run_path(run_id)
    meta = read_json(os.path.join(rdir, "run.json")) or {}
    if unknown_format(meta):
        raise UsageError(f"run {run_id} was {unknown_format(meta)}")
    if meta.get("session"):
        raise UsageError(f"run {run_id} is a turn of session {meta['session']}: continue it with "
                         f"run --session {meta['session']}")
    runs = conversation_runs(meta["session_uuid"]) if meta.get("session_uuid") else []
    for _, m in runs:
        if unknown_format(m):
            raise UsageError(f"run {m.get('run_id')} of the conversation of run {run_id} was {unknown_format(m)}")
    pruned = [m["pruned"] for _, m in runs if m.get("pruned")]
    if pruned:
        raise UsageError(f"the conversation of run {run_id} was pruned by gc on "
                         f"{datetime.fromtimestamp(min(pruned)).date().isoformat()}; its answer, summary and diff are "
                         "kept")
    if current_state(rdir)["state"] in ACTIVE:
        raise UsageError(f"run {run_id} is still running: wait for it or stop it first")
    if "options" not in meta or not meta.get("session_uuid"):
        raise UsageError(f"run {run_id} has no conversation to resume (Copilot never started it)")
    if not os.path.isdir(meta["home"]):
        raise UsageError(f"the conversation of run {run_id} no longer exists (gc removed the run that started it)")
    if not os.path.isdir(meta["copilot_cwd"]):
        raise UsageError(f"the directory run {run_id} worked in is gone: {meta['copilot_cwd']}")
    if not conversation_saved(meta):
        raise UsageError(f"run {run_id} has no conversation to resume (Copilot saved none, or it was deleted)")
    for r, m in runs:
        if current_state(r)["state"] in ACTIVE:
            raise UsageError(f"run {m['run_id']} is still continuing the conversation of run {run_id}")
    latest_dir, latest = max(runs, key=lambda r: r[1].get("conversation_seq", 0))
    used = (read_json(os.path.join(latest_dir, "summary.json")) or {}).get("premium_requests") or 0
    warnings = [] if latest["run_id"] == run_id else [
        f"run {run_id}'s conversation was continued since by run {latest['run_id']}: this run continues after that "
        "one"]
    return dict(meta, premium_before=(latest.get("premium_before") or 0) + used, warnings=warnings,
                conversation_seq=latest.get("conversation_seq", 0) + 1)


# --- commands ------------------------------------------------------------------------------------------------------

def read_brief(args):
    if args.prompt_file == "-":
        brief = sys.stdin.read()
    elif args.prompt_file:
        with open(args.prompt_file) as f:
            brief = f.read()
    else:
        raise UsageError("--prompt-file F or --prompt-file - is required")
    if not brief.strip():
        raise UsageError("the brief is empty")
    return brief


def cmd_run(args):
    engine = engine_kind(args)
    resolved = {}
    opts = resolve_options(args, engine, resolved)
    # Before any lock: stdin may be slow.
    brief = None if args.prompt_file is None and opts["session"] else read_brief(args)
    if opts["session"]:
        check_session_name(opts["session"])
    if engine == "sdk":
        sdk = sdk_engine_for_run()
        if isinstance(sdk, int):
            return sdk
        if opts["tools"] == "read" and not resolved:  # an inherited level and its paths are resolved under the lock
            sdk["read_paths"] = effective_read_paths()
        return start_run(opts, brief, args.wait, sdk=sdk, inherit=bool(resolved))
    return start_run(opts, brief, args.wait, inherit=bool(resolved))


def effective_read_paths(home=None):
    """(realpaths, warnings) of `sandbox_read_paths`; a hard error is a UsageError (`read` exits 3)."""
    cfg = read_config()
    try:
        return sandbox_config.read_paths(cfg.get("sandbox_read_paths"), home or os.environ["HOME"])
    except sandbox_config.ConfigError as e:
        raise UsageError(f"user config: {e}") from None


def cmd_resume(args):
    """A new run that continues an unnamed run's conversation with that run's options; only the timeout, the wait,
    the brief and the follow-up may differ."""
    if args.timeout is not None and args.timeout <= 0:
        raise UsageError("--timeout must be positive")
    engine = engine_kind(args)
    brief = None if args.prompt_file is None else read_brief(args)  # before the lock: stdin may be slow
    held = flock(gc_lock_path())
    try:
        resume = resume_source(args.run)
        opts = dict(resume["options"])
        try:
            saved = opts.get("env", [])
            check_env_names(saved if isinstance(saved, list) else [None])
        except UsageError as e:
            # Recorded by an older version, whose rules were looser.
            raise UsageError(f"run {args.run} cannot be resumed with its saved options ({e}); start a new run") \
                from None
        opts, notes = resumed_level(args.run, opts, getattr(args, "tools", None))
        resume = dict(resume, warnings=resume["warnings"] + notes)
        check_resumed_options(args.run, opts, engine)
        if engine == "sdk" and opts["tools"] == "all" and resume.get("engine", "cli") == "cli":
            resume["warnings"].append(ALL_WIDER.format(run=args.run))
        if args.timeout is not None:
            opts["timeout"] = args.timeout
        if args.followup is False:
            opts["followup"] = False
        # Only once the record is known to be resumable here: this may start the engine's setup.
        sdk = sdk_engine_for_run() if engine == "sdk" else None
        if isinstance(sdk, int):
            return sdk
        if sdk is not None and opts["tools"] == "read":
            sdk["read_paths"] = effective_read_paths()
        return start_run(opts, brief, args.wait, resume, held, sdk)
    finally:
        os.close(held)


# `resume --tools`: never wider than the record's level (plan §1 Migration, R3-09); a legacy `edit` counts as `auto`.
NARROWER = {"all": ("all", "auto", "read"), "auto": ("auto", "read"), "edit": ("auto", "read"), "read": ("read",)}


def resumed_level(run_id, opts, wanted):
    """(options, warnings) of a resume at `wanted` (None: the record's level). A legacy `tools: edit` record (every
    pre-1.0.0 edit run, old read-shell runs included) resumes at `auto`, its `allow_shell` as stage-0 approvals, with
    a warning (X11); the CLI engine then refuses it."""
    opts = dict(CALLER_DEFAULTS, **opts)
    level = opts["tools"]
    if wanted == "edit":
        raise UsageError(EDIT_REMOVED)
    allowed = NARROWER.get(level, (level,))
    if wanted is not None and wanted not in allowed:
        raise UsageError(f"run {run_id} ran at --tools {level}: resume --tools may only narrow it (to "
                         f"{' or '.join(allowed)})")
    notes = []
    if level == "edit" and wanted is None:
        opts["tools"] = "auto"
        notes.append(f"run {run_id} ran at the removed --tools edit: it resumes at --tools auto, which can write "
                     "files; resume it with --tools read to keep it read-only")
    elif wanted is not None:
        opts["tools"] = wanted
    return opts, notes


def check_resumed_options(run_id, opts, engine):
    """A resume runs on the current engine whatever engine recorded the run (plan §1 Migration): its options must be
    valid there."""
    if engine == "sdk":
        try:
            check_sdk_options(opts)
        except UsageError as e:
            raise UsageError(f"run {run_id} cannot be resumed on the SDK engine: {e}") from None
    else:
        try:
            check_cli_options(opts)
        except UsageError as e:
            raise UsageError(f"run {run_id} cannot be resumed on the CLI engine ({e}); resume it on the SDK engine "
                             f"({TO_SDK})") from None


def sdk_engine_for_run():
    """The SDK engine's {eng, info, account}, or the exit code after printing that setup is needed."""
    eng = engine_setup.current()
    try:
        info = engine_setup.require_engine(eng)
    except engine_setup.SetupNeeded as e:
        emit(e.args[0])
        return EXIT_INTERNAL
    return {"eng": eng, "info": info, "account": require_account()}


def start_run(opts, brief, wait, resume=None, held=None, sdk=None, inherit=False):
    """`resume`: from resume_source; `held`: the gc lock it was checked under, released once this run is recorded
    and launched, or its setup failed and its directory is gone. `sdk`: the SDK engine's {eng, info, account,
    read_paths}; None runs the CLI engine. `inherit`: the session turn keeps its last turn's level."""
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    run_dir = os.path.join(runs_dir(), run_id)
    os.makedirs(os.path.join(run_dir, "tmp"), mode=0o700)
    os.chmod(run_dir, 0o700)
    # The run lock, held from here on and handed over to the supervisor, which keeps it until it has recorded
    # itself, also if this launcher dies first: the run is live meanwhile (see settle).
    lease = flock(os.path.join(run_dir, "lock"))
    created = time.time()
    lock_fd = in_use = None
    launched, undo = False, {}
    try:
        write_json_atomic(os.path.join(run_dir, "run.json"), {"run_id": run_id, "created": created,
                                                              "format_version": FORMAT_VERSION,
                                                              "engine": "sdk" if sdk else "cli"})
        if opts["session"]:
            lock_fd = flock(session_lock_path(opts["session"]), blocking=False)
            if lock_fd is None:
                raise UsageError(f"session {opts['session']} is busy (a turn is running)")
        meta = prepare_run(opts, brief, run_id, run_dir, created, resume, sdk, inherit, undo)
        log = open(os.path.join(run_dir, "supervisor.log"), "w")
        fds = (lease,) if lock_fd is None else (lease, lock_fd)
        python, env = [sys.executable], None
        if sdk:
            # The supervisor imports the SDK: the engine's Python, isolated, holding the engine in use (an inherited
            # shared lock, so gc keeps the engine) and with no token in its environment.
            in_use = engine_setup.acquire_in_use(sdk["eng"]["dir"])
            python, fds = [sdk["info"]["venv_python"], "-I"], (*fds, in_use)
            env = supervisor_env(os.path.join(run_dir, "tmp"))
        sup = subprocess.Popen([*python, os.path.abspath(__file__), "_supervise", run_dir, str(lease),
                                *([] if lock_fd is None else [str(lock_fd)])],
                               stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                               pass_fds=fds, env=env)
        launched = True
        log.close()
        if sup.wait(timeout=LAUNCH_TIMEOUT):  # the launcher forks the real supervisor and exits 0 at once
            raise RuntimeError(f"the supervisor failed to start; see {run_dir}/supervisor.log")
        wait_ready(run_dir)
    except BaseException as e:
        if launched:  # a supervisor not yet ready puts back the turn it published (end_turn) and honours the stop
            open(os.path.join(run_dir, "abandoned"), "w").close()
            open(os.path.join(run_dir, "stop-requested"), "w").close()
            # a supervisor sees the markers before its handoff (and ends) or has made ready: wait to tell which
            ready, deadline = os.path.join(run_dir, "ready"), time.time() + 2
            while isinstance(e, Exception) and os.path.exists(os.path.join(run_dir, "supervisor.json")) and \
                    time.time() < deadline and not (
                    os.path.exists(ready) or os.path.exists(os.path.join(run_dir, "summary.json"))):
                time.sleep(0.05)
            if isinstance(e, Exception) and os.path.exists(ready):
                raise RuntimeError(f"run {run_id} had already started, so it is stopped and its level stands: "
                                   f"{e}") from e
        else:
            shutil.rmtree(run_dir, ignore_errors=True)
            if "session" in undo:  # still under the session lock
                path = os.path.join(session_dir(opts["session"]), "session.json")
                if undo["session"] is None:
                    os.unlink(path)
                else:
                    write_json_atomic(path, undo["session"])
        raise
    finally:
        for fd in (lock_fd, lease, in_use):
            if fd is not None:
                os.close(fd)
        if held is not None:
            fcntl.flock(held, fcntl.LOCK_UN)

    if wait is not None:
        return wait_for([run_dir], wait)
    emit({"run_id": run_id, "run_dir": run_dir, "session": opts["session"], "session_uuid": meta["session_uuid"],
          "resumed_from": meta["resumed_from"], "state": "running", "warnings": meta["warnings"]})
    return EXIT_OK


def wait_ready(run_dir):
    deadline = time.time() + LAUNCH_TIMEOUT
    while not os.path.exists(os.path.join(run_dir, "ready")):
        if os.path.exists(os.path.join(run_dir, "summary.json")) and not os.path.exists(os.path.join(run_dir, "ready")):
            sup, end = read_json(os.path.join(run_dir, "supervisor.json")) or {}, time.time() + 2
            while alive(sup.get("pid"), sup.get("start")) and time.time() < end:  # it restores and unlocks first
                time.sleep(0.05)
            raise RuntimeError(f"run {os.path.basename(run_dir)} stopped or failed before it started; see "
                               f"{run_dir}/supervisor.log")
        if time.time() > deadline:
            raise RuntimeError(f"supervisor did not start in time, so the run is stopped; see {run_dir}/supervisor.log")
        time.sleep(0.05)


def supervisor_env(tmpdir):
    """The SDK engine supervisor's environment: none of the caller's tokens or Python settings; the runtime's own
    environment is in runtime-env.json."""
    env = {"HOME": os.environ["HOME"], "PATH": os.environ.get("PATH", ""), "TMPDIR": tmpdir,
           "LANG": os.environ.get("LANG", "en_US.UTF-8")}
    env.update({k: v for k, v in os.environ.items() if k.startswith("COPILOT_DELEGATE_")})
    return env


def prepare_run(opts, brief, run_id, run_dir, created, resume=None, sdk=None, inherit=False, undo=None):
    """Everything before the supervisor starts: session state, clone, home, argv. Writes and returns run.json.
    `brief`: None without --prompt-file: the run continues its conversation with RESUME_PROMPT (a session turn is
    refused when the session has none). `resume`: the conversation a `resume` continues (resume_source)."""
    warnings, sess = [], None
    # Every run names its conversation, so a follow-up can resume it.
    sid, resumed, premium_before = str(uuid.uuid4()), False, 0
    home = os.path.join(run_dir, "home")
    copilot_cwd, snapshot_root, isolate_source = opts["cwd"], git_toplevel(opts["cwd"]), None
    if resume:
        sid, resumed, premium_before, home = resume["session_uuid"], True, resume["premium_before"], resume["home"]
        warnings += resume["warnings"]
    if sdk is None:
        warnings.append(CLI_FALLBACK)

    if opts["session"]:
        sdir = session_dir(opts["session"])
        sess_path = os.path.join(sdir, "session.json")
        no_conversation = f"session {opts['session']} has no conversation to continue: --prompt-file is required"
        # Checked before the session dir exists, so a mistyped name leaves none.
        if brief is None and not os.path.exists(sess_path):
            raise UsageError(no_conversation)
        os.makedirs(sdir, exist_ok=True)
        sess = read_json(sess_path, {})
        if unknown_format(sess):
            raise UsageError(f"session {opts['session']} was {unknown_format(sess)}")
        pinned = {k: opts[k] for k in ("cwd", "isolate", "sandbox")}
        if sess.get("pinned") and sess["pinned"] != pinned:
            raise UsageError(f"session {opts['session']} is pinned to {sess['pinned']}")
        prev = sess.get("current_run") and os.path.join(runs_dir(), sess["current_run"])
        if prev and os.path.isdir(prev):
            foreign = unknown_format(read_json(os.path.join(prev, "run.json")) or {})
            if foreign:
                raise UsageError(f"session {opts['session']}'s last turn {sess['current_run']} was {foreign}")
            # A turn whose supervisor died is finalized here; one that settle finds live (another process is
            # settling it) keeps the session busy.
            if settle(prev, session_locked=True) is None:
                raise UsageError(f"session {opts['session']} is busy (a turn is running)")
            sess = read_json(sess_path, {})
        if inherit:
            # under the session lock: from the turn this one continues, not one that ended meanwhile
            opts["tools"] = default_level(opts["session"], "sdk" if sdk else "cli", sess)
            (check_sdk_options if sdk else check_cli_options)(opts)
            if sdk and opts["tools"] == "read":
                sdk["read_paths"] = effective_read_paths()
        home = os.path.join(sdir, "home")
        # Only now, with the previous turn settled, is uuid final.
        if sess.get("uuid"):
            sid, resumed, premium_before = sess["uuid"], True, sess.get("premium_total")
        elif brief is None:
            raise UsageError(no_conversation)
        elif sess.get("attempted"):
            warnings.append("this session has no conversation to continue yet: this turn starts a new conversation")
    brief = RESUME_PROMPT if brief is None else brief
    with open(os.path.join(run_dir, "brief.md"), "w") as f:
        f.write(brief)
    session_args = ["--resume", sid] if resumed else ["--session-id", sid]

    if opts["isolate"]:
        work = os.path.join(session_dir(opts["session"]) if sess is not None else run_dir, "work")
        if resume:  # continue in the earlier run's clone
            work, isolate_source = resume["snapshot_root"], resume["isolate_source"]
            rel = os.path.relpath(resume["copilot_cwd"], work)
        elif sess is not None and sess.get("isolate_source"):
            isolate_source, rel = sess["isolate_source"], sess["isolate_rel"]
        else:
            isolate_source, rel = make_clone(opts["cwd"], work)
        copilot_cwd, snapshot_root = os.path.normpath(os.path.join(work, rel)), work
        os.makedirs(copilot_cwd, exist_ok=True)  # git does not clone an empty cwd directory
        if sess is not None:
            sess.update(isolate_source=isolate_source, isolate_rel=rel)
        if has_submodules(isolate_source):
            warnings.append("submodules are not populated in the clone")
    elif snapshot_root and has_submodules(snapshot_root):
        warnings.append("changes inside submodules are not tracked; run with --cwd inside the submodule to track them")

    if sess is not None:
        if undo is not None:  # a launch that fails before the supervisor starts puts the record back
            undo["session"] = read_json(sess_path)
        # the turn and its level become the session's only once the supervisor takes over (publish_turn)
        sess.update(pinned={k: opts[k] for k in ("cwd", "isolate", "sandbox")}, attempted=True)
        write_json_atomic(sess_path, stamped(sess))

    # A denied path in the caller's checkout is denied in the clone too; run.json keeps the options as given.
    sandbox_opts = dict(opts, deny_paths=clone_deny_paths(opts["deny_paths"], isolate_source, snapshot_root)) \
        if isolate_source else opts
    if sdk:
        conversation = {"resumed": resumed, "resumed_from": resume["run_id"] if resume else None,
                        "conversation_seq": resume["conversation_seq"] if resume else 0,
                        "premium_before": premium_before}
        return prepare_sdk_run(opts, brief, run_id, run_dir, created, sdk, home, sid, copilot_cwd, snapshot_root,
                               isolate_source, warnings, conversation, sandbox_opts["deny_paths"])
    version = copilot_version()
    names = builtin_agent_names(version)
    if not names:
        warnings.append("built-in agent definitions not found: subagents may use their default models")
    agent_names = sorted(set(names + ["general-purpose"] + repo_agent_names(copilot_cwd)))
    prepare_home(home, build_settings(sandbox_opts, agent_names))
    prompt, inputs = compose_prompt(opts, brief, run_dir)
    if inputs:
        opts = dict(opts, add_dirs=opts["add_dirs"] + [inputs])
    argv = build_argv(opts, prompt, session_args)
    followup_argv = build_argv(opts, FOLLOWUP_PROMPT, ["--resume", sid]) if opts["followup"] else None

    writers = [] if (isolate_source or opts["tools"] == "read" or not snapshot_root) \
        else concurrent_writers(snapshot_root, run_id)
    if writers:
        warnings.append(f"other in-place runs are writing to the same repository: {writers}")
    meta = {"run_id": run_id, "created": created, "format_version": FORMAT_VERSION, "engine": "cli",
            "options": opts, "argv": argv,
            "followup_argv": followup_argv,
            "env_names": sorted(build_env(opts, home, "").keys()), "home": home, "copilot_cwd": copilot_cwd,
            "snapshot_root": snapshot_root, "isolate_source": isolate_source, "copilot_version": version,
            "concurrent_writers": writers, "warnings": warnings, "session": opts["session"], "session_uuid": sid,
            "resumed": resumed, "resumed_from": resume["run_id"] if resume else None,
            "conversation_seq": resume["conversation_seq"] if resume else 0, "premium_before": premium_before}
    write_json_atomic(os.path.join(run_dir, "run.json"), meta)
    return meta


RUNTIME_ENV = "runtime-env.json"


def clone_deny_paths(deny_paths, source, work):
    """--deny-path entries plus, for each inside the caller's checkout `source`, its counterpart in the clone `work`."""
    out = list(deny_paths)
    for d in deny_paths:
        real = os.path.realpath(d)
        if real == source or real.startswith(source.rstrip("/") + "/"):
            mapped = os.path.normpath(os.path.join(work, os.path.relpath(real, source)))
            if mapped not in out:
                out.append(mapped)
    return out


def prepare_sdk_run(opts, brief, run_id, run_dir, created, sdk, home, sid, cwd, snapshot_root, isolate_source,
                    warnings, conversation, deny_paths):
    """prepare_run for the SDK engine: the run's home, git config and sandbox, run.json, and the runtime's
    environment in runtime-env.json (0600; the supervisor removes it once the runtime has started)."""
    level = opts["tools"]
    runtime = os.environ.get("COPILOT_DELEGATE_RUNTIME") or sdk["info"]["runtime"]
    names = runtime_agent_names(runtime)
    if not names:
        warnings.append("built-in agent definitions not found: subagents may use their default models")
    agent_names = sorted(set(names + ["general-purpose"] + repo_agent_names(cwd)))
    # The sandbox is configured on the session, never in settings.json.
    prepare_home(home, build_settings(dict(opts, sandbox=False), agent_names))
    prompt, inputs = compose_prompt(opts, brief, run_dir, "sdk")
    for d in opts.get("instructions_dirs") or []:
        if not glob.glob(os.path.join(glob.escape(d), ".github", "instructions", "**", "*.instructions.md"),
                         recursive=True):
            warnings.append(f"--instructions-dir {d} has no .github/instructions/*.instructions.md file, the only "
                            "format the runtime reads there: it adds no instructions")
    add_dirs = opts["add_dirs"] + ([inputs] if inputs else [])
    tmpdir = os.path.join(run_dir, "tmp")
    state_path = os.path.join(home, "session-state", sid)
    roots = [cwd, *add_dirs]
    sandbox = read_paths = grants = gitconfig = None
    if level == "read":
        read_paths, path_warnings = sdk["read_paths"]
        warnings += path_warnings
        grants, grant_warnings = sandbox_config.git_grants([cwd, *opts["add_dirs"]], roots, os.environ["HOME"])
        warnings += grant_warnings
        gitconfig = os.path.join(home, "gitconfig")
        with open(gitconfig, "w") as f:
            f.write(sandbox_config.run_gitconfig(sandbox_config.user_git_values(os.environ["HOME"])))
        sandbox = sandbox_config.read_config(
            cwd=cwd, add_dirs=add_dirs,
            readonly=[state_path, gitconfig, os.path.join(engine_setup.PLUGIN, "bin"), *read_paths, *grants],
            readwrite=[tmpdir], denied=deny_paths)
    elif opts["sandbox"]:
        sandbox = sandbox_config.opt_in_config(deny_paths)
    env = build_runtime_env(opts["env"], home, tmpdir, run_id, roots, git=gitconfig)
    env_file = os.path.join(run_dir, RUNTIME_ENV)
    fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(env, f)
    pin = engine_setup.load_pin()
    writers = [] if (isolate_source or level == "read" or not snapshot_root) \
        else concurrent_writers(snapshot_root, run_id)
    if writers:
        warnings.append(f"other in-place runs are writing to the same repository: {writers}")
    meta = {"run_id": run_id, "created": created, "format_version": FORMAT_VERSION, "engine": "sdk",
            "engine_dir": sdk["eng"]["dir"], "options": opts, "prompt": prompt, "add_dirs": add_dirs,
            "env_names": sorted(env), "home": home, "copilot_cwd": cwd, "snapshot_root": snapshot_root,
            "isolate_source": isolate_source, "sdk_version": pin["sdk"], "cli_version": pin["cli"],
            "account": sdk["account"], "runtime": runtime,
            "pin": {k: pin[k] for k in ("sdk", "cli", "protocol")},
            "policy_roots": [*add_dirs, os.path.join(run_dir, "tmp"), state_path, *([snapshot_root] if isolate_source
                                                                                    else [])],
            "sandbox": sandbox, "sandbox_read_paths": read_paths, "sandbox_git_grants": grants,
            "concurrent_writers": writers, "warnings": warnings, "session": opts["session"], "session_uuid": sid,
            **conversation}
    write_json_atomic(os.path.join(run_dir, "run.json"), meta)
    return meta


def wait_for(run_dirs, seconds):
    """Waits until one of the runs has ended or waits for the caller, and prints its state (the first run's on
    timeout); with several runs, also `runs`: every run's id and state. A run waiting for the caller comes before
    one that has ended, so repeating a wait on the same ids reaches every waiting run."""
    deadline = time.time() + float(seconds)
    while True:
        states = [current_state(d) for d in run_dirs]
        ready = next((st for st in states if st["state"] in ACTIVE and st["state"] not in WAITABLE), None) or \
            next((st for st in states if st["state"] not in WAITABLE), None)
        timed_out = ready is None and time.time() >= deadline
        if ready is not None or timed_out:
            st = ready or states[0]
            if len(run_dirs) > 1:
                st = dict(st, runs=[{"run_id": x["run_id"], "state": x["state"]} for x in states])
            emit(st)
            return EXIT_RUNNING if timed_out else exit_for(st)
        time.sleep(min(1, max(0, deadline - time.time())))


def exit_for(summary):
    if summary["state"] in ACTIVE:
        return EXIT_RUNNING
    if summary["state"] == "unknown":
        return EXIT_USAGE
    if summary["state"] == "done":
        return EXIT_OK
    if summary.get("failure_reason") == "invalid_request":
        return EXIT_USAGE
    return EXIT_RUN_FAILED


def cmd_wait(args):
    """`wait RUN_ID… [SECONDS]`: the last word that is a number and not a run id, in either list, is the timeout."""
    words, seconds = list(getattr(args, "ordered", None) or list(args.runs) + list(args.any or [])), 100.0
    for k in range(len(words) - 1, -1, -1):
        if RUN_ID.fullmatch(words[k]):
            continue
        try:
            seconds = float(words[k])
        except ValueError:
            continue
        del words[k]
        break
    if not 0 <= seconds < float("inf"):  # also NaN
        raise UsageError("wait takes a finite number of seconds, 0 or more")
    if not words:
        raise UsageError("wait needs a run id")
    dirs = []
    for w in words:
        d = run_path(w)
        if d not in dirs:
            dirs.append(d)
    return wait_for(dirs, seconds)


def cmd_result(args):
    st = current_state(run_path(args.run))
    emit(st)
    return exit_for(st)


def cmd_show(args):
    """`show RUN_ID answer|diff`: the artifact's text on stdout, so a caller needs no read access to the state dir."""
    if args.max_bytes is not None and args.max_bytes < 0:
        raise UsageError("--max-bytes takes 0 or more")
    st = current_state(run_path(args.run))
    what = "answer" if args.what == "answer" else "patch"
    path = st.get("answer_file" if args.what == "answer" else "diff_file")
    if not path or not (os.path.exists(path) or os.path.exists(path + ".xz")):
        raise UsageError(f"run {args.run} has no {what}" + (" yet" if st["state"] in ACTIVE else ""))
    with open_stream(path) as f:
        text = f.read()
    data = text.encode("utf-8", "replace")
    if args.max_bytes is not None and len(data) > args.max_bytes:
        text = data[:args.max_bytes].decode("utf-8", "ignore")  # never ends mid-character
        if text and not text.endswith("\n"):
            text += "\n"
        text += f"[truncated: showing {args.max_bytes} of {len(data)} bytes]\n"
    sys.stdout.write(text)
    sys.stdout.flush()
    return EXIT_OK


def cmd_status(args):
    if args.run:
        rdir = run_path(args.run)
        st = current_state(rdir)
        meta = read_json(os.path.join(rdir, "run.json")) or {}
        if meta.get("pruned"):
            st = dict(st, pruned=True)
        if st["state"] in ACTIVE and meta.get("engine") == "sdk":
            st = dict(st, progress=read_json(os.path.join(rdir, "progress.json")))
        emit(st)
        return EXIT_OK
    out = []
    for rid in sorted(os.listdir(runs_dir()), reverse=True)[:50] if os.path.isdir(runs_dir()) else []:
        rdir = os.path.join(runs_dir(), rid)
        meta = read_json(os.path.join(rdir, "run.json")) or {} if os.path.isdir(rdir) else {}
        st = "options" in meta and scan_state(rdir)
        if not st:
            continue
        out.append({"run_id": rid, "state": st["state"], "model": meta["options"].get("model"),
                    "session": meta.get("session"), "cwd": meta.get("copilot_cwd"),
                    "started": datetime.fromtimestamp(meta["created"]).isoformat(timespec="seconds"),
                    **({"pruned": True} if meta.get("pruned") else {})})
    emit({"runs": out})
    return EXIT_OK


def scan_state(rdir):
    """current_state for a listing, or None when gc removed the run meanwhile."""
    try:
        return current_state(rdir)
    except FileNotFoundError:
        if os.path.isdir(rdir):
            raise
        return None


def cmd_pending(args):
    """Every open question and approval of the active runs, oldest run first."""
    out = []
    for rid in sorted(os.listdir(runs_dir())) if os.path.isdir(runs_dir()) else []:
        rdir = os.path.join(runs_dir(), rid)
        if not os.path.isdir(rdir) or os.path.exists(os.path.join(rdir, "summary.json")):
            continue
        st = scan_state(rdir)
        if not st or st["state"] not in ("waiting_input", "waiting_approval"):
            continue
        base = {"run_id": rid, "model": st.get("model")}
        q = st.get("question")
        if q:
            out.append(dict(base, kind="question", id=q.get("id"), text=q.get("text"), choices=q.get("choices"),
                            rule_reason=None, deadline=q.get("deadline")))
        for a in st.get("approvals") or []:
            out.append(dict(base, kind="approval", id=a.get("id"), tool=a.get("tool"), command=a.get("command"),
                            target=a.get("target"), rule_reason=a.get("rule_reason"), deadline=a.get("deadline")))
    emit({"pending": out})
    return EXIT_OK


TAIL_POLL = 0.2


def cmd_tail(args):
    """The run's recorded events from number --since on, digested; with --wait, wait up to S seconds for one while
    the run is active."""
    if args.since < 0 or not (0 <= args.wait < float("inf")):  # also NaN
        raise UsageError("--since and --wait take finite numbers of 0 or more")
    rdir = run_path(args.run)
    meta = read_json(os.path.join(rdir, "run.json")) or {}
    if unknown_format(meta):
        raise UsageError(f"run {args.run} was {unknown_format(meta)}")
    if meta and meta.get("engine", "cli") != "sdk":
        raise UsageError(f"run {args.run} ran on the CLI engine: tail reads SDK-engine runs")
    deadline = time.time() + args.wait
    while True:
        st = current_state(rdir)
        digest = sdk_events.tail(sdk_events.read_events(os.path.join(rdir, "events.jsonl")), args.since)
        if digest["events"] or st["state"] not in ACTIVE or time.time() >= deadline:
            break
        time.sleep(min(TAIL_POLL, max(0, deadline - time.time())))
    emit({"run_id": args.run, "state": st["state"], "next": digest["next"],
          "progress": read_json(os.path.join(rdir, "progress.json")), "events": digest["events"]})
    return EXIT_OK


def cmd_stop(args):
    run_dir = run_path(args.run)
    summary_path = os.path.join(run_dir, "summary.json")
    foreign = unknown_format(read_json(os.path.join(run_dir, "run.json")) or {})
    if foreign and not os.path.exists(summary_path):
        raise UsageError(f"run {args.run} was {foreign}")
    if not os.path.exists(summary_path):
        open(os.path.join(run_dir, "stop-requested"), "w").close()
        sup = read_json(os.path.join(run_dir, "supervisor.json"), {})
        if alive(sup.get("pid"), sup.get("start")):
            os.kill(sup["pid"], signal.SIGTERM)
        deadline = time.time() + 30
        while time.time() < deadline and not os.path.exists(summary_path):
            if current_state(run_dir)["state"] not in ACTIVE:
                break
            time.sleep(0.2)
    st = current_state(run_dir)
    emit({"run_id": args.run, "state": st["state"]})
    return EXIT_RUNNING if st["state"] in ACTIVE else EXIT_OK


# --- control: send, interrupt (plan §1 Control channel) ------------------------------------------------------------

def read_message(path):
    """The message of --prompt-file; a given but empty or unreadable path is a usage error, never "no message"."""
    if path == "-":
        text = sys.stdin.read()
    else:
        try:
            with open(path) as f:
                text = f.read()
        except (OSError, ValueError) as e:
            raise UsageError(f"--prompt-file {path!r}: {e.strerror if isinstance(e, OSError) else e}") from None
    if not text.strip():
        raise UsageError("the message is empty")
    return text


def control_command(args, payload):
    """Deliver one request to the run's supervisor; (reply, state). The receipt comes first, so a retry after the run
    ended still gets its stored reply (R3-15). Exit 3 for a run that is not active; EXIT_INTERNAL after no reply."""
    rid = getattr(args, "request_id", None)
    rid = rid if rid is not None else uuid.uuid4().hex
    if not control.REQUEST_ID.fullmatch(rid):
        raise UsageError("--request-id takes 1 to 64 of A-Z a-z 0-9 . _ -")
    rdir = run_path(args.run)
    meta = read_json(os.path.join(rdir, "run.json")) or {}
    if unknown_format(meta):
        raise UsageError(f"run {args.run} was {unknown_format(meta)}")
    if meta and meta.get("engine", "cli") != "sdk":
        raise UsageError(f"run {args.run} ran on the CLI engine: {args.command} needs an SDK-engine run")
    request = dict(payload, request_id=rid, at=control.stamp())
    digest = control.request_hash(request)
    summary = os.path.join(rdir, "summary.json")
    try:
        got = control.outcome(rdir, rid, digest)
        if got is None:
            if current_state(rdir)["state"] in ACTIVE:
                control.submit(rdir, request)
                got = control.await_reply(rdir, rid, digest, control_timeout(), lambda: os.path.exists(summary))
            else:
                got = control.outcome(rdir, rid, digest) or ("ended", None)
    except control.Mismatch:
        raise UsageError(f"request id {rid} was used for another request") from None
    state = current_state(rdir)["state"]
    if got is None and state in ACTIVE:
        raise NoReply(rid, state)
    if got is None or got[0] != "reply":
        raise NotActive(f"run {args.run} is not active (state {state})", rdir, state)
    return rid, got[1], state


class NotActive(UsageError):
    def __init__(self, message, rdir, state):
        super().__init__(message)
        self.rdir, self.state = rdir, state


def recorded_resolution(rdir, payload):
    """An ended run's resolution of the question or approval `payload` names, from its events: a late decision is
    "already resolved" (AC-C12), as it would have been while the run was active. None when the id is not found."""
    if not payload.get("id"):
        return None
    kind, noun = ((sdk_events.QUESTION, "question") if payload["type"] == "answer" else
                  (sdk_events.APPROVAL, "approval"))
    found = None
    for e in sdk_events.read_events(os.path.join(rdir, "events.jsonl")):
        d = e.get("data") or {}
        if e.get("type") == kind and d.get("id") == payload["id"] and \
                (d.get("resolution") or d.get("answered_by")):
            found = d.get("answered_by") if kind == sdk_events.QUESTION else d.get("resolution")
    return None if found is None else {"error": f"{noun} already resolved", "resolution": found,
                                       "id": payload["id"]}


class NoReply(Exception):
    def __init__(self, rid, state):
        super().__init__(rid)
        self.rid, self.state = rid, state


def control_exit(out, reply):
    if reply.get("accepted", True):
        emit(out)
        return EXIT_OK
    reason = reply.get("reason")
    error = f"not accepted: {reason}" + (f" ({reply['error']})" if reply.get("error") else "")
    emit(dict(out, reason=reason, error=error, kind="usage" if reason != "error" else "internal"))
    return EXIT_INTERNAL if reason == "error" else EXIT_USAGE


def control_no_reply(args, e):
    emit({"run_id": args.run, "request_id": e.rid, "state": e.state, "kind": "internal",
          "error": f"the run's supervisor did not reply within {control_timeout():g} s; retry with "
                   f"--request-id {e.rid}"})
    return EXIT_INTERNAL


def cmd_send(args):
    if args.prompt_file is None:
        raise UsageError("--prompt-file F or --prompt-file - is required")
    payload = {"type": "send", "mode": args.mode, "prompt": read_message(args.prompt_file)}
    try:
        rid, reply, state = control_command(args, payload)
    except NoReply as e:
        return control_no_reply(args, e)
    out = {"run_id": args.run, "request_id": rid, "accepted": bool(reply.get("accepted", True)),
           "mode": reply.get("mode", args.mode), "message_id": reply.get("message_id"),
           "queued": reply.get("queued"), "state": state}
    return control_exit(out, reply)


def cmd_interrupt(args):
    payload = {"type": "interrupt", "mode": None,
               "prompt": read_message(args.prompt_file) if args.prompt_file is not None else None}
    try:
        _, reply, state = control_command(args, payload)
    except NoReply as e:
        return control_no_reply(args, e)
    out = {"run_id": args.run, "interrupted": bool(reply.get("interrupted")),
           "continues": bool(reply.get("continues")), "state": state}
    return control_exit(out, reply)


# --- the caller's decisions: answer, approve, deny (plan §1 Caller decisions) ---------------------------------------

def decision_command(args, payload, out):
    """Deliver one answer/approve/deny to the run's supervisor; the reply's fields fill `out`. Exit 3 when the run is
    not active or the supervisor refused it (no such question or approval, a wrong id or choice, already resolved)."""
    try:
        _, reply, state = control_command(args, payload)
    except NotActive as e:
        late = recorded_resolution(e.rdir, payload)
        if late is None:
            raise
        emit({"run_id": args.run, **late, "state": e.state, "kind": "usage"})
        return EXIT_USAGE
    except NoReply as e:
        # No --request-id here: a decision applied late makes a blind retry exit 3 "already resolved".
        emit({"run_id": args.run, "state": e.state, "kind": "internal",
              "error": f"the run's supervisor did not reply within {control_timeout():g} s; the {payload['type']} "
                       f"may still be applied: check status {args.run} before retrying"})
        return EXIT_INTERNAL
    if reply.get("accepted", True):
        out.update({k: reply.get(k) for k in out if k in reply}, state=state)
        emit({"run_id": args.run, **out})
        return EXIT_OK
    fields = {k: v for k, v in reply.items() if k not in ("accepted", "reason")}
    if reply.get("reason") != "refused":
        fields["error"] = f"not accepted: {reply.get('reason')}"
    emit({"run_id": args.run, **fields, "state": state, "kind": "usage"})
    return EXIT_USAGE


def cmd_answer(args):
    given = [x for x in (args.text, args.choice, args.prompt_file) if x is not None]
    if len(given) != 1:
        raise UsageError("answer takes exactly one of --text T, --choice N or --prompt-file F")
    payload = {"type": "answer", "id": args.id}
    if args.choice is not None:
        payload["choice"] = args.choice
    else:
        payload["text"] = args.text if args.text is not None else read_message(args.prompt_file)
        if not payload["text"].strip():
            raise UsageError("the answer is empty")
    return decision_command(args, payload, {"answered": True, "question_id": None})


def cmd_approve(args):
    if args.id is None:
        raise UsageError("approve needs --id AID (the approval you were shown)")
    return decision_command(args, {"type": "approve", "id": args.id},
                            {"approval_id": None, "verdict": "approve"})


def cmd_deny(args):
    payload = {"type": "deny", "id": args.id}
    if args.reason is not None:
        payload["reason"] = args.reason
    return decision_command(args, payload, {"approval_id": None, "verdict": "deny"})


def cmd_gc(args):
    """Prune what is past --older-than (drop what serves only a live run or resuming it, keep the record), delete
    whole what is past --purge-after. A pass holds gc-pass.lock throughout, which keeps other gc passes out, and the gc
    lock (see the resume section) for steps 1-3. Compression and emptying the trash are slow and come after releasing
    the gc lock: nothing but gc reads a marked run's stdout.raw or anything in trash/ (a run's supervisor, which
    compresses its stream when the run ends, has exited before gc touches the run)."""
    now = time.time()
    older = now - args.older_than * 86400
    if args.purge_after is not None:
        value, name = args.purge_after, "--purge-after"
    elif os.environ.get("COPILOT_DELEGATE_PURGE_AFTER"):
        value, name = os.environ["COPILOT_DELEGATE_PURGE_AFTER"], "$COPILOT_DELEGATE_PURGE_AFTER"
    else:
        value, name = "180", "the default --purge-after"
    days = purge_after_days(value, name, args.older_than)
    purge = None if days is None else now - (days or args.older_than) * 86400
    out = {"removed": [], "pruned": [], "warnings": [], "freed_bytes": 0}
    os.makedirs(state_dir(), exist_ok=True)
    guard = flock(os.path.join(state_dir(), "gc-pass.lock"), blocking=False)
    if guard is None:
        emit(dict(out, warnings=["another gc is running"]))
        return EXIT_OK
    try:
        held = flock(gc_lock_path())
        try:
            runs, turns = gc_records()
            busy = gc_sessions(older, purge, turns, out)
            gc_archives(purge, out)
            compress = gc_runs(runs, older, purge, busy, int(now), out)
        finally:
            os.close(held)
        for rdir in compress:
            try:
                out["freed_bytes"] += compress_stream(rdir)
            except (OSError, lzma.LZMAError) as e:
                name = "events.jsonl" if os.path.exists(os.path.join(rdir, "events.jsonl")) else "stdout.raw"
                out["warnings"].append(f"could not compress {rdir}/{name} ({e}); the next gc tries again")
        gc_shared(older, now, out)
        warnings, freed = empty_trash()
        out["warnings"] += warnings
        out["freed_bytes"] += freed
        engines, warnings, freed = gc_engines()
        out["warnings"] += warnings
        out["freed_bytes"] += freed
        if engines:
            out["engines_removed"] = engines
    finally:
        os.close(guard)
    emit(out)
    return EXIT_OK


# `models` and doctor share <state>/models-home and make a call dir in <state>/sdk-calls each. Nothing there is older
# than this while a call runs (a call is bounded by SDK_CALL_TIMEOUT), whatever --older-than says.
SHARED_MIN_AGE = 3600


def gc_shared(older, now, out):
    """Drop what grows in the shared home (its runtime logs and conversations) and the call dirs a killed call left,
    once past the prune age; the home's config and the runtime's lock files (dot names) stay."""
    cutoff = min(older, now - SHARED_MIN_AGE)
    home = os.path.join(state_dir(), "models-home")
    parts = [e.path for d in (os.path.join(home, "logs"), os.path.join(home, "session-state"),
                              os.path.join(state_dir(), "sdk-calls"))
             for e in dir_entries(d) if not e.name.startswith(".") and newest_mtime(e.path) < cutoff]
    drop(parts, out["warnings"])


def newest_mtime(path):
    """The newest mtime of `path` and, for a directory (not a symlink), of its entries; infinite when it vanishes
    meanwhile (a call removing its own dir)."""
    try:
        return max([os.lstat(path).st_mtime] + [e.stat(follow_symlinks=False).st_mtime for e in dir_entries(path)])
    except FileNotFoundError:
        return float("inf")


def gc_engines():
    """Engines of other pins or Pythons, unused for 14 days and held by nobody (engine_setup.gc_engines)."""
    try:
        return engine_setup.gc_engines(engine_setup.current()["hash"])
    except OSError as e:
        return [], [f"engine gc skipped: {e}"], 0


def purge_after_days(value, name, older_days):
    """The purge age in days, from `value` given as `name` (where it came from); None: never. 0 purges at the prune
    age."""
    if value == "never":
        return None
    try:
        days = float(value)
        if not days >= 0:
            raise ValueError
    except ValueError:
        raise UsageError(f"{name} must be a number of days or never, not {value!r}") from None
    if 0 < days < older_days:
        raise UsageError(f"{name} must be 0 or at least --older-than ({older_days:g} days), not {value}")
    return days


def gc_records():
    """Every run in runs/ as classify_runs takes it (state unknown until settled, unless it has ended), and the
    summaries of the session turns, by session name and isolate_source."""
    records, turns = [], {}
    for rid in sorted(os.listdir(runs_dir())) if os.path.isdir(runs_dir()) else []:
        r = gc_record(os.path.join(runs_dir(), rid))
        records.append(r)
        if r["summary"] and r["meta"].get("session"):
            turns.setdefault((r["meta"]["session"], r["meta"].get("isolate_source")), []).append(r["summary"])
    return records, turns


def gc_record(rdir):
    # summary.json first: a run.json read after it is complete. A marked run ended before it was marked.
    summary = read_json(os.path.join(rdir, "summary.json"))
    meta = read_json(os.path.join(rdir, "run.json")) or {}
    return {"id": os.path.basename(rdir), "dir": rdir, "meta": meta, "summary": summary,
            "born": meta.get("created") or os.path.getmtime(rdir),
            "state": "ended" if summary or meta.get("pruned") else "unknown"}


def gc_sessions(older, purge, turns, out):
    """Step 1, before the runs, so a session's turns are still there: each session whose lock gc gets without waiting
    is settled, then purged into trash/, archived into pruned-sessions/ (its name is free again from then on) or
    kept. The session lock is held from the settle through the rename. Returns the names of the sessions it could not
    lock or found active, so not flagged from their turns this pass."""
    sroot, busy = os.path.join(state_dir(), "sessions"), set()
    for name in sorted(os.listdir(sroot)) if os.path.isdir(sroot) else []:
        fd = flock(session_lock_path(name), blocking=False)
        if fd is None:
            busy.add(name)
            continue
        try:
            sdir = os.path.join(sroot, name)
            path = os.path.join(sdir, "session.json")
            current = read_json(path, {}).get("current_run")
            current = current and os.path.join(runs_dir(), current)
            if unknown_format(read_json(path, {})) or current and \
                    unknown_format(read_json(os.path.join(current, "run.json")) or {}):
                busy.add(name)
                out["warnings"].append(f"left alone, written by a newer or other copilot-delegate: session:{name}")
                continue
            state = "active" if current and os.path.isdir(current) \
                and current_state(current, session_locked=True)["state"] in ACTIVE else "ended"
            if state == "active":
                busy.add(name)
            sess = read_json(path, {})
            # Every turn of the name and repository counts, whatever its conversation: the session's clone also has
            # the changes of a turn under a conversation it never adopted (one that saved none, before the turn that
            # started the adopted one). A turn of an earlier session of the name counts too: keeping whole is safe.
            mine = turns.get((name, sess.get("isolate_source")), [])
            if state == "ended" and session_held(sess, mine) and not sess.get("untracked_changes"):
                # A turn that ended before finish_session set the flag. The session keeps its age.
                times = [(p, os.stat(p)) for p in (sdir, path)]
                write_json_atomic(path, stamped(dict(sess, untracked_changes=True)))
                for p, st in times:
                    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
            changed = max([os.path.getmtime(sdir)] + [os.path.getmtime(os.path.join(sdir, f))
                                                      for f in os.listdir(sdir)])
            outcome = classify_session(sess, changed, state, mine, older, purge)
            if outcome == "purge":
                os.makedirs(os.path.join(state_dir(), "trash"), exist_ok=True)
                os.rename(sdir, os.path.join(state_dir(), "trash", uuid.uuid4().hex))
                out["removed"].append(f"session:{name}")
            elif outcome == "prune":
                os.makedirs(os.path.join(state_dir(), "pruned-sessions"), exist_ok=True)
                os.rename(sdir, os.path.join(state_dir(), "pruned-sessions", f"{name}-{int(time.time())}"))
                out["pruned"].append(f"session:{name}")
            elif outcome == "kept_whole":
                out["warnings"].append(f"kept whole: isolated changes not fully tracked: session:{name}")
        finally:
            os.close(fd)
    return busy


def gc_archives(purge, out):
    """Step 2: an archived session is purged by the time in its name; else what a prune drops from it is dropped
    (again: a gc stopped after archiving it left them)."""
    aroot = os.path.join(state_dir(), "pruned-sessions")
    for name in sorted(os.listdir(aroot)) if os.path.isdir(aroot) else []:
        adir = os.path.join(aroot, name)
        archived = re.fullmatch(r".+-([0-9]+)", name)
        if not archived:
            out["warnings"].append(f"not an archived session, left alone: {adir}")
        elif unknown_format(read_json(os.path.join(adir, "session.json"), {})):
            out["warnings"].append(f"left alone, written by a newer or other copilot-delegate: pruned-sessions/{name}")
        elif purge is not None and int(archived.group(1)) < purge:
            os.makedirs(os.path.join(state_dir(), "trash"), exist_ok=True)
            os.rename(adir, os.path.join(state_dir(), "trash", uuid.uuid4().hex))
            out["removed"].append(f"pruned-sessions/{name}")
        else:
            drop(dropped_parts(adir, SESSION_DROPPED), out["warnings"])


def gc_runs(records, older, purge, busy, now, out):
    """Step 3, per group of runs. The runs of a group past the prune age that may be live are settled (a lost run is
    finalized, so its summary is written before anything is dropped); younger ones are left as they are. A whole
    group leaves runs/ in one rename per run into trash/, the run that started the conversation first, so a gc stopped
    half-way leaves only whole runs there, none of them resumable. A pruned group is marked first, then trimmed: a gc
    stopped half-way leaves marked runs, which the next one finishes. Nothing in runs/ refers to trash/: empty_trash
    needs no lock. The turns of the `busy` sessions are not purged this pass: a turn may be the only sign that its
    session's clone holds changes no patch has, until a pass that settles the session flags it. Returns the run
    directories whose stdout.raw is to compress."""
    compress, table = [], None
    for runs in group_runs(records):
        foreign = [r["id"] for r in runs if unknown_format(r["meta"])]
        if foreign:
            out["warnings"].append(f"left alone, written by a newer or other copilot-delegate: {', '.join(foreign)}")
            continue
        if group_due(runs, older):
            for r in runs:
                if r["state"] == "unknown":
                    active = current_state(r["dir"])["state"] in ACTIVE
                    r.update(gc_record(r["dir"]), state="active" if active else "ended")
                    table = None  # its supervisor may have started after the table was taken
                # A supervisor still compresses its run's stream after the summary: gc leaves the run until it exits.
                # A marked run's supervisor exited before it was marked.
                if r["state"] != "ended" or r["meta"].get("pruned"):
                    continue
                sup = read_json(os.path.join(r["dir"], "supervisor.json"), {})
                if sup.get("pid"):
                    table = ps_table() if table is None else table
                    if table.get(sup["pid"], (None, None, None))[2] == sup.get("start"):
                        r["state"] = "active"
        outcome = classify_runs(runs, older, None if runs[0]["meta"].get("session") in busy else purge)
        if outcome in ("purge", "launch_failed"):
            os.makedirs(os.path.join(state_dir(), "trash"), exist_ok=True)
            for r in sorted(runs, key=lambda r: bool(r["meta"].get("resumed_from"))):
                os.rename(r["dir"], os.path.join(state_dir(), "trash", r["id"]))
                out["removed"].append(r["id"])
        elif outcome == "prune":
            out["pruned"] += [r["id"] for r in runs if mark_pruned(r["dir"], now)]
            for r in runs:
                drop(dropped_parts(r["dir"], RUN_DROPPED), out["warnings"])
            compress += [r["dir"] for r in runs]
        elif outcome == "kept_whole":
            out["warnings"].append("kept whole: isolated changes not fully tracked: "
                                   + ", ".join(r["id"] for r in runs))
    return compress


def mark_pruned(rdir, now):
    """Record in a run's run.json that gc pruned it: its conversation can no longer be resumed. The file is re-read
    here, never written from what an earlier read found. Returns whether it was not marked before."""
    path = os.path.join(rdir, "run.json")
    meta = read_json(path)
    if meta.get("pruned"):
        return False
    write_json_atomic(path, dict(meta, pruned=now))
    return True


def empty_trash():
    """Delete everything in trash/, also what an earlier gc left; what cannot be deleted stays for the next gc. Only a
    gc pass deletes from trash/, one at a time (gc-pass.lock). Returns the warnings and the bytes freed."""
    trash = os.path.join(state_dir(), "trash")
    warnings, freed = [], 0
    for name in sorted(os.listdir(trash)) if os.path.isdir(trash) else []:
        path = os.path.join(trash, name)
        try:
            size = tree_bytes(path)
            if os.path.isdir(path) and not os.path.islink(path):
                rmtree_writable(path)
            else:
                os.unlink(path)
            freed += size
        except OSError as e:
            warnings.append(f"could not delete {path} ({e}); the next gc tries again")
    return warnings, freed


def rmtree_writable(path):
    """shutil.rmtree, also of read-only directories at any depth: a file or directory it cannot delete is tried again
    once its parent has u+w."""
    def retry(func, failed, _):
        if func not in (os.unlink, os.rmdir):
            raise
        parent = os.path.dirname(failed)
        os.chmod(parent, os.lstat(parent).st_mode & 0o7777 | 0o200)
        func(failed)

    shutil.rmtree(path, **{"onexc" if sys.version_info >= (3, 12) else "onerror": retry})


tree_bytes = engine_setup.tree_bytes  # one accounting rule for runs and engines


# What a prune drops from a run's directory (its stdout.raw is compressed instead) and from an archived session's,
# besides their home outside HOME_KEPT, the model's own files in the home's session-state/<uuid>/.
RUN_DROPPED = ("tmp", "work", "work.tmp", "git-config.json", "caller-dirty.patch", "stdout.raw.xz.tmp",
               "events.jsonl.xz.tmp", RUNTIME_ENV, "control", "progress.json", "waiting.json")
SESSION_DROPPED = ("work", "work.tmp", "caller-dirty.patch")
HOME_KEPT = ("files", "checkpoints", "research", "plan.md")


def group_runs(runs):
    """gc's groups of runs (dicts with `id` and `meta`, its run.json): an unnamed conversation's runs together - the
    one that started it holds the home and clone they all use - and every other run alone."""
    groups = {}
    for r in runs:
        meta = r["meta"]
        groups.setdefault(r["id"] if meta.get("session") else meta.get("session_uuid") or r["id"], []).append(r)
    return list(groups.values())


def group_due(runs, older):
    """Whether a group of runs is past the prune age `older` (a unix time): all its runs are, or one is marked, so an
    interrupted prune is completed whatever the ages are now."""
    return max(r["born"] for r in runs) < older or any(r["meta"].get("pruned") for r in runs)


def classify_runs(runs, older, purge):
    """What gc does with a group of runs: leave, unresolved, purge, launch_failed (removed whole too), kept_whole or
    prune. Each run: `meta`, `summary` (None without summary.json), `born` (run.json's created, else its directory's
    mtime) and `state`: ended, active, or unknown when it has no summary and was not settled. A group with an unknown
    run is unresolved whatever its age, except a due one that never started Copilot (launch_failed). `older` and
    `purge`: the prune and purge cutoffs (unix times; purge None: never)."""
    started = any("options" in r["meta"] for r in runs)
    if any(r["state"] == "active" for r in runs):
        return "leave"
    if any(r["state"] == "unknown" for r in runs):
        return "launch_failed" if not started and group_due(runs, older) else "unresolved"
    if not group_due(runs, older):
        return "leave"
    if purge is not None and max(r["born"] for r in runs) < purge:
        return "purge"
    if not started:
        return "launch_failed"
    # Only an unnamed conversation's own clone can hold the only copy of its changes; a session's is the session's.
    # A run without a summary here was marked, so it was found tracked before.
    if not runs[0]["meta"].get("session") and any(r["meta"].get("isolate_source") for r in runs) \
            and any(r["summary"] and untracked(r["summary"]) for r in runs):
        return "kept_whole"
    return "prune"


def classify_session(sess, changed, state, turns, older, purge):
    """What gc does with a session: leave, unresolved, purge, kept_whole or prune (archive it). `sess`: its
    session.json; `changed`: the newest mtime of its directory and its entries; `state`: its current turn's, ended
    (also when that run is gone) or active as gc finds it after settling, or unknown, which the read-only preview
    passes (it settles nothing) and which is unresolved; `turns`: the summaries of its turns still in runs/."""
    if state == "active":
        return "leave"
    if state == "unknown":
        return "unresolved"
    if changed >= older:
        return "leave"
    if purge is not None and changed < purge:
        return "purge"
    if session_held(sess, turns):
        return "kept_whole"
    return "prune"


def session_held(sess, turns):
    """An isolated session whose clone may hold changes no patch has: a turn flagged it, or one in runs/ shows it."""
    return bool(sess.get("isolate_source")) and bool(sess.get("untracked_changes") or any(map(untracked, turns)))


def dropped_parts(d, names):
    """What a prune drops from the directory `d`: its entries `names`, and its home outside HOME_KEPT. Never follows
    a symlink."""
    parts = [os.path.join(d, n) for n in names if os.path.lexists(os.path.join(d, n))]
    for e in dir_entries(os.path.join(d, "home")):
        if e.name != "session-state" or not e.is_dir(follow_symlinks=False):
            parts.append(e.path)
            continue
        for conv in dir_entries(e.path):
            if conv.is_dir(follow_symlinks=False):
                parts += [x.path for x in dir_entries(conv.path) if x.name not in HOME_KEPT]
            else:
                parts.append(conv.path)
    return parts


def dir_entries(path):
    """The entries of `path`, sorted, when it is a directory (not a symlink to one)."""
    if not os.path.isdir(path) or os.path.islink(path):
        return []
    with os.scandir(path) as it:
        return sorted(it, key=lambda e: e.name)


def drop(parts, warnings):
    """Rename each part straight into trash/ under a new name, so a trash entry is complete when it appears."""
    trash = os.path.join(state_dir(), "trash")
    os.makedirs(trash, exist_ok=True)
    for p in parts:
        try:
            os.rename(p, os.path.join(trash, uuid.uuid4().hex))
        except OSError as e:
            warnings.append(f"could not drop {p} ({e}); the next gc tries again")


def compress_stream(rdir):
    """Replace an ended run's event stream (stdout.raw, or events.jsonl of an SDK-engine run) by its .xz (written to
    <name>.xz.tmp first, so a .xz is always complete). A .xz.tmp found there is deleted first and never written
    through, and one this call wrote is deleted when it fails. Returns the bytes saved: none without a stream or its
    run directory."""
    saved = sum(compress_file(rdir, name) for name in ("stdout.raw", "events.jsonl"))
    repoint_events_file(rdir)
    return saved


def repoint_events_file(rdir):
    """Keep an SDK summary's events_file naming a file that exists once its stream is compressed."""
    path, lock = os.path.join(rdir, "summary.json"), os.path.join(rdir, "lock")
    if not os.path.exists(os.path.join(rdir, "events.jsonl.xz")) or not os.path.exists(lock):
        return
    fd = flock(lock)
    try:
        summary = read_json(path)
        if summary and summary.get("events_file") and not os.path.exists(summary["events_file"]):
            summary["events_file"] = os.path.join(rdir, "events.jsonl.xz")
            write_json_atomic(path, summary)
    finally:
        os.close(fd)


def compress_file(rdir, name):
    raw, tmp = os.path.join(rdir, name), os.path.join(rdir, name + ".xz.tmp")
    try:
        src = open(raw, "rb")
    except FileNotFoundError:
        return 0
    with src:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        dst = lzma.open(tmp, "xb", preset=6)  # a tmp another process created meanwhile is left alone
        try:
            with dst:
                shutil.copyfileobj(src, dst)
            os.replace(tmp, raw + ".xz")
        except (OSError, lzma.LZMAError):
            if os.path.lexists(tmp):
                os.unlink(tmp)
            raise
    saved = os.path.getsize(raw) - os.path.getsize(raw + ".xz")
    os.unlink(raw)
    return saved


def engine_kind(args):
    engine = getattr(args, "engine", None) or os.environ.get("COPILOT_DELEGATE_ENGINE") or "sdk"
    if engine not in ("cli", "sdk"):
        raise UsageError(f"--engine must be cli or sdk, not {engine!r}")
    return engine


def models_picks():
    """The user's picks if present, else the bundled template; the first line names the source."""
    path = os.path.expanduser("~/.config/copilot-delegate/models.md")
    if not os.path.isfile(path):
        path = os.path.join(engine_setup.PLUGIN, "skills", "delegate", "models.example.md")
    sys.stdout.write(f"<!-- source: {path} -->\n{read_text(path)}")
    sys.stdout.flush()
    return EXIT_OK


def cmd_models(args):
    if args.picks:
        return models_picks()
    if engine_kind(args) == "sdk":
        return cmd_models_sdk(args)
    cache = os.path.join(state_dir(), "models.json")
    cached = read_json(cache)
    if cached and not args.refresh and time.time() - cached["fetched"] < 86400:
        emit({"models": cached["models"], "cached_at": cached["fetched"], "source": "cache",
              "warnings": [CLI_FALLBACK]})
        return EXIT_OK
    home = os.path.join(state_dir(), "models-home")
    prepare_home(home, {"includeCoAuthoredBy": False})
    env = build_env(dict(DEFAULTS), home, tempfile.gettempdir())
    proc = subprocess.Popen([copilot_bin(), "--acp", *ALWAYS_FLAGS], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env, cwd=tempfile.gettempdir())
    deadline = time.time() + ACP_TIMEOUT
    buf = b""

    def rpc(i, method, params):
        nonlocal buf
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n").encode())
        proc.stdin.flush()
        while True:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == i:
                    if "error" in msg:
                        raise RuntimeError(f"ACP {method} failed: {msg['error'].get('message', msg['error'])}")
                    return msg["result"]
            remaining = deadline - time.time()
            if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                raise RuntimeError(f"ACP {method}: no answer within {ACP_TIMEOUT} s")
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError(f"ACP {method}: Copilot exited without answering")
            buf += chunk

    try:
        rpc(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        res = rpc(2, "session/new", {"cwd": tempfile.gettempdir(), "mcpServers": []})
    finally:
        proc.kill()
        proc.wait()
        proc.stdin.close()
        proc.stdout.close()
    models, seen = [], set()
    for m in res.get("models", {}).get("availableModels", []):
        if m["modelId"] in seen:
            continue
        seen.add(m["modelId"])
        meta = m.get("_meta") or {}
        models.append({"id": m["modelId"], "name": m.get("name"), "multiplier": meta.get("copilotUsage"),
                       "category": meta.get("copilotPriceCategory")})
    os.makedirs(state_dir(), exist_ok=True)
    write_json_atomic(cache, {"fetched": time.time(), "models": models})
    emit({"models": models, "cached_at": time.time(), "source": "acp", "warnings": [CLI_FALLBACK]})
    return EXIT_OK


# --- SDK engine calls (models, doctor) --------------------------------------------------------------------------------

SDK_ENGINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sdk_engine.py")
# End-to-end bound of one `models` or doctor check, stopping the runtime included (AC-A11).
SDK_CALL_TIMEOUT = 30
# The engine gets the bound minus this, so it can stop the runtime itself before the hard kill.
SDK_ENGINE_MARGIN = 3
MODELS_TTL = 86400


def sdk_call_timeout():
    """SDK_CALL_TIMEOUT; tests lower it."""
    return float(os.environ.get("COPILOT_DELEGATE_SDK_TIMEOUT", SDK_CALL_TIMEOUT))


class EngineFailed(Exception):
    """An SDK engine call failed: `reason` is a failure_reason (account_mismatch, engine_mismatch, timeout,
    copilot_error)."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def require_account():
    account, _ = expected_account()
    if account is None:
        raise UsageError("no Copilot account is recorded and there is no Copilot login to record it from: run "
                         "`copilot login`, or `copilot-delegate doctor --set-account LOGIN [--host H]`")
    return account


def killpg_quietly(pgid):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def kill_runtime(pid_file):
    try:
        with open(pid_file) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return
    killpg_quietly(pid)


def sdk_call(command, eng, info, account, extra=None):
    """Run `sdk_engine.py command` in the engine's venv against the pinned runtime, with the dedicated models home
    (never ~/.copilot); its reply, or EngineFailed. SIGTERM ends the call through the same cleanup as an interrupt."""
    def terminated(signum, frame):
        raise SystemExit(128 + signum)

    try:
        previous = signal.signal(signal.SIGTERM, terminated)
    except ValueError:  # not the main thread
        previous = None
    try:
        return run_sdk_call(command, eng, info, account, extra)
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def run_sdk_call(command, eng, info, account, extra=None):
    root = state_dir()
    home = os.path.join(root, "models-home")
    prepare_home(home, {"includeCoAuthoredBy": False})
    calls = os.path.join(root, "sdk-calls")
    os.makedirs(calls, exist_ok=True)
    call_dir = in_use = proc = None
    finished = False
    try:
        call_dir = tempfile.mkdtemp(prefix="call-", dir=calls)
        tmpdir = os.path.join(call_dir, "tmp")
        os.makedirs(tmpdir)
        try:
            env = build_runtime_env([], home, tmpdir)
        except TokenInEnv as e:
            raise EngineFailed("account_mismatch", str(e)) from None
        pid_file, stderr_log = os.path.join(call_dir, "runtime.pid"), os.path.join(call_dir, "stderr.log")
        timeout = sdk_call_timeout()
        pin = engine_setup.load_pin()
        req = {"runtime": os.environ.get("COPILOT_DELEGATE_RUNTIME") or info["runtime"], "env": env, "home": home,
               "cwd": tmpdir, "pid_file": pid_file, "stderr_log": stderr_log, "expected": account,
               "pin": {k: pin[k] for k in ("sdk", "cli", "protocol")},
               "timeout": max(timeout - SDK_ENGINE_MARGIN, 1), **(extra or {})}
        # The engine process itself gets no token and nothing of the caller's Python or Copilot settings.
        proc_env = {"HOME": os.environ["HOME"], "PATH": os.environ.get("PATH", ""), "TMPDIR": tmpdir,
                    "LANG": os.environ.get("LANG", "en_US.UTF-8")}
        in_use = engine_setup.acquire_in_use(eng["dir"])
        proc = subprocess.Popen([info["venv_python"], "-I", SDK_ENGINE, command], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=tmpdir,
                                env=proc_env, start_new_session=True)
        try:
            out, err = proc.communicate(json.dumps(req), timeout=timeout)
        except subprocess.TimeoutExpired:
            raise EngineFailed("timeout", f"the SDK engine did not finish within {timeout:g} s") from None
        finished = proc.returncode == 0
        try:
            reply = json.loads(out.strip().splitlines()[-1])
        except (IndexError, ValueError):
            reply = None
        if not isinstance(reply, dict):
            raise EngineFailed("engine_mismatch", f"the SDK engine failed (exit {proc.returncode}): "
                                                  f"{err.strip()[-500:] or out.strip()[-200:]}")
        if not reply.get("ok"):
            error = reply.get("error") or "the SDK engine failed"
            tail = engine_setup.tail(stderr_log, 500).strip()
            if reply.get("failure_reason") in ("copilot_error", "timeout") and tail:
                error += f"; runtime stderr: {tail}"
            raise EngineFailed(reply.get("failure_reason") or "copilot_error", error)
        return reply
    finally:
        # Both process groups go before the lock and the pid file, on every way out (timeout, interrupt, crash).
        # SIGTERM waits until the cleanup is done (sdk_call's handler then raises).
        masked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            if proc is not None and not finished:
                killpg_quietly(proc.pid)
                proc.wait()
                kill_runtime(pid_file)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        pipe.close()
                    except OSError:
                        pass
            if in_use is not None:
                os.close(in_use)
            if call_dir is not None:
                shutil.rmtree(call_dir, ignore_errors=True)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, masked)


def norm_host(host):
    return str(host).rstrip("/").lower()


def models_cache_key(account, eng):
    return {"host": norm_host(account["host"]), "login": account["login"].lower(), "engine": eng["hash"]}


def usable_models_cache(path, key):
    try:
        cached = read_json(path)
    except (OSError, ValueError):
        return None
    if not (isinstance(cached, dict) and cached.get("key") == key and isinstance(cached.get("fetched"), (int, float))
            and isinstance(cached.get("models"), list) and all(isinstance(m, dict) for m in cached["models"])):
        return None
    return cached if time.time() - cached["fetched"] < MODELS_TTL else None


def cmd_models_sdk(args):
    eng = engine_setup.current()
    try:
        info = engine_setup.require_engine(eng)
    except engine_setup.SetupNeeded as e:
        emit(e.args[0])
        return EXIT_INTERNAL
    account = require_account()
    cache = os.path.join(state_dir(), "models-sdk.json")
    key = models_cache_key(account, eng)
    cached = None if args.refresh else usable_models_cache(cache, key)
    fresh = cached is not None
    try:
        # The cache is served only once the runtime confirms the account, like a fresh listing.
        reply = sdk_call("check" if fresh else "models", eng, info, account)
    except EngineFailed as e:
        emit({"error": str(e), "failure_reason": e.reason, "kind": "engine"})
        return EXIT_RUN_FAILED
    if fresh:
        emit({"models": cached["models"], "cached_at": cached["fetched"], "source": "sdk", "cached": True})
        return EXIT_OK
    models, seen = [], set()
    for m in reply["models"]:
        if m["id"] not in seen:
            seen.add(m["id"])
            models.append(m)
    now = time.time()
    write_json_atomic(cache, {"key": key, "fetched": now, "models": models})
    emit({"models": models, "cached_at": now, "source": "sdk", "cached": False})
    return EXIT_OK


# --- user config and doctor ----------------------------------------------------------------------------------------

DEFAULT_HOST = "https://github.com"
LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
HOST_RE = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]+)?")


def read_config():
    try:
        cfg = read_json(config_path(), {})
    except ValueError as e:
        raise UsageError(f"{config_path()} is not valid JSON ({e})") from None
    if not isinstance(cfg, dict):
        raise UsageError(f"{config_path()} is not a JSON object")
    return cfg


def write_config(cfg):
    """Atomic, file 0600; a directory we create is 0700."""
    d = os.path.dirname(os.path.abspath(config_path()))
    if not os.path.isdir(d):
        os.makedirs(d, mode=0o700)
        os.chmod(d, 0o700)  # makedirs' mode is masked by the umask
    write_json_atomic(config_path(), cfg)
    os.chmod(config_path(), 0o600)


def copilot_last_login():
    """{host, login} of Copilot's last login (~/.copilot/config.json), or None."""
    try:
        user = load_commented_json(os.path.join(user_copilot_home(), "config.json")).get("lastLoggedInUser")
    except (OSError, ValueError, AttributeError):
        return None
    if isinstance(user, dict) and isinstance(user.get("login"), str) and isinstance(user.get("host"), str):
        return {"host": user["host"], "login": user["login"]}
    return None


def expected_account():
    """The account SDK-engine commands require, recorded from Copilot's last login the first time one finds none
    recorded, and never overwritten afterwards. (account, source); (None, None) while there is nothing to record."""
    cfg = read_config()
    if isinstance(cfg.get("account"), dict):
        return cfg["account"], cfg.get("account_source")
    login = copilot_last_login()
    if login is None:
        return None, None
    cfg.update(account=login, account_source="lastLoggedInUser")
    write_config(cfg)
    return login, "lastLoggedInUser"


def set_account(login, host):
    if not LOGIN_RE.fullmatch(login):
        raise UsageError(f"--set-account: {login!r} is not a GitHub login")
    if not HOST_RE.fullmatch(host):
        raise UsageError(f"--host must be an https:// URL without a path, not {host!r}")
    cfg = read_config()
    cfg.update(account={"host": host, "login": login}, account_source="set-account")
    write_config(cfg)


def adopt_state():
    """doctor --adopt-state: take over a state directory that holds runs (the cutover step)."""
    root = state_dir()
    marker = os.path.join(root, ADOPTED)
    held = flock(gc_lock_path())
    try:
        if not os.path.exists(marker):
            write_json_atomic(marker, {"format_version": FORMAT_VERSION, "adopted": time.time(),
                                       "how": "adopted" if state_in_use(root) else "fresh"})
    finally:
        os.close(held)
    return read_json(marker)


def plugin_version():
    meta = read_json(os.path.join(engine_setup.PLUGIN, ".claude-plugin", "plugin.json"), {}) or {}
    return meta.get("version")


def outside_plugin(name):
    """Where `name` resolves on PATH when that is not this plugin's bin/, else None."""
    found = shutil.which(name)
    if found and os.path.realpath(found) != os.path.realpath(os.path.join(engine_setup.PLUGIN, "bin", name)):
        return found
    return None


def doctor_engine(engine, problems, warnings):
    """The engine section; with --engine sdk an engine that cannot run is a problem."""
    try:
        eng = engine_setup.current()
    except OSError as e:
        problems.append(f"cannot read the engine pins: {e}")
        return {"dir": None, "hash": None, "complete": False, "setup_failed": None}, None, None, None
    st = engine_setup.status(eng)
    out = {"dir": eng["dir"], "hash": eng["hash"], "complete": st["complete"], "installing": st["installing"],
           "setup_failed": st["setup_failed"], "log": st["log"], "platform": eng["platform"]}
    pin = engine_setup.load_pin()
    sdk = {"pinned": pin.get("sdk"), "installed": None}
    cli = {"pinned": pin.get("cli"), "path": None, "installed_cli": shutil.which(copilot_bin())}
    report = problems if engine == "sdk" else warnings
    usable = None
    supported = eng["platform"] in (pin.get("runtime_manifest_sha256") or {})
    if not supported:
        report.append(f"no pinned Copilot runtime for {eng['platform']}: the SDK engine supports macOS only")
    if st["complete"]:
        info = st["engine"]
        cli["path"] = info["runtime"]
        in_use = engine_setup.acquire_in_use(eng["dir"])
        try:
            got = engine_setup.probe(info["venv_python"], engine_setup.step_env())
            sdk["installed"] = got.get("sdk")
            mismatched = [k for k in ("sdk", "protocol", "cli") if got.get(k) != pin.get(k)]
            if mismatched:
                report.append(f"the engine's SDK reports {', '.join(f'{k} {got.get(k)!r}' for k in mismatched)}, "
                              f"unlike the pin; remove {eng['dir']} and run copilot-delegate-setup --wait")
            else:
                usable = info
        except (engine_setup.SetupFailed, OSError, ValueError, subprocess.TimeoutExpired) as e:
            report.append(f"the engine does not work ({e}); remove {eng['dir']} and run copilot-delegate-setup --wait")
        finally:
            os.close(in_use)
        if not os.access(info["runtime"], os.X_OK):
            report.append(f"the pinned runtime {info['runtime']} is not executable")
    elif st["installing"]:
        report.append("the engine is being installed; retry shortly")
    elif st["setup_failed"]:
        f = st["setup_failed"]
        report.append(f"engine setup failed (attempt {f.get('attempts')}: {f.get('error')}); see {st['log']}; "
                      "retry with copilot-delegate-setup --wait")
    elif supported:
        report.append("the engine is not installed; run copilot-delegate-setup --wait")
    return out, (sdk, cli), eng, usable


def cmd_doctor(args):
    if args.host is not None and args.set_account is None:
        raise UsageError("--host needs --set-account")
    engine = engine_kind(args)
    problems, warnings = [], [CLI_FALLBACK] if engine == "cli" else []
    out = {"ok": False, "python": {"executable": sys.executable, "version": platform.python_version()},
           "plugin_version": plugin_version(), "engine_kind": engine}
    if args.adopt_state:
        out["state"] = {"dir": state_dir(), "adopted": adopt_state()}
    if args.set_account is not None:
        set_account(args.set_account, args.host or DEFAULT_HOST)
    eng, versions, current_eng, usable = doctor_engine(engine, problems, warnings)
    out["engine"] = eng
    out["sdk"], out["cli"] = versions or ({"pinned": None, "installed": None}, {"pinned": None, "path": None,
                                                                               "installed_cli": None})
    if engine == "cli" and not out["cli"]["installed_cli"]:
        problems.append(f"{copilot_bin()} is not on PATH (the CLI engine runs it)")
    account, source = expected_account()
    current = copilot_last_login()
    out["account"] = {"expected": account, "source": source, "login": (current or {}).get("login"),
                      "host": (current or {}).get("host")}
    # With --engine sdk the account is required (AC-I6); for the CLI engine it only concerns later SDK runs.
    report = problems if engine == "sdk" else warnings
    if account is None:
        report.append("no account recorded and no Copilot login to record: run `copilot login`, or "
                      "`copilot-delegate doctor --set-account LOGIN`")
    elif current and (norm_host(current["host"]) != norm_host(account.get("host"))
                      or current["login"].lower() != str(account.get("login")).lower()):
        report.append(f"Copilot's last login ({current['login']} on {current['host']}) is not the expected account "
                      f"({account.get('login')} on {account.get('host')}); SDK-engine runs will refuse to start")
    out["env"] = {"refused_present": [v for v in TOKEN_VARS if v in os.environ]}
    try:
        build_runtime_env([], os.path.join(state_dir(), "models-home"), tempfile.gettempdir())
    except TokenInEnv as e:
        problems.append(str(e))
    out["runtime"] = None
    sandboxable = sandbox_config.platform_supported()
    host_support = None
    if engine == "sdk" and usable and account is not None:
        try:
            reply = sdk_call("check", current_eng, usable, account, {"host_support": sandboxable})
            out["runtime"] = {"version": reply["status"]["version"], "protocol": reply["status"]["protocol"],
                              "auth": reply["auth"]}
            host_support = reply.get("host_support")
        except EngineFailed as e:
            out["runtime"] = {"failure_reason": e.reason, "error": str(e)}
            problems.append(f"the runtime check failed ({e.reason}): {e}")
        except UsageError as e:
            problems.append(f"the runtime check could not start: {e}")
    out["platform"] = {"system": sys.platform, "machine": platform.machine(), "runtime": engine_setup.runtime_platform()}
    out["sandbox"] = doctor_sandbox(engine, sandboxable, host_support, problems, warnings)
    for name in ("copilot-delegate", "tf-readonly"):
        found = outside_plugin(name)
        if found:
            warnings.append(f"`{name}` on PATH is {found}, not this plugin's")
    out.update(ok=not problems, problems=problems, warnings=warnings)
    emit(out)
    return EXIT_OK if not problems else EXIT_INTERNAL


def doctor_sandbox(engine, sandboxable, host_support, problems, warnings):
    """{supported, features, read_paths, git_grants} for the `read` sandbox; git_grants for the current directory."""
    out = {"supported": None, "features": None, "read_paths": None, "git_grants": None}
    if not sandboxable:
        (problems if engine == "sdk" else warnings).append(
            f"the read sandbox supports macOS only; on {sys.platform} `--tools read` and --sandbox runs refuse to start")
        out["supported"] = False
    elif host_support is not None:
        try:
            sandbox_config.check_host_support(host_support, False)
            out["supported"] = True
        except sandbox_config.Unsupported as e:
            out["supported"] = False
            (problems if engine == "sdk" else warnings).append(str(e))
        out["features"] = host_support.get("capabilities")
    try:
        out["read_paths"], path_warnings = effective_read_paths()
        warnings += path_warnings
    except UsageError as e:
        problems.append(str(e))
    try:
        cwd = os.getcwd()
        out["git_grants"], grant_warnings = sandbox_config.git_grants([cwd], [cwd], os.environ["HOME"])
        warnings += grant_warnings
    except OSError:
        pass
    return out


# --- supervisor ----------------------------------------------------------------------------------------------------

def watchdog_cutoff(run_dir):
    """The wall-clock time at which a supervisor of the run is ended: the run's deadline (`created` plus its timeout,
    from run.json) plus watchdog_seconds(); now plus that when run.json is missing, corrupt or incomplete."""
    margin = watchdog_seconds()
    try:
        meta = read_json(os.path.join(run_dir, "run.json"))
        return meta["created"] + meta["options"]["timeout"] + margin
    except Exception:
        return time.time() + margin


def arm_watchdog(cutoff):
    """Arm faulthandler's timer, replacing any earlier arming, for the wall-clock time left until `cutoff` (at least
    1 s, at most the longest interval it can count); when it fires, it writes "Timeout" and every thread's stack to
    stderr and ends the process with _exit(1). Raises what arming raises."""
    # faulthandler's limit and threading.TIMEOUT_MAX are both CPython's PY_TIMEOUT_MAX.
    faulthandler.dump_traceback_later(min(max(1, cutoff - time.time()), threading.TIMEOUT_MAX), exit=True)


def start_watchdog(run_dir):
    """Arm the watchdog for the run's cutoff, and start a daemon thread that re-arms it every WATCHDOG_REARM_SECONDS
    (its timer stops while the machine sleeps). Never raises: a failure to arm it, or to start or run that thread,
    writes one line to stderr (supervisor.log) and leaves whatever timer is already armed."""

    def failed(what, e):
        try:
            print(f"copilot-delegate watchdog {what}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        except Exception:  # nowhere left to report it
            pass

    def rearm(cutoff):
        try:
            while True:
                time.sleep(WATCHDOG_REARM_SECONDS)
                arm_watchdog(cutoff)
        except Exception as e:
            failed("no longer re-armed (its last arming stays)", e)

    # every thread made here (faulthandler's and rearm) inherits SIGTERM/SIGINT blocked: only the main thread takes
    # them, so the handoff mask holds them
    mask = None
    try:
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
        cutoff = watchdog_cutoff(run_dir)
        arm_watchdog(cutoff)
    except Exception as e:
        failed("not armed", e)
    else:
        try:
            threading.Thread(target=rearm, args=(cutoff,), daemon=True).start()
        except Exception as e:
            failed("armed once, never re-armed", e)
    finally:
        if mask is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def supervise(run_dir, lease, session_lock=None):
    """`session_lock`: the session lock of a session turn, which the launcher handed over."""
    ctx, ok = {"lease": lease}, False
    try:
        try:
            _supervise(run_dir, ctx)
            ok = True
        except Exception as e:  # any supervisor failure must still stop Copilot and end in a summary
            with open(os.path.join(run_dir, "stderr.log"), "a") as f:
                f.write(f"\ncopilot-delegate supervisor error: {type(e).__name__}: {e}\n")
            # Also before Copilot was recorded: it carries the marker from its start. Not recorded itself yet, it
            # still holds the run lock (the lease) and writes the summary under it, so nobody else finds the run
            # lost meanwhile.
            rid = os.path.basename(run_dir)
            stop_processes(lambda table: (ctx["collect"](table) if "collect" in ctx else set())
                           | marked_processes(table, rid))
            finalize_once(run_dir, held="lease" in ctx, proc_exit=-1)
            release_lease(ctx)
            raise
    finally:  # no cleanup error may keep the session locked or an abandoned level in place
        end_turn(ctx, session_lock)
    if ok:  # the session's next turn may start during the compression
        compress_ended_stream(run_dir)


def end_turn(ctx, session_lock):
    """Give the session lock up. `ready` is the handoff: a turn abandoned before it (or that could not create it)
    first puts back the turn and level it replaced, still under the lock, so no later turn inherits them; a turn
    that reached it has started and its level stands. A supervisor killed outright (SIGKILL), or a restore write that
    fails (a full disk), leaves the abandoned turn."""
    try:
        if "turn" in ctx and ctx.get("abandoned"):
            session, run_id, prev = ctx["turn"]
            set_turn(session, prev, only_if=run_id)
    finally:
        if session_lock is not None:
            fcntl.flock(session_lock, fcntl.LOCK_UN)
            os.close(session_lock)


def compress_ended_stream(run_dir):
    """Once a run has its summary nothing reads its event stream (stdout.raw or events.jsonl) again: keep it as its
    .xz, as gc does for a pruned run. A failure leaves the stream for gc to compress when it prunes the run."""
    name = "events.jsonl" if os.path.exists(os.path.join(run_dir, "events.jsonl")) else "stdout.raw"
    try:
        compress_stream(run_dir)
    except (OSError, lzma.LZMAError) as e:
        print(f"copilot-delegate: could not compress {run_dir}/{name} ({e}); gc compresses it when it prunes "
              "the run", file=sys.stderr)


def release_lease(ctx):
    """Give up the run lock the launcher handed over (start_run), once this supervisor has recorded itself, or has
    written the summary after failing before that."""
    if "lease" in ctx:
        fcntl.flock(ctx["lease"], fcntl.LOCK_UN)
        os.close(ctx.pop("lease"))


TURN_FIELDS = ("current_run", "last_tools")


def set_turn(session, fields, only_if=None):
    """Set session.json's current turn and level (None removes one); with `only_if`, only while it names that run.
    Returns the values it replaced. The caller holds the session lock."""
    path = os.path.join(session_dir(session), "session.json")
    sess = read_json(path, {})
    if unknown_format(sess) or only_if and sess.get("current_run") != only_if:
        return None
    before = {k: sess.get(k) for k in TURN_FIELDS}
    for k in TURN_FIELDS:
        if fields.get(k) is None:
            sess.pop(k, None)
        else:
            sess[k] = fields[k]
    write_json_atomic(path, stamped(sess))
    return before


def publish_turn(meta):
    """Make this turn the session's current one: by the supervisor, before `ready`, while it holds the session lock
    (until end_turn) and the lease. Returns the turn and level it replaced."""
    return set_turn(meta["session"], {"current_run": meta["run_id"], "last_tools": meta["options"]["tools"]})


def mark_ready(run_dir):
    """Create `ready` by a rename: it is visible complete or not at all, so a failure here never undoes a handoff the
    launcher saw."""
    tmp = os.path.join(run_dir, "ready.tmp")
    open(tmp, "w").close()
    os.replace(tmp, os.path.join(run_dir, "ready"))


def _supervise(run_dir, ctx):
    state = {"stop": False}
    signal.signal(signal.SIGTERM, lambda *_: state.update(stop=True))
    signal.signal(signal.SIGINT, lambda *_: state.update(stop=True))
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    meta = read_json(os.path.join(run_dir, "run.json"))
    sup_path = os.path.join(run_dir, "supervisor.json")
    sup = {"pid": os.getpid(), "start": proc_start(os.getpid())}
    write_json_atomic(sup_path, sup)
    stop_file = os.path.join(run_dir, "stop-requested")
    prev = publish_turn(meta) if meta.get("session") and not os.path.exists(stop_file) else None
    if prev is not None:
        ctx["turn"] = (meta["session"], meta["run_id"], prev)
    # a signal that comes during the check is held until ready exists (the watchdog's thread blocks them too): the
    # turn has then started and stops
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
    try:
        if state["stop"] or os.path.exists(os.path.join(run_dir, "abandoned")) or os.path.exists(stop_file):
            ctx["abandoned"] = True  # given up or stopped before the handoff: no ready, and the stop is honoured below
        else:
            try:
                mark_ready(run_dir)
            except BaseException:
                ctx["abandoned"] = True
                raise
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    release_lease(ctx)

    def stop_wanted():
        return state["stop"] or ctx.get("abandoned") or os.path.exists(stop_file)

    top = meta.get("snapshot_root")
    if top:
        try:
            if meta["options"]["sandbox"] and not read_sandboxed(meta):
                save_git_config(top, os.path.join(run_dir, "git-config.json"))
            sup["pre_tree"] = snapshot(top)
        except RuntimeError as e:
            meta["warnings"].append(f"pre-run snapshot failed: {e}")
            write_json_atomic(os.path.join(run_dir, "run.json"), meta)
    write_json_atomic(sup_path, sup)
    if stop_wanted() or os.path.exists(os.path.join(run_dir, "summary.json")):
        finalize_once(run_dir, stopped=True)
        return
    if meta.get("engine") == "sdk":
        return supervise_sdk(run_dir, ctx, meta, sup, sup_path, stop_wanted)

    env = build_env(meta["options"], meta["home"], os.path.join(run_dir, "tmp"), meta["run_id"])
    run_id = meta["run_id"]
    deadline = meta["created"] + meta["options"]["timeout"]
    owned = set()

    def supervise_copilot(argv, mode):
        """Run one Copilot process until it exits, a stop is wanted or the run's deadline passes, then stop what
        it started. Returns (exit code, stopped, timed_out)."""
        with open(os.path.join(run_dir, "stdout.raw"), mode) as out, \
                open(os.path.join(run_dir, "stderr.log"), mode) as err:
            child = subprocess.Popen(argv, cwd=meta["copilot_cwd"], env=env, stdin=subprocess.DEVNULL,
                                     stdout=out, stderr=err, start_new_session=True)
        root = (child.pid, proc_start(child.pid))
        ctx["collect"] = lambda table: owned_processes(table, owned | {root}, {child.pid})
        ctx["cleanup"] = lambda table: ctx["collect"](table) | marked_processes(table, run_id)
        sup.update(copilot_pid=child.pid, copilot_start=root[1])
        write_json_atomic(sup_path, sup)
        stopped = timed_out = False
        while True:
            # Remember everything Copilot starts (incl. new sessions that outlive their parent) for the cleanup.
            now = ctx["collect"](ps_table())
            if not now <= owned:
                owned.update(now)
                sup["owned"] = sorted(owned)
                write_json_atomic(sup_path, sup)
            # A stop wins over an exit: one requested before or while Copilot ran ends the run aborted. The stop is
            # checked before poll() reaps an exited Copilot, so its group id stays reserved for the cleanup.
            if stop_wanted():
                stopped = True
                break
            if child.poll() is not None:
                break
            if time.time() > deadline:
                timed_out = True
                break
            time.sleep(0.5)
        # Copilot's group id is only trusted while Copilot runs; afterwards: what was seen, plus the run marker.
        stop_processes(ctx["cleanup"] if (stopped or timed_out)
                       else (lambda table: owned_processes(table, owned) | marked_processes(table, run_id)))
        try:
            code = child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            code = None
        return code, stopped, timed_out

    def halted():
        """(stopped, timed_out) right now; a wanted stop wins over the deadline, as in the poll loop."""
        stopped = stop_wanted()
        return stopped, not stopped and time.time() > deadline

    def start_followup():
        """The last check for a stop or the deadline, then the markers and the follow-up itself: a run halted before
        this point has no marker, so it never counts as attempted. Returns (started, exit code, stopped,
        timed_out)."""
        stopped, timed_out = halted()
        if stopped or timed_out:
            return False, None, stopped, timed_out
        marker = {"type": FOLLOWUP_EVENT, "data": {"reason": "no_answer"}}
        for name in ("stdout.raw", "stderr.log"):
            append_event(os.path.join(run_dir, name), marker)
        return (True, *supervise_copilot(meta["followup_argv"], "ab"))

    code, stopped, timed_out = supervise_copilot(meta["argv"], "wb")
    skipped = post_tree = None
    # Events, then the conversation and the snapshot: a run whose first process answered, failed otherwise, changed
    # files or names another conversation needs no follow-up and ends on its own terms, so a stop or the deadline
    # arriving during that process's cleanup does not change it, as with --no-followup.
    a = without_answer(run_dir) if not (stopped or timed_out) and code == 0 and meta.get("followup_argv") else None
    if a is not None:
        wanted, post_tree = wants_followup(run_dir, meta, sup, a)
        if wanted:
            stopped, timed_out = halted()
            if not (stopped or timed_out) and deadline - time.time() < followup_min_seconds():
                skipped = "insufficient time"
            elif not (stopped or timed_out):
                started, code, stopped, timed_out = start_followup()
                if started:
                    post_tree = None  # the follow-up may have changed the tree since
    finalize_once(run_dir, stopped=stopped, timed_out=timed_out, followup_skipped=skipped, post_tree=post_tree,
                  proc_exit=None if (stopped or timed_out) else code)


def sdk_request(run_dir, meta):
    """What sdk_engine.supervise needs, from run.json and runtime-env.json."""
    o = meta["options"]
    env_file = os.path.join(run_dir, RUNTIME_ENV)
    with open(env_file) as f:
        env = json.load(f)
    return {"runtime": meta["runtime"], "env": env, "env_file": env_file, "home": meta["home"],
            "cwd": meta["copilot_cwd"], "pid_file": os.path.join(run_dir, "runtime.pid"),
            "stderr_log": os.path.join(run_dir, "stderr.log"), "expected": meta["account"], "pin": meta["pin"],
            "events": os.path.join(run_dir, "events.jsonl"), "progress": os.path.join(run_dir, "progress.json"),
            "run_dir": run_dir,
            "session_id": meta["session_uuid"], "level": o["tools"], "model": o["model"], "effort": o["effort"],
            "long_context": o["long_context"], "subagents": o["subagents"], "allow_shell": o["allow_shell"],
            "deny_shell": o["deny_shell"], "deny_paths": o["deny_paths"], "add_dirs": meta["add_dirs"],
            "instructions": o["instructions"], "disabled_servers": BUILTIN_MCP_SERVERS, "sandbox": meta["sandbox"],
            "roots": meta["policy_roots"], "deadline": meta["created"] + o["timeout"], "prompt": meta["prompt"],
            "gate_timeout": sdk_call_timeout(), "resume": bool(meta.get("resumed")),
            "followup": bool(o["followup"]), "followup_prompt": FOLLOWUP_PROMPT,
            "followup_min": followup_min_seconds(), "ask": bool(o.get("ask")),
            "ask_timeout": o.get("ask_timeout", DEFAULTS["ask_timeout"]),
            "approval_timeout": o.get("approval_timeout", DEFAULTS["approval_timeout"]),
            "schema": o.get("schema"), "system_append": o.get("system_append"),
            "instructions_dirs": o.get("instructions_dirs") or []}


# The runtime's built-in MCP servers (phase 4b live: configSource builtin), disabled on every run (AC-A5).
BUILTIN_MCP_SERVERS = ["github-mcp-server"]


def supervise_sdk(run_dir, ctx, meta, sup, sup_path, stop_wanted):
    """The SDK engine's run (plan §3): sdk_engine.supervise drives the session; this side keeps supervisor.json
    (the runtime's pid and what it starts, for settle), stops what is left and writes the summary."""
    import asyncio
    import sdk_engine
    run_id = meta["run_id"]
    owned = set()
    root = [None]

    def collect(table):
        return owned_processes(table, owned | ({root[0]} if root[0] else set()),
                               {root[0][0]} if root[0] else set())

    ctx["collect"] = collect

    class Host:
        @staticmethod
        def runtime_started(pid):
            if pid:
                root[0] = (pid, proc_start(pid))
                sup.update(copilot_pid=pid, copilot_start=root[0][1])
                write_json_atomic(sup_path, sup)

        @staticmethod
        def stop_wanted():
            return stop_wanted()

        @staticmethod
        def alive(pid):
            return alive(pid, root[0][1] if root[0] and root[0][0] == pid else None)

        @staticmethod
        def poll():
            now = collect(ps_table())
            if not now <= owned:
                owned.update(now)
                sup["owned"] = sorted(owned)
                write_json_atomic(sup_path, sup)

        @staticmethod
        def followup_check():
            return sdk_followup_check(run_dir, meta, sup)

    result = asyncio.run(sdk_engine.supervise(sdk_request(run_dir, meta), Host()))
    stop_processes(lambda table: collect(table) | marked_processes(table, run_id))
    finalize_once(run_dir, stopped=result["stopped"], timed_out=result["timed_out"])


def sdk_followup_check(run_dir, meta, sup):
    """After an SDK run's first turn: "send" when the turn alone would leave the run failed/no_answer and it changed no
    files, with at least the follow-up minimum of the timeout left; "insufficient time" when less is left; else None
    (the same rules as the CLI engine's follow-up). A stop or the deadline is the engine's to act on, and only when a
    follow-up is wanted."""
    o = meta["options"]
    a = sdk_events.analyse_sdk(sdk_events.read_events(os.path.join(run_dir, "events.jsonl")), o["tools"])
    if sdk_events.decide_state_sdk(a, None) != ("failed", "no_answer"):
        return None
    # The follow-up turn must start from the repo's own config.
    restored = restore_config_warnings(run_dir)
    if restored:
        meta["warnings"] += restored
        write_json_atomic(os.path.join(run_dir, "run.json"), meta)
    top, pre = meta.get("snapshot_root"), sup.get("pre_tree")
    # A sandboxed run gets no host-side git here: a process it left behind or a moved gitdir pointer could hand git
    # a config the restore never saw. Unknown changes count as none, as in finalize.
    sandboxed = o.get("sandbox") or os.path.exists(os.path.join(run_dir, "git-config.json"))
    # With --schema the follow-up carries the schema, so changed files do not stand in for the answer.
    if top and pre and not sandboxed and o.get("schema") is None:
        try:
            if tree_changes(top, pre, snapshot(top)):
                return None
        except RuntimeError:
            pass
    if meta["created"] + o["timeout"] - time.time() < followup_min_seconds():
        return "insufficient time"
    return "send"


def without_answer(run_dir):
    """The cheap first check for a follow-up: the analysed events when they alone would leave the run
    failed/no_answer, else None."""
    a = analyse(parse_events(os.path.join(run_dir, "stdout.raw")))
    state = decide_state(a, None, 0, read_text(os.path.join(run_dir, "stderr.log")), False, False, False)
    return a if state == ("failed", "no_answer") else None


def wants_followup(run_dir, meta, sup, a):
    """For a first process whose events show no answer (`a`): whether to resume its conversation once and ask for
    the final answer — only when its result names the run's conversation and it changed no files. Returns (wanted,
    post_tree); post_tree is the snapshot taken here, if any, for finalize to reuse when no follow-up runs."""
    warnings, changed, post_tree = [], None, None
    sid = a["result"].get("sessionId")
    if sid not in (None, meta["session_uuid"]):
        warnings.append(f"no follow-up: Copilot's result names conversation {sid}, not {meta['session_uuid']}")
    else:
        top, pre = meta.get("snapshot_root"), sup.get("pre_tree")
        if top and pre:
            warnings += restore_config_warnings(run_dir)
            try:
                post_tree = snapshot(top)
                changed = tree_changes(top, pre, post_tree)
            except RuntimeError as e:  # unknown changes count as none, as in finalize
                warnings.append(f"snapshot before the follow-up failed: {e}")
    if warnings:
        meta["warnings"] += warnings
        write_json_atomic(os.path.join(run_dir, "run.json"), meta)
    return sid in (None, meta["session_uuid"]) and not changed, post_tree


def append_event(path, event):
    """Append one JSON line to a Copilot output file, on a line of its own."""
    prefix = b""
    with open(path, "rb") as f:
        if f.seek(0, os.SEEK_END):
            f.seek(-1, os.SEEK_END)
            prefix = b"" if f.read(1) == b"\n" else b"\n"
    with open(path, "ab") as f:
        f.write(prefix + (json.dumps(event) + "\n").encode())


# --- CLI -----------------------------------------------------------------------------------------------------------

class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(message)


def add_run_options(p):
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--long-context", dest="long_context", action="store_const", const=True)
    p.add_argument("--tools", choices=["read", "auto", "edit", "all"])
    p.add_argument("--engine", choices=["cli", "sdk"])
    p.add_argument("--allow-shell", dest="allow_shell", action="append")
    p.add_argument("--deny-shell", dest="deny_shell", action="append")
    p.add_argument("--cwd")
    p.add_argument("--add-dir", dest="add_dirs", action="append")
    p.add_argument("--isolate", action="store_const", const=True)
    p.add_argument("--sandbox", action="store_const", const=True)
    p.add_argument("--deny-path", dest="deny_paths", action="append")
    p.add_argument("--env", action="append")
    p.add_argument("--subagents", choices=["on", "off"])
    p.add_argument("--no-instructions", dest="instructions", action="store_const", const=False)
    p.add_argument("--no-followup", dest="followup", action="store_const", const=False)
    p.add_argument("--timeout", type=int)
    p.add_argument("--session")
    p.add_argument("--policy")
    p.add_argument("--prompt-file", dest="prompt_file")
    p.add_argument("--wait", type=float)
    p.add_argument("--ask", action="store_const", const=True)
    p.add_argument("--ask-timeout", dest="ask_timeout", type=int)
    p.add_argument("--approval-timeout", dest="approval_timeout", type=int)
    p.add_argument("--schema")
    p.add_argument("--system-file", dest="system_file")
    p.add_argument("--instructions-dir", dest="instructions_dirs", action="append")


class _InOrder(argparse.Action):
    """Extends its list and `ordered`, so wait sees the run ids in the order given across `--any` and `--`."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, list(getattr(namespace, self.dest, None) or []) + list(values))
        namespace.ordered = list(getattr(namespace, "ordered", None) or []) + list(values)


def make_parser():
    parser = Parser(prog="copilot-delegate", description="Run one headless Copilot CLI session per task.")
    sub = parser.add_subparsers(dest="command", parser_class=Parser)
    add_run_options(sub.add_parser("run"))
    p = sub.add_parser("resume"); p.add_argument("run"); p.add_argument("--prompt-file", dest="prompt_file")
    p.add_argument("--engine", choices=["cli", "sdk"])
    p.add_argument("--timeout", type=int); p.add_argument("--wait", type=float)
    p.add_argument("--no-followup", dest="followup", action="store_const", const=False)
    p.add_argument("--tools", choices=["read", "auto", "edit", "all"])
    # --any marks waiting on several runs (the only mode); it takes words too, so it may stand anywhere among them
    p = sub.add_parser("wait"); p.add_argument("runs", nargs="*", metavar="RUN_ID", action=_InOrder)
    p.add_argument("--any", nargs="*", action=_InOrder, metavar="RUN_ID")
    sub.add_parser("pending")
    p = sub.add_parser("result"); p.add_argument("run")
    p = sub.add_parser("status"); p.add_argument("run", nargs="?")
    p = sub.add_parser("stop"); p.add_argument("run")
    p = sub.add_parser("tail"); p.add_argument("run"); p.add_argument("--since", type=int, default=0)
    p.add_argument("--wait", type=float, default=0)
    p = sub.add_parser("send"); p.add_argument("run"); p.add_argument("--prompt-file", dest="prompt_file")
    p.add_argument("--mode", choices=["immediate", "enqueue"], default="immediate")
    p.add_argument("--request-id", dest="request_id")
    p = sub.add_parser("interrupt"); p.add_argument("run"); p.add_argument("--prompt-file", dest="prompt_file")
    p.add_argument("--request-id", dest="request_id")
    p = sub.add_parser("answer"); p.add_argument("run"); p.add_argument("--text")
    p.add_argument("--choice", type=int); p.add_argument("--prompt-file", dest="prompt_file"); p.add_argument("--id")
    p = sub.add_parser("approve"); p.add_argument("run"); p.add_argument("--id")
    p = sub.add_parser("deny"); p.add_argument("run"); p.add_argument("--id"); p.add_argument("--reason")
    p = sub.add_parser("show"); p.add_argument("run"); p.add_argument("what", choices=["answer", "diff"])
    p.add_argument("--max-bytes", dest="max_bytes", type=int)
    p = sub.add_parser("models"); p.add_argument("--refresh", action="store_true")
    p.add_argument("--picks", action="store_true")
    p.add_argument("--engine", choices=["cli", "sdk"])
    p = sub.add_parser("gc"); p.add_argument("--older-than", dest="older_than", type=float, default=7)
    p.add_argument("--purge-after", dest="purge_after")
    p = sub.add_parser("doctor"); p.add_argument("--set-account", dest="set_account", metavar="LOGIN")
    p.add_argument("--host"); p.add_argument("--adopt-state", dest="adopt_state", action="store_true")
    p.add_argument("--engine", choices=["cli", "sdk"])
    return parser


COMMANDS = {"run": cmd_run, "resume": cmd_resume, "wait": cmd_wait, "result": cmd_result, "show": cmd_show,
            "status": cmd_status, "stop": cmd_stop, "tail": cmd_tail, "send": cmd_send, "interrupt": cmd_interrupt,
            "answer": cmd_answer, "approve": cmd_approve, "deny": cmd_deny, "pending": cmd_pending, "gc": cmd_gc,
            "models": cmd_models, "doctor": cmd_doctor}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_supervise"]:
        if os.fork() > 0:  # detach: the launcher exits so the supervisor is never anyone's zombie
            os._exit(0)
        start_watchdog(argv[1])
        supervise(argv[1], int(argv[2]), int(argv[3]) if len(argv) > 3 else None)
        return EXIT_OK
    try:
        args = make_parser().parse_args(argv)
        if not args.command:
            raise UsageError("a command is required: run, resume, wait, result, status, tail, send, interrupt, "
                             "answer, approve, deny, pending, stop, models, gc, doctor")
        if args.command == "run" and args.subagents is not None:
            args.subagents = args.subagents == "on"
        if args.command == "doctor" and args.adopt_state:
            # Adoption turns the guard off for good, so it never falls back to the default state directory.
            if not os.environ.get("COPILOT_DELEGATE_STATE"):
                raise StateError("set COPILOT_DELEGATE_STATE to the directory to adopt")
        else:
            guard_state()
        return COMMANDS[args.command](args)
    except UsageError as e:
        emit({"error": str(e), "kind": "usage"})
        return EXIT_USAGE
    except StateError as e:
        emit({"error": str(e), "kind": "state"})
        return EXIT_INTERNAL
    except Exception as e:  # report every other failure as JSON with exit 1, never a bare traceback
        emit({"error": f"{type(e).__name__}: {e}", "kind": "internal"})
        return EXIT_INTERNAL


if __name__ == "__main__":
    sys.exit(main())

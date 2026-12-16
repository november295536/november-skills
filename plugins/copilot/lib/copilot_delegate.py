"""copilot-delegate: run headless GitHub Copilot sessions (one model, one task each) in the background through the
Copilot SDK, each under a detached supervisor, and collect their results as files."""

import argparse
import faulthandler
import fcntl
import json
import lzma
import os
import platform
import re
import shlex
import shutil
import signal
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


def decision_timeout():
    """DECISION_TIMEOUT; tests lower it through the supervisor's environment."""
    return float(os.environ.get("COPILOT_DELEGATE_DECISION_TIMEOUT", DECISION_TIMEOUT))


def watchdog_seconds():
    """WATCHDOG_SECONDS; tests lower it through the supervisor's environment."""
    return float(os.environ.get("COPILOT_DELEGATE_WATCHDOG_SECONDS", WATCHDOG_SECONDS))


# --- constants ----------------------------------------------------------------------------------------------------

# Each replaces Copilot's stored login when set, so none may reach the runtime.
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_SDK_AUTH_TOKEN")
LARGE_BRIEF = 64 * 1024
INHERIT = {"model": "inherit", "effortLevel": "inherit", "contextTier": "inherit"}
# Read runs may use shell for reading; the line tells the model where that stops.
READ_SHELL_LINE = ("You may read with gh, aws and terraform. Do not push, publish, deploy, comment or change anything "
                   "remote; leave that to the caller.")
FOLLOWUP_PROMPT = ("Your previous turn ended without a final answer. Do not start over, make no further changes and "
                   "run no commands: only write your complete final answer now, in your final message, from the work "
                   "you have already done, in the format the original instructions asked for.")
# A follow-up starts only while at least this many seconds of the run's timeout are left.
FOLLOWUP_MIN_SECONDS = 60
# Variables that would point our own git calls at another repository or index.
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX")
# Alive (stop, settle and gc treat it as running); `wait` loops only while WAITABLE: a run waiting
# for the caller's answer or approval returns at once.
ACTIVE = ("starting", "running", "waiting_input", "waiting_approval")
WAITABLE = ("starting", "running")
RUN_MARKER = "COPILOT_DELEGATE_RUN"
LAUNCH_TIMEOUT = 30
# A supervisor still running this long after its run's deadline is ended by its watchdog (start_watchdog).
WATCHDOG_SECONDS = 6 * 3600
# The watchdog's timer stops while the machine sleeps: it is re-armed this often with the wall-clock time left.
WATCHDOG_REARM_SECONDS = 600

EXIT_OK, EXIT_INTERNAL, EXIT_RUN_FAILED, EXIT_USAGE, EXIT_RUNNING = 0, 1, 2, 3, 124

# Version of run.json this code writes and reads.
FORMAT_VERSION = 2


class UsageError(Exception):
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
    """Why this code must not settle or modify a run.json (written by another version), else None. An empty record
    is a run whose run.json is not written yet."""
    if not record:
        return None
    version = record.get("format_version", 1)
    if version != FORMAT_VERSION or record.get("engine") != "sdk":
        return f"written by another copilot-delegate version (format_version {version!r}): start a new run"
    return None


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

DEFAULTS = {"model": None, "effort": None, "tools": "auto", "cwd": None, "add_dirs": [], "isolate": False,
            "timeout": 3600, "schema": None}
LEVELS = ("read", "auto")
# Questions are always offered; one wait for every caller decision, an approval or a question.
ASK = True
DECISION_TIMEOUT = 600


def resolve_options(args):
    """The run's options from its flags, validated."""
    opts = dict(DEFAULTS)
    for key in DEFAULTS:
        value = getattr(args, key, None)
        if value is not None:
            opts[key] = list(value) if key == "add_dirs" else value
    if not opts["model"]:
        raise UsageError("--model is required")
    check_level(opts["tools"])
    if opts["schema"] == "":
        raise UsageError("--schema needs a file, not an empty path")
    if opts["schema"] is not None:
        try:
            opts["schema"] = structured.load_schema(opts["schema"])
        except structured.SchemaError as e:
            raise UsageError(f"--schema: {e}") from None
    opts["cwd"] = os.path.realpath(opts["cwd"] or os.getcwd())
    if not os.path.isdir(opts["cwd"]):
        raise UsageError(f"--cwd is not a directory: {opts['cwd']}")
    opts["add_dirs"] = [os.path.realpath(d) for d in opts["add_dirs"]]
    if opts["timeout"] <= 0:
        raise UsageError("--timeout must be positive")
    return opts


def check_level(level):
    if level not in LEVELS:
        raise UsageError("--tools must be read or auto")


# --- Prompt / env / settings ---------------------------------------------------------------------------------------

def compose_prompt(brief, run_dir, level):
    """The prompt (with the read line at `read`): very large briefs go to a file Copilot reads. Returns (prompt,
    inputs dir or None)."""
    text = (READ_SHELL_LINE + "\n\n" if level == "read" else "") + brief
    if len(text.encode()) <= LARGE_BRIEF:
        return text, None
    inputs = os.path.join(run_dir, "inputs")
    os.makedirs(inputs, exist_ok=True)
    path = os.path.join(inputs, "brief.md")
    with open(path, "w") as f:
        f.write(brief)
    short = (READ_SHELL_LINE + "\n\n" if level == "read" else "") + \
        f"Your full task is in the file {path}. Read it completely, then do it."
    return short, inputs


# Set over the caller's environment: no command waits on a key press or a prompt.
RUNTIME_FIXED = {"AWS_PAGER": "", "GH_PAGER": "cat", "PAGER": "cat", "GIT_PAGER": "cat", "GH_PROMPT_DISABLED": "1",
                 "GH_NO_UPDATE_NOTIFIER": "1", "COPILOT_BASH_PATH": "/bin/bash",
                 # The runtime otherwise captures a login shell's environment for tool commands: a profile could
                 # export a token or change PATH.
                 "COPILOT_DISABLE_LOGIN_SHELL_ENV": "1"}
# With `account` set, the shells' bash: the caller's token variables, which the runtime does not get, then bash.
SHELL_WRAPPER = "shell.sh"


def inside(path, roots):
    return any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def case_insensitive(path):
    """Whether the volume of the existing directory `path` ignores case (macOS by default): its case alias is it."""
    alias = path.swapcase()
    try:
        return alias != path and os.path.samefile(path, alias)
    except OSError:
        return False


def _path_key(path, fold):
    path = os.path.normcase(path)
    return path.casefold() if fold else path


def runtime_path(roots):
    """The plugin's bin/ first, then the caller's PATH without relative entries and entries inside `roots`, where
    the model could place a binary: the run's tmp always, the read roots at `read` only. A case alias of a root on a
    case-insensitive volume is that root."""
    real_roots = [(os.path.realpath(r), case_insensitive(os.path.realpath(r))) for r in roots]

    def in_a_root(e):
        real = os.path.realpath(e)
        return any(inside(_path_key(real, fold), [_path_key(r, fold)]) for r, fold in real_roots)
    keep = [e for e in os.environ.get("PATH", "").split(os.pathsep)
            if e and os.path.isabs(e) and not in_a_root(e)]
    return os.pathsep.join([os.path.join(engine_setup.PLUGIN, "bin"), *keep])


def build_runtime_env(home, tmpdir, run_id=None, roots=(), git=None, account=None, shell=None):
    """The caller's environment with the run's values over it. With `account` set the runtime gets no token
    variable (it would replace the checked login) and `shell`, the wrapper that gives them back to the shells, is
    its bash. The SDK adds COPILOT_HOME (the same home) and COPILOT_RUNTIME_PROCESS_FILE_LOGGING. `git`: the run's git
    config file at `read`, which also turns on the command-scope git hardening."""
    # Copilot's own settings (COPILOT_ALLOW_ALL and the like) come from the run, never from the caller.
    env = {k: v for k, v in os.environ.items()
           if k in TOKEN_VARS or not k.startswith(("COPILOT_", "GITHUB_COPILOT_"))}
    if account:
        for name in TOKEN_VARS:
            env.pop(name, None)
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("TERM", "xterm")
    if git:
        # git at read runs with exactly the run's config: none of the caller's GIT_* settings
        env = {k: v for k, v in env.items() if not k.startswith("GIT_")}
        env.update(sandbox_config.hardening_env(), GIT_CONFIG_GLOBAL=git)
    env.update({"NODE_DISABLE_COMPILE_CACHE": "1", "PATH": runtime_path([*roots, tmpdir]), "TMPDIR": tmpdir,
                "COPILOT_HOME": home, **RUNTIME_FIXED})
    if shell:
        env["COPILOT_BASH_PATH"] = shell
    if run_id:
        env[RUN_MARKER] = run_id
    else:
        env.pop(RUN_MARKER, None)
    if account:
        assert_runtime_env(env)
    return env


def write_shell_wrapper(path):
    """The shells' bash when `account` is set: exports the caller's token variables, then runs /bin/bash."""
    lines = ["#!/bin/bash"] + [f"export {name}={shlex.quote(os.environ[name])}" for name in TOKEN_VARS
                               if name in os.environ] + ['exec /bin/bash "$@"', ""]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines))
    return path


class TokenInEnv(Exception):
    pass


def assert_runtime_env(env):
    leaked = [name for name in TOKEN_VARS if name in env]
    if leaked:
        raise TokenInEnv(f"the runtime environment holds {', '.join(leaked)}; refusing to start the runtime (a token "
                         "would replace the Copilot login)")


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


def build_settings(agent_names):
    settings = {"includeCoAuthoredBy": False, "continueOnAutoMode": False, "autoUpdate": False}
    if agent_names:
        settings["subagents"] = {"agents": {n: dict(INHERIT) for n in agent_names}}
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


def stop_processes(collect, grace=None):
    """TERM what collect(table) returns (re-collected each round, so late children are caught), KILL whatever is
    left after `grace` seconds. A pid is signalled only while its start time still matches."""
    signalled = set()
    deadline = time.time() + (control.scaled(10) if grace is None else grace)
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

def read_text(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def tree_result(run_dir, top, pre, post_tree, warnings):
    """(files_changed, diff_file, post_tree) from the pre-run snapshot; problems go to `warnings`."""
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


def drop_secrets(run_dir):
    """Remove the files that may hold the caller's tokens; every terminal path calls it under the run lock."""
    for name in (RUNTIME_ENV, SHELL_WRAPPER):
        try:
            os.unlink(os.path.join(run_dir, name))
        except OSError:
            pass


def finalize(run_dir, stopped=False, timed_out=False, lost=False):
    """Write messages/answer, the post-run snapshot and summary.json from events.jsonl. Callers hold the run lock
    (finalize_once, settle)."""
    meta = read_json(os.path.join(run_dir, "run.json"))
    sup = read_json(os.path.join(run_dir, "supervisor.json"), {})
    o = meta["options"]
    drop_secrets(run_dir)
    events_file = os.path.join(run_dir, "events.jsonl")
    if not os.path.exists(events_file) and os.path.exists(events_file + ".xz"):
        events_file += ".xz"
    events = sdk_events.read_events(os.path.join(run_dir, "events.jsonl"))
    a = sdk_events.analyse_sdk(events, policy.removed_tools(o["tools"], meta.get("subagents", True), ASK))
    with open(os.path.join(run_dir, "messages.md"), "w") as f:
        f.write("\n\n".join(c for c in a["messages"] if c.strip()))
    with open(os.path.join(run_dir, "answer.md"), "w") as f:
        f.write(a["answer"])
    warnings = list(meta.get("warnings", []))
    top, pre = meta.get("snapshot_root"), sup.get("pre_tree")
    files_changed, diff_file, post_tree = tree_result(run_dir, top, pre, None, warnings)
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
        "run_id": meta["run_id"], "conversation_id": meta.get("conversation_id") or meta["run_id"],
        "turn": meta.get("conversation_seq", 0) + 1, "run_dir": run_dir, "state": state, "failure_reason": reason,
        "followup": followup, "error": errors[:5] or None, "model_requested": requested,
        "models_used": a["models"] or None,
        "model_fallback": fallback, "effort": o["effort"], "tools": o["tools"], "disabled_tools": a["disabled_tools"],
        "premium_requests": a["premium_total"], "usage": a["usage"], "tool_call_verdicts": a["calls"],
        "duration_s": round(time.time() - meta["created"], 1), "isolated": bool(meta.get("isolate_source")),
        "answer_file": os.path.join(run_dir, "answer.md"), "messages_file": os.path.join(run_dir, "messages.md"),
        "diff_file": diff_file, "apply_cmd": None, "undo_cmd": None, "pre_tree": pre, "post_tree": post_tree,
        "files_changed": files_changed, "tool_calls": a["tool_calls"], "commands": a["commands"],
        "denied": a["denied"], "subagents": a["subagents"], "session_uuid": meta.get("session_uuid"),
        "resumed": meta.get("resumed", False), "resumed_from": meta.get("resumed_from"),
        "concurrent_writers": meta.get("concurrent_writers", []), "cwd": meta["copilot_cwd"], "warnings": warnings,
        "sdk_version": meta.get("sdk_version"), "cli_version": meta.get("cli_version"),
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


def run_dirs():
    """Every run directory in runs/; other entries (a .DS_Store) are skipped."""
    d = runs_dir()
    names = sorted(os.listdir(d)) if os.path.isdir(d) else []
    return [os.path.join(d, n) for n in names if os.path.isdir(os.path.join(d, n))]


def concurrent_writers(top, own_run):
    """Other in-place, writing runs active on the same repository. A run with a summary has ended and is not read."""
    found = []
    for rdir in run_dirs():
        rid = os.path.basename(rdir)
        if os.path.exists(os.path.join(rdir, "summary.json")):
            continue
        meta = read_json(os.path.join(rdir, "run.json")) or {}
        if rid == own_run or "options" not in meta or meta.get("isolate_source") \
                or meta["options"]["tools"] == "read" or meta.get("snapshot_root") != top:
            continue
        if current_state(rdir)["state"] in ACTIVE:
            found.append(rid)
    return found


def current_state(run_dir):
    """The summary once the run has ended (settle decides), else `running` once its supervisor has recorded itself
    (`waiting_input` / `waiting_approval` with the pending question and approvals while the run waits for the caller),
    `starting` before."""
    summary = settle(run_dir)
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


def settle(run_dir):
    """The only place that decides that a run without a summary has ended; returns its summary, or None while it may
    be live. It is live while its lock is held: by its launcher from its creation until its supervisor has recorded
    itself (start_run hands the lock over), or by whoever writes its summary. Holding it, it re-reads the run's files:
    no summary and no live recorded supervisor means none exists or ever will, so it stops what the run may have left
    running and writes the summary. It never waits for a lock, so gc and send can call it under the gc lock."""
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
    fd = flock(os.path.join(run_dir, "lock"), blocking=False)
    if fd is None:
        return read_json(path)
    try:
        summary = read_json(path)
        meta = read_json(os.path.join(run_dir, "run.json"))
        sup = read_json(os.path.join(run_dir, "supervisor.json"), {})
        if summary or alive(sup.get("pid"), sup.get("start")):
            return summary
        rid = os.path.basename(run_dir)
        if meta is None and time.time() - os.path.getmtime(run_dir) < 60:
            return None  # `run` has created its lock but not taken it yet (flock opens the file, then locks it)
        if "options" not in (meta or {}):  # it never started a supervisor: nothing to stop or record
            drop_secrets(run_dir)
            return launch_failed
        # Also when no Copilot pid was recorded: the supervisor may have died right after starting it.
        root = (sup.get("copilot_pid"), sup.get("copilot_start"))
        groups = {root[0]} if alive(*root) else set()
        owned = {tuple(x) for x in sup.get("owned", [])} | {root}
        stop_processes(lambda table: owned_processes(table, owned, groups) | marked_processes(table, rid))
        stopped = os.path.exists(os.path.join(run_dir, "stop-requested"))
        return finalize(run_dir, stopped=stopped, lost=not stopped)
    finally:
        os.close(fd)


# --- conversations -------------------------------------------------------------------------------------------------
# An ID names a conversation. `send` to an ended run starts its next turn: a run of its own, which continues the
# conversation in the home (and, with --isolate, the clone) of its first turn, so it stays linear like the clone and
# the caller's tree. One lock keeps new turns and gc apart: `send` holds the gc lock from reading the latest turn
# until the new one is recorded and launched, gc while it decides on runs, not while it compresses streams or empties
# the trash. Whichever holds it sees every turn of the conversation, and none can start meanwhile, only end.

def gc_lock_path():
    os.makedirs(state_dir(), exist_ok=True)
    return os.path.join(state_dir(), "gc.lock")


def conversation_state(meta):
    """Copilot's own state for the run's conversation, under its COPILOT_HOME."""
    return os.path.join(meta["home"], "session-state", meta["session_uuid"])


def conversation_saved(meta):
    """Whether the run's conversation can be continued. The SDK runtime makes the state directory when it creates the
    session and writes events.jsonl there only once a message was sent; resuming it before fails ("Session not
    found")."""
    path = conversation_state(meta)
    return os.path.exists(os.path.join(path, "events.jsonl"))


def conversation_runs(uuid):
    """(run dir, run.json) of every run of a conversation: the run that started it and its resumes. A run.json names
    its conversation from its complete write on."""
    runs = []
    for rdir in run_dirs():
        m = read_json(os.path.join(rdir, "run.json")) or {}
        if m.get("session_uuid") == uuid:
            runs.append((rdir, m))
    return runs


def latest_turn(run_id):
    """(run dir of the conversation's latest turn, conversation ID). An ID names a conversation: `send` to an ended run
    adds a turn, a run of its own, and any turn's id resolves to the same conversation."""
    rdir = run_path(run_id)
    meta = read_json(os.path.join(rdir, "run.json")) or {}
    conv = meta.get("conversation_id") or run_id
    if meta.get("session_uuid") and not unknown_format(meta):
        runs = conversation_runs(meta["session_uuid"])
        if runs:
            rdir = max(runs, key=lambda r: r[1].get("conversation_seq", 0))[0]
    return rdir, conv


class TurnActive(Exception):
    """Another `send` started the conversation's next turn meanwhile: the message goes to that turn."""


def continue_source(rdir):
    """run.json of the conversation's latest turn `rdir`, checked under the gc lock, with the next turn's number.
    Every turn must have ended; a lost one is finalized here, stopping its Copilot. None may be pruned: gc dropped the
    conversation's state."""
    meta = read_json(os.path.join(rdir, "run.json")) or {}
    conv = meta.get("conversation_id") or os.path.basename(rdir)
    if unknown_format(meta):
        raise UsageError(f"run {conv} was {unknown_format(meta)}")
    runs = conversation_runs(meta["session_uuid"]) if meta.get("session_uuid") else []
    for _, m in runs:
        if unknown_format(m):
            raise UsageError(f"a turn of run {conv} was {unknown_format(m)}")
    pruned = [m["pruned"] for _, m in runs if m.get("pruned")]
    if pruned:
        raise UsageError(f"the conversation of run {conv} was pruned by gc on "
                         f"{datetime.fromtimestamp(min(pruned)).date().isoformat()}; its answer, summary and diff are "
                         "kept")
    if "options" not in meta or not meta.get("session_uuid"):
        raise UsageError(f"run {conv} has no conversation to continue (Copilot never started it)")
    if not os.path.isdir(meta["home"]):
        raise UsageError(f"the conversation of run {conv} no longer exists (gc removed its first turn)")
    if not os.path.isdir(meta["copilot_cwd"]):
        raise UsageError(f"the directory run {conv} worked in is gone: {meta['copilot_cwd']}")
    if not conversation_saved(meta):
        raise UsageError(f"run {conv} has no conversation to continue (Copilot saved none, or it was deleted)")
    for r, _ in runs:
        if current_state(r)["state"] in ACTIVE:
            raise TurnActive(r)
    latest = max((m.get("conversation_seq", 0) for _, m in runs), default=0)
    return dict(meta, conversation_id=conv, conversation_seq=latest + 1,
                first_ids=next_decision_ids(r for r, _ in runs))


def next_decision_ids(run_dirs):
    """{"a": n, "q": m}: the first approval and question numbers after every id the earlier turns used."""
    used = {"a": 0, "q": 0}
    for rdir in run_dirs:
        for e in sdk_events.read_events(os.path.join(rdir, "events.jsonl")):
            d = e.get("data") if e.get("type") in (sdk_events.APPROVAL, sdk_events.QUESTION) else None
            m = re.fullmatch(r"([aq])([0-9]+)", str((d or {}).get("id")))
            if m:
                used[m[1]] = max(used[m[1]], int(m[2]))
    return {k: n + 1 for k, n in used.items()}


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
    permissions = permissions_setting()  # a bad config fails before any other work
    opts = resolve_options(args)
    brief = read_brief(args)  # before any lock: stdin may be slow
    sdk = sdk_engine_for_run(permissions)
    if isinstance(sdk, int):
        return sdk
    if opts["tools"] == "read":
        sdk["read_paths"] = effective_read_paths()
    return start_run(opts, brief, sdk)


def effective_read_paths(home=None):
    """(realpaths, warnings) of `sandbox_read_paths`; a hard error is a UsageError (`read` exits 3)."""
    cfg = read_config()
    try:
        return sandbox_config.read_paths(cfg.get("sandbox_read_paths"), home or os.environ["HOME"])
    except sandbox_config.ConfigError as e:
        raise UsageError(f"user config: {e}") from None


def continue_conversation(run_id, message, permissions, request=None):
    """The conversation's next turn, with the run's options; only the message differs. Its latest turn is looked up
    again under the gc lock: gc may have removed the conversation meanwhile."""
    held = flock(gc_lock_path())
    try:
        source = continue_source(latest_turn(run_id)[0])
        opts = {k: source["options"].get(k, v) for k, v in DEFAULTS.items()}
        check_level(opts["tools"])
        # Only once the conversation is known to continue: this may start the engine's setup.
        sdk = sdk_engine_for_run(permissions)
        if isinstance(sdk, int):
            return sdk
        if opts["tools"] == "read":
            sdk["read_paths"] = effective_read_paths()
        return start_run(opts, message, sdk, dict(source, request=request), held)
    finally:
        os.close(held)


def sdk_engine_for_run(permissions):
    """The SDK engine's {eng, info, account, subagents, permissions}, or the exit code after printing that setup is
    needed."""
    eng = engine_setup.current()
    try:
        info = engine_setup.require_engine(eng)
    except engine_setup.SetupNeeded as e:
        emit(e.args[0])
        return EXIT_INTERNAL
    return {"eng": eng, "info": info, "account": expected_account(), "subagents": subagents_setting(),
            "permissions": permissions}


def start_run(opts, brief, sdk, resume=None, held=None):
    """`sdk`: the engine's {eng, info, account, read_paths}. `resume`: from continue_source; `held`: the gc lock it was
    checked under, released once this run is recorded and launched, or its setup failed and its directory is gone."""
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    run_dir = os.path.join(runs_dir(), run_id)
    os.makedirs(os.path.join(run_dir, "tmp"), mode=0o700)
    os.chmod(run_dir, 0o700)
    # The run lock, held from here on and handed over to the supervisor, which keeps it until it has recorded
    # itself, also if this launcher dies first: the run is live meanwhile (see settle).
    lease = flock(os.path.join(run_dir, "lock"))
    created = time.time()
    in_use = None
    launched = False
    try:
        write_json_atomic(os.path.join(run_dir, "run.json"), {"run_id": run_id, "created": created,
                                                              "format_version": FORMAT_VERSION, "engine": "sdk"})
        meta = prepare_run(opts, brief, run_id, run_dir, created, sdk, resume)
        log = open(os.path.join(run_dir, "supervisor.log"), "w")
        # The supervisor imports the SDK: the engine's Python, isolated, holding the engine in use (an inherited
        # shared lock, so gc keeps the engine) and with no token in its environment.
        in_use = engine_setup.acquire_in_use(sdk["eng"]["dir"])
        sup = subprocess.Popen([sdk["info"]["venv_python"], "-I", os.path.abspath(__file__), "_supervise", run_dir,
                                str(lease)],
                               stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                               pass_fds=(lease, in_use), env=supervisor_env(os.path.join(run_dir, "tmp")))
        launched = True
        log.close()
        if sup.wait(timeout=LAUNCH_TIMEOUT):  # the launcher forks the real supervisor and exits 0 at once
            raise RuntimeError(f"the supervisor failed to start; see {run_dir}/supervisor.log")
        wait_ready(run_dir)
        if resume and resume.get("request"):  # only once the turn runs: a retry after a failed launch tries again
            request = resume["request"]
            reply = {"accepted": True, "turn": meta["conversation_seq"] + 1}
            control.prepare(run_dir)
            control.write_atomic(control.receipt_path(run_dir, request["request_id"]),
                                 {"request_hash": control.request_hash(request), "reply": reply})
    except BaseException as e:
        if launched:  # a supervisor not yet ready honours the stop
            open(os.path.join(run_dir, "abandoned"), "w").close()
            open(os.path.join(run_dir, "stop-requested"), "w").close()
            # a supervisor sees the markers before its handoff (and ends) or has made ready: wait to tell which
            ready, deadline = os.path.join(run_dir, "ready"), time.time() + 2
            while isinstance(e, Exception) and os.path.exists(os.path.join(run_dir, "supervisor.json")) and \
                    time.time() < deadline and not (
                    os.path.exists(ready) or os.path.exists(os.path.join(run_dir, "summary.json"))):
                time.sleep(0.05)
            if isinstance(e, Exception) and os.path.exists(ready):
                raise RuntimeError(f"run {run_id} had already started, so it is stopped: "
                                   f"{e}") from e
            sup = read_json(os.path.join(run_dir, "supervisor.json"), {})
            if not alive(sup.get("pid"), sup.get("start")):
                drop_secrets(run_dir)  # no supervisor will finalize it; this launcher still holds the lock
        else:
            shutil.rmtree(run_dir, ignore_errors=True)
        raise
    finally:
        for fd in (lease, in_use):
            if fd is not None:
                os.close(fd)
        if held is not None:
            fcntl.flock(held, fcntl.LOCK_UN)

    out = {"run_id": meta["conversation_id"], "run_dir": run_dir, "session_uuid": meta["session_uuid"],
           "turn": meta["conversation_seq"] + 1, "state": "running", "warnings": meta["warnings"]}
    if resume and resume.get("request"):
        out.update(request_id=resume["request"]["request_id"], delivery="new turn")
    emit(out)
    return EXIT_OK


def wait_ready(run_dir):
    deadline = time.time() + LAUNCH_TIMEOUT
    check = time.time() + 0.5  # how often to look whether the recorded supervisor still lives (a ps call)
    while not os.path.exists(os.path.join(run_dir, "ready")):
        if os.path.exists(os.path.join(run_dir, "summary.json")) and not os.path.exists(os.path.join(run_dir, "ready")):
            sup, end = read_json(os.path.join(run_dir, "supervisor.json")) or {}, time.time() + 2
            while alive(sup.get("pid"), sup.get("start")) and time.time() < end:  # it restores and unlocks first
                time.sleep(0.05)
            raise RuntimeError(f"run {os.path.basename(run_dir)} stopped or failed before it started; see "
                               f"{run_dir}/supervisor.log")
        if time.time() > check:
            check, sup = time.time() + 0.5, read_json(os.path.join(run_dir, "supervisor.json"), {})
            if sup.get("pid") and not alive(sup["pid"], sup.get("start")) and \
                    not os.path.exists(os.path.join(run_dir, "ready")):
                raise RuntimeError(f"the supervisor ended before the run started; see {run_dir}/supervisor.log")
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


def prepare_run(opts, brief, run_id, run_dir, created, sdk, resume=None):
    """Everything before the supervisor starts: the clone, the run's home, git config and sandbox, run.json, and the
    runtime's environment in runtime-env.json (0600; the supervisor removes it once the runtime has started).
    `resume`: the conversation a new turn continues (continue_source). Writes and returns run.json."""
    warnings = []
    sid, resumed = str(uuid.uuid4()), False
    home = os.path.join(run_dir, "home")
    cwd, snapshot_root, isolate_source = opts["cwd"], git_toplevel(opts["cwd"]), None
    if resume:
        sid, resumed, home = resume["session_uuid"], True, resume["home"]
    with open(os.path.join(run_dir, "brief.md"), "w") as f:
        f.write(brief)

    if opts["isolate"]:
        if resume:  # continue in the earlier run's clone
            work, isolate_source = resume["snapshot_root"], resume["isolate_source"]
            rel = os.path.relpath(resume["copilot_cwd"], work)
        else:
            work = os.path.join(run_dir, "work")
            isolate_source, rel = make_clone(opts["cwd"], work)
        cwd, snapshot_root = os.path.normpath(os.path.join(work, rel)), work
        os.makedirs(cwd, exist_ok=True)  # git does not clone an empty cwd directory
        if has_submodules(isolate_source):
            warnings.append("submodules are not populated in the clone")
    elif snapshot_root and has_submodules(snapshot_root):
        warnings.append("changes inside submodules are not tracked; run with --cwd inside the submodule to track them")

    level = opts["tools"]
    runtime = os.environ.get("COPILOT_DELEGATE_RUNTIME") or sdk["info"]["runtime"]
    names = runtime_agent_names(runtime)
    if not names:
        warnings.append("built-in agent definitions not found: subagents may use their default models")
    agent_names = sorted(set(names + ["general-purpose"] + repo_agent_names(cwd)))
    prepare_home(home, build_settings(agent_names))
    prompt, inputs = compose_prompt(brief, run_dir, opts["tools"])
    add_dirs = opts["add_dirs"] + ([inputs] if inputs else [])
    tmpdir = os.path.join(run_dir, "tmp")
    state_path = os.path.join(home, "session-state", sid)
    roots = [cwd, *add_dirs]
    sandbox = read_paths = grants = gitconfig = None
    shell = write_shell_wrapper(os.path.join(run_dir, SHELL_WRAPPER)) if sdk["account"] else None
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
            readonly=[state_path, gitconfig, os.path.join(engine_setup.PLUGIN, "bin"), *([shell] if shell else []),
                      *read_paths, *grants],
            readwrite=[tmpdir])
    policy_roots = [*add_dirs, tmpdir, state_path, *([snapshot_root] if isolate_source else [])]
    # at auto the project's own tools (.venv/bin, node_modules/.bin) stay on PATH
    env = build_runtime_env(home, tmpdir, run_id, [cwd, *policy_roots] if level == "read" else (), git=gitconfig,
                            account=sdk["account"], shell=shell)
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
            "account": sdk["account"], "subagents": sdk["subagents"], "permissions": sdk["permissions"],
            "runtime": runtime,
            "pin": {k: pin[k] for k in ("sdk", "cli", "protocol")},
            "policy_roots": policy_roots,
            "sandbox": sandbox, "sandbox_read_paths": read_paths, "sandbox_git_grants": grants,
            "concurrent_writers": writers, "warnings": warnings, "session_uuid": sid, "resumed": resumed,
            "resumed_from": resume["run_id"] if resume else None,
            "conversation_id": resume["conversation_id"] if resume else run_id,
            "conversation_seq": resume["conversation_seq"] if resume else 0,
            "first_ids": resume["first_ids"] if resume else None}
    write_json_atomic(os.path.join(run_dir, "run.json"), meta)
    return meta


RUNTIME_ENV = "runtime-env.json"
# How often `wait` reads its runs' state files: cheap, and how late it can report a run that ended.
WAIT_POLL = 0.2


def wait_for(targets, seconds):
    """Waits until one of the runs (dir, conversation ID) has ended or waits for the caller. An ended run prints its
    end report; otherwise its state as JSON (the first run's on timeout), with several runs also `runs`. A run
    waiting for the caller comes before one that has ended, so repeating a wait reaches every waiting run."""
    deadline = time.time() + float(seconds)
    while True:
        states = [(current_state(d), conv) for d, conv in targets]
        ready = next((x for x in states if x[0]["state"] in ACTIVE and x[0]["state"] not in WAITABLE), None) or \
            next((x for x in states if x[0]["state"] not in WAITABLE), None)
        timed_out = ready is None and time.time() >= deadline
        if ready is not None or timed_out:
            st, conv = ready or states[0]
            if ended(st):
                sys.stdout.write(end_report(st, conv))
                return exit_for(st)
            out = dict(st, run_id=conv)
            if len(targets) > 1:
                out["runs"] = [{"run_id": c, "state": x["state"]} for x, c in states]
            emit(out)
            return EXIT_RUNNING if timed_out else exit_for(st)
        time.sleep(min(WAIT_POLL, max(0, deadline - time.time())))


def ended(st):
    return st["state"] not in ACTIVE and st["state"] != "unknown"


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


def kilo(n):
    n = n or 0
    return f"{round(n / 1000)}k" if n >= 1000 else str(n)


def end_report(summary, conv):
    """What a Claude Code subagent notification carries, plus usage and tool-call counts (design.md, End report)."""
    u, c = summary.get("usage"), summary.get("tool_call_verdicts")
    head = f"run_id: {conv}   state: {summary['state']}"
    if summary.get("failure_reason"):
        head += f"   failure_reason: {summary['failure_reason']}"
    # Absent from runs of older versions and runs that never started; zeros would read as a run that did nothing.
    usage = "not recorded" if u is None else (f"{kilo(u.get('input_tokens'))} in "
                                              f"({kilo(u.get('cached_tokens'))} cached) · "
                                              f"{kilo(u.get('output_tokens'))} out")
    calls = "not recorded" if c is None else f"{c.get('allowed', 0)} allowed, {c.get('denied', 0)} denied"
    lines = [head, f"usage: {usage} · {round(summary.get('duration_s') or 0)} s", f"tool calls: {calls}"]
    if summary.get("isolated"):
        lines.append(f"patch: {summary.get('diff_file') or 'none'}")
    details = os.path.join(summary["run_dir"], "summary.json")
    if os.path.exists(details):  # a run that never launched has none
        lines.append(f"details: {details}")
    lines += ["---", read_text(summary.get("answer_file") or "").rstrip("\n")]
    return "\n".join(lines) + "\n"


# How long `wait` waits by default: below the 10 minutes Claude Code's Bash tool holds a command.
WAIT_SECONDS = 540


def cmd_wait(args):
    """`wait ID… [SECS]`: the last word that is a number and not a run id is the timeout."""
    words, seconds = list(args.runs), float(WAIT_SECONDS)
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
    targets = []
    for w in words:
        t = latest_turn(w)
        if t[0] not in [d for d, _ in targets]:
            targets.append(t)
    return wait_for(targets, seconds)


# How many of the latest events `status` shows while a run is active.
STATUS_EVENTS = 20


def cmd_status(args):
    """Exits as `wait` would: 0 done, 2 failed, 3 invalid, 124 still active."""
    rdir, conv = latest_turn(args.run)
    st = current_state(rdir)
    if ended(st):
        sys.stdout.write(end_report(st, conv))
        return exit_for(st)
    out = dict(st, run_id=conv)
    if st["state"] in ACTIVE:
        events = sdk_events.tail(sdk_events.read_events(os.path.join(rdir, "events.jsonl")))["events"]
        out.update(progress=read_json(os.path.join(rdir, "progress.json")), events=events[-STATUS_EVENTS:])
    emit(out)
    return exit_for(st)


def cmd_stop(args):
    run_dir, conv = latest_turn(args.run)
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
    emit({"run_id": conv, "state": st["state"]})
    return EXIT_RUNNING if st["state"] in ACTIVE else EXIT_OK


# --- control: send, decide -----------------------------------------------------------------------------------------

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


def control_command(rdir, payload, request_id=None):
    """Deliver one request to the run's supervisor; (request id, reply, state). The receipt comes first, so a retry
    after the run ended still gets its stored reply. NotActive for a run that is not active; NoReply after no
    reply."""
    rid = request_id if request_id is not None else uuid.uuid4().hex
    if not control.REQUEST_ID.fullmatch(rid):
        raise UsageError("--request-id takes 1 to 64 of A-Z a-z 0-9 . _ -")
    meta = read_json(os.path.join(rdir, "run.json")) or {}
    if unknown_format(meta):
        raise UsageError(f"run {os.path.basename(rdir)} was {unknown_format(meta)}")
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
        raise NotActive(f"run {meta.get('conversation_id') or os.path.basename(rdir)} is not active (state {state})",
                        rdir, state)
    return rid, got[1], state


class NotActive(UsageError):
    def __init__(self, message, rdir, state):
        super().__init__(message)
        self.rdir, self.state = rdir, state


def recorded_resolution(rdir, payload):
    """An ended run's resolution of the question or approval `payload` names, from its events: a late decision is
    "already resolved", as it would have been while the run was active. None when the id is not found."""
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


SETTLE_SECONDS = 30  # a closing turn writes its summary within this


def settled(rdir):
    """Whether the turn, its inbox closed, ends within SETTLE_SECONDS."""
    deadline = time.monotonic() + SETTLE_SECONDS
    while current_state(rdir)["state"] in ACTIVE:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def delivered(rdir, request):
    """(turn, reply) of the conversation's turn that holds this request's receipt, newest turn first, or None. A
    refusal at a turn's close is no delivery: the next turn took the message."""
    meta = read_json(os.path.join(rdir, "run.json")) or {}
    runs = conversation_runs(meta["session_uuid"]) if meta.get("session_uuid") else [(rdir, meta)]
    turns = [r for r, _ in sorted(runs, key=lambda r: r[1].get("conversation_seq", 0), reverse=True)]
    try:
        for turn in turns:
            reply = control.receipt(turn, request["request_id"], control.request_hash(request))
            if reply is not None and reply.get("reason") != control.RUN_ENDED:
                return turn, reply
    except control.Mismatch:
        raise UsageError(f"request id {request['request_id']} was used for another request") from None
    return None


def cmd_send(args):
    """Queued while the run is live (`--now` interrupts its turn), else a new turn of the same conversation."""
    permissions = permissions_setting()  # a bad config fails before any other work
    if args.message is None and args.prompt_file is None:
        raise UsageError("send needs a message: an argument, or --prompt-file F|-")
    if args.message is not None and args.prompt_file is not None:
        raise UsageError("send takes the message as an argument or --prompt-file, not both")
    message = read_message(args.prompt_file) if args.prompt_file is not None else args.message
    if not message.strip():
        raise UsageError("the message is empty")
    payload = {"type": "interrupt", "mode": None, "prompt": message} if args.now else \
        {"type": "send", "mode": "enqueue", "prompt": message}
    rid = args.request_id if args.request_id is not None else uuid.uuid4().hex
    if not control.REQUEST_ID.fullmatch(rid):
        raise UsageError("--request-id takes 1 to 64 of A-Z a-z 0-9 . _ -")
    request = dict(payload, request_id=rid)
    for _ in range(3):  # a turn another `send` starts meanwhile takes the message
        rdir, conv = latest_turn(args.run)
        found = delivered(rdir, request)
        if found:
            turn, reply = found
            out = {"run_id": conv, "request_id": rid, "accepted": bool(reply.get("accepted", True)),
                   "delivery": "new turn" if "turn" in reply else "interrupted" if args.now else "queued",
                   "state": current_state(turn)["state"]}
            out.update({k: reply[k] for k in ("turn", "queued") if k in reply})
            return control_exit(out, reply)
        try:
            rid, reply, state = control_command(rdir, payload, rid)
        except NoReply as e:
            emit({"run_id": conv, "request_id": e.rid, "state": e.state, "kind": "internal",
                  "error": f"the run's supervisor did not reply within {control_timeout():g} s; retry with "
                           f"--request-id {e.rid}"})
            return EXIT_INTERNAL
        except NotActive:
            reply = None
        if reply is None or reply.get("reason") == control.RUN_ENDED:  # it ended first: the next turn takes it
            try:
                return continue_conversation(args.run, message, permissions, request)
            except TurnActive as e:
                if control.closed(e.args[0]) and not settled(e.args[0]):
                    emit({"run_id": conv, "request_id": rid, "state": current_state(e.args[0])["state"],
                          "kind": "internal", "error": f"the run's last turn is still closing after "
                                                       f"{SETTLE_SECONDS:g} s; send again"})
                    return EXIT_INTERNAL
                continue
        out = {"run_id": conv, "request_id": rid, "accepted": bool(reply.get("accepted", True)),
               "delivery": "interrupted" if args.now else "queued", "queued": reply.get("queued"), "state": state}
        return control_exit(out, reply)
    raise UsageError(f"run {conv} keeps starting new turns: send again")


DECISIONS = ("approve", "deny", "answer")
DECISION_ID = re.compile(r"[aq][0-9]+")


def cmd_decide(args):
    """approve or deny a pending permission (aN), answer a question (qN)."""
    qid, verdict, text = args.qid, args.verdict, args.text
    if not DECISION_ID.fullmatch(qid):
        raise UsageError(f"not a decision id: {qid} (a permission is aN, a question qN)")
    if qid.startswith("q") and verdict != "answer":
        raise UsageError(f"{qid} is a question: decide {args.run} {qid} answer TEXT")
    if qid.startswith("a") and verdict == "answer":
        raise UsageError(f"{qid} is a permission: decide {args.run} {qid} approve|deny")
    if verdict == "approve" and text is not None:
        raise UsageError("approve takes no text")
    if verdict == "answer" and text is None:
        raise UsageError("answer needs TEXT, or - to read it from stdin")
    if text == "-":
        text = read_message("-").rstrip("\r\n")  # a heredoc or echo ends with a newline the choices lack
    rdir, conv = latest_turn(args.run)
    if verdict == "answer":
        if not text.strip():
            raise UsageError("the answer is empty")
        payload = {"type": "answer", "id": qid, "text": text}
        q = current_state(rdir).get("question") or {}
        if q.get("id") == qid and text in (q.get("choices") or []):  # a listed choice is answered as that choice
            payload = {"type": "answer", "id": qid, "choice": q["choices"].index(text) + 1}
        elif q.get("id") == qid and q.get("choices") and q.get("allow_freeform") is False:
            raise UsageError(f"{qid} takes one of its choices: {', '.join(q['choices'])}")
        return decision_command(rdir, conv, payload, {"answered": True, "question_id": None})
    payload = {"type": verdict, "id": qid}
    if text is not None:
        payload["reason"] = text
    return decision_command(rdir, conv, payload, {"approval_id": None, "verdict": verdict})


def decision_command(rdir, conv, payload, out):
    """Deliver one decision to the run's supervisor; the reply's fields fill `out`. Exit 3 when the run is not active
    or the supervisor refused it (no such question or approval, a wrong choice, already resolved)."""
    try:
        _, reply, state = control_command(rdir, payload)
    except NotActive as e:
        late = recorded_resolution(e.rdir, payload)
        if late is None:
            raise
        emit({"run_id": conv, **late, "state": e.state, "kind": "usage"})
        return EXIT_USAGE
    except NoReply as e:
        emit({"run_id": conv, "state": e.state, "kind": "internal",
              "error": f"the run's supervisor did not reply within {control_timeout():g} s; the decision may still "
                       f"be applied: check status {conv} before retrying"})
        return EXIT_INTERNAL
    if reply.get("accepted", True):
        out.update({k: reply.get(k) for k in out if k in reply}, state=state)
        emit({"run_id": conv, **out})
        return EXIT_OK
    fields = {k: v for k, v in reply.items() if k not in ("accepted", "reason")}
    if reply.get("reason") != "refused":
        fields["error"] = f"not accepted: {reply.get('reason')}"
    emit({"run_id": conv, **fields, "state": state, "kind": "usage"})
    return EXIT_USAGE


def cmd_gc(args):
    """Prune what is past --older-than (drop what serves only a live run or resuming it, keep the record), delete
    whole what is past --purge-after. A pass holds gc-pass.lock throughout, which keeps other gc passes out, and the gc
    lock (see the resume section) while it decides on runs. Compression and emptying the trash are slow and come after
    releasing the gc lock: nothing but gc reads a marked run's events.jsonl or anything in trash/ (a run's supervisor,
    which compresses its stream when the run ends, has exited before gc touches the run)."""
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
            compress = gc_runs(gc_records(), older, purge, int(now), out)
        finally:
            os.close(held)
        for rdir in compress:
            try:
                out["freed_bytes"] += compress_stream(rdir)
            except (OSError, lzma.LZMAError) as e:
                out["warnings"].append(f"could not compress {rdir}/events.jsonl ({e}); the next gc tries again")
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
    """Every run in runs/ as classify_runs takes it (state unknown until settled, unless it has ended)."""
    return [gc_record(rdir) for rdir in run_dirs()]


def gc_record(rdir):
    # summary.json first: a run.json read after it is complete. A marked run ended before it was marked.
    summary = read_json(os.path.join(rdir, "summary.json"))
    meta = read_json(os.path.join(rdir, "run.json")) or {}
    return {"id": os.path.basename(rdir), "dir": rdir, "meta": meta, "summary": summary,
            "born": meta.get("created") or os.path.getmtime(rdir),
            "state": "ended" if summary or meta.get("pruned") else "unknown"}


def gc_runs(records, older, purge, now, out):
    """Per group of runs. The runs of a group past the prune age that may be live are settled (a lost run is
    finalized, so its summary is written before anything is dropped); younger ones are left as they are. A whole
    group leaves runs/ in one rename per run into trash/, the run that started the conversation first, so a gc stopped
    half-way leaves only whole runs there, none of them resumable. A pruned group is marked first, then trimmed: a gc
    stopped half-way leaves marked runs, which the next one finishes. Nothing in runs/ refers to trash/: empty_trash
    needs no lock. Returns the run directories whose events.jsonl is to compress."""
    compress, table = [], None
    for runs in group_runs(records):
        # A directory without run.json is one of ours whose launch died first.
        foreign = [r["id"] for r in runs if unknown_format(r["meta"])]
        if foreign:
            out["warnings"].append(f"left alone, written by another copilot-delegate version (remove them by hand "
                                   f"when no longer needed): {', '.join(foreign)}")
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
        outcome = classify_runs(runs, older, purge)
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


# What a prune drops from a run's directory (its events.jsonl is compressed instead), besides its home outside
# HOME_KEPT, the model's own files in the home's session-state/<uuid>/.
RUN_DROPPED = ("tmp", "work", "work.tmp", "caller-dirty.patch", "events.jsonl.xz.tmp", RUNTIME_ENV, SHELL_WRAPPER,
               "control",
               "progress.json", "waiting.json")
HOME_KEPT = ("files", "checkpoints", "research", "plan.md")


def group_runs(runs):
    """gc's groups of runs (dicts with `id` and `meta`, its run.json): a conversation's runs together - the one that
    started it holds the home and clone they all use - and every other run alone."""
    groups = {}
    for r in runs:
        groups.setdefault(r["meta"].get("session_uuid") or r["id"], []).append(r)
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
    # A conversation's own clone can hold the only copy of its changes. A run without a summary here was marked, so
    # it was found tracked before.
    if any(r["meta"].get("isolate_source") for r in runs) and any(r["summary"] and untracked(r["summary"])
                                                                  for r in runs):
        return "kept_whole"
    return "prune"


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
    """Replace an ended run's events.jsonl by its .xz (written to <name>.xz.tmp first, so a .xz is always complete).
    A .xz.tmp found there is deleted first and never written through, and one this call wrote is deleted when it
    fails. Returns the bytes saved: none without a stream or its run directory."""
    saved = compress_file(rdir, "events.jsonl")
    repoint_events_file(rdir)
    return saved


def repoint_events_file(rdir):
    """Keep a summary's events_file naming a file that exists once its stream is compressed."""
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


# --- SDK engine calls (models, doctor) --------------------------------------------------------------------------------

SDK_ENGINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sdk_engine.py")
# End-to-end bound of one `models` or doctor check, stopping the runtime included.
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

    def __init__(self, reason, message, auth=None):
        super().__init__(message)
        self.reason, self.auth = reason, auth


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
            env = build_runtime_env(home, tmpdir, account=account)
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
            raise EngineFailed(reply.get("failure_reason") or "copilot_error", error, reply.get("auth"))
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


def models_cache_key(auth, eng):
    """The login the runtime reported and the engine: a cache is served only to the same login."""
    return {"host": norm_host(auth.get("host")), "login": str(auth.get("login")).lower(), "engine": eng["hash"]}


def fresh_models_cache(path, eng):
    """The cache when it is well formed, fresh and of this engine, else None; its login is checked by the caller."""
    try:
        cached = read_json(path)
    except (OSError, ValueError):
        return None
    if not (isinstance(cached, dict) and isinstance(cached.get("key"), dict)
            and cached["key"].get("engine") == eng["hash"] and isinstance(cached.get("fetched"), (int, float))
            and isinstance(cached.get("models"), list) and all(isinstance(m, dict) for m in cached["models"])):
        return None
    return cached if time.time() - cached["fetched"] < MODELS_TTL else None


def cmd_models(args):
    eng = engine_setup.current()
    try:
        info = engine_setup.require_engine(eng)
    except engine_setup.SetupNeeded as e:
        emit(e.args[0])
        return EXIT_INTERNAL
    account = expected_account()
    cache = os.path.join(state_dir(), "models-sdk.json")
    try:
        cached = None if args.refresh else fresh_models_cache(cache, eng)
        if cached is not None:
            # Served only once the runtime confirms the login it was listed for.
            reply = sdk_call("check", eng, info, account)
            if cached["key"] == models_cache_key(reply["auth"], eng):
                emit({"models": cached["models"], "cached_at": cached["fetched"], "source": "sdk", "cached": True})
                return EXIT_OK
        reply = sdk_call("models", eng, info, account)
    except EngineFailed as e:
        emit({"error": str(e), "failure_reason": e.reason, "kind": "engine"})
        return EXIT_RUN_FAILED
    key = models_cache_key(reply["auth"], eng)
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

def read_config():
    try:
        cfg = read_json(config_path(), {})
    except ValueError as e:
        raise UsageError(f"{config_path()} is not valid JSON ({e})") from None
    if not isinstance(cfg, dict):
        raise UsageError(f"{config_path()} is not a JSON object")
    return cfg


def expected_account():
    """The account runs must use ({host, login} from the user config), or None: Copilot's own login then."""
    account = read_config().get("account")
    return account if isinstance(account, dict) else None


def subagents_setting():
    """The `subagents` setting: whether Copilot may start subagents (default on)."""
    value = read_config().get("subagents", True)
    if not isinstance(value, bool):
        raise UsageError(f"`subagents` in {config_path()} must be true or false")
    return value


def permissions_setting():
    """The `permissions` setting: the user's deny, ask and allow lists (all empty by default)."""
    try:
        return policy.check_permissions(read_config().get("permissions", {}))
    except ValueError as e:
        raise UsageError(f"{config_path()}: {e}") from None


def plugin_version():
    meta = read_json(os.path.join(engine_setup.PLUGIN, ".claude-plugin", "plugin.json"), {}) or {}
    return meta.get("version")


def outside_plugin(name):
    """Where `name` resolves on PATH when that is not this plugin's bin/, else None."""
    found = shutil.which(name)
    if found and os.path.realpath(found) != os.path.realpath(os.path.join(engine_setup.PLUGIN, "bin", name)):
        return found
    return None


def doctor_engine(problems):
    """The engine section; an engine that cannot run is a problem."""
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
    cli = {"pinned": pin.get("cli"), "path": None}
    usable = None
    supported = eng["platform"] in (pin.get("runtime_manifest_sha256") or {})
    if not supported:
        problems.append(f"no pinned Copilot runtime for {eng['platform']}: copilot-delegate supports macOS only")
    if st["complete"]:
        info = st["engine"]
        cli["path"] = info["runtime"]
        in_use = engine_setup.acquire_in_use(eng["dir"])
        try:
            got = engine_setup.probe(info["venv_python"], engine_setup.step_env())
            sdk["installed"] = got.get("sdk")
            mismatched = [k for k in ("sdk", "protocol", "cli") if got.get(k) != pin.get(k)]
            if mismatched:
                problems.append(f"the engine's SDK reports {', '.join(f'{k} {got.get(k)!r}' for k in mismatched)}, "
                                f"unlike the pin; remove {eng['dir']} and run copilot-delegate-setup --wait")
            else:
                usable = info
        except (engine_setup.SetupFailed, OSError, ValueError, subprocess.TimeoutExpired) as e:
            problems.append(f"the engine does not work ({e}); remove {eng['dir']} and run copilot-delegate-setup "
                            "--wait")
        finally:
            os.close(in_use)
        if not os.access(info["runtime"], os.X_OK):
            problems.append(f"the pinned runtime {info['runtime']} is not executable")
    elif st["installing"]:
        problems.append("the engine is being installed; retry shortly")
    elif st["setup_failed"]:
        f = st["setup_failed"]
        problems.append(f"engine setup failed (attempt {f.get('attempts')}: {f.get('error')}); see {st['log']}; "
                        "retry with copilot-delegate-setup --wait")
    elif supported:
        problems.append("the engine is not installed; run copilot-delegate-setup --wait")
    return out, (sdk, cli), eng, usable


def cmd_doctor(args):
    permissions = permissions_setting()  # a bad config fails before any other diagnostics, as in run
    problems, warnings = [], []
    out = {"ok": False, "python": {"executable": sys.executable, "version": platform.python_version()},
           "plugin_version": plugin_version(), "permissions": permissions}
    eng, versions, current_eng, usable = doctor_engine(problems)
    out["engine"] = eng
    out["sdk"], out["cli"] = versions or ({"pinned": None, "installed": None}, {"pinned": None, "path": None})
    account = expected_account()
    out["account"] = {"expected": account, "in_use": None}
    # Without an account the runtime inherits them and authenticates with one.
    out["env"] = {"refused_present": [v for v in TOKEN_VARS if v in os.environ] if account else []}
    try:
        build_runtime_env(os.path.join(state_dir(), "models-home"), tempfile.gettempdir(), account=account)
    except TokenInEnv as e:
        problems.append(str(e))
    out["runtime"] = None
    sandboxable = sandbox_config.platform_supported()
    host_support = None
    if usable:
        try:
            reply = sdk_call("check", current_eng, usable, account, {"host_support": sandboxable})
            out["runtime"] = {"version": reply["status"]["version"], "protocol": reply["status"]["protocol"],
                              "auth": reply["auth"]}
            out["account"]["in_use"] = {"login": reply["auth"].get("login"), "host": reply["auth"].get("host")}
            host_support = reply.get("host_support")
        except EngineFailed as e:
            out["runtime"] = {"failure_reason": e.reason, "error": str(e)}
            if e.auth:  # the gate refused the login, which is still the one in use
                out["account"]["in_use"] = {"login": e.auth.get("login"), "host": e.auth.get("host")}
            problems.append(f"the runtime check failed ({e.reason}): {e}")
        except UsageError as e:
            problems.append(f"the runtime check could not start: {e}")
    out["platform"] = {"system": sys.platform, "machine": platform.machine(), "runtime": engine_setup.runtime_platform()}
    out["sandbox"] = doctor_sandbox(sandboxable, host_support, problems, warnings)
    found = outside_plugin("copilot-delegate")
    if found:
        warnings.append(f"`copilot-delegate` on PATH is {found}, not this plugin's")
    out.update(ok=not problems, problems=problems, warnings=warnings)
    emit(out)
    return EXIT_OK if not problems else EXIT_INTERNAL


def doctor_sandbox(sandboxable, host_support, problems, warnings):
    """{supported, features, read_paths, git_grants} for the `read` sandbox; git_grants for the current directory."""
    out = {"supported": None, "features": None, "read_paths": None, "git_grants": None}
    if not sandboxable:
        problems.append(f"the read sandbox supports macOS only; on {sys.platform} `--tools read` runs refuse to start")
        out["supported"] = False
    elif host_support is not None:
        try:
            sandbox_config.check_host_support(host_support)
            out["supported"] = True
        except sandbox_config.Unsupported as e:
            out["supported"] = False
            problems.append(str(e))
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


def supervise(run_dir, lease):
    ctx = {"lease": lease}
    try:
        _supervise(run_dir, ctx)
    except Exception as e:  # any supervisor failure must still stop Copilot and end in a summary
        with open(os.path.join(run_dir, "stderr.log"), "a") as f:
            f.write(f"\ncopilot-delegate supervisor error: {type(e).__name__}: {e}\n")
        # Also before Copilot was recorded: it carries the marker from its start. Not recorded itself yet, it still
        # holds the run lock (the lease) and writes the summary under it, so nobody else finds the run lost meanwhile.
        rid = os.path.basename(run_dir)
        stop_processes(lambda table: (ctx["collect"](table) if "collect" in ctx else set())
                       | marked_processes(table, rid))
        finalize_once(run_dir, held="lease" in ctx)
        release_lease(ctx)
        raise
    compress_ended_stream(run_dir)


def compress_ended_stream(run_dir):
    """Once a run has its summary nothing reads its events.jsonl again: keep it as its .xz, as gc does for a pruned
    run. A failure leaves the stream for gc to compress when it prunes the run."""
    try:
        compress_stream(run_dir)
    except (OSError, lzma.LZMAError) as e:
        print(f"copilot-delegate: could not compress {run_dir}/events.jsonl ({e}); gc compresses it when it prunes "
              "the run", file=sys.stderr)


def release_lease(ctx):
    """Give up the run lock the launcher handed over (start_run), once this supervisor has recorded itself, or has
    written the summary after failing before that."""
    if "lease" in ctx:
        fcntl.flock(ctx["lease"], fcntl.LOCK_UN)
        os.close(ctx.pop("lease"))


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
    # a signal that comes during the check is held until ready exists (the watchdog's thread blocks them too): the
    # run has then started and stops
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
            sup["pre_tree"] = snapshot(top)
        except RuntimeError as e:
            meta["warnings"].append(f"pre-run snapshot failed: {e}")
            write_json_atomic(os.path.join(run_dir, "run.json"), meta)
    write_json_atomic(sup_path, sup)
    if stop_wanted() or os.path.exists(os.path.join(run_dir, "summary.json")):
        finalize_once(run_dir, stopped=True)
        return
    supervise_sdk(run_dir, ctx, meta, sup, sup_path, stop_wanted)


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
            "subagents": meta.get("subagents", True), "permissions": meta.get("permissions"),
            "add_dirs": meta["add_dirs"],
            "disabled_servers": BUILTIN_MCP_SERVERS,
            "sandbox": meta["sandbox"], "deadline": meta["created"] + o["timeout"],
            "prompt": meta["prompt"], "gate_timeout": sdk_call_timeout(), "resume": bool(meta.get("resumed")),
            "followup_prompt": FOLLOWUP_PROMPT, "followup_min": followup_min_seconds(), "ask": ASK,
            "ask_timeout": decision_timeout(), "approval_timeout": decision_timeout(), "schema": o.get("schema"),
            "first_ids": meta.get("first_ids")}


# The runtime's built-in MCP servers (configSource builtin), disabled on every run.
BUILTIN_MCP_SERVERS = ["github-mcp-server"]


def supervise_sdk(run_dir, ctx, meta, sup, sup_path, stop_wanted):
    """The SDK engine's run: sdk_engine.supervise drives the session; this side keeps supervisor.json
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
    """After a run's first turn: "send" when the turn alone would leave the run failed/no_answer and it changed no
    files, with at least the follow-up minimum of the timeout left; "insufficient time" when less is left; else None.
    A stop or the deadline is the engine's to act on, and only when a follow-up is wanted."""
    o = meta["options"]
    a = sdk_events.analyse_sdk(sdk_events.read_events(os.path.join(run_dir, "events.jsonl")))
    if sdk_events.decide_state_sdk(a, None) != ("failed", "no_answer"):
        return None
    top, pre = meta.get("snapshot_root"), sup.get("pre_tree")
    # With --schema the follow-up carries the schema, so changed files do not stand in for the answer. Unknown
    # changes count as none, as in finalize.
    if top and pre and o.get("schema") is None:
        try:
            if tree_changes(top, pre, snapshot(top)):
                return None
        except RuntimeError:
            pass
    if meta["created"] + o["timeout"] - time.time() < followup_min_seconds():
        return "insufficient time"
    return "send"


# --- CLI -----------------------------------------------------------------------------------------------------------

class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(message)


def add_run_options(p):
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--tools", choices=LEVELS)
    p.add_argument("--cwd")
    p.add_argument("--add-dir", dest="add_dirs", action="append")
    p.add_argument("--isolate", action="store_const", const=True)
    p.add_argument("--timeout", type=int)
    p.add_argument("--prompt-file", dest="prompt_file")
    p.add_argument("--schema")


def make_parser():
    parser = Parser(prog="copilot-delegate", description="Run headless Copilot sessions in the background.")
    sub = parser.add_subparsers(dest="command", parser_class=Parser)
    add_run_options(sub.add_parser("run", help="start a run; prints its ID"))
    p = sub.add_parser("wait", help="until a run ends or needs a decision")
    p.add_argument("runs", nargs="*", metavar="ID")
    p = sub.add_parser("status", help="progress and decisions; the end report once ended")
    p.add_argument("run", metavar="ID")
    p = sub.add_parser("decide", help="approve, deny or answer a pending decision")
    p.add_argument("run", metavar="ID"); p.add_argument("qid", metavar="QID")
    p.add_argument("verdict", choices=DECISIONS); p.add_argument("text", nargs="?", metavar="TEXT")
    p = sub.add_parser("send", help="message a run; continues an ended one")
    p.add_argument("run", metavar="ID"); p.add_argument("message", nargs="?")
    p.add_argument("--prompt-file", dest="prompt_file"); p.add_argument("--now", action="store_true")
    p.add_argument("--request-id", dest="request_id")
    p = sub.add_parser("stop", help="stop a run"); p.add_argument("run", metavar="ID")
    p = sub.add_parser("models", help="the models the account can use")
    p.add_argument("--refresh", action="store_true")
    p = sub.add_parser("gc", help="remove old runs")
    p.add_argument("--older-than", dest="older_than", type=float, default=7)
    p.add_argument("--purge-after", dest="purge_after")
    sub.add_parser("doctor", help="check the setup")
    return parser


COMMANDS = {"run": cmd_run, "wait": cmd_wait, "status": cmd_status, "decide": cmd_decide, "send": cmd_send,
            "stop": cmd_stop, "models": cmd_models, "gc": cmd_gc, "doctor": cmd_doctor}


def parse_args(argv):
    parser = make_parser()
    args, extra = parser.parse_known_args(argv)
    # Before Python 3.12 an optional positional takes its empty match ahead of the options, so `send ID --now MSG`
    # (or `--now -- -MSG`) leaves MSG over.
    if getattr(args, "command", None) == "send" and args.message is None:
        rest = extra[1:] if extra[:1] == ["--"] else extra
        if len(rest) == 1 and (rest is not extra or not rest[0].startswith("-")):
            args.message, extra = rest[0], []
    if extra:
        parser.error("unrecognized arguments: " + " ".join(extra))
    return args


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_supervise"]:
        if os.fork() > 0:  # detach: the launcher exits so the supervisor is never anyone's zombie
            os._exit(0)
        start_watchdog(argv[1])
        supervise(argv[1], int(argv[2]))
        return EXIT_OK
    try:
        args = parse_args(argv)
        if not args.command:
            raise UsageError("a command is required: " + ", ".join(COMMANDS))
        return COMMANDS[args.command](args)
    except UsageError as e:
        emit({"error": str(e), "kind": "usage"})
        return EXIT_USAGE
    except Exception as e:  # report every other failure as JSON with exit 1, never a bare traceback
        emit({"error": f"{type(e).__name__}: {e}", "kind": "internal"})
        return EXIT_INTERNAL


if __name__ == "__main__":
    sys.exit(main())

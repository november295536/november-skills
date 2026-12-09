#!/usr/bin/env python3
"""Generate fixtures/state-v1 by running a previous copilot-delegate (format 1, no format_version) against its own
fake Copilot. Usage: make_state_v1.py OLD_TREE [OUT]

OLD_TREE holds that version's lib/copilot_delegate.py and tests/fake_copilot.py; they are copied to a temp
directory first, so OLD_TREE is only read. OUT defaults to tests/fixtures/state-v1. The fake replays this tree's
fixtures/normal.jsonl, so nothing from a real run is recorded."""
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TESTS = os.path.dirname(HERE)
sys.path.insert(0, TESTS)
import state_v1  # noqa: E402

old_tree = os.path.abspath(sys.argv[1])
out = os.path.abspath(sys.argv[2]) if len(sys.argv) > 2 else state_v1.FIXTURE


def inside(a, b):
    a, b = os.path.realpath(a), os.path.realpath(b)
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep)


# OUT is deleted and rewritten: only an absent directory or one this script made, never near OLD_TREE.
if inside(out, old_tree) or inside(old_tree, out):
    raise SystemExit(f"OUT and OLD_TREE overlap: {out}, {old_tree}")
if os.path.lexists(out):
    try:
        with open(os.path.join(out, "manifest.json")) as f:
            made_here = json.load(f).get("generated_by") == "tests/tools/make_state_v1.py"
    except (OSError, ValueError, AttributeError):
        made_here = False
    if not made_here:
        raise SystemExit(f"OUT exists and was not made by this script: {out}")
work = os.path.realpath(tempfile.mkdtemp(prefix="state-v1-"))
old = os.path.join(work, "old")
for part in ("lib/copilot_delegate.py", "tests/fake_copilot.py"):
    os.makedirs(os.path.dirname(os.path.join(old, part)), exist_ok=True)
    shutil.copy(os.path.join(old_tree, part), os.path.join(old, part))
root = os.path.join(work, "root")
state, user = os.path.join(root, "state"), os.path.join(root, "user-copilot")
os.makedirs(user)
with open(os.path.join(user, "config.json"), "w") as f:
    f.write('// managed\n{"lastLoggedInUser": {"host": "https://github.com", "login": "someone"},\n'
            ' "loggedInUsers": [{"host": "https://github.com", "login": "someone"}], "firstLaunchAt": "x"}\n')
repo = os.path.join(root, "repo")
head = state_v1.make_repo(repo)
# The read-shell policy as format 1 shipped it (tools: edit), without any personal add_dirs.
policy = os.path.join(work, "read-shell-v1.json")
with open(os.path.join(TESTS, "..", "policies", "read-shell.json")) as f:
    shell = json.load(f)
with open(policy, "w") as f:
    json.dump({"tools": "edit", "allow_shell": shell["allow_shell"]}, f)
env = dict(os.environ, COPILOT_DELEGATE_STATE=state, COPILOT_DELEGATE_BIN=os.path.join(old, "tests", "fake_copilot.py"),
           COPILOT_DELEGATE_USER_HOME=user, FAKE_FIXTURE=os.path.join(TESTS, "fixtures", "normal.jsonl"),
           FAKE_MODE="replay", PYTHONDONTWRITEBYTECODE="1", COPILOT_DELEGATE_CONFIG=os.path.join(work, "config.json"),
           COPILOT_DELEGATE_ENGINE_DIR=os.path.join(work, "engines"))
PASS = ["--env", "FAKE_FIXTURE", "--env", "FAKE_MODE"]


def cli(*argv, **extra):
    brief = os.path.join(work, f"brief-{time.time_ns()}.md")
    with open(brief, "w") as f:
        f.write("Review a.txt and report what it says.\n")
    argv = [*argv, "--prompt-file", brief, *PASS] if argv[0] == "run" else list(argv)
    proc = subprocess.run([sys.executable, os.path.join(old, "lib", "copilot_delegate.py"), *argv], cwd=repo,
                          env=dict(env, **extra), capture_output=True, text=True)
    result = json.loads(proc.stdout)
    print(" ".join(argv[:3]), "->", result.get("state"), result.get("run_id"), file=sys.stderr)
    return result


def quiet(run_id):
    """Wait until the run's supervisor has exited (it compresses the stream after the summary)."""
    path = os.path.join(state, "runs", run_id, "supervisor.json")
    for _ in range(300):
        pid = json.load(open(path)).get("pid") if os.path.exists(path) else None
        try:
            os.kill(pid, 0) if pid else None
        except ProcessLookupError:
            return
        if not pid:
            return
        time.sleep(0.1)
    raise SystemExit(f"supervisor of {run_id} did not exit")


EPOCH = 1767225600  # 2026-01-01T00:00:00Z


def normalize(tree, runs):
    """Replace what the generation run left that looks like a real machine: run ids and `created` (local clock),
    session uuids, pids and process start times. Times keep their deltas from EPOCH; run ids are UTC like them."""
    rdir = os.path.join(tree, "state", "runs")
    metas = sorted((json.load(open(os.path.join(rdir, r, "run.json"))) for r in os.listdir(rdir)),
                   key=lambda m: m["created"])
    t0, subs, pid = metas[0]["created"], [], 90000
    for i, m in enumerate(metas):
        created = EPOCH + (m["created"] - t0)
        stamp = time.gmtime(int(created))
        new_id = time.strftime("%Y%m%d-%H%M%S-", stamp) + f"{0xa00000 + i + 1:06x}"
        subs += [(m["run_id"], new_id), (f'"created": {m["created"]!r}', f'"created": {round(created, 6)!r}')]
        sup_path = os.path.join(rdir, m["run_id"], "supervisor.json")
        sup = json.load(open(sup_path))
        start = time.strftime("%a %b %e %H:%M:%S %Y", stamp)
        for p, s in [(sup["pid"], sup["start"]), (sup.get("copilot_pid"), sup.get("copilot_start"))]:
            if p:
                pid += 1
                subs += [(f": {p},", f": {pid},"), (f"[\n   {p},", f"[\n   {pid},"), (f"[{p},", f"[{pid},"), (s, start)]
    uuids = []
    for m in metas:
        if m["session_uuid"] not in uuids:
            uuids.append(m["session_uuid"])
    subs += [(u, f"5e551000-0000-4000-8000-{n:012x}") for n, u in enumerate(uuids, 1)]
    for old_text, new_text in subs:
        state_v1.rewrite(tree, old_text, new_text)
    for d, dirs, _ in os.walk(tree, topdown=False):
        for name in dirs:
            new = name
            for old_text, new_text in subs:
                new = new.replace(old_text, new_text)
            if new != name:
                os.rename(os.path.join(d, name), os.path.join(d, new))
    ids = dict(subs)
    return {k: [ids[r] for r in v] if isinstance(v, list) else ids[v] for k, v in runs.items()}


runs = {}
runs["done"] = cli("run", "--model", "m1", "--cwd", repo, "--wait", "60")["run_id"]
runs["read_shell"] = cli("run", "--model", "m1", "--policy", policy, "--cwd", repo, "--wait", "60")["run_id"]
runs["session"] = [cli("run", "--model", "m1", "--session", "s1", "--cwd", repo, "--wait", "60")["run_id"]
                   for _ in range(2)]
for rid in [runs["done"], runs["read_shell"], *runs["session"]]:
    quiet(rid)
# A run whose supervisor and Copilot died: no summary, left for the next version to settle.
lost = cli("run", "--model", "m1", "--cwd", repo, FAKE_MODE="replay,checkpoint_hang")["run_id"]
sup_path = os.path.join(state, "runs", lost, "supervisor.json")
for _ in range(300):
    sup = json.load(open(sup_path)) if os.path.exists(sup_path) else {}
    if sup.get("copilot_pid"):
        break
    time.sleep(0.1)
else:
    raise SystemExit("the lost run's Copilot did not start")
time.sleep(1)  # let the fake write its events up to the checkpoint
os.kill(sup["pid"], signal.SIGKILL)
os.kill(sup["copilot_pid"], signal.SIGKILL)
runs["lost"] = lost
time.sleep(0.5)

shutil.rmtree(out, ignore_errors=True)
os.makedirs(out)
shutil.copytree(root, os.path.join(out, "root"), symlinks=True,
                ignore=shutil.ignore_patterns("repo", "__pycache__"))
state_v1.rewrite(os.path.join(out, "root"), env["COPILOT_DELEGATE_BIN"], "copilot")  # as a real run records it
state_v1.rewrite(os.path.join(out, "root"), root, state_v1.ROOT)
runs = normalize(os.path.join(out, "root"), runs)
with open(os.path.join(old_tree, "lib", "copilot_delegate.py"), "rb") as f:
    code = hashlib.sha256(f.read()).hexdigest()
with open(os.path.join(out, "manifest.json"), "w") as f:
    json.dump({"head": head, "runs": runs, "generated_by": "tests/tools/make_state_v1.py",
               "old_copilot_delegate_sha256": code}, f, indent=1)
    f.write("\n")
leftover = subprocess.run(["grep", "-r", "-l", "-e", work, "-e", "/var/folders", "-e", "/Users/", out],
                          capture_output=True, text=True).stdout
if leftover:
    raise SystemExit(f"absolute paths left in: {leftover}")
shutil.rmtree(work, ignore_errors=True)
print(json.dumps(runs))

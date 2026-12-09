#!/usr/bin/env python3
"""Stand-in for the copilot binary in tests. Behaviour comes from FAKE_MODE (comma-separated):
replay (default) prints FAKE_FIXTURE; sleep waits FAKE_SLEEP seconds first; ignore_term ignores SIGTERM;
crash exits 1 without output; badmodel prints the bad-model error; grandchild starts a setsid sleeper and writes
its pid to FAKE_GRANDCHILD (with bare_env, in an environment of PATH only);
orphan leaves a TERM-ignoring sleeper re-parented away but still in this process group,
pid in FAKE_GRANDCHILD; daemon double-forks a new-session sleeper and returns at once, pid in FAKE_GRANDCHILD;
gitconfig adds a clean filter to the repo's .git/config that would create PWNED; edit appends to FAKE_EDIT (relative to cwd); create writes FAKE_CREATE.
stop_request creates the run's stop-requested file (the run dir is TMPDIR's parent) just before exiting;
other_session reports a random sessionId in the fixture's result events (otherwise they name the --session-id or
--resume conversation).
checkpoint_hang replays the fixture up to and including its last session.usage_checkpoint, flushes, then blocks until
killed (an interrupted turn with usage and no result); nostate replays without saving the conversation state.
A follow-up call (-p FOLLOWUP_PROMPT) reads FAKE_FOLLOWUP_X instead of FAKE_X (MODE, FIXTURE, SLEEP, EXIT) when set.
Conversation state, as Copilot keeps it: --session-id X creates $COPILOT_HOME/session-state/X/ (except in crash and
badmodel modes, which fail before the conversation starts, and nostate), --resume X fails like a missing session when
that directory is absent; every call except in nostate mode appends {"prompt": …} to its events.jsonl.
--acp answers initialize and session/new with two models (acp_hang: never answers).
Every call records argv, cwd and env names to FAKE_RECORD (JSON lines)."""
import json
import os
import signal
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
sys.dont_write_bytecode = True  # no lib/__pycache__ from the tests
from copilot_delegate import FOLLOWUP_PROMPT  # noqa: E402

record = os.environ.get("FAKE_RECORD")
if record:
    with open(record, "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}) + "\n")

if sys.argv[1:] == ["--version"]:
    print("GitHub Copilot CLI 9.9.9.")
    sys.exit(0)


def arg(flag):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv[:-1] else None


followup = arg("-p") == FOLLOWUP_PROMPT


def env(name, default=None):
    return (followup and os.environ.get("FAKE_FOLLOWUP_" + name)) or os.environ.get("FAKE_" + name, default)


modes = set(env("MODE", "replay").split(","))
if "--acp" in sys.argv:
    if "acp_hang" in modes:
        time.sleep(300)
    models = {"availableModels": [{"modelId": "m1", "name": "M1", "_meta": {"copilotUsage": "1x"}},
                                  {"modelId": "m2", "name": "M2", "_meta": {"copilotUsage": "0x"}}]}
    for line in sys.stdin:
        req = json.loads(line)
        result = {"protocolVersion": 1} if req["method"] == "initialize" else {"sessionId": "s", "models": models}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}) + "\n")
        sys.stdout.flush()
    sys.exit(0)
conversation = arg("--session-id") or arg("--resume")
if conversation and not modes & {"crash", "badmodel"}:
    state = os.path.join(os.environ["COPILOT_HOME"], "session-state", conversation)
    if arg("--resume") and not os.path.isdir(state):
        sys.stderr.write(f"Error: no session found with id {conversation}\n")
        sys.exit(1)
    if "nostate" not in modes:
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, "events.jsonl"), "a") as f:
            f.write(json.dumps({"prompt": arg("-p")}) + "\n")
if "ignore_term" in modes:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if "grandchild" in modes:
    p = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True,
                         env={"PATH": "/usr/bin:/bin"} if "bare_env" in modes else None)
    with open(os.environ["FAKE_GRANDCHILD"], "w") as f:
        f.write(str(p.pid))
if "orphan" in modes:
    sleeper = f"{sys.executable} -c 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)'"
    subprocess.run(["/bin/sh", "-c", f'{sleeper} & echo $! > {os.environ["FAKE_GRANDCHILD"]}'])
if "daemon" in modes:
    daemon = (f"import os, time; os.setsid(); pid = os.fork()\n"
              f"if pid: open({os.environ['FAKE_GRANDCHILD']!r}, 'w').write(str(pid)); os._exit(0)\n"
              f"time.sleep(300)")
    subprocess.run([sys.executable, "-c", daemon])
if "badmodel" in modes:
    sys.stderr.write('Error: Model "nope" from --model flag is not available.\n')
    sys.exit(1)
if "crash" in modes:
    sys.exit(1)
if "gitconfig" in modes:
    with open(".git/config", "a") as f:
        f.write('[filter "x"]\n\tclean = touch PWNED; cat\n')
    with open(".gitattributes", "w") as f:
        f.write("* filter=x\n")
if "edit" in modes:
    with open(os.environ["FAKE_EDIT"], "a") as f:
        f.write("edited by fake copilot\n")
if "create" in modes:
    with open(os.environ["FAKE_CREATE"], "w") as f:
        f.write("new file\n")
if "sleep" in modes:
    end = time.time() + float(env("SLEEP", "300"))
    while time.time() < end:
        time.sleep(0.1)
fixture = env("FIXTURE")
if fixture:
    sid = str(uuid.uuid4()) if "other_session" in modes else arg("--session-id") or arg("--resume")
    with open(fixture) as f:
        lines = f.readlines()
    if "checkpoint_hang" in modes:
        last = max(i for i, line in enumerate(lines) if '"session.usage_checkpoint"' in line)
        lines = lines[:last + 1]
    for line in lines:
        event = json.loads(line) if sid and '"result"' in line else None
        if isinstance(event, dict) and event.get("type") == "result":
            event["sessionId"] = sid
            line = json.dumps(event) + "\n"
        sys.stdout.write(line)
if "checkpoint_hang" in modes:
    sys.stdout.flush()
    while True:
        time.sleep(1)
if "stop_request" in modes:
    sys.stdout.flush()
    open(os.path.join(os.path.dirname(os.environ["TMPDIR"]), "stop-requested"), "w").close()
sys.exit(int(env("EXIT", "0")))

import offline  # noqa: F401 (first: empty HOME, no tokens, no network)

import contextlib
import io
import json
import lzma
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
sys.dont_write_bytecode = True  # no lib/__pycache__ from the tests either
import copilot_delegate as cd  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures")
FAKE = os.path.join(HERE, "fake_copilot.py")


def fixture(name):
    return os.path.join(FIXTURES, name)


def adopt(state):
    """A state directory that this code owns, as cutover leaves it: tests may create runs in it before any command."""
    os.makedirs(state, exist_ok=True)
    cd.write_json_atomic(os.path.join(state, cd.ADOPTED), {"format_version": cd.FORMAT_VERSION, "how": "test"})


# Longer than a supervisor's own stop grace (10 s): one stopping its children finishes first.
LEFTOVER_GRACE = 15


def stop_leftovers(path, grace=LEFTOVER_GRACE):
    """Stop every process a test left behind under `path`: each whose command line or environment holds it (a
    supervisor has its run dir in argv; a fake Copilot and what it starts carry TMPDIR and COPILOT_HOME under it), and
    the descendants of these, found before they are signalled (a process may lack the dir in its environment, and
    a macOS platform binary hides its environment while SIP is on). Each round reads one `ps` for both: TERM what is
    new, then KILL what is left once `grace` seconds have passed, as stop_processes does. Nothing here calls the
    module, so a mutant of it cannot break the cleanup."""

    def scan():
        """(pid, start time) of each process to stop, and start time by pid of every process."""
        # The C locale gives lstart its five fields ("Mon Nov  2 16:28:18 2026").
        ps = subprocess.Popen(["ps", "-A", "-E", "-ww", "-o", "pid=,ppid=,lstart=,command="], stdout=subprocess.PIPE,
                              text=True, env=dict(os.environ, LC_ALL="C"))
        starts, children, pending = {}, {}, []
        for line in ps.communicate()[0].splitlines():
            fields = line.split(None, 7)
            pid, ppid, command = int(fields[0]), int(fields[1]), fields[7] if len(fields) > 7 else ""
            starts[pid] = " ".join(fields[2:7])
            children.setdefault(ppid, []).append(pid)
            if path in command and pid not in (os.getpid(), ps.pid):
                pending.append(pid)
        found = set()
        while pending:
            pid = pending.pop()
            if (pid, starts[pid]) not in found:
                found.add((pid, starts[pid]))
                pending.extend(children.get(pid, ()))
        return found, starts

    signalled = set()
    deadline = time.time() + grace
    while True:
        found, starts = scan()
        # What was signalled stays to stop while its pid has the same start time, which orphaning leaves alone: an
        # orphan whose environment does not show the dir is no longer found, and its parent pid has changed.
        left = {(p, s) for p, s in found | signalled if starts.get(p) == s}
        if not left:
            return
        final = time.time() >= deadline
        for pid, _ in (left if final else left - signalled):
            try:
                os.kill(pid, signal.SIGKILL if final else signal.SIGTERM)
            except ProcessLookupError:  # exited since ps read it
                continue
        if final:
            return
        signalled |= left
        time.sleep(0.2)


class Env(unittest.TestCase):
    """Isolated state dir, user Copilot home and fake binary for every test."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cd-test-"))
        self.state = os.path.join(self.tmp, "state")
        adopt(self.state)
        self.user_home = os.path.join(self.tmp, "user-copilot")
        os.makedirs(self.user_home)
        with open(os.path.join(self.user_home, "config.json"), "w") as f:
            f.write('// managed\n{"lastLoggedInUser": {"host": "https://github.com", "login": "someone"},\n'
                    ' "loggedInUsers": [{"host": "https://github.com", "login": "someone"}],\n'
                    ' "trustedFolders": ["/somewhere"], "firstLaunchAt": "x"}\n')
        self.record = os.path.join(self.tmp, "record.jsonl")
        self._saved = dict(os.environ)
        os.environ.update(COPILOT_DELEGATE_STATE=self.state, COPILOT_DELEGATE_BIN=FAKE,
                          COPILOT_DELEGATE_CONFIG=os.path.join(self.tmp, "config.json"),
                          COPILOT_DELEGATE_ENGINE_DIR=os.path.join(self.tmp, "engines"),
                          COPILOT_DELEGATE_USER_HOME=self.user_home, FAKE_RECORD=self.record,
                          COPILOT_DELEGATE_ENGINE="cli",
                          FAKE_FIXTURE=fixture("normal.jsonl"), FAKE_MODE="replay")
        os.environ.pop("FAKE_EXIT", None)
        os.environ.pop("COPILOT_DELEGATE_FOLLOWUP_MIN_SECONDS", None)
        os.environ.pop("COPILOT_DELEGATE_WATCHDOG_SECONDS", None)
        for name in ("MODE", "FIXTURE", "SLEEP", "EXIT"):
            os.environ.pop("FAKE_FOLLOWUP_" + name, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        stop_leftovers(self.tmp)
        shutil.rmtree(self.tmp, ignore_errors=True)

    FAKE_VARS = ("FAKE_RECORD", "FAKE_FIXTURE", "FAKE_MODE", "FAKE_SLEEP", "FAKE_EDIT", "FAKE_CREATE",
                 "FAKE_GRANDCHILD", "FAKE_EXIT", "FAKE_FOLLOWUP_MODE", "FAKE_FOLLOWUP_FIXTURE", "FAKE_FOLLOWUP_SLEEP",
                 "FAKE_FOLLOWUP_EXIT")

    @staticmethod
    def du(path):
        """Bytes deleting the files under `path` frees: files with other hard links (a local git clone's objects)
        count for nothing."""
        return sum(st.st_size for st in (os.lstat(os.path.join(d, f)) for d, _, files in os.walk(path) for f in files)
                   if st.st_nlink == 1)

    @staticmethod
    def meta(out):
        """run.json of a run, from its run output."""
        return cd.read_json(os.path.join(out["run_dir"], "run.json"))

    @contextlib.contextmanager
    def unreadable(self, path):
        """The file `path`, which git cannot read, while in the block; readable again afterwards."""
        with open(path, "w") as f:
            f.write("secret\n")
        os.chmod(path, 0)
        try:
            yield
        finally:
            os.chmod(path, 0o600)

    def cli(self, *argv):
        if argv[:1] == ("run",):
            argv = argv + tuple(x for v in self.FAKE_VARS for x in ("--env", v))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cd.main(list(argv))
        lines = [l for l in out.getvalue().splitlines() if l.strip()]
        self.assertEqual(len(lines), 1, f"expected one JSON line, got {out.getvalue()!r}")
        result = json.loads(lines[0])
        if argv[:1] == ("stop",) and code == cd.EXIT_OK:  # an ended run's supervisor still compresses its stream
            self.supervisor_gone(os.path.join(cd.runs_dir(), argv[1]))
        return code, result

    def brief(self, text="Do the task."):
        path = os.path.join(self.tmp, f"brief-{time.time_ns()}.md")
        with open(path, "w") as f:
            f.write(text)
        return path

    def fixture_with_total(self, total, name="normal.jsonl", result=True):
        """A fixture whose result and usage checkpoints report `total` premium requests (Copilot's cumulative
        count for the conversation); without its result event when `result` is false."""
        path = os.path.join(self.tmp, f"{name}-{total}-{result}.jsonl")
        with open(fixture(name)) as src, open(path, "w") as dst:
            for line in src:
                e = json.loads(line)
                if e.get("type") == "result" and not result:
                    continue
                if e.get("type") == "result":
                    e["usage"]["premiumRequests"] = total
                elif e.get("type") == "session.usage_checkpoint":
                    e["data"]["totalPremiumRequests"] = total
                dst.write(json.dumps(e) + "\n")
        return path

    def repo(self, name="repo"):
        path = os.path.join(self.tmp, name)
        os.makedirs(path)
        for args in (["init", "-q"], ["config", "user.name", "t"], ["config", "user.email", "t@t"]):
            subprocess.run(["git", "-C", path, *args], check=True)
        with open(os.path.join(path, "a.txt"), "w") as f:
            f.write("one\n")
        os.makedirs(os.path.join(path, "sub"))
        with open(os.path.join(path, "sub", "b.txt"), "w") as f:
            f.write("bee\n")
        subprocess.run(["git", "-C", path, "add", "."], check=True)
        subprocess.run(["git", "-C", path, "commit", "-qm", "init"], check=True)
        return path

    def run_and_wait(self, *extra, cwd=None, wait=30):
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", cwd or self.tmp,
                             "--wait", str(wait), *extra)
        return code, self.quiet(out)

    def quiet(self, out):
        """`out`, once the supervisor of an ended run has exited: it compresses the stream after the summary."""
        if out.get("run_dir") and out.get("state") not in (None, *cd.ACTIVE):
            self.supervisor_gone(out["run_dir"])
        return out

    def prepare_here(self, *extra, cwd=None, sdk=False):
        """A run prepared as `run` prepares it (with the options `extra`), but not started: supervise_here supervises
        it in this process, so a test can patch the module. `sdk`: an SDK-engine run, prepared as cmd_run does."""
        args = cd.make_parser().parse_args(["run", "--model", "m1", "--cwd", cwd or self.tmp, *extra,
                                            *(x for v in self.FAKE_VARS for x in ("--env", v))])
        run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        run_dir = os.path.join(cd.runs_dir(), run_id)
        os.makedirs(os.path.join(run_dir, "tmp"))
        engine = None
        opts = cd.resolve_options(args, "sdk" if sdk else "cli")
        if sdk:
            eng = cd.engine_setup.current()
            engine = {"eng": eng, "info": cd.engine_setup.require_engine(eng), "account": cd.require_account()}
            if opts["tools"] == "read":
                engine["read_paths"] = cd.effective_read_paths()
        cd.prepare_run(opts, "Do the task.", run_id, run_dir, time.time(), None, engine)
        return run_dir

    def supervise_here(self, run_dir, through_main=False, session_lock=None):
        """Supervise a prepared run in this process: by supervise, or with `through_main` by main's _supervise branch
        (its fork returning as in the child, which main then is), which must exit 0. Returns summary.json. Callers
        passing `through_main` must patch cd.faulthandler and cd.threading: main would otherwise arm a real timer that
        ends this process, and start the re-arming thread in it."""
        handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        lease = cd.flock(os.path.join(run_dir, "lock"))  # the lease start_run hands over
        try:
            if through_main:
                argv = ["_supervise", run_dir, str(lease), *([] if session_lock is None else [str(session_lock)])]
                with mock.patch.object(cd.os, "fork", return_value=0):
                    self.assertEqual(cd.main(argv), cd.EXIT_OK)
            else:
                cd.supervise(run_dir, lease, session_lock)
        finally:
            for s, handler in handlers.items():
                signal.signal(s, handler)
        return cd.read_json(os.path.join(run_dir, "summary.json"))

    @staticmethod
    def streams(run_dir):
        """The names of the run's event stream files."""
        return sorted(n for n in os.listdir(run_dir) if n.startswith("stdout"))

    def supervisor_gone(self, run_dir):
        """Until the run's supervisor has exited: after the summary it still compresses the event stream. One that
        supervise_here ran in this process has finished by the time it returned."""
        for _ in range(100):
            sup = cd.read_json(os.path.join(run_dir, "supervisor.json"), {})
            if sup.get("pid") == os.getpid() or not cd.alive(sup.get("pid"), sup.get("start")):
                return
            time.sleep(0.1)
        self.fail("the supervisor did not exit")

    @staticmethod
    def as_exited(run_dir):
        """Record a run that supervise_here supervised as one whose supervisor has exited: its recorded pid is this
        still-running test process, which gc would take for a supervisor still compressing."""
        path = os.path.join(run_dir, "supervisor.json")
        cd.write_json_atomic(path, dict(cd.read_json(path), start="exited"))

    def ended_stream(self, run_dir):
        """The event stream of a run that ended normally: its supervisor left only stdout.raw.xz."""
        self.supervisor_gone(run_dir)
        self.assertFalse(os.path.exists(os.path.join(run_dir, "stdout.raw")))
        with open(os.path.join(run_dir, "stdout.raw.xz"), "rb") as f:
            return lzma.decompress(f.read())

    def uncompressed(self, run_dir):
        """The event stream as stdout.raw, as a run has it whose supervisor never compressed it (it died first, or the
        compression failed); a stream the supervisor compressed is put back. Returns its bytes."""
        self.supervisor_gone(run_dir)
        raw, xz = os.path.join(run_dir, "stdout.raw"), os.path.join(run_dir, "stdout.raw.xz")
        if os.path.exists(xz):
            with open(xz, "rb") as f, open(raw, "wb") as out:
                out.write(lzma.decompress(f.read()))
            os.unlink(xz)
        with open(raw, "rb") as f:
            return f.read()

    def wait_for_copilot(self, run_dir):
        """supervisor.json of a run once its supervisor has recorded its Copilot."""
        for _ in range(100):
            sup = cd.read_json(os.path.join(run_dir, "supervisor.json"), {})
            if sup.get("copilot_pid"):
                return sup
            time.sleep(0.1)
        self.fail("no Copilot was recorded")

    @staticmethod
    def wait_pid_file(path):
        for _ in range(100):
            if os.path.exists(path) and os.path.getsize(path):
                break
            time.sleep(0.1)
        with open(path) as f:
            return int(f.read())

    def spawn(self, *argv):
        """The tool in a process of its own. Called in this process it would deadlock on a lock this process holds:
        an flock belongs to the open file, and each open makes a new one."""
        if argv[:1] == ("run",):
            argv = argv + tuple(x for v in self.FAKE_VARS for x in ("--env", v))
        proc = subprocess.Popen([sys.executable, cd.__file__, *argv], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        self.addCleanup(lambda: (proc.kill(), proc.communicate()))
        return proc

    def gate(self, command, condition):
        """Hold each `command` the tool runs while the sh `condition` holds, until opened: a stand-in first in PATH,
        which the tool's processes started from now on inherit. Returns (reached, open): reached() waits until one
        is held."""
        d = tempfile.mkdtemp(dir=self.tmp)
        flag, here = os.path.join(d, "open"), os.path.join(d, "reached")
        with open(os.path.join(d, command), "w") as f:
            f.write(f'#!/bin/sh\nif [ ! -e "{flag}" ] && {condition}; then\n  touch "{here}"\n'
                    f'  while [ ! -e "{flag}" ]; do sleep 0.05; done\nfi\nexec "{shutil.which(command)}" "$@"\n')
        os.chmod(os.path.join(d, command), 0o755)
        os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]

        def reached(timeout=30):
            deadline = time.time() + timeout
            while not os.path.exists(here):
                self.assertLess(time.time(), deadline, f"no {command} was held")
                time.sleep(0.05)

        return reached, lambda: open(flag, "w").close()

    def gate_supervisors(self):
        """Hold every supervisor started from now on at its first `ps`, before it records itself or starts
        anything: a `ps` whose parent is a supervisor."""
        return self.gate("ps", f'"{shutil.which("ps")}" -o command= -p $PPID | grep -q -- " _supervise "')

    def wait_for_checkpoint(self, out):
        """Until the turn's Copilot has written its usage checkpoint; returns supervisor.json by then."""
        for _ in range(100):
            sup = cd.read_json(os.path.join(out["run_dir"], "supervisor.json"), {})
            if sup.get("copilot_pid") and "session.usage_checkpoint" in cd.read_text(
                    os.path.join(out["run_dir"], "stdout.raw")):
                return sup
            time.sleep(0.1)
        self.fail("Copilot wrote no usage checkpoint")

    def lose_turn(self, name, mode):
        """A turn of session `name` in `mode` (with checkpoint_hang) whose supervisor is killed once Copilot has
        reported 15 premium requests in a usage checkpoint, and that nothing settled yet. Returns its run output and
        supervisor.json."""
        os.environ.update(FAKE_MODE=mode, FAKE_FIXTURE=self.fixture_with_total(15, result=False))
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--session", name)
        sup = self.wait_for_checkpoint(out)
        os.kill(sup["pid"], signal.SIGKILL)
        time.sleep(0.3)
        self.assertFalse(os.path.exists(os.path.join(out["run_dir"], "summary.json")))
        return out, sup

    def untracked_turn(self, name, cwd, unreadable, *extra):
        """A turn of session `name` whose pre-run snapshot fails on the file `unreadable` (git cannot read it), so its
        changes cannot be determined; the file is readable again afterwards."""
        with self.unreadable(unreadable):
            _, t = self.run_and_wait("--session", name, *extra, cwd=cwd)
        self.assertEqual((t["state"], t["files_changed"], t["diff_file"]), ("done", None, None))
        self.assertTrue(any(w.startswith("pre-run snapshot failed") for w in t["warnings"]), t["warnings"])
        return t

    @staticmethod
    def still_waiting(proc, seconds):
        try:
            proc.wait(timeout=seconds)
            return False
        except subprocess.TimeoutExpired:
            return True

    @staticmethod
    def result(proc, timeout=30):
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, json.loads(out)

    def recorded(self):
        with open(self.record) as f:
            calls = [json.loads(l) for l in f]
        return [c for c in calls if c["argv"] != ["--version"]]

    def wait_for_calls(self, n):
        """Until n Copilot calls are recorded: a supervisor starts Copilot after the launch returns."""
        for _ in range(300):
            if os.path.exists(self.record) and len(self.recorded()) >= n:
                return
            time.sleep(0.1)
        self.fail(f"fewer than {n} Copilot calls")

    @staticmethod
    def flag(call, name):
        """The value of option `name` in a recorded call's argv, or None."""
        argv = call["argv"]
        return argv[argv.index(name) + 1] if name in argv else None

    NEW_CONVERSATION = "this session has no conversation to continue yet: this turn starts a new conversation"

    def conversation(self, name):
        """What session `name`'s session.json says about its conversation: uuid and premium_total, and completed,
        which nothing writes, so comparing the whole result also checks it is absent."""
        sess = cd.read_json(os.path.join(self.state, "sessions", name, "session.json"))
        return {k: sess[k] for k in ("completed", "uuid", "premium_total") if k in sess}

    @staticmethod
    def conversation_saved(turn):
        """Whether Copilot saved the conversation of a run (session-state/<uuid> under its home)."""
        return os.path.isdir(cd.conversation_state(cd.read_json(os.path.join(turn["run_dir"], "run.json"))))

    def calls_of(self, turn):
        """The Copilot calls of a run, in order."""
        return [c for c in self.recorded() if c["env"]["COPILOT_DELEGATE_RUN"] == turn["run_id"]]

    def assert_needs_brief(self, name):
        """A turn of session `name` without --prompt-file is refused: the session has no conversation to continue."""
        code, out = self.cli("run", "--model", "m1", "--cwd", self.tmp, "--session", name, "--wait", "30")
        self.assertEqual((code, out["kind"], out["error"]),
                         (3, "usage", f"session {name} has no conversation to continue: --prompt-file is required"))

    def assert_session_continues(self, name, t1, t2, premium, total, brief="Do the task."):
        """t2, the turn of session `name` after t1, resumed the conversation t1 started, in the same Copilot home and
        with `brief`; it reports `premium` premium requests, and the session's total is then `total`."""
        sid, home = t1["session_uuid"], os.path.join(self.state, "sessions", name, "home")
        firsts, [call] = self.calls_of(t1), self.calls_of(t2)
        self.assertEqual((self.flag(firsts[0], "--session-id"), self.flag(firsts[0], "--resume")), (sid, None))
        self.assertEqual((self.flag(call, "--resume"), self.flag(call, "--session-id")), (sid, None))
        self.assertEqual((firsts[0]["env"]["COPILOT_HOME"], call["env"]["COPILOT_HOME"]), (home, home))
        self.assertEqual(self.flag(call, "-p"), cd.OUTWARD_LINE + "\n\n" + brief)
        with open(os.path.join(home, "session-state", sid, "events.jsonl")) as f:
            self.assertEqual([json.loads(l)["prompt"] for l in f], [self.flag(c, "-p") for c in firsts + [call]])
        self.assertEqual((t2["state"], t2["resumed"], t2["session_uuid"], t2["premium_requests"]),
                         ("done", True, sid, premium))
        self.assertNotIn(self.NEW_CONVERSATION, t2["warnings"])
        self.assertEqual(self.conversation(name), {"uuid": sid, "premium_total": total})

    def assert_starts_anew(self, name, t1, t2, premium):
        """t2, the turn of session `name` after t1, which left the session no conversation, started a new one (with
        the warning) and reports `premium` premium requests, which are then the session's total."""
        self.assertEqual((t2["state"], t2["resumed"], t2["premium_requests"]), ("done", False, premium))
        self.assertNotEqual(t2["session_uuid"], t1["session_uuid"])
        self.assertIn(self.NEW_CONVERSATION, t2["warnings"])
        [call] = self.calls_of(t2)
        self.assertEqual((self.flag(call, "--session-id"), self.flag(call, "--resume")), (t2["session_uuid"], None))
        self.assertEqual(self.conversation(name), {"uuid": t2["session_uuid"], "premium_total": premium})

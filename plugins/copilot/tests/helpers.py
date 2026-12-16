import offline  # noqa: F401 (first: empty HOME, no tokens, no network)

import contextlib
import io
import json
import os
import re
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
ACCOUNT = {"host": "https://github.com", "login": "someone"}


def fixture(name):
    return os.path.join(FIXTURES, name)


# Longer than a supervisor's own stop grace (10 s): one stopping its children finishes first.
LEFTOVER_GRACE = 15


def stop_leftovers(path, grace=LEFTOVER_GRACE):
    """Stop every process a test left behind under `path`: each whose command line or environment holds it (a
    supervisor has its run dir in argv; a fake runtime and what it starts carry TMPDIR and COPILOT_HOME under it), and
    the descendants of these, found before they are signalled (a process may lack the dir in its environment, and
    a macOS platform binary hides its environment while SIP is on). Each round reads one `ps` for both: TERM what is
    new, then KILL what is left once `grace` seconds have passed, as stop_processes does. Nothing here calls the
    module, so a mutant of it cannot break the cleanup."""

    def scan():
        """(pid, start time) of each process to stop, and start time by pid of every process."""
        # The C locale gives lstart its five fields ("Mon Nov  2 16:28:18 2026").
        ps = subprocess.Popen(["ps", "-A", "-E", "-ww", "-o", "pid=,ppid=,stat=,lstart=,command="],
                              stdout=subprocess.PIPE, text=True, env=dict(os.environ, LC_ALL="C"))
        starts, children, pending = {}, {}, []
        for line in ps.communicate()[0].splitlines():
            fields = line.split(None, 8)
            if fields[2].startswith("Z"):  # already dead, waiting for its parent to reap it
                continue
            pid, ppid, command = int(fields[0]), int(fields[1]), fields[8] if len(fields) > 8 else ""
            starts[pid] = " ".join(fields[3:8])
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
    """Isolated state dir, user config (with an account) and user Copilot home for every test."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cd-test-"))
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        self.user_home = os.path.join(self.tmp, "user-copilot")
        os.makedirs(self.user_home)
        with open(os.path.join(self.user_home, "config.json"), "w") as f:
            f.write('// managed\n{"lastLoggedInUser": {"host": "https://github.com", "login": "someone"},\n'
                    ' "loggedInUsers": [{"host": "https://github.com", "login": "someone"}],\n'
                    ' "trustedFolders": ["/somewhere"], "firstLaunchAt": "x"}\n')
        self.config = os.path.join(self.tmp, "config.json")
        cd.write_json_atomic(self.config, {"account": dict(ACCOUNT)})
        self._saved = dict(os.environ)
        os.environ.update(COPILOT_DELEGATE_STATE=self.state, COPILOT_DELEGATE_CONFIG=self.config,
                          COPILOT_DELEGATE_ENGINE_DIR=os.path.join(self.tmp, "engines"),
                          COPILOT_DELEGATE_USER_HOME=self.user_home)
        for name in ("FOLLOWUP_MIN_SECONDS", "WATCHDOG_SECONDS", "DECISION_TIMEOUT"):
            os.environ.pop("COPILOT_DELEGATE_" + name, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        stop_leftovers(self.tmp)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_lists(self, **lists):
        """The user's `permissions` lists in this test's config."""
        cfg = cd.read_config()
        cfg["permissions"] = lists
        cd.write_json_atomic(cd.config_path(), cfg)

    @staticmethod
    def du(path):
        """Bytes deleting the files under `path` frees: files with other hard links (a local git clone's objects)
        count for nothing."""
        return sum(st.st_size for st in (os.lstat(os.path.join(d, f)) for d, _, files in os.walk(path) for f in files)
                   if st.st_nlink == 1)

    @staticmethod
    def turn_id(out):
        """The run id of one turn: `run_id` in command output names the conversation."""
        return os.path.basename(out["run_dir"])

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
        """(exit code, output): one JSON line, or an end report read back as its summary.json plus `report` and the
        report's `run_id` (the conversation's)."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cd.main(list(argv))
        text = out.getvalue()
        if text.startswith("run_id: "):
            result = self.read_report(text)
        else:
            lines = [l for l in text.splitlines() if l.strip()]
            self.assertEqual(len(lines), 1, f"expected one JSON line, got {text!r}")
            result = json.loads(lines[0])
        if argv[:1] == ("stop",) and code == cd.EXIT_OK:  # an ended run's supervisor still compresses its stream
            self.supervisor_gone(cd.latest_turn(argv[1])[0])
        return code, result

    @staticmethod
    def read_report(text):
        head = dict(re.findall(r"(\w+): (\S+)", text.split("\n", 1)[0]))
        details = re.search(r"^details: (.+)$", text, re.M).group(1)
        summary = cd.read_json(details) or {"state": head["state"], "failure_reason": head.get("failure_reason"),
                                            "run_dir": os.path.dirname(details)}
        return dict(summary, run_id=head["run_id"], report=text)

    def brief(self, text="Do the task."):
        path = os.path.join(self.tmp, f"brief-{time.time_ns()}.md")
        with open(path, "w") as f:
            f.write(text)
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

    def run_and_wait(self, *extra, cwd=None, wait=180, brief="Do the task."):
        """`run`, then `wait` on it: the run's state once it has ended or waits for the caller."""
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(brief), "--cwd", cwd or self.tmp,
                             *extra)
        if code != cd.EXIT_OK:
            return code, out
        code, out = self.cli("wait", out["run_id"], str(wait))
        return code, self.quiet(out)

    def send_and_wait(self, run_id, *extra, brief="Go on.", wait=180):
        """`send` to an ended run (its next turn), then `wait` on it."""
        code, out = self.cli("send", run_id, "--prompt-file", self.brief(brief), *extra)
        if code != cd.EXIT_OK:
            return code, out
        code, out = self.cli("wait", out["run_id"], str(wait))
        return code, self.quiet(out)

    def quiet(self, out):
        """`out`, once the supervisor of an ended run has exited: it compresses the stream after the summary."""
        if out.get("run_dir") and out.get("state") not in (None, *cd.ACTIVE):
            self.supervisor_gone(out["run_dir"])
        return out

    def prepare_here(self, *extra, cwd=None):
        """A run prepared as `run` prepares it (with the options `extra`), but not started; needs an installed
        engine."""
        args = cd.make_parser().parse_args(["run", "--model", "m1", "--cwd", cwd or self.tmp, *extra])
        run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        run_dir = os.path.join(cd.runs_dir(), run_id)
        os.makedirs(os.path.join(run_dir, "tmp"))
        opts = cd.resolve_options(args)
        eng = cd.engine_setup.current()
        engine = {"eng": eng, "info": cd.engine_setup.require_engine(eng), "account": cd.expected_account(),
                  "subagents": cd.subagents_setting(), "permissions": cd.permissions_setting()}
        if opts["tools"] == "read":
            engine["read_paths"] = cd.effective_read_paths()
        cd.prepare_run(opts, "Do the task.", run_id, run_dir, time.time(), engine)
        return run_dir

    def supervise_here(self, run_dir, through_main=False):
        """Supervise a prepared run in this process: by supervise, or with `through_main` by main's _supervise branch
        (its fork returning as in the child, which main then is), which must exit 0. Returns summary.json. Callers
        passing `through_main` must patch cd.faulthandler and cd.threading: main would otherwise arm a real timer that
        ends this process, and start the re-arming thread in it."""
        handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        lease = cd.flock(os.path.join(run_dir, "lock"))  # the lease start_run hands over
        try:
            if through_main:
                argv = ["_supervise", run_dir, str(lease)]
                with mock.patch.object(cd.os, "fork", return_value=0):
                    self.assertEqual(cd.main(argv), cd.EXIT_OK)
            else:
                cd.supervise(run_dir, lease)
        finally:
            for s, handler in handlers.items():
                signal.signal(s, handler)
        return cd.read_json(os.path.join(run_dir, "summary.json"))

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

    @staticmethod
    def waiting_on_lock(proc, path, seconds=20):
        """Whether `proc` reached the lock file `path` and still waits there: it has the file open (flock opens it,
        then blocks while this process holds the lock) and has not ended."""
        want, deadline = os.path.realpath(path), time.monotonic() + seconds
        while proc.poll() is None and time.monotonic() < deadline:
            listed = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(proc.pid), "-Fn"], capture_output=True,
                                    text=True).stdout
            if any(line[1:] == want for line in listed.splitlines() if line.startswith("n")):
                return proc.poll() is None
            time.sleep(0.05)
        return False

    @staticmethod
    def still_waiting(proc, seconds):
        try:
            proc.wait(timeout=seconds)
            return False
        except subprocess.TimeoutExpired:
            return True

    def result(self, proc, timeout=30):
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, self.read_report(out) if out.startswith("run_id: ") else json.loads(out)

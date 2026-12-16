import contextlib
import errno
import io
import json
import lzma
import os
import re
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers import Env, cd, stop_leftovers


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                          text=True).stdout.strip()[:1] not in ("Z", "")


def write_tree(root, files):
    """Create `files` (relative path: bytes) under root; returns root."""
    for rel, data in files.items():
        os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
        with open(os.path.join(root, rel), "wb") as f:
            f.write(data)
    return root


def read_tree(root):
    """Relative path: bytes of every file under root (a symlink: ("->", its target))."""
    found = {}
    for d, dirs, names in os.walk(root):
        for n in names + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
            p = os.path.join(d, n)
            if os.path.islink(p):
                found[os.path.relpath(p, root)] = ("->", os.readlink(p))
            else:
                with open(p, "rb") as f:
                    found[os.path.relpath(p, root)] = f.read()
    return found


class Killed(Exception):
    """A gc stopped at that point."""


PRUNED = "the conversation of run {} was pruned by gc on {}; its answer, summary and diff are kept"


class Runs(Env):

    def test_looking_at_an_abandoned_directory_does_not_make_it_look_new(self):
        # Its launcher died before locking it: no lock, no run.json, so its age is its directory's mtime, which
        # creating a lock file in it would reset (then status says starting and gc keeps it for another 7 days).
        rid = "20200101-000000-dddddd"
        rdir, old = os.path.join(self.state, "runs", rid), int(time.time()) - 8 * 86400
        os.makedirs(rdir)
        os.utime(rdir, (old, old))
        self.assertEqual([self.cli("status", rid)[1].get("failure_reason") for _ in range(2)], ["launch_failed"] * 2)
        self.assertNotIn("details:", self.cli("status", rid)[1]["report"])  # no summary.json to point at
        self.assertEqual((os.listdir(rdir), os.path.getmtime(rdir)), ([], old))
        self.assertEqual(self.cli("gc")[1]["removed"], [rid])

    def test_start_time_independent_of_caller_time_zone(self):
        os.environ["TZ"] = "Asia/Tokyo"
        tokyo = cd.proc_start(os.getpid())
        os.environ["TZ"] = "America/New_York"
        self.assertEqual(cd.proc_start(os.getpid()), tokyo)
        self.assertEqual(cd.ps_table()[os.getpid()][2], tokyo)

    def test_zombie_is_not_alive(self):
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        time.sleep(0.3)
        try:
            self.assertIsNone(cd.proc_start(pid))
            self.assertNotIn(pid, cd.ps_table())
        finally:
            os.waitpid(pid, 0)
        self.assertIsNotNone(cd.proc_start(os.getpid()))
        self.assertFalse(cd.alive(999999, None))
        self.assertFalse(cd.alive(os.getpid(), None))

    def test_wait_on_a_starting_run_is_still_running(self):
        rid = "20200101-000000-cccccc"
        rdir = os.path.join(self.state, "runs", rid)
        os.makedirs(rdir)
        self.addCleanup(os.close, cd.flock(os.path.join(rdir, "lock")))  # its launcher is still at work
        cd.write_json_atomic(os.path.join(rdir, "run.json"), {"run_id": rid, "created": 1,
                                                              "format_version": cd.FORMAT_VERSION, "engine": "sdk"})
        start = time.time()
        code, st = self.cli("wait", rid, "2")
        self.assertEqual((code, st["state"]), (124, "starting"))
        self.assertGreaterEqual(time.time() - start, 1.5)
        code, st = self.cli("status", rid)
        self.assertEqual(code, 124)

    def test_unknown_run_is_usage_error(self):
        code, out = self.cli("wait", "20990101-000000-abcdef")
        self.assertEqual(code, 3)
        code, out = self.cli("stop", "../etc")
        self.assertEqual(code, 3)


class Pruning(Env):
    """gc's parts, each alone: grouping, the classifier, what a prune drops, compression and emptying the trash."""
    OLDER, PURGE = 1000, 100  # cutoffs: born before 100 is due for the purge, before 1000 for the prune

    @staticmethod
    def rec(born=500, state="ended", files=(), diff="d.patch", **meta):
        """A run as classify_runs sees it; meta options=None leaves out its options (Copilot never started)."""
        meta = {k: v for k, v in dict({"options": {}}, **meta).items() if v is not None}
        summary = {"files_changed": None if files is None else list(files), "diff_file": diff} \
            if state == "ended" and "options" in meta else None
        return {"meta": meta, "summary": summary, "born": born, "state": state}

    def test_runs_are_grouped_by_conversation(self):
        runs = [{"id": "a", "meta": {"session_uuid": "u1"}}, {"id": "b", "meta": {"session_uuid": "u1",
                                                                                 "resumed_from": "a"}},
                {"id": "x", "meta": {}}, {"id": "y", "meta": {"run_id": "y", "created": 1}},
                {"id": "c", "meta": {"session_uuid": "u3"}}]
        self.assertEqual([[r["id"] for r in g] for g in cd.group_runs(runs)], [["a", "b"], ["x"], ["y"], ["c"]])

    def test_what_gc_does_with_a_group_of_runs(self):
        rec, changed = self.rec, [{"status": "A", "path": "x"}]
        cases = [
            ([rec(born=1000)], "leave"),  # not yet due
            ([rec(born=999)], "prune"),
            ([rec(born=100)], "prune"),  # not yet due for the purge
            ([rec(born=99)], "purge"),
            ([rec(born=50), rec(born=1000)], "leave"),  # a conversation goes when all its runs are due
            ([rec(born=50), rec(born=60, state="active")], "leave"),
            ([rec(born=2000, pruned=1)], "prune"),  # marked: an interrupted prune is completed
            ([rec(born=50), rec(born=2000, pruned=1)], "prune"),
            ([rec(born=50, pruned=1)], "purge"),
            ([rec(born=2000, pruned=1), rec(born=2000, state="active")], "leave"),
            ([rec(state="unknown")], "unresolved"),
            ([rec(born=1000, state="unknown")], "unresolved"),  # whatever its age: the preview settles nothing
            ([rec(born=50), rec(state="unknown")], "unresolved"),
            ([rec(born=50, state="unknown"), rec(born=1000)], "unresolved"),
            ([rec(state="unknown", options=None)], "launch_failed"),
            ([rec(born=1000, state="unknown", options=None)], "unresolved"),  # may still be launching
            ([rec(options=None)], "launch_failed"),
            ([rec(born=50, options=None)], "purge"),
            ([rec(state="active", options=None)], "leave"),
            ([rec(isolate_source="/r"), rec(isolate_source="/r", files=None, diff=None)], "kept_whole"),
            ([rec(isolate_source="/r", files=changed, diff=None)], "kept_whole"),  # changes without a diff
            ([rec(files=None, diff=None), rec(isolate_source="/r")], "kept_whole"),
            ([rec(born=99, isolate_source="/r", files=None, diff=None)], "purge"),
            ([rec(isolate_source="/r", files=changed)], "prune"),
            ([rec(isolate_source="/r", files=[], diff=None)], "prune"),
            ([rec(files=None, diff=None)], "prune"),  # in place: the changes are in the caller's tree
            ([rec(files=changed, diff=None)], "prune"),
            ([dict(rec(isolate_source="/r", pruned=1), summary=None)], "prune"),  # marked, its summary deleted since
        ]
        self.assertEqual([cd.classify_runs(runs, self.OLDER, self.PURGE) for runs, _ in cases],
                         [outcome for _, outcome in cases])
        self.assertEqual([cd.classify_runs(runs, self.OLDER, None) for runs in ([rec(born=1)], [rec(born=1, pruned=1)],
                                                                                [rec(born=1, options=None)])],
                         ["prune", "prune", "launch_failed"])

    CONV = "home/session-state/0f8e2b4c-1111-2222-3333-444455556666/"
    KEPT_IN_HOME = {CONV + "files/shot.png": b"png", CONV + "files/deep/log.txt": b"log",
                    CONV + "checkpoints/1.md": b"c", CONV + "research/r.md": b"r", CONV + "plan.md": b"plan"}
    DROPPED_FROM_HOME = {"home/config.json": b"{}", "home/logs/copilot.log": b"l", "home/session-store.db": b"db",
                         CONV + "events.jsonl": b"e", CONV + "session.db": b"s", CONV + "rewind-file-snapshots/x": b"x",
                         "home/session-state/stray.txt": b"t"}

    def test_a_prune_drops_its_lists_and_the_home_outside_the_allowlist(self):
        outside = write_tree(os.path.join(self.tmp, "outside"), {"events.jsonl": b"not ours"})
        kept = dict(self.KEPT_IN_HOME, **{"run.json": b"{}", "summary.json": b"{}", "answer.md": b"a",
                                          "messages.md": b"m", "diff.patch": b"d", "inputs/i.txt": b"i",
                                          "events.jsonl.xz": b"xz", "stderr.log": b"", "brief.md": b"b"})
        dropped = dict(self.DROPPED_FROM_HOME, **{"tmp/cache/blob": b"t", "work/a.txt": b"w", "work.tmp/b": b"w",
                                                  "caller-dirty.patch": b"p", "events.jsonl.xz.tmp": b"partial",
                                                  cd.RUNTIME_ENV: b"{}", "control/done/x.json": b"{}",
                                                  "progress.json": b"{}", "waiting.json": b"{}"})
        rdir = write_tree(os.path.join(self.tmp, "run"), dict(kept, **dropped))
        os.symlink(outside, os.path.join(rdir, "home", "session-state", "linked"))
        os.symlink(outside, os.path.join(rdir, self.CONV, "linked"))
        parts = cd.dropped_parts(rdir, cd.RUN_DROPPED)
        expected = ["tmp", "work", "work.tmp", "caller-dirty.patch", "events.jsonl.xz.tmp", cd.RUNTIME_ENV, "control",
                    "progress.json", "waiting.json", "home/config.json", "home/logs", self.CONV + "events.jsonl",
                    self.CONV + "linked", self.CONV + "rewind-file-snapshots", self.CONV + "session.db",
                    "home/session-state/linked", "home/session-state/stray.txt", "home/session-store.db"]
        self.assertEqual(parts, [os.path.join(rdir, p) for p in expected])
        warnings = []
        cd.drop(parts, warnings)
        trash = os.path.join(self.state, "trash")
        self.assertEqual((warnings, read_tree(rdir), len(os.listdir(trash))), ([], kept, len(expected)))
        self.assertTrue(all(re.fullmatch("[0-9a-f]{32}", n) for n in os.listdir(trash)))
        self.assertEqual(read_tree(outside), {"events.jsonl": b"not ours"})

    def test_compression_replaces_the_stream_losslessly(self):
        raw = b"".join(json.dumps({"type": "assistant.message_delta", "data": {"deltaContent": f"word {i} "}}).encode()
                       + b"\n" for i in range(3000))
        rdir = write_tree(os.path.join(self.tmp, "run"),
                          {"events.jsonl": raw, "events.jsonl.xz.tmp": b"left by a stopped gc"})
        saved = cd.compress_stream(rdir)
        with open(os.path.join(rdir, "events.jsonl.xz"), "rb") as f:
            xz = f.read()
        self.assertEqual((lzma.decompress(xz), xz, saved), (raw, lzma.compress(raw, preset=6), len(raw) - len(xz)))
        self.assertEqual(sorted(os.listdir(rdir)), ["events.jsonl.xz"])
        self.assertEqual(cd.compress_stream(rdir), 0)  # nothing left to compress
        with open(os.path.join(rdir, "events.jsonl.xz"), "rb") as f:
            self.assertEqual(f.read(), xz)
        self.assertEqual(cd.compress_stream(os.path.join(self.tmp, "gone")), 0)


    def test_untracked_means_changes_that_may_be_missing_from_the_patch(self):
        changed = [{"status": "A", "path": "x"}]
        cases = [(None, None, True), (None, "d.patch", True), (changed, None, True), (changed, "d.patch", False),
                 ([], None, False)]
        self.assertEqual([cd.untracked({"files_changed": f, "diff_file": d}) for f, d, _ in cases],
                         [u for _, _, u in cases])

    def test_compression_never_writes_through_a_scratch_path_left_there(self):
        rdir, target = os.path.join(self.tmp, "r"), os.path.join(self.tmp, "elsewhere")
        write_tree(rdir, {"events.jsonl": b"events\n" * 100})
        with open(target, "wb") as f:
            f.write(b"keep")
        os.symlink(target, os.path.join(rdir, "events.jsonl.xz.tmp"))
        cd.compress_stream(rdir)
        self.assertEqual(os.listdir(rdir), ["events.jsonl.xz"])
        self.assertFalse(os.path.islink(os.path.join(rdir, "events.jsonl.xz")))
        with open(os.path.join(rdir, "events.jsonl.xz"), "rb") as f:
            self.assertEqual(lzma.decompress(f.read()), b"events\n" * 100)
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"keep")

    def test_compression_leaves_a_scratch_file_another_process_created_meanwhile(self):
        rdir = write_tree(os.path.join(self.tmp, "r"), {"events.jsonl": b"events\n", "events.jsonl.xz.tmp": b"theirs"})
        unlink, calls = os.unlink, []

        def late(path):  # the other process creates its file again right after the leftover is deleted
            unlink(path)
            if not calls:
                with open(path, "wb") as f:
                    f.write(b"theirs")
            calls.append(path)

        with mock.patch.object(cd.os, "unlink", late):
            with self.assertRaises(FileExistsError):
                cd.compress_stream(rdir)
        self.assertEqual(read_tree(rdir), {"events.jsonl": b"events\n", "events.jsonl.xz.tmp": b"theirs"})

    def test_a_compression_that_cannot_be_published_leaves_only_the_raw_stream(self):
        rdir = write_tree(os.path.join(self.tmp, "r"), {"events.jsonl": b"events\n"})
        with mock.patch.object(cd.os, "replace", side_effect=OSError(errno.EXDEV, "cross-device")):
            with self.assertRaises(OSError):
                cd.compress_stream(rdir)
        self.assertEqual(os.listdir(rdir), ["events.jsonl"])

    def test_a_stream_that_cannot_be_compressed_at_the_end_is_left_whole_for_gc(self):
        # compress_ended_stream, after the summary: a failure is one line on stderr (supervisor.log).
        raw = b"events\n" * 1000
        for failure in (OSError(errno.ENOSPC, "No space left on device"), lzma.LZMAError("bad")):
            rdir = write_tree(os.path.join(self.tmp, type(failure).__name__), {"events.jsonl": raw})

            def failing(src, dst, *args):
                dst.write(src.read(100))
                raise failure

            err = io.StringIO()
            with mock.patch.object(cd.shutil, "copyfileobj", failing), contextlib.redirect_stderr(err):
                cd.compress_ended_stream(rdir)
            self.assertEqual(read_tree(rdir), {"events.jsonl": raw})
            self.assertIn(f"could not compress {rdir}/events.jsonl ({failure})", err.getvalue())
    def test_a_prune_never_follows_a_symlinked_home_or_session_state(self):
        outside = write_tree(os.path.join(self.tmp, "outside"), {"u/events.jsonl": b"e", "u/files/f": b"f"})
        linked_state, linked_home = (write_tree(os.path.join(self.tmp, n), {"run.json": b"{}"}) for n in ("a", "b"))
        os.makedirs(os.path.join(linked_state, "home"))
        os.symlink(outside, os.path.join(linked_state, "home", "session-state"))
        os.symlink(outside, os.path.join(linked_home, "home"))
        self.assertEqual([cd.dropped_parts(d, cd.RUN_DROPPED) for d in (linked_state, linked_home)],
                         [[os.path.join(linked_state, "home", "session-state")], []])
        warnings = []
        cd.drop(cd.dropped_parts(linked_state, cd.RUN_DROPPED), warnings)
        self.assertEqual((warnings, os.listdir(os.path.join(linked_state, "home"))), ([], []))
        self.assertEqual(read_tree(outside), {"u/events.jsonl": b"e", "u/files/f": b"f"})

    def test_a_part_that_cannot_be_dropped_is_reported_and_the_rest_dropped(self):
        rdir = write_tree(os.path.join(self.tmp, "run"), {"tmp/x": b"t", "caller-dirty.patch": b"{}"})
        rename = os.rename

        def refused(src, dst):
            if src.endswith("caller-dirty.patch"):
                raise PermissionError(13, "Permission denied", src)
            return rename(src, dst)

        warnings = []
        with mock.patch.object(cd.os, "rename", refused):
            cd.drop(cd.dropped_parts(rdir, cd.RUN_DROPPED), warnings)
        self.assertEqual(warnings, [f"could not drop {rdir}/caller-dirty.patch ([Errno 13] Permission denied: "
                                    f"'{rdir}/caller-dirty.patch'); the next gc tries again"])
        self.assertEqual(read_tree(rdir), {"caller-dirty.patch": b"{}"})

    def test_emptying_the_trash_removes_files_and_read_only_trees(self):
        trash = os.path.join(self.state, "trash")
        outside = write_tree(os.path.join(self.tmp, "outside"), {"keep.txt": b"keep"})
        write_tree(trash, {"file": b"12345", "ro/sub/deeper/f": b"1234567", "ro/g": b"12"})
        os.symlink(outside, os.path.join(trash, "link"))
        # Hard links, as a local git clone's objects are: deleting them frees nothing.
        os.link(os.path.join(outside, "keep.txt"), os.path.join(trash, "hardlink"))
        os.link(os.path.join(outside, "keep.txt"), os.path.join(trash, "ro", "sub", "hardlink"))
        for d in ("ro/sub/deeper", "ro/sub", "ro"):
            os.chmod(os.path.join(trash, d), 0o500)
        os.chmod(os.path.join(trash, "ro", "g"), 0o400)
        warnings, freed = cd.empty_trash()
        self.assertEqual((warnings, freed, os.listdir(trash)), ([], 5 + 7 + 2 + len(outside), []))
        self.assertEqual(read_tree(outside), {"keep.txt": b"keep"})
        self.assertEqual(os.stat(os.path.join(outside, "keep.txt")).st_nlink, 1)

    def test_what_cannot_be_listed_stays_in_the_trash_with_a_warning(self):
        trash = os.path.join(self.state, "trash")
        write_tree(trash, {"locked/f": b"123", "file": b"12345"})
        os.chmod(os.path.join(trash, "locked"), 0)
        try:
            warnings, freed = cd.empty_trash()
        finally:
            os.chmod(os.path.join(trash, "locked"), 0o700)
        self.assertEqual((len(warnings), freed, os.listdir(trash)), (1, 5, ["locked"]))
        self.assertTrue(warnings[0].startswith(f"could not delete {trash}/locked ([Errno 13] Permission denied"),
                        warnings[0])
        self.assertEqual(cd.empty_trash(), ([], 3))


class Gc(Env):
    """The gc pass: what it prunes, purges and keeps whole, its locks, and what a pass stopped half-way leaves."""
    NOTHING = {"removed": [], "pruned": [], "warnings": [], "freed_bytes": 0}

    def test_a_run_copilot_never_started_is_removed_whole_at_the_prune_age(self):
        old, young = (os.path.join(self.state, "runs", f"20200101-000000-{x}") for x in ("aaaaaa", "bbbbbb"))
        for rdir, days in ((old, 8), (young, 6)):
            write_tree(rdir, {"tmp/x": b"12345"})
            cd.write_json_atomic(os.path.join(rdir, "run.json"),
                                 {"run_id": os.path.basename(rdir), "created": time.time() - days * 86400,
                                  "format_version": cd.FORMAT_VERSION, "engine": "sdk"})
        size = self.du(old)
        self.assertEqual(self.cli("gc"), (0, dict(self.NOTHING, removed=[os.path.basename(old)], freed_bytes=size)))
        self.assertEqual(os.listdir(cd.runs_dir()), [os.path.basename(young)])



class Watchdog(Env):
    """A supervisor never outlives its run's deadline by more than six hours (COPILOT_DELEGATE_WATCHDOG_SECONDS)."""

    def test_the_watchdog_is_armed_then_rearmed_with_the_wall_clock_time_left(self):
        # Its timer stops while the machine sleeps; each re-arming counts from the wall clock again, at least 1 s.
        run_dir = os.path.join(self.tmp, "run")
        os.makedirs(run_dir)
        cd.write_json_atomic(os.path.join(run_dir, "run.json"), {"created": 1000, "options": {"timeout": 100}})
        cutoff = 1000 + 100 + 6 * 3600
        clock = [cutoff - 7200]
        woke = iter([cutoff - 3000, cutoff + 50])  # each wait for the next re-arming, the machine slept through

        class Stop(BaseException):  # past the re-arming thread's handler, which takes every Exception
            pass

        def sleep(seconds):
            clock[0] = next(woke, None)
            if clock[0] is None:
                raise Stop

        with mock.patch.object(cd.threading, "Thread") as thread, \
                mock.patch.object(cd.faulthandler, "dump_traceback_later") as arm, \
                mock.patch.object(cd.time, "time", lambda: clock[0]), \
                mock.patch.object(cd.time, "sleep", side_effect=sleep) as sleeps:
            cd.start_watchdog(run_dir)
            thread.assert_called_once_with(target=mock.ANY, args=(cutoff,), daemon=True)
            thread.return_value.start.assert_called_once_with()
            with self.assertRaises(Stop):
                thread.call_args.kwargs["target"](cutoff)
        self.assertEqual(arm.call_args_list, [mock.call(7200, exit=True), mock.call(3000, exit=True),
                                              mock.call(1, exit=True)])
        self.assertEqual(sleeps.call_args_list, [mock.call(600)] * 3)


class Leftovers(Env):
    """stop_leftovers, which tearDown runs before it deletes the test's tmp dir."""

    def leftover(self, code):
        """A Python child that has the test's dir in its environment only, out of reach of a command-line match. It
        runs `code`, with os, signal, subprocess and time imported, and `ready(pid)` to report a pid; returns (the
        child, that pid). Killed and reaped at cleanup."""
        ready = os.path.join(self.tmp, "ready")
        child = subprocess.Popen([sys.executable, "-c", "import os, signal, subprocess, time\n"
                                  "def ready(pid): open(os.environ['READY'], 'w').write(str(pid))\n" + code],
                                 env=dict(os.environ, READY=ready))
        self.addCleanup(lambda: (child.kill(), child.wait()))
        return child, self.wait_pid_file(ready)

    @staticmethod
    def ps(*args):
        """pid → the rest of each line of `ps -o pid=,command= …`."""
        out = subprocess.run(["ps", *args, "-o", "pid=,command="], capture_output=True, text=True).stdout
        return {int(pid): rest for pid, _, rest in (line.strip().partition(" ") for line in out.splitlines())}

    def test_a_term_ignoring_descendant_orphaned_during_the_grace_is_killed_once_it_has_passed(self):
        # The parent exits on its TERM; its /bin/sleep child inherited TERM ignored and runs without the dir in its
        # environment, so from then on it is neither found nor a descendant, and its parent pid has changed.
        parent, sleeper = self.leftover("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                                        "sleeper = subprocess.Popen(['/bin/sleep', '300'],"
                                        " env={'PATH': '/usr/bin:/bin'})\n"
                                        "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
                                        "ready(sleeper.pid)\nsleeper.wait()")
        start = cd.proc_start(sleeper)
        self.addCleanup(lambda: cd.alive(sleeper, start) and os.kill(sleeper, signal.SIGKILL))
        with_env = self.ps("-A", "-E", "-ww")
        self.assertIn(self.tmp, with_env[parent.pid])
        self.assertNotIn(self.tmp, with_env[sleeper])
        began = time.time()
        stop_leftovers(self.tmp, grace=1)
        took = time.time() - began
        gone = time.time() + 2  # for the KILL to land
        while pid_alive(sleeper) and time.time() < gone:
            time.sleep(0.05)
        self.assertFalse(pid_alive(sleeper))
        # The parent ended on its TERM, during the grace; the sleeper outlived its own and was killed once it passed.
        self.assertEqual(parent.wait(timeout=5), -signal.SIGTERM)
        self.assertTrue(1 <= took < 5, took)

    def test_teardown_stops_what_the_test_left_behind_then_deletes_its_dir(self):
        left, pid = self.leftover("ready(os.getpid())\ntime.sleep(300)")
        self.assertEqual(pid, left.pid)
        # Cleanups run after tearDown, this one before the leftover's own.
        self.addCleanup(lambda: self.assertEqual((left.wait(timeout=5), os.path.exists(self.tmp)),
                                                 (-signal.SIGTERM, False)))


if __name__ == "__main__":
    unittest.main()

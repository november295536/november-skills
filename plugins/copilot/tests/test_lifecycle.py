import contextlib
import errno
import faulthandler
import io
import json
import lzma
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
import uuid
from unittest import mock

from helpers import FAKE, Env, cd, fixture, stop_leftovers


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
    def test_the_cli_engine_warns_that_it_is_a_fallback(self):
        # From 1.0.0 (plan §1 Migration): every CLI-engine run says so, in its start output and its summary.
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        self.assertEqual((code, out["warnings"][0]), (0, cd.CLI_FALLBACK))
        code, summary = self.cli("wait", out["run_id"], "30")
        self.assertEqual((code, summary["warnings"].count(cd.CLI_FALLBACK)), (0, 1))
        self.assertIn("narrower than the SDK engine", cd.CLI_FALLBACK)
        # models (fresh and cached) and doctor say it too: a persistent COPILOT_DELEGATE_ENGINE=cli is otherwise silent.
        for argv in (("models", "--refresh"), ("models",), ("doctor",)):
            self.assertIn(cd.CLI_FALLBACK, self.cli(*argv)[1]["warnings"], argv)
        policy = os.path.join(self.tmp, "bogus.json")
        with open(policy, "w") as f:
            json.dump({"tools": "bogus"}, f)
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--policy", policy)
        self.assertEqual((code, out["error"]), (cd.EXIT_USAGE, "--tools must be read, auto or all"))

    def test_run_wait_done_and_json_contract(self):
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        self.assertEqual(code, 0)
        self.assertEqual(out["state"], "running")
        code, summary = self.cli("wait", out["run_id"], "30")
        self.assertEqual((code, summary["state"]), (0, "done"))
        self.assertIsNone(summary["files_changed"])
        self.assertTrue(any("not a git repository" in w for w in summary["warnings"]))
        with open(summary["answer_file"]) as f:
            self.assertTrue(f.read().strip())
        code, again = self.cli("result", out["run_id"])
        self.assertEqual((code, again["state"]), (0, "done"))

    def test_launch_uses_clean_env_dedicated_home_and_prompt_prefix(self):
        os.environ.update(GH_TOKEN="x", AWS_SECRET_ACCESS_KEY="y")
        self.run_and_wait()
        call = self.recorded()[0]
        env = call["env"]
        for name in ("GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "COPILOT_DELEGATE_STATE"):
            self.assertNotIn(name, env)
        self.assertTrue(env["COPILOT_HOME"].startswith(self.state))
        self.assertTrue(env["TMPDIR"].startswith(self.state))
        prompt = call["argv"][call["argv"].index("-p") + 1]
        self.assertTrue(prompt.startswith(cd.OUTWARD_LINE))
        self.assertTrue(prompt.endswith("Do the task."))

    def test_an_ended_run_keeps_its_event_stream_compressed(self):
        run_dir, compress, raw = self.prepare_here(), cd.compress_stream, []

        def capture(rdir):
            with open(os.path.join(rdir, "stdout.raw"), "rb") as f:
                raw.append(f.read())
            return compress(rdir)

        with mock.patch.object(cd, "compress_stream", capture):
            s = self.supervise_here(run_dir)
        self.assertEqual(s["state"], "done")
        self.assertEqual(self.streams(run_dir), ["stdout.raw.xz"])
        with open(os.path.join(run_dir, "stdout.raw.xz"), "rb") as f:
            self.assertEqual([lzma.decompress(f.read())], raw)
        self.assertIn(b'"type": "result"', raw[0])

    def test_a_session_turn_gives_up_the_session_lock_before_compressing(self):
        run_dir, path = self.prepare_here("--session", "s1"), cd.session_lock_path("s1")
        lock, free = cd.flock(path), []
        held = os.dup(lock)  # as the launcher's copy: closing alone would not give the lock up
        self.addCleanup(os.close, held)

        def probe(rdir):
            fd = cd.flock(path, blocking=False)
            free.append(fd is not None)
            if fd is not None:
                os.close(fd)

        with mock.patch.object(cd, "compress_ended_stream", probe):
            s = self.supervise_here(run_dir, session_lock=lock)
        self.assertEqual((s["state"], free), ("done", [True]))
        with self.assertRaises(OSError):
            os.fstat(lock)

    def handed_over(self, name="s1", publish=None, ready=None, fail=None, before_ready=None):
        """Supervise a session turn at --tools all, after an earlier turn at read, with the launcher's session lock.
        `publish`/`ready`: run after the supervisor publishes / creates ready; `fail`: functions made to raise.
        Returns session.json, once the session lock is checked free."""
        os.makedirs(cd.session_dir(name))
        path = os.path.join(cd.session_dir(name), "session.json")
        cd.write_json_atomic(path, {"current_run": "earlier", "last_tools": "read"})
        run_dir = self.prepare_here("--session", name, "--tools", "all")
        lock = cd.flock(cd.session_lock_path(name))
        self.addCleanup(os.close, lock)
        real_publish, real_ready = cd.publish_turn, cd.mark_ready

        def published(meta):
            prev = real_publish(meta)
            if publish:
                publish(run_dir)
            return prev

        def made_ready(rdir):
            if before_ready:
                before_ready(run_dir)
            real_ready(rdir)
            if ready:
                ready(run_dir)
        patches = [mock.patch.object(cd, "publish_turn", published), mock.patch.object(cd, "mark_ready", made_ready)]
        patches += [mock.patch.object(cd, f, side_effect=OSError(f)) for f in fail or ()]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            try:
                self.supervise_here(run_dir, session_lock=os.dup(lock))
            except (OSError, RuntimeError):
                pass
        free = cd.flock(cd.session_lock_path(name), blocking=False)
        self.assertIsNotNone(free)
        os.close(free)
        sess = cd.read_json(path)
        return run_dir, (sess["current_run"], sess["last_tools"])

    @staticmethod
    def abandon(run_dir):  # as the launcher does when it gives up
        for marker in ("abandoned", "stop-requested"):
            open(os.path.join(run_dir, marker), "w").close()

    def test_ready_is_the_handoff_of_a_session_turn(self):
        run_dir, turn = self.handed_over("ok")
        self.assertEqual(turn, (os.path.basename(run_dir), "all"))
        # given up before ready: put back
        run_dir, turn = self.handed_over("before", publish=self.abandon)
        self.assertEqual(turn, ("earlier", "read"))
        self.assertFalse(os.path.exists(os.path.join(run_dir, "ready")))
        # given up after ready: the turn had started and its level stands
        run_dir, turn = self.handed_over("after", ready=self.abandon)
        self.assertEqual(turn, (os.path.basename(run_dir), "all"))
        run_dir, turn = self.handed_over("failed", fail=["release_lease"])  # the first failure is past ready
        self.assertTrue(os.path.exists(os.path.join(run_dir, "ready")))
        self.abandon(run_dir)  # the launcher gives up once the supervisor has ended
        self.assertEqual(cd.read_json(os.path.join(cd.session_dir("failed"), "session.json"))["current_run"],
                         os.path.basename(run_dir))

    def test_a_turn_that_cannot_create_ready_is_put_back_whatever_else_fails(self):
        _, turn = self.handed_over("ready", fail=["mark_ready"])
        self.assertEqual(turn, ("earlier", "read"))
        _, turn = self.handed_over("cleanup", fail=["mark_ready", "finalize_once", "release_lease"])
        self.assertEqual(turn, ("earlier", "read"))

    def test_a_stop_or_a_failed_rename_before_ready_puts_the_turn_back(self):
        run_dir, turn = self.handed_over("signal", publish=lambda rdir: os.kill(os.getpid(), signal.SIGTERM))
        self.assertEqual(turn, ("earlier", "read"))
        self.assertFalse(os.path.exists(os.path.join(run_dir, "ready")))
        real = os.replace

        def no_ready(src, dst):
            if dst.endswith(os.sep + "ready"):
                raise OSError("rename")
            return real(src, dst)
        with mock.patch.object(cd.os, "replace", no_ready):
            run_dir, turn = self.handed_over("rename")
        self.assertEqual(turn, ("earlier", "read"))
        self.assertFalse(os.path.exists(os.path.join(run_dir, "ready")))

    def test_a_signal_during_the_handoff_comes_after_ready(self):
        held = []

        def term(run_dir):  # between the check and the rename
            held.append(signal.SIGTERM in signal.pthread_sigmask(signal.SIG_BLOCK, []))
            os.kill(os.getpid(), signal.SIGTERM)
        run_dir, turn = self.handed_over("held", before_ready=term)
        self.assertEqual(held, [True])
        self.assertTrue(os.path.exists(os.path.join(run_dir, "ready")))
        self.assertEqual(turn, (os.path.basename(run_dir), "all"))  # it had started: its level stands
        self.assertNotEqual(cd.read_json(os.path.join(run_dir, "summary.json"))["state"], "done")  # and it stopped

    def test_the_watchdog_thread_leaves_handoff_signals_to_the_main_thread(self):
        run_dir, real_sleep, seen = self.prepare_here(), time.sleep, []

        def sleep(seconds):  # the rearm thread's first wait: note its mask, then park it for good
            if "rearm" not in threading.current_thread().name:
                return real_sleep(seconds)
            blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])
            seen.append({signal.SIGTERM, signal.SIGINT} <= blocked)
            return real_sleep(10 ** 6)
        self.addCleanup(faulthandler.cancel_dump_traceback_later)
        with mock.patch.object(cd.time, "sleep", sleep):
            cd.start_watchdog(run_dir)  # arms the real faulthandler too; its native thread's mask is not visible here
            deadline = time.time() + 10
            while not seen and time.time() < deadline:
                real_sleep(0.01)
        self.assertEqual(seen, [True])  # a process signal can then only reach the main thread, which defers it
        self.assertNotIn(signal.SIGTERM, signal.pthread_sigmask(signal.SIG_BLOCK, []))  # the main thread's mask is back
        others = [t for t in threading.enumerate() if t is not threading.main_thread() and "rearm" not in t.name]
        if others:  # a thread of another test could take the signal
            print(f"\nskipping the handoff half: other threads alive: {others}", file=sys.stderr)
            self.skipTest(f"other threads alive: {others}")
        pending = []

        def term(rdir):  # in the handoff window, with the watchdog's thread running
            os.kill(os.getpid(), signal.SIGTERM)
            real_sleep(0.2)
            pending.append(signal.SIGTERM in signal.sigpending())
        run_dir, turn = self.handed_over("watched", before_ready=term)
        self.assertEqual(pending, [True])  # handled only once ready existed
        self.assertEqual(turn, (os.path.basename(run_dir), "all"))

    def test_an_abandoned_turn_never_starts_copilot(self):
        def abandoned_only(run_dir):
            open(os.path.join(run_dir, "abandoned"), "w").close()
        run_dir, turn = self.handed_over("only", publish=abandoned_only)
        self.assertEqual(turn, ("earlier", "read"))
        self.assertFalse(os.path.exists(os.path.join(run_dir, "stdout.raw")))  # Copilot's output, had it run
        self.assertNotEqual(cd.read_json(os.path.join(run_dir, "summary.json"))["state"], "done")

    def test_an_abandoned_turn_keeps_a_turn_that_replaced_it(self):
        def replaced(run_dir):
            cd.set_turn("s1", {"current_run": "later", "last_tools": "auto"})
            self.abandon(run_dir)
        _, turn = self.handed_over(publish=replaced)
        self.assertEqual(turn, ("later", "auto"))

    def test_main_hands_the_supervisor_the_session_lock_it_was_given(self):
        run_dir, path = self.prepare_here("--session", "s1"), cd.session_lock_path("s1")
        lock, free = cd.flock(path), []
        held = os.dup(lock)  # as the launcher's copy: closing alone would not give the lock up
        self.addCleanup(os.close, held)

        def probe(rdir):
            fd = cd.flock(path, blocking=False)
            free.append(fd is not None)
            if fd is not None:
                os.close(fd)

        with mock.patch.object(cd, "compress_ended_stream", probe), mock.patch.object(cd, "faulthandler"), \
                mock.patch.object(cd, "threading"):
            s = self.supervise_here(run_dir, through_main=True, session_lock=lock)
        self.assertEqual((s["state"], free), ("done", [True]))

    def test_the_launcher_hands_a_session_turn_its_session_lock_by_number(self):
        real, seen = subprocess.Popen, []

        def popen(argv, *args, **kw):
            if "_supervise" in argv:
                seen.append((argv, kw["pass_fds"]))
                raise OSError("stopped before the supervisor")
            return real(argv, *args, **kw)

        with mock.patch.object(cd.subprocess, "Popen", popen), contextlib.redirect_stdout(io.StringIO()):
            cd.main(["run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--session", "s1"])
            cd.main(["run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp])
        (turn, turn_fds), (run, run_fds) = seen
        self.assertEqual((len(turn_fds), turn[-2:]), (2, [str(turn_fds[0]), str(turn_fds[1])]))
        self.assertEqual((len(run_fds), run[-1]), (1, str(run_fds[0])))

    def test_compression_never_writes_through_a_scratch_path_left_there(self):
        rdir, target = os.path.join(self.tmp, "r"), os.path.join(self.tmp, "elsewhere")
        os.makedirs(rdir)
        with open(os.path.join(rdir, "stdout.raw"), "wb") as f:
            f.write(b"events\n" * 100)
        with open(target, "wb") as f:
            f.write(b"keep")
        os.symlink(target, os.path.join(rdir, "stdout.raw.xz.tmp"))
        cd.compress_stream(rdir)
        self.assertEqual(self.streams(rdir), ["stdout.raw.xz"])
        self.assertFalse(os.path.islink(os.path.join(rdir, "stdout.raw.xz")))
        with open(os.path.join(rdir, "stdout.raw.xz"), "rb") as f:
            self.assertEqual(lzma.decompress(f.read()), b"events\n" * 100)
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"keep")

    def test_compression_leaves_a_scratch_file_another_process_created_meanwhile(self):
        rdir = os.path.join(self.tmp, "r")
        os.makedirs(rdir)
        write_tree(rdir, {"stdout.raw": b"events\n", "stdout.raw.xz.tmp": b"theirs"})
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
        self.assertEqual(read_tree(rdir), {"stdout.raw": b"events\n", "stdout.raw.xz.tmp": b"theirs"})

    def test_a_compression_that_cannot_be_published_leaves_only_the_raw_stream(self):
        rdir = os.path.join(self.tmp, "r")
        os.makedirs(rdir)
        with open(os.path.join(rdir, "stdout.raw"), "wb") as f:
            f.write(b"events\n")
        with mock.patch.object(cd.os, "replace", side_effect=OSError(errno.EXDEV, "cross-device")):
            with self.assertRaises(OSError):
                cd.compress_stream(rdir)
        self.assertEqual(self.streams(rdir), ["stdout.raw"])

    def test_a_stream_that_cannot_be_compressed_at_the_end_is_left_whole_for_gc(self):
        run_dir = self.prepare_here()

        def no_space(src, dst, *args):
            dst.write(src.read(100))
            raise OSError(errno.ENOSPC, "No space left on device")

        err = io.StringIO()
        with mock.patch.object(cd.shutil, "copyfileobj", no_space), contextlib.redirect_stderr(err):
            s = self.supervise_here(run_dir)
        self.assertEqual(s["state"], "done")
        self.assertEqual(self.streams(run_dir), ["stdout.raw"])
        self.assertEqual(cd.analyse(cd.parse_events(os.path.join(run_dir, "stdout.raw")))["answer"],
                         cd.read_text(s["answer_file"]))
        self.assertIn(f"could not compress {run_dir}/stdout.raw", err.getvalue())

    def test_a_codec_error_at_the_end_is_reported_and_the_run_still_done(self):
        run_dir, err = self.prepare_here(), io.StringIO()
        with mock.patch.object(cd, "compress_stream", side_effect=lzma.LZMAError("bad")), \
                contextlib.redirect_stderr(err):
            s = self.supervise_here(run_dir)
        self.assertEqual((s["state"], self.streams(run_dir)), ("done", ["stdout.raw"]))
        self.assertIn(f"could not compress {run_dir}/stdout.raw (bad)", err.getvalue())

    def test_a_summary_written_again_reads_the_compressed_stream(self):
        _, s = self.run_and_wait()
        self.assertEqual(self.streams(s["run_dir"]), ["stdout.raw.xz"])
        answer = cd.read_text(s["answer_file"])
        for name in ("summary.json", "answer.md"):
            os.unlink(os.path.join(s["run_dir"], name))
        code, again = self.cli("result", s["run_id"])
        self.assertEqual((code, again["state"], cd.read_text(s["answer_file"])), (0, "done", answer))

    def test_a_failed_supervisor_leaves_the_stream_uncompressed(self):
        run_dir = self.prepare_here()
        with mock.patch.object(cd, "without_answer", side_effect=OSError("boom")):
            with self.assertRaisesRegex(OSError, "boom"):
                self.supervise_here(run_dir)
        self.assertEqual(cd.read_json(os.path.join(run_dir, "summary.json"))["state"], "failed")
        self.assertEqual(self.streams(run_dir), ["stdout.raw"])

    def test_in_place_edit_reported_with_patch(self):
        r = self.repo()
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("caller\n")
        os.environ.update(FAKE_MODE="edit,replay", FAKE_EDIT="a.txt", FAKE_FIXTURE=fixture("empty_answer.jsonl"))
        code, s = self.run_and_wait(cwd=r)
        self.assertEqual((code, s["state"]), (0, "done"))
        self.assertEqual(s["files_changed"], [{"status": "M", "path": "a.txt"}])
        with open(s["diff_file"]) as f:
            patch = f.read()
        self.assertIn("+edited by fake copilot", patch)
        self.assertNotIn("+caller", patch)
        self.assertIsNone(s["apply_cmd"])

    def test_isolate_returns_apply_cmd_and_leaves_checkout(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="made.txt")
        code, s = self.run_and_wait("--isolate", cwd=os.path.join(r, "sub"))
        self.assertEqual(s["state"], "done")
        self.assertFalse(os.path.exists(os.path.join(r, "sub", "made.txt")))
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "sub/made.txt"}])
        self.assertTrue(s["apply_cmd"].startswith(f"git -C {r} apply"))
        subprocess.run(s["apply_cmd"], shell=True, check=True, cwd=os.path.join(r, "sub"))
        self.assertTrue(os.path.exists(os.path.join(r, "sub", "made.txt")))
        self.assertEqual(self.recorded()[0]["cwd"], os.path.join(s["cwd"]))

    def test_bad_model_is_usage_exit(self):
        os.environ.update(FAKE_MODE="badmodel")
        code, s = self.run_and_wait()
        self.assertEqual((code, s["state"], s["failure_reason"]), (3, "failed", "invalid_request"))

    def test_crash_is_copilot_error(self):
        os.environ.update(FAKE_MODE="crash")
        code, s = self.run_and_wait()
        self.assertEqual((code, s["failure_reason"]), (2, "copilot_error"))

    def test_wait_returns_124_while_running(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="20")
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        code, st = self.cli("wait", out["run_id"], "1")
        self.assertEqual((code, st["state"]), (124, "running"))
        code, st = self.cli("result", out["run_id"])
        self.assertEqual(code, 124)
        self.cli("stop", out["run_id"])

    def test_stop_immediately_after_run(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        code, st = self.cli("stop", out["run_id"])
        self.assertEqual((code, st["state"]), (0, "aborted"))

    def test_stop_kills_setsid_grandchild_and_term_ignorer(self):
        gc_file = os.path.join(self.tmp, "gc.pid")
        os.environ.update(FAKE_MODE="grandchild,ignore_term,sleep,replay", FAKE_SLEEP="120",
                          FAKE_GRANDCHILD=gc_file)
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        grandchild = self.wait_pid_file(gc_file)
        self.assertTrue(pid_alive(grandchild))
        code, st = self.cli("stop", out["run_id"])
        self.assertEqual(st["state"], "aborted")
        time.sleep(0.5)
        self.assertFalse(pid_alive(grandchild))

    def test_stop_kills_orphan_left_in_process_group(self):
        orphan_file = os.path.join(self.tmp, "orphan.pid")
        os.environ.update(FAKE_MODE="orphan,sleep,replay", FAKE_SLEEP="120", FAKE_GRANDCHILD=orphan_file)
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        orphan = self.wait_pid_file(orphan_file)
        self.assertTrue(pid_alive(orphan))
        self.cli("stop", out["run_id"])
        time.sleep(0.5)
        self.assertFalse(pid_alive(orphan))

    def test_normal_exit_cleans_up_everything_copilot_started(self):
        orphan_file, gc_file = os.path.join(self.tmp, "orphan.pid"), os.path.join(self.tmp, "gc.pid")
        os.environ.update(FAKE_MODE="orphan,grandchild,sleep,replay", FAKE_SLEEP="1.5", FAKE_GRANDCHILD=gc_file)
        os.environ["FAKE_GRANDCHILD"] = gc_file
        code, s = self.run_and_wait(wait=60)
        self.assertEqual(s["state"], "done")
        self.assertFalse(pid_alive(self.wait_pid_file(gc_file)))

    def test_normal_exit_kills_detached_daemon_by_run_marker(self):
        daemon_file = os.path.join(self.tmp, "daemon.pid")
        os.environ.update(FAKE_MODE="daemon,replay", FAKE_GRANDCHILD=daemon_file)
        code, s = self.run_and_wait(wait=60)
        self.assertEqual(s["state"], "done")
        self.assertFalse(pid_alive(self.wait_pid_file(daemon_file)))
        self.assertEqual(self.recorded()[0]["env"]["COPILOT_DELEGATE_RUN"], s["run_id"])

    def test_normal_exit_kills_term_ignoring_orphan(self):
        orphan_file = os.path.join(self.tmp, "orphan.pid")
        os.environ.update(FAKE_MODE="orphan,replay", FAKE_GRANDCHILD=orphan_file)
        code, s = self.run_and_wait(wait=60)
        self.assertEqual(s["state"], "done")
        self.assertFalse(pid_alive(self.wait_pid_file(orphan_file)))

    def test_run_wait_zero_and_launch_fields(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="20")
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--wait", "0")
        self.assertEqual((code, out["state"]), (124, "running"))
        self.assertTrue(os.path.isdir(out["run_dir"]))
        self.assertIn("warnings", out)
        self.cli("stop", out["run_id"])

    def test_stop_on_finished_run(self):
        _, s = self.run_and_wait()
        code, out = self.cli("stop", s["run_id"])
        self.assertEqual((code, out["state"]), (0, "done"))

    def test_apply_and_undo_commands_quote_paths(self):
        r = self.repo("my repo")
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="made.txt")
        _, s = self.run_and_wait("--isolate", cwd=r)
        subprocess.run(s["apply_cmd"], shell=True, check=True)
        self.assertTrue(os.path.exists(os.path.join(r, "made.txt")))
        os.environ.update(FAKE_MODE="edit,replay", FAKE_EDIT="a.txt")
        _, s = self.run_and_wait(cwd=r)
        subprocess.run(s["undo_cmd"], shell=True, check=True)
        with open(os.path.join(r, "a.txt")) as f:
            self.assertEqual(f.read(), "one\n")

    def test_large_brief_goes_to_inputs_dir(self):
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief("x" * (cd.LARGE_BRIEF + 10)),
                             "--cwd", self.tmp, "--wait", "30")
        argv = self.recorded()[0]["argv"]
        self.assertEqual(argv[argv.index("--add-dir") + 1], os.path.join(out["run_dir"], "inputs"))

    def test_submodule_warning_in_place(self):
        r = self.repo()
        with open(os.path.join(r, ".gitmodules"), "w") as f:
            f.write('[submodule "m"]\n\tpath = m\n\turl = ./m\n')
        _, s = self.run_and_wait(cwd=r)
        self.assertTrue(any("submodules are not tracked" in w for w in s["warnings"]))

    def test_sandbox_restores_git_config_before_snapshot(self):
        r = self.repo()
        with open(os.path.join(r, ".git", "config"), "rb") as f:
            before = f.read()
        os.environ.update(FAKE_MODE="gitconfig,replay")
        _, s = self.run_and_wait("--sandbox", cwd=r)
        with open(os.path.join(r, ".git", "config"), "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertFalse(os.path.exists(os.path.join(r, "PWNED")))
        self.assertTrue(any("restored" in w for w in s["warnings"]))
        self.assertIn({"status": "A", "path": ".gitattributes"}, s["files_changed"])

    def test_launch_failed_and_gc(self):
        rid = "20200101-000000-abcdef"
        rdir = os.path.join(self.state, "runs", rid)
        os.makedirs(rdir)
        cd.write_json_atomic(os.path.join(rdir, "run.json"), {"run_id": rid, "created": 1})
        code, st = self.cli("status", rid)
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "launch_failed"))
        empty = os.path.join(self.state, "runs", "20200101-000000-eeeeee")  # died before writing run.json
        os.makedirs(empty)
        open(os.path.join(empty, "lock"), "w").close()
        os.utime(empty, (1, 1))
        fresh = os.path.join(self.state, "runs", "20200101-000000-ffffff")  # between its directory and its lock
        os.makedirs(fresh)
        self.assertEqual(self.cli("status", os.path.basename(fresh))[1]["state"], "starting")
        opened = os.path.join(self.state, "runs", "20200101-000000-cccccc")  # its lock created, not yet taken
        os.makedirs(opened)
        open(os.path.join(opened, "lock"), "w").close()
        self.assertEqual(self.cli("status", os.path.basename(opened))[1]["state"], "starting")
        starting = os.path.join(self.state, "runs", "20200101-000000-bbbbbb")
        os.makedirs(starting)
        self.addCleanup(os.close, cd.flock(os.path.join(starting, "lock")))  # its launcher is still at work
        cd.write_json_atomic(os.path.join(starting, "run.json"),
                             {"run_id": "20200101-000000-bbbbbb", "created": 1})
        _, done = self.run_and_wait("--session", "old")
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertIn(rid, out["removed"])
        self.assertIn(done["run_id"], out["removed"])
        self.assertIn("session:old", out["removed"])
        self.assertIn(os.path.basename(empty), out["removed"])
        self.assertNotIn("20200101-000000-bbbbbb", out["removed"])
        self.assertNotIn(os.path.basename(fresh), out["removed"])
        self.assertNotIn(os.path.basename(opened), out["removed"])

    def test_looking_at_an_abandoned_directory_does_not_make_it_look_new(self):
        # Its launcher died before locking it: no lock, no run.json, so its age is its directory's mtime, which
        # creating a lock file in it would reset (then status says starting and gc keeps it for another 7 days).
        rid = "20200101-000000-dddddd"
        rdir, old = os.path.join(self.state, "runs", rid), int(time.time()) - 8 * 86400
        os.makedirs(rdir)
        os.utime(rdir, (old, old))
        self.assertEqual([self.cli("status", rid)[1].get("failure_reason") for _ in range(2)], ["launch_failed"] * 2)
        self.assertEqual((os.listdir(rdir), os.path.getmtime(rdir)), ([], old))
        self.assertEqual(self.cli("gc")[1]["removed"], [rid])

    def test_models_via_acp(self):
        os.environ.update(FAKE_MODE="replay")
        code, out = self.cli("models", "--refresh")
        self.assertEqual([m["id"] for m in out["models"]], ["m1", "m2"])
        self.assertEqual(out["models"][1]["multiplier"], "0x")
        code, out = self.cli("models")
        self.assertEqual(out["source"], "cache")

    def test_models_hang_is_bounded(self):
        hanging = os.path.join(self.tmp, "hanging-copilot")
        with open(hanging, "w") as f:
            f.write(f'#!/bin/sh\nFAKE_MODE=acp_hang exec "{sys.executable}" "{FAKE}" "$@"\n')
        os.chmod(hanging, 0o755)
        os.environ["COPILOT_DELEGATE_BIN"] = hanging
        saved, cd.ACP_TIMEOUT = cd.ACP_TIMEOUT, 1
        try:
            start = time.time()
            code, out = self.cli("models", "--refresh")
        finally:
            cd.ACP_TIMEOUT = saved
        self.assertEqual(code, 1)
        self.assertIn("no answer", out["error"])
        self.assertLess(time.time() - start, 10)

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
        cd.write_json_atomic(os.path.join(rdir, "run.json"), {"run_id": rid, "created": 1})
        start = time.time()
        code, st = self.cli("wait", rid, "2")
        self.assertEqual((code, st["state"]), (124, "starting"))
        self.assertGreaterEqual(time.time() - start, 1.5)
        code, st = self.cli("result", rid)
        self.assertEqual(code, 124)

    def test_timeout(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        code, s = self.run_and_wait("--timeout", "2", wait=40)
        self.assertEqual((code, s["state"]), (2, "timeout"))

    def test_lost_supervisor_is_recovered_and_copilot_killed(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="edit,sleep,replay", FAKE_SLEEP="120", FAKE_EDIT="a.txt")
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", r)
        sup = self.wait_for_copilot(out["run_dir"])
        os.kill(sup["pid"], signal.SIGKILL)
        time.sleep(2.5)
        code, st = self.cli("status", out["run_id"])
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "supervisor_lost"))
        self.assertEqual(st["files_changed"], [{"status": "M", "path": "a.txt"}])
        time.sleep(0.5)
        self.assertFalse(pid_alive(sup["copilot_pid"]))

    def test_lost_supervisor_that_never_recorded_copilot_still_has_it_stopped(self):
        # It died between starting Copilot and recording its pid: Copilot is found by the run marker.
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="120")
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        sup_path = os.path.join(out["run_dir"], "supervisor.json")
        sup = self.wait_for_copilot(out["run_dir"])
        os.kill(sup["pid"], signal.SIGKILL)
        time.sleep(0.3)
        cd.write_json_atomic(sup_path, {"pid": sup["pid"], "start": sup["start"]})
        code, st = self.cli("status", out["run_id"])
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "supervisor_lost"))
        time.sleep(0.5)
        self.assertFalse(pid_alive(sup["copilot_pid"]))

    def test_stopping_a_lost_run_ends_it_aborted(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="120")
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        sup = self.wait_for_copilot(out["run_dir"])
        os.kill(sup["pid"], signal.SIGKILL)
        time.sleep(0.3)
        self.assertEqual(self.cli("stop", out["run_id"]), (0, {"run_id": out["run_id"], "state": "aborted"}))
        time.sleep(0.5)
        self.assertFalse(pid_alive(sup["copilot_pid"]))

    def test_a_run_whose_first_write_fails_leaves_no_directory(self):
        write = cd.write_json_atomic

        def disk_full(path, obj):
            if os.path.basename(path) == "run.json":
                raise OSError(28, "No space left on device")
            write(path, obj)

        with mock.patch.object(cd, "write_json_atomic", disk_full):
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        self.assertEqual((code, out["kind"], os.listdir(cd.runs_dir())), (1, "internal", []))

    def test_a_launch_that_gives_up_leaves_its_supervisor_the_run_lock_and_a_stop(self):
        # The run lock passes to the supervisor before it exists, so with the launcher gone and nothing recorded the
        # run is starting, not lost. The stop the launcher left keeps that supervisor from starting Copilot.
        reached, release = self.gate_supervisors()
        with mock.patch.object(cd, "LAUNCH_TIMEOUT", 1):
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        reached()
        self.assertEqual((code, out["kind"]), (1, "internal"))
        [rid] = os.listdir(cd.runs_dir())
        self.assertEqual(self.cli("status", rid)[1]["state"], "starting")
        release()
        code, s = self.cli("wait", rid, "30")
        self.assertEqual((code, s["state"]), (2, "aborted"))
        self.assertFalse(os.path.exists(self.record))

    def test_a_supervisor_records_itself_before_it_gives_up_the_run_lock(self):
        run_dir, held = self.prepare_here(), []
        write = cd.write_json_atomic

        def check(path, obj):
            write(path, obj)
            if path == os.path.join(run_dir, "supervisor.json") and not held:
                fd = cd.flock(os.path.join(run_dir, "lock"), blocking=False)
                held.append(fd is None)
                if fd is not None:
                    os.close(fd)

        with mock.patch.object(cd, "write_json_atomic", check):
            s = self.supervise_here(run_dir)
        self.assertEqual((held, s["state"]), ([True], "done"))

    def test_a_supervisor_that_fails_before_recording_itself_ends_the_run_failed_then_gives_up_the_run_lock(self):
        run_dir, write, flock = self.prepare_here(), cd.write_json_atomic, cd.flock

        def no_record(path, obj):
            if path == os.path.join(run_dir, "supervisor.json"):
                raise OSError("disk full")
            write(path, obj)

        def bounded(path, blocking=True):  # fails where flock would wait forever for a lock this process holds
            for _ in range(50):
                fd = flock(path, blocking=False)
                if fd is not None or not blocking:
                    return fd
                time.sleep(0.1)
            raise AssertionError(f"{path} is still held")

        def sweep(collect):  # still unrecorded, so the run lock alone keeps others from finding the run ended
            fd = flock(os.path.join(run_dir, "lock"), blocking=False)
            held.append(fd is None)
            if fd is not None:
                os.close(fd)
            return stop_processes(collect)

        def released(ctx):  # another process looks at the run as soon as its lock is free
            release_lease(ctx)
            seen.append(self.result(self.spawn("status", os.path.basename(run_dir)))[1].get("failure_reason"))

        held, seen, stop_processes, release_lease = [], [], cd.stop_processes, cd.release_lease
        with mock.patch.object(cd, "write_json_atomic", no_record), mock.patch.object(cd, "flock", bounded), \
                mock.patch.object(cd, "stop_processes", sweep), mock.patch.object(cd, "release_lease", released):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.supervise_here(run_dir)
        s = cd.read_json(os.path.join(run_dir, "summary.json"))
        self.assertEqual((s["state"], s["failure_reason"], os.path.exists(self.record), held, seen),
                         ("failed", "copilot_error", False, [True], ["copilot_error"]))

    def test_a_lost_run_finalized_by_another_before_its_lock_is_taken_keeps_that_summary(self):
        _, s = self.run_and_wait()
        os.unlink(os.path.join(s["run_dir"], "summary.json"))
        cd.write_json_atomic(os.path.join(s["run_dir"], "supervisor.json"), {"pid": 999999, "start": "x"})
        lock, flock, other = os.path.join(s["run_dir"], "lock"), cd.flock, dict(s, state="aborted")

        def finalized_first(path, *args, **kw):
            if path == lock:
                cd.write_json_atomic(os.path.join(s["run_dir"], "summary.json"), other)
            return flock(path, *args, **kw)

        with mock.patch.object(cd, "flock", finalized_first):
            code, st = self.cli("status", s["run_id"])
        self.assertEqual((code, st), (0, other))

    def test_a_supervisor_that_fails_before_recording_copilot_still_stops_it_and_ends_the_run_under_its_lock(self):
        # It fails right after starting Copilot, before tracking it: Copilot carries the run marker from its start.
        # It has given up the lease by then, so it takes the run lock again, here held by another process meanwhile.
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        run_dir, real_popen, real_start, started = self.prepare_here(), subprocess.Popen, cd.proc_start, []
        unlocked, holder, finalize, written = os.path.join(self.tmp, "unlocked"), [], cd.finalize, []
        hold = ("import fcntl, os, sys, time\nfd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
                "fcntl.flock(fd, fcntl.LOCK_EX)\nprint(flush=True)\ntime.sleep(1)\nopen(sys.argv[2], 'w').close()\n"
                "fcntl.flock(fd, fcntl.LOCK_UN)")

        def popen(argv, *args, **kw):
            proc = real_popen(argv, *args, **kw)
            if argv[0] == FAKE:
                started.append(proc)
                self.addCleanup(lambda: (proc.kill(), proc.wait()))
            return proc

        def failing(pid):
            if pid != os.getpid():
                if not holder:
                    holder.append(real_popen([sys.executable, "-c", hold, os.path.join(run_dir, "lock"), unlocked],
                                             stdout=subprocess.PIPE, text=True))
                    holder[0].stdout.readline()
                raise OSError("ps failed")
            return real_start(pid)

        def finalized(*args, **kw):
            written.append(os.path.exists(unlocked))
            return finalize(*args, **kw)

        with mock.patch.object(cd.subprocess, "Popen", popen), mock.patch.object(cd, "proc_start", failing), \
                mock.patch.object(cd, "finalize", finalized):
            with self.assertRaisesRegex(OSError, "ps failed"):
                self.supervise_here(run_dir)
        holder[0].communicate(timeout=5)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].wait(timeout=5), -signal.SIGTERM)
        self.assertEqual((cd.read_json(os.path.join(run_dir, "summary.json"))["state"], written), ("failed", [True]))

    def test_gc_keeps_a_run_whose_launch_completed_after_gc_read_it(self):
        # gc read the run while its launcher was preparing it (run.json without options, no supervisor), and the
        # launch completed before gc took the run lock: gc decides on what it re-reads under that lock.
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        reached, release = self.gate("git", '[ -n "$HOLD_LAUNCHER" ]')
        with mock.patch.dict(os.environ, HOLD_LAUNCHER="1"):
            launcher = self.spawn("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        reached()
        [rid] = os.listdir(cd.runs_dir())
        rdir, flock, launched = os.path.join(cd.runs_dir(), rid), cd.flock, []

        def launched_meanwhile(path, *args, **kw):
            if path == os.path.join(rdir, "lock") and not launched:
                before = (sorted(cd.read_json(os.path.join(rdir, "run.json"))),
                          os.path.exists(os.path.join(rdir, "supervisor.json")))
                release()
                launched.append((before, self.result(launcher)[0]))
            return flock(path, *args, **kw)

        with mock.patch.object(cd, "flock", launched_meanwhile):
            code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual(launched, [((["created", "engine", "format_version", "run_id"], False), 0)])
        self.assertEqual((code, out["removed"], out["pruned"]), (0, [], []))
        self.assertEqual(self.cli("status", rid)[1]["state"], "running")
        self.assertEqual(self.cli("stop", rid)[1]["state"], "aborted")

    def test_a_run_started_inside_another_is_stopped_with_it(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        _, outer = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        # As before resume: started by the outer run's Copilot, its supervisor inherits the outer run's marker.
        with mock.patch.dict(os.environ, {cd.RUN_MARKER: outer["run_id"]}):
            _, inner = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        sup = self.wait_for_copilot(inner["run_dir"])
        self.assertEqual(self.cli("stop", outer["run_id"])[1]["state"], "aborted")
        code, s = self.cli("wait", inner["run_id"], "20")
        self.assertEqual((code, s["state"]), (2, "aborted"))
        self.assertFalse(pid_alive(sup["copilot_pid"]))

    def test_a_run_is_locked_before_anything_can_read_it(self):
        write, gc = cd.write_json_atomic, []

        def gc_meanwhile(path, obj):
            write(path, obj)
            if os.path.basename(path) == "run.json" and not gc:
                gc.append(self.result(self.spawn("gc", "--older-than", "0", "--purge-after", "0")))

        with mock.patch.object(cd, "write_json_atomic", gc_meanwhile):
            code, s = self.run_and_wait()
        self.assertEqual((gc, code, s["state"]),
                         ([(0, {"removed": [], "pruned": [], "warnings": [], "freed_bytes": 0})], 0, "done"))

    def test_a_run_is_settled_on_what_its_files_say_under_its_lock(self):
        # status read the run while its launcher prepared it; before status took the run lock, the launch completed
        # and the supervisor died after starting Copilot: a lost run, whose Copilot is stopped.
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        reached, release = self.gate("git", '[ -n "$HOLD_LAUNCHER" ]')
        with mock.patch.dict(os.environ, HOLD_LAUNCHER="1"):
            launcher = self.spawn("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        reached()
        [rid] = os.listdir(cd.runs_dir())
        lock, flock, sup = os.path.join(cd.runs_dir(), rid, "lock"), cd.flock, {}

        def lost_meanwhile(path, *args, **kw):
            if path == lock and not sup:
                release()
                self.result(launcher)
                sup.update(self.wait_for_copilot(os.path.join(cd.runs_dir(), rid)))
                os.kill(sup["pid"], signal.SIGKILL)
                while pid_alive(sup["pid"]):
                    time.sleep(0.05)
            return flock(path, *args, **kw)

        with mock.patch.object(cd, "flock", lost_meanwhile):
            code, st = self.cli("status", rid)
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "supervisor_lost"))
        self.assertFalse(pid_alive(sup["copilot_pid"]))

    def test_status_lists_runs(self):
        _, out = self.run_and_wait()
        code, st = self.cli("status")
        self.assertEqual(code, 0)
        self.assertIn(out["run_id"], [r["run_id"] for r in st["runs"]])

    def test_unknown_run_is_usage_error(self):
        code, out = self.cli("wait", "20990101-000000-abcdef")
        self.assertEqual(code, 3)
        code, out = self.cli("stop", "../etc")
        self.assertEqual(code, 3)

    def test_concurrent_in_place_writers_warned(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="20")
        _, first = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", r)
        os.environ.update(FAKE_MODE="replay")
        _, second = self.run_and_wait(cwd=r)
        self.assertEqual(second["concurrent_writers"], [first["run_id"]])
        self.cli("stop", first["run_id"])

    def test_concurrent_writers_skip_runs_that_ended_without_reading_them(self):
        r = self.repo()
        _, ended = self.run_and_wait(cwd=r)
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="20")
        _, first = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", r)
        os.environ.update(FAKE_MODE="replay")
        writers, read_json, read = cd.concurrent_writers, cd.read_json, []

        def recording(top, own_run):
            def reading(path, *args, **kw):
                read.append(os.path.relpath(path, cd.runs_dir()))
                return read_json(path, *args, **kw)
            with mock.patch.object(cd, "read_json", reading):
                return writers(top, own_run)

        with mock.patch.object(cd, "concurrent_writers", recording):
            _, second = self.run_and_wait(cwd=r)
        self.assertEqual(second["concurrent_writers"], [first["run_id"]])
        self.assertIn(os.path.join(first["run_id"], "run.json"), read)
        self.assertEqual([p for p in read if p.startswith(ended["run_id"])], [])
        self.cli("stop", first["run_id"])

    def test_gc_keeps_running_runs(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="20")
        _, running = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertNotIn(running["run_id"], out["removed"] + out["pruned"])
        self.cli("stop", running["run_id"])


class Sessions(Env):
    def session_run(self, name="s1", **env):
        os.environ.update(env)
        return self.run_and_wait("--session", name)

    def test_resume_after_a_completed_turn_even_if_the_next_was_stopped(self):
        _, t1 = self.session_run(FAKE_MODE="replay")
        self.assertFalse(t1["resumed"])
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        _, t2 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--session", "s1")
        self.cli("stop", t2["run_id"])
        _, t3 = self.session_run(FAKE_MODE="replay")
        self.assertTrue(t3["resumed"])
        calls = self.recorded()
        self.assertIn("--session-id", calls[0]["argv"])
        uuid1 = calls[0]["argv"][calls[0]["argv"].index("--session-id") + 1]
        self.assertEqual(calls[-1]["argv"][calls[-1]["argv"].index("--resume") + 1], uuid1)
        self.assertEqual(calls[0]["env"]["COPILOT_HOME"], calls[-1]["env"]["COPILOT_HOME"])

    def test_next_turn_recovers_a_turn_whose_supervisor_died(self):
        self.session_run(FAKE_MODE="replay", name="rec")
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="120")
        _, t2 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--session", "rec")
        sup = self.wait_for_copilot(t2["run_dir"])
        os.kill(sup["pid"], signal.SIGKILL)
        time.sleep(0.3)
        _, t3 = self.session_run(FAKE_MODE="replay", name="rec")  # no status call in between
        self.assertTrue(t3["resumed"])
        prev = cd.read_json(os.path.join(t2["run_dir"], "summary.json"))
        self.assertEqual(prev["failure_reason"], "supervisor_lost")
        self.assertFalse(pid_alive(sup["copilot_pid"]))

    def test_the_next_turn_is_refused_while_another_process_settles_the_last(self):
        # The last turn's supervisor died, and another process holds its run lock (a status that read it before its
        # session was recorded, say): until that is done the turn may be live, so the session is busy.
        self.session_run(FAKE_MODE="replay", name="settling")
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="120")
        _, t2 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                         "--session", "settling")
        sup = self.wait_for_copilot(t2["run_dir"])
        os.kill(sup["pid"], signal.SIGKILL)
        time.sleep(0.3)
        calls, held = len(self.recorded()), cd.flock(os.path.join(t2["run_dir"], "lock"))
        try:
            code, out = self.session_run(FAKE_MODE="replay", name="settling")
        finally:
            os.close(held)
        self.assertEqual((code, out["kind"], out["error"]),
                         (3, "usage", "session settling is busy (a turn is running)"))
        sess = cd.read_json(os.path.join(self.state, "sessions", "settling", "session.json"))
        self.assertEqual((len(self.recorded()), sess["current_run"], len(os.listdir(cd.runs_dir()))),
                         (calls, t2["run_id"], 2))
        code, t3 = self.session_run(FAKE_MODE="replay", name="settling")
        self.assertEqual((code, t3["resumed"]), (0, True))
        prev = cd.read_json(os.path.join(t2["run_dir"], "summary.json"))
        self.assertEqual(prev["failure_reason"], "supervisor_lost")
        self.assertFalse(pid_alive(sup["copilot_pid"]))

    def test_isolated_session_recovers_from_interrupted_clone(self):
        r = self.repo()
        sdir = os.path.join(self.state, "sessions", "iso2")
        os.makedirs(os.path.join(sdir, "work", "junk"))
        cd.write_json_atomic(os.path.join(sdir, "session.json"), {"attempted": True})
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="n.txt")
        code, t = self.run_and_wait("--session", "iso2", "--isolate", cwd=r)
        self.assertEqual((code, t["state"]), (0, "done"))
        self.assertEqual(t["files_changed"], [{"status": "A", "path": "n.txt"}])

    def test_failed_first_turn_gets_a_fresh_uuid(self):
        # Copilot failed before starting the conversation: no result and nothing saved, so nothing is adopted.
        _, t1 = self.session_run(FAKE_MODE="crash")
        self.assertEqual((t1["failure_reason"], self.conversation("s1"), self.conversation_saved(t1)),
                         ("copilot_error", {}, False))
        _, t2 = self.session_run(FAKE_MODE="replay")
        self.assertEqual(self.flag(self.calls_of(t1)[0], "--session-id"), t1["session_uuid"])
        self.assert_starts_anew("s1", t1, t2, 7.5)

    def test_a_turn_whose_launcher_died_while_it_started_blocks_nobody(self):
        # Its supervisor holds the session lock, and until it has recorded itself the run lock: the turn is live,
        # found so at once, also by gc, which holds the gc lock meanwhile.
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        reached, release = self.gate_supervisors()
        launcher = self.spawn("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                              "--session", "d")
        reached()
        launcher.kill()
        launcher.wait()
        [rid] = os.listdir(cd.runs_dir())
        gc = self.spawn("gc", "--older-than", "0", "--purge-after", "0")
        self.assertFalse(self.still_waiting(gc, 5))
        self.assertEqual(self.result(gc), (0, {"removed": [], "pruned": [], "warnings": [], "freed_bytes": 0}))
        self.assertEqual(self.cli("status", rid)[1]["state"], "starting")
        release()
        self.assertEqual(self.cli("stop", rid)[1]["state"], "aborted")

    def test_a_lost_turn_is_left_to_whoever_holds_the_session(self):
        # The next turn settles it under the session lock; until that lock is free others find it live, at once.
        self.session_run(FAKE_MODE="replay", name="held")
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="120")
        _, t2 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--session", "held")
        sup = self.wait_for_copilot(t2["run_dir"])
        os.kill(sup["pid"], signal.SIGKILL)
        time.sleep(0.3)
        held = cd.flock(cd.session_lock_path("held"))
        try:
            status = self.spawn("status", t2["run_id"])
            self.assertFalse(self.still_waiting(status, 5))
            self.assertEqual(self.result(status)[1]["state"], "running")
        finally:
            os.close(held)
        code, st = self.cli("status", t2["run_id"])
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "supervisor_lost"))
        self.assertFalse(pid_alive(sup["copilot_pid"]))

    def test_a_turn_whose_run_json_appears_under_its_run_lock_is_left_to_its_session(self):
        # Its first read found no run.json, so no session lock is held for it: it is not settled this time.
        _, t1 = self.session_run(FAKE_MODE="replay", name="late")
        rdir = os.path.join(cd.runs_dir(), "20200101-000000-dddddd")
        os.makedirs(rdir)
        open(os.path.join(rdir, "lock"), "w").close()  # its launcher's, held until its supervisor has recorded itself
        meta = dict(cd.read_json(os.path.join(t1["run_dir"], "run.json")), run_id=os.path.basename(rdir))
        held, flock = cd.flock(cd.session_lock_path("late")), cd.flock  # the next turn
        self.addCleanup(os.close, held)

        def written_meanwhile(path, *args, **kw):
            if path == os.path.join(rdir, "lock") and not os.path.exists(os.path.join(rdir, "run.json")):
                cd.write_json_atomic(os.path.join(rdir, "supervisor.json"), {"pid": 999999, "start": "x"})
                cd.write_json_atomic(os.path.join(rdir, "run.json"), meta)
            return flock(path, *args, **kw)

        with mock.patch.object(cd, "flock", written_meanwhile):
            code, st = self.cli("status", os.path.basename(rdir))
        self.assertEqual((code, st["state"]), (0, "running"))
        self.assertFalse(os.path.exists(os.path.join(rdir, "summary.json")))

    def test_concurrent_turn_refused(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="20")
        _, t1 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--session", "s2")
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--session", "s2")
        self.assertEqual(code, 3)
        self.assertIn("busy", out["error"])
        self.cli("stop", t1["run_id"])

    def test_pinned_options(self):
        self.session_run(FAKE_MODE="replay", name="s3")
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--session", "s3", "--sandbox")
        self.assertEqual(code, 3)
        self.assertIn("pinned", out["error"])

    def test_premium_requests_per_turn(self):
        _, t1 = self.session_run(FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(2), name="s4")
        _, t2 = self.session_run(FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(5), name="s4")
        self.assertEqual((t1["premium_requests"], t2["premium_requests"]), (2, 3))

    def test_a_turn_that_failed_without_result_is_continued(self):
        # Copilot saved the conversation and reported 15 in a usage checkpoint, then failed before any result: the
        # conversation and its 15 are the session's, so the next turn resumes it and counts only its own 4.
        _, t1 = self.session_run(FAKE_FIXTURE=self.fixture_with_total(15, result=False), FAKE_EXIT="1", name="fz")
        self.assertEqual((t1["state"], t1["failure_reason"], t1["premium_requests"]), ("failed", "copilot_error", 15))
        self.assertEqual(self.conversation("fz"), {"uuid": t1["session_uuid"], "premium_total": 15})
        os.environ.pop("FAKE_EXIT")
        _, t2 = self.session_run(FAKE_FIXTURE=self.fixture_with_total(19), name="fz")
        self.assert_session_continues("fz", t1, t2, 4, 19)

    def test_a_timed_out_turn_is_continued(self):
        os.environ.update(FAKE_MODE="checkpoint_hang", FAKE_FIXTURE=self.fixture_with_total(15, result=False))
        code, t1 = self.run_and_wait("--session", "ct", "--timeout", "3", wait=40)
        self.assertEqual((code, t1["state"], t1["failure_reason"], t1["premium_requests"]),
                         (2, "timeout", "timeout", 15))
        self.assertEqual(self.conversation("ct"), {"uuid": t1["session_uuid"], "premium_total": 15})
        _, t2 = self.session_run("ct", FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(19))
        self.assert_session_continues("ct", t1, t2, 4, 19)

    def test_a_stopped_turn_is_continued(self):
        os.environ.update(FAKE_MODE="checkpoint_hang", FAKE_FIXTURE=self.fixture_with_total(15, result=False))
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--session", "cs")
        self.wait_for_checkpoint(out)
        self.assertEqual(self.cli("stop", out["run_id"])[1]["state"], "aborted")
        code, t1 = self.cli("result", out["run_id"])
        self.assertEqual((code, t1["failure_reason"], t1["premium_requests"]), (2, "aborted", 15))
        self.assertEqual(self.conversation("cs"), {"uuid": t1["session_uuid"], "premium_total": 15})
        _, t2 = self.session_run("cs", FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(19))
        self.assert_session_continues("cs", t1, t2, 4, 19)

    def test_a_turn_interrupted_before_any_usage_is_continued_from_zero(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        code, t1 = self.run_and_wait("--session", "c0", "--timeout", "3", wait=40)
        self.assertEqual((code, t1["state"], t1["premium_requests"]), (2, "timeout", None))
        self.assertEqual(self.conversation("c0"), {"uuid": t1["session_uuid"]})
        _, t2 = self.session_run("c0", FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(4))
        self.assert_session_continues("c0", t1, t2, 4, 4)

    def test_a_checkpoint_without_saved_conversation_is_not_continued(self):
        _, t1 = self.session_run("ns", FAKE_MODE="nostate,replay", FAKE_EXIT="1",
                                 FAKE_FIXTURE=self.fixture_with_total(15, result=False))
        self.assertEqual((t1["state"], t1["failure_reason"], t1["premium_requests"]), ("failed", "copilot_error", 15))
        self.assertEqual((self.conversation("ns"), self.conversation_saved(t1)), ({}, False))
        os.environ.pop("FAKE_EXIT")
        _, t2 = self.session_run("ns", FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(4))
        self.assert_starts_anew("ns", t1, t2, 4)

    def test_a_result_adopts_the_conversation_without_saved_state(self):
        # A result naming the conversation adopts it although Copilot saved none; the fake then refuses its --resume.
        _, t1 = self.session_run("nr", FAKE_MODE="nostate,replay", FAKE_FIXTURE=self.fixture_with_total(6))
        self.assertEqual((t1["state"], t1["premium_requests"]), ("done", 6))
        self.assertEqual((self.conversation("nr"), self.conversation_saved(t1)),
                         ({"uuid": t1["session_uuid"], "premium_total": 6}, False))
        _, t2 = self.session_run("nr", FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(10))
        [call] = self.calls_of(t2)
        self.assertEqual((self.flag(call, "--resume"), self.flag(call, "--session-id")), (t1["session_uuid"], None))

    def test_an_invalid_request_whose_result_names_the_conversation_is_continued(self):
        code, t1 = self.session_run("ia", FAKE_FIXTURE=fixture("effort_unsupported.jsonl"))
        self.assertEqual((code, t1["failure_reason"], t1["premium_requests"]), (3, "invalid_request", 0))
        self.assertEqual(self.conversation("ia"), {"uuid": t1["session_uuid"], "premium_total": 0})
        _, t2 = self.session_run("ia", FAKE_FIXTURE=self.fixture_with_total(4))
        self.assert_session_continues("ia", t1, t2, 4, 4)

    def test_an_invalid_request_without_result_is_not_continued(self):
        # Copilot saved the conversation but refused the request: the next turn starts anew.
        code, t1 = self.session_run("ib", FAKE_FIXTURE=self.fixture_with_total(0, "effort_unsupported.jsonl", False))
        self.assertEqual((code, t1["failure_reason"], t1["premium_requests"]), (3, "invalid_request", None))
        self.assertEqual((self.conversation("ib"), self.conversation_saved(t1)), ({}, True))
        _, t2 = self.session_run("ib", FAKE_FIXTURE=self.fixture_with_total(4))
        self.assert_starts_anew("ib", t1, t2, 4)

    def test_a_lost_turn_is_continued_with_the_default_brief(self):
        # No status or result in between: the turn without --prompt-file settles the lost one, which adopts its
        # conversation, and continues it with RESUME_PROMPT.
        out, sup = self.lose_turn("lost", "checkpoint_hang")
        os.environ.update(FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(19))
        code, t2 = self.cli("run", "--model", "m1", "--cwd", self.tmp, "--session", "lost", "--wait", "30")
        self.assertEqual(code, 0)
        t1 = cd.read_json(os.path.join(out["run_dir"], "summary.json"))
        self.assertEqual((t1["state"], t1["failure_reason"], t1["premium_requests"]),
                         ("failed", "supervisor_lost", 15))
        self.assertFalse(pid_alive(sup["copilot_pid"]))
        self.assert_session_continues("lost", t1, t2, 4, 19, brief=cd.RESUME_PROMPT)
        with open(os.path.join(t2["run_dir"], "brief.md")) as f:
            self.assertEqual(f.read(), cd.RESUME_PROMPT)

    def test_a_new_session_needs_a_brief(self):
        self.assert_needs_brief("new")
        self.assertFalse(os.path.exists(os.path.join(self.state, "sessions", "new")))
        self.assertEqual(os.listdir(cd.runs_dir()), [])
        self.assertFalse(os.path.exists(self.record))

    def test_a_session_without_conversation_needs_a_brief_once_its_lost_turn_is_settled(self):
        out, sup = self.lose_turn("nc", "nostate,checkpoint_hang")
        self.assert_needs_brief("nc")
        t1 = cd.read_json(os.path.join(out["run_dir"], "summary.json"))
        self.assertEqual((t1["failure_reason"], t1["premium_requests"]), ("supervisor_lost", 15))
        self.assertFalse(pid_alive(sup["copilot_pid"]))
        self.assertEqual(os.listdir(cd.runs_dir()), [out["run_id"]])
        self.assertEqual(self.conversation("nc"), {})
        self.assertEqual(len(self.recorded()), 1)

    def test_a_brief_is_still_required_without_a_session_and_never_empty(self):
        code, out = self.cli("run", "--model", "m1", "--cwd", self.tmp)
        self.assertEqual((code, out["kind"], out["error"]),
                         (3, "usage", "--prompt-file F or --prompt-file - is required"))
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(""), "--cwd", self.tmp,
                             "--session", "empty")
        self.assertEqual((code, out["kind"], out["error"]), (3, "usage", "the brief is empty"))
        self.assertFalse(os.path.exists(os.path.join(self.state, "sessions", "empty")))
        self.assertFalse(os.path.exists(self.record))

    def test_resumed_turn_without_result_advances_the_sessions_total(self):
        # Turn 2 resumes the session's conversation and fails after a usage checkpoint of 25, before any result: its
        # 15 are the session's, so turn 3 (30 in total) reports only its own 5, not 20. Turn 4 is aborted with a
        # checkpoint lower than the total: it reports 0 and the total stays 30.
        def turn(**env):
            _, t = self.session_run(name="fr", **env)
            return t, cd.read_json(os.path.join(self.state, "sessions", "fr", "session.json"))["premium_total"]

        t1, total1 = turn(FAKE_FIXTURE=self.fixture_with_total(10))
        t2, total2 = turn(FAKE_FIXTURE=self.fixture_with_total(25, result=False), FAKE_EXIT="1")
        os.environ.pop("FAKE_EXIT")
        t3, total3 = turn(FAKE_FIXTURE=self.fixture_with_total(30))
        t4, total4 = turn(FAKE_FIXTURE=fixture("aborted_no_result.jsonl"))
        turns = (t1, t2, t3, t4)
        self.assertEqual([(t["state"], t["failure_reason"]) for t in turns],
                         [("done", None), ("failed", "copilot_error"), ("done", None), ("aborted", "aborted")])
        self.assertEqual([t["resumed"] for t in turns], [False, True, True, True])
        self.assertEqual({t["session_uuid"] for t in turns}, {t1["session_uuid"]})
        self.assertEqual([t["premium_requests"] for t in turns], [10, 15, 5, 0])
        self.assertEqual([total1, total2, total3, total4], [10, 25, 30, 30])

    def test_isolated_session_keeps_clone_and_cumulative_patch(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="one.txt")
        _, t1 = self.run_and_wait("--session", "iso", "--isolate", cwd=r)
        os.environ.update(FAKE_CREATE="two.txt")
        _, t2 = self.run_and_wait("--session", "iso", "--isolate", cwd=r)
        self.assertEqual(t2["files_changed"], [{"status": "A", "path": "two.txt"}])
        with open(t2["session_patch"]) as f:
            cumulative = f.read()
        self.assertIn("one.txt", cumulative)
        self.assertIn("two.txt", cumulative)

    def test_isolated_session_continues_an_interrupted_turn_in_its_clone(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="create,checkpoint_hang", FAKE_CREATE="one.txt",
                          FAKE_FIXTURE=self.fixture_with_total(15, result=False))
        code, t1 = self.run_and_wait("--session", "isc", "--isolate", "--timeout", "3", cwd=r, wait=40)
        self.assertEqual((code, t1["state"], t1["files_changed"]), (2, "timeout", [{"status": "A", "path": "one.txt"}]))
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="two.txt", FAKE_FIXTURE=self.fixture_with_total(19))
        _, t2 = self.run_and_wait("--session", "isc", "--isolate", cwd=r)
        self.assert_session_continues("isc", t1, t2, 4, 19)
        self.assertEqual(t2["files_changed"], [{"status": "A", "path": "two.txt"}])
        work = os.path.join(self.state, "sessions", "isc", "work")
        self.assertEqual([c["cwd"] for c in self.calls_of(t1) + self.calls_of(t2)], [work, work])
        subprocess.run(t2["session_apply_cmd"], shell=True, check=True)
        status = subprocess.run(["git", "-C", r, "status", "--porcelain", "--untracked-files=all"],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, "?? one.txt\n?? two.txt\n")
        for name in ("one.txt", "two.txt"):
            with open(os.path.join(r, name)) as applied, open(os.path.join(work, name)) as clone:
                self.assertEqual((applied.read(), clone.read()), ("new file\n", "new file\n"))

    def test_an_isolated_turn_with_untracked_changes_marks_its_session_for_good(self):
        r, sess = self.repo(), lambda: cd.read_json(os.path.join(self.state, "sessions", "u", "session.json"))
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="one.txt")
        _, t1 = self.run_and_wait("--session", "u", "--isolate", cwd=r)
        self.assertEqual(t1["files_changed"], [{"status": "A", "path": "one.txt"}])
        self.assertNotIn("untracked_changes", sess())
        os.environ.update(FAKE_CREATE="two.txt")
        self.untracked_turn("u", r, os.path.join(self.state, "sessions", "u", "work", "unreadable"), "--isolate")
        self.assertIs(sess()["untracked_changes"], True)
        os.environ.update(FAKE_CREATE="three.txt")
        _, t3 = self.run_and_wait("--session", "u", "--isolate", cwd=r)
        self.assertEqual((t3["files_changed"], bool(t3["diff_file"])), ([{"status": "A", "path": "three.txt"}], True))
        self.assertIs(sess()["untracked_changes"], True)

    def test_an_in_place_turn_with_untracked_changes_does_not_mark_its_session(self):
        r = self.repo()
        self.untracked_turn("p", r, os.path.join(r, "unreadable"))
        self.assertNotIn("untracked_changes", cd.read_json(os.path.join(self.state, "sessions", "p", "session.json")))

    def test_untracked_means_changes_that_may_be_missing_from_the_patch(self):
        changed = [{"status": "A", "path": "x"}]
        cases = [(None, None, True), (None, "d.patch", True), (changed, None, True), (changed, "d.patch", False),
                 ([], None, False)]
        self.assertEqual([cd.untracked({"files_changed": f, "diff_file": d}) for f, d, _ in cases],
                         [u for _, _, u in cases])


class Followups(Env):
    @staticmethod
    def without_conversation(argv):
        """argv minus the conversation flag and the prompt, which are all a follow-up may change."""
        out, skip = [], False
        for x in argv:
            if skip:
                skip = False
            elif x in ("--session-id", "--resume", "-p"):
                skip = True
            else:
                out.append(x)
        return out

    def test_stop_right_before_the_launch_leaves_no_marker(self):
        # The stop arrives after every earlier check, while the time left is compared with the minimum budget: only
        # the last check before the markers sees it. Second round: the deadline has passed by then as well, and the
        # stop still wins, as in the poll loop.
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        self.addCleanup(setattr, cd, "time", time)

        class Late:  # the module's clock, hours past any deadline
            sleep = staticmethod(time.sleep)

            @staticmethod
            def time():
                return time.time() + 7200

        for n, late in enumerate((False, True), 1):
            run_dir, reached = self.prepare_here(), []

            def boundary():
                reached.append(True)
                open(os.path.join(run_dir, "stop-requested"), "w").close()
                if late:
                    cd.time = Late
                return float("-inf")  # never too little time: the launch path decides

            with mock.patch.object(cd, "followup_min_seconds", boundary):
                s = self.supervise_here(run_dir)
            cd.time = time
            self.assertEqual(reached, [True])
            self.assertEqual((s["state"], s["failure_reason"], s["followup"]), ("aborted", "aborted", None))
            self.assertFalse(any("follow-up" in w for w in s["warnings"]), s["warnings"])
            self.assertNotIn(cd.FOLLOWUP_EVENT, self.ended_stream(run_dir).decode())
            self.assertNotIn(cd.FOLLOWUP_EVENT, cd.read_text(os.path.join(run_dir, "stderr.log")))
            self.assertEqual(len(self.recorded()), n)

    def test_eligibility_snapshot_is_reused_when_no_followup_runs(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="edit,replay", FAKE_EDIT="a.txt", FAKE_FIXTURE=fixture("empty_answer.jsonl"))
        run_dir, taken = self.prepare_here(cwd=r), []
        real = cd.snapshot

        def counting(top):
            taken.append(top)
            return real(top)

        with mock.patch.object(cd, "snapshot", counting):
            s = self.supervise_here(run_dir)
        self.assertEqual((s["state"], s["followup"]), ("done", None))
        self.assertEqual(s["files_changed"], [{"status": "M", "path": "a.txt"}])
        self.assertTrue(s["diff_file"])
        self.assertEqual(taken, [r, r])  # before the run and once after it; finalize reuses the second
        self.assertEqual(len(self.recorded()), 1)

    def wait_until_reaped(self, run_dir):
        """Until the first Copilot process is reaped, not just exited: the supervisor has left its poll loop."""
        sup_path = os.path.join(run_dir, "supervisor.json")
        for _ in range(100):
            copilot_pid = cd.read_json(sup_path, {}).get("copilot_pid")
            try:
                if copilot_pid:
                    os.kill(copilot_pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail("the first Copilot process was not reaped")

    def test_stop_during_cleanup_after_an_answer_is_ignored(self):
        # The first process answers and exits, leaving a TERM-ignoring orphan, so its cleanup takes the 10 s grace.
        # A stop requested meanwhile comes after the answer: the run is done, as with --no-followup.
        orphan_file = os.path.join(self.tmp, "orphan.pid")
        os.environ.update(FAKE_MODE="orphan,replay", FAKE_GRANDCHILD=orphan_file,
                          FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        self.wait_until_reaped(out["run_dir"])
        self.assertFalse(os.path.exists(os.path.join(out["run_dir"], "summary.json")))
        code, st = self.cli("stop", out["run_id"])
        self.assertEqual((code, st["state"]), (0, "done"))
        code, s = self.cli("result", out["run_id"])
        self.assertEqual((code, s["state"], s["failure_reason"], s["followup"]), (0, "done", None, None))
        self.assertTrue(os.path.exists(os.path.join(out["run_dir"], "stop-requested")))
        self.assertEqual(len(self.recorded()), 1)
        with open(orphan_file) as f:
            self.assertFalse(pid_alive(int(f.read())))

    def test_stop_during_cleanup_after_changes_without_answer_is_ignored(self):
        # As above, but the first process gives no answer and changes a file: it needs no follow-up, so it ends on
        # its own terms (done, as with --no-followup) and the stop requested during its cleanup does not count.
        r = self.repo()
        orphan_file = os.path.join(self.tmp, "orphan.pid")
        os.environ.update(FAKE_MODE="orphan,edit,replay", FAKE_GRANDCHILD=orphan_file, FAKE_EDIT="a.txt",
                          FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", r)
        self.wait_until_reaped(out["run_dir"])
        self.assertFalse(os.path.exists(os.path.join(out["run_dir"], "summary.json")))
        code, st = self.cli("stop", out["run_id"])
        self.assertEqual((code, st["state"]), (0, "done"))
        code, s = self.cli("result", out["run_id"])
        self.assertEqual((code, s["state"], s["failure_reason"], s["followup"]), (0, "done", None, None))
        self.assertEqual(s["files_changed"], [{"status": "M", "path": "a.txt"}])
        self.assertTrue(s["diff_file"])
        self.assertTrue(os.path.exists(os.path.join(out["run_dir"], "stop-requested")))
        self.assertEqual(len(self.recorded()), 1)
        self.assertNotIn(cd.FOLLOWUP_EVENT, self.ended_stream(out["run_dir"]).decode())
        with open(orphan_file) as f:
            self.assertFalse(pid_alive(int(f.read())))

    def test_empty_answer_resumes_the_same_conversation_once(self):
        r = self.repo()
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_FIXTURE=self.fixture_with_total(30))
        code, s = self.run_and_wait("--effort", "high", "--tools", "read", "--deny-shell", "rm", "--add-dir",
                                    self.tmp, cwd=r)
        self.assertEqual((code, s["state"], s["failure_reason"]), (0, "done", None))
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": True})
        first, second = self.recorded()
        sid = first["argv"][first["argv"].index("--session-id") + 1]
        self.assertEqual(second["argv"][second["argv"].index("--resume") + 1], sid)
        self.assertNotIn("--session-id", second["argv"])
        self.assertEqual(s["session_uuid"], sid)
        self.assertEqual(second["argv"][-2:], ["-p", cd.FOLLOWUP_PROMPT])
        self.assertEqual(self.without_conversation(second["argv"]), self.without_conversation(first["argv"]))
        self.assertEqual((second["cwd"], second["env"]), (first["cwd"], first["env"]))

        normal = cd.analyse(cd.parse_events(fixture("normal.jsonl")))
        empty = cd.analyse(cd.parse_events(fixture("empty_answer.jsonl")))
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), normal["answer"])
        with open(s["messages_file"]) as f:
            messages = f.read()
        self.assertTrue(messages.startswith(next(c for _, c in empty["messages"] if c.strip())))
        self.assertTrue(messages.endswith(normal["answer"]))
        self.assertEqual(s["tool_calls"], empty["tool_calls"] + normal["tool_calls"])
        self.assertEqual(s["models_used"], ["claude-opus-5.5", "gpt-5.5"])
        self.assertEqual(s["premium_requests"], 30)
        self.assertEqual(s["files_changed"], [])
        self.assertIsNone(s["error"])
        for text in (self.ended_stream(s["run_dir"]).decode(), cd.read_text(os.path.join(s["run_dir"], "stderr.log"))):
            self.assertEqual(sum(cd.FOLLOWUP_EVENT in line for line in text.splitlines()), 1)

    def test_followup_without_answer_stays_no_answer(self):
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"))
        code, s = self.run_and_wait()
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "failed", "no_answer"))
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": False})
        calls = self.recorded()
        self.assertEqual(len(calls), 2)
        self.assertEqual(["--resume" in c["argv"] for c in calls], [False, True])

    def test_answer_or_other_failure_gets_no_followup(self):
        _, s = self.run_and_wait()
        self.assertEqual((s["state"], s["followup"]), ("done", None))
        os.environ.update(FAKE_FIXTURE=fixture("content_filtered.jsonl"))
        _, s = self.run_and_wait()
        self.assertEqual((s["failure_reason"], s["followup"]), ("content_filtered", None))
        os.environ.update(FAKE_MODE="crash")
        _, s = self.run_and_wait()
        self.assertEqual((s["failure_reason"], s["followup"]), ("copilot_error", None))
        self.assertEqual(len(self.recorded()), 3)

    def test_empty_answer_with_changes_gets_no_followup(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="edit,replay", FAKE_EDIT="a.txt", FAKE_FIXTURE=fixture("empty_answer.jsonl"))
        _, s = self.run_and_wait(cwd=r)
        self.assertEqual((s["state"], s["followup"]), ("done", None))
        self.assertEqual(len(self.recorded()), 1)

    def test_no_followup_flag_and_policy(self):
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        _, s = self.run_and_wait("--no-followup")
        self.assertEqual((s["state"], s["failure_reason"], s["followup"]), ("failed", "no_answer", None))
        self.assertIsNone(cd.read_json(os.path.join(s["run_dir"], "run.json"))["followup_argv"])
        pol = os.path.join(self.tmp, "p.json")
        with open(pol, "w") as f:
            json.dump({"followup": False}, f)
        _, s = self.run_and_wait("--policy", pol)
        self.assertEqual((s["state"], s["failure_reason"], s["followup"]), ("failed", "no_answer", None))
        self.assertEqual(["--resume" in c["argv"] for c in self.recorded()], [False, False])

    def test_stop_during_followup_is_aborted(self):
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_MODE="sleep,replay",
                          FAKE_SLEEP="60", FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        self.wait_for_calls(2)
        sup_path = os.path.join(out["run_dir"], "supervisor.json")
        for _ in range(100):
            followup_pid = cd.read_json(sup_path, {}).get("copilot_pid")
            if followup_pid and pid_alive(followup_pid):
                break
            time.sleep(0.1)
        code, st = self.cli("wait", out["run_id"], "0.5")
        self.assertEqual((code, st["state"]), (124, "running"))
        code, st = self.cli("stop", out["run_id"])
        self.assertEqual((code, st["state"]), (0, "aborted"))
        code, s = self.cli("result", out["run_id"])
        self.assertEqual((code, s["failure_reason"]), (2, "aborted"))
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": False})
        time.sleep(0.5)
        self.assertFalse(pid_alive(followup_pid))
        self.assertEqual(len(self.recorded()), 2)

    def test_timeout_counts_from_run_start_through_the_followup(self):
        # With a 1 s minimum budget the follow-up starts when the first process ends (~8 s in), leaving ~16 s of slack
        # for setup, polling and cleanup within the 25 s budget; it would need 300 s. Counted from run creation the
        # run ends at ~25 s; counted from the follow-up's start (8 s or later) it would end after 33 s at the earliest.
        os.environ.update(COPILOT_DELEGATE_FOLLOWUP_MIN_SECONDS="1", FAKE_MODE="sleep,replay", FAKE_SLEEP="8",
                          FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_SLEEP="300",
                          FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        code, s = self.run_and_wait("--timeout", "25", wait=90)
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "timeout", "timeout"))
        self.assertIsNotNone(s["followup"])
        self.assertTrue(s["followup"]["attempted"])
        self.assertEqual(len(self.recorded()), 2)
        self.assertGreaterEqual(s["duration_s"], 25)
        self.assertLess(s["duration_s"], 33)

    def test_deadline_passed_between_the_processes_is_a_timeout(self):
        # The first process exits at once but leaves a TERM-ignoring orphan: its cleanup outlasts the 5 s budget.
        orphan_file = os.path.join(self.tmp, "orphan.pid")
        os.environ.update(FAKE_MODE="orphan,replay", FAKE_GRANDCHILD=orphan_file,
                          FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        code, s = self.run_and_wait("--timeout", "5", wait=60)
        self.assertEqual((code, s["state"], s["failure_reason"], s["followup"]), (2, "timeout", "timeout", None))
        self.assertEqual(len(self.recorded()), 1)
        with open(orphan_file) as f:
            self.assertFalse(pid_alive(int(f.read())))

    def test_too_little_time_left_skips_the_followup(self):
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        code, s = self.run_and_wait("--timeout", "30")
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "failed", "no_answer"))
        self.assertEqual(s["followup"], {"attempted": False, "reason": "no_answer", "skipped": "insufficient time"})
        self.assertTrue(any("insufficient time" in w for w in s["warnings"]))
        self.assertEqual(len(self.recorded()), 1)

    def test_stop_requested_before_the_first_process_exits_wins(self):
        # The fake creates stop-requested, then exits: the stop came first, so the run is aborted - with no
        # follow-up after an empty answer, and not done after a real one.
        os.environ.update(FAKE_MODE="replay,stop_request", FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        for n, fx in enumerate(("empty_answer.jsonl", "normal.jsonl"), 1):
            os.environ.update(FAKE_FIXTURE=fixture(fx))
            code, s = self.run_and_wait()
            self.assertEqual((code, s["state"], s["failure_reason"], s["followup"]), (2, "aborted", "aborted", None))
            self.assertEqual(len(self.recorded()), n)

    def test_content_filtered_followup_is_not_answered(self):
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"),
                          FAKE_FOLLOWUP_FIXTURE=fixture("content_filtered.jsonl"))
        code, s = self.run_and_wait()
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "failed", "content_filtered"))
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": False})

    def test_followup_reporting_less_premium_does_not_lower_the_total(self):
        # The follow-up was refused (invalid_request), but the first process's result names the conversation: it is
        # the session's, and the next turn resumes it.
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"),
                          FAKE_FOLLOWUP_FIXTURE=fixture("effort_unsupported.jsonl"))
        _, s = self.run_and_wait("--session", "fu3")
        self.assertEqual((s["state"], s["followup"]["attempted"], s["premium_requests"]), ("failed", True, 15))
        self.assertEqual(s["failure_reason"], "invalid_request")
        self.assertEqual(self.conversation("fu3"), {"uuid": s["session_uuid"], "premium_total": 15})
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(19))
        _, t2 = self.run_and_wait("--session", "fu3")
        self.assert_session_continues("fu3", s, t2, 4, 19)

    def test_followup_refused_without_result_keeps_the_first_processs_conversation(self):
        # The refused follow-up reports no result, so the turn's own result is the first process's, and as an
        # invalid_request turn, saved state alone would not adopt it: that result keeps the conversation and its 15.
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"),
                          FAKE_FOLLOWUP_FIXTURE=self.fixture_with_total(0, "effort_unsupported.jsonl", result=False))
        code, t1 = self.run_and_wait("--session", "fu5")
        self.assertEqual((code, t1["failure_reason"], t1["followup"]["attempted"], t1["premium_requests"]),
                         (3, "invalid_request", True, 15))
        self.assertEqual(len(self.calls_of(t1)), 2)
        self.assertEqual(self.conversation("fu5"), {"uuid": t1["session_uuid"], "premium_total": 15})
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(19))
        _, t2 = self.run_and_wait("--session", "fu5")
        self.assert_session_continues("fu5", t1, t2, 4, 19)

    def test_followup_in_another_conversation_is_not_done(self):
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_MODE="replay,other_session",
                          FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        code, s = self.run_and_wait()
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "failed", "copilot_error"))
        self.assertIn("follow-up did not resume the same conversation", s["error"])
        self.assertFalse(s["followup"]["answered"])

    def test_no_followup_when_the_first_result_names_another_conversation(self):
        os.environ.update(FAKE_MODE="replay,other_session", FAKE_FIXTURE=fixture("empty_answer.jsonl"),
                          FAKE_FOLLOWUP_FIXTURE=fixture("normal.jsonl"))
        code, s = self.run_and_wait()
        self.assertEqual((code, s["state"], s["failure_reason"], s["followup"]), (2, "failed", "no_answer", None))
        self.assertTrue(any(w.startswith("no follow-up: Copilot's result names conversation") for w in s["warnings"]))
        self.assertEqual(len(self.recorded()), 1)

    def test_followup_in_another_conversation_does_not_set_the_sessions_total(self):
        # The follow-up reports 30 for a conversation other than the session's: neither cost nor conversation is
        # the session's, so the next turn resumes the first process's conversation from its 15.
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_MODE="replay,other_session",
                          FAKE_FOLLOWUP_FIXTURE=self.fixture_with_total(30))
        _, t1 = self.run_and_wait("--session", "fx")
        self.assertEqual((t1["state"], t1["failure_reason"], t1["premium_requests"]), ("failed", "copilot_error", 15))
        self.assertTrue(t1["followup"]["attempted"])
        self.assertTrue(any("the cost is uncertain" in w for w in t1["warnings"]), t1["warnings"])
        self.assertEqual(self.conversation("fx"), {"uuid": t1["session_uuid"], "premium_total": 15})
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(30), FAKE_FOLLOWUP_MODE="replay")
        _, t2 = self.run_and_wait("--session", "fx")
        self.assertEqual((t2["state"], t2["resumed"], t2["session_uuid"], t2["premium_requests"]),
                         ("done", True, t1["session_uuid"], 15))

    def test_first_result_in_another_conversation_leaves_the_saved_one_to_continue(self):
        # The result names another conversation, but Copilot saved this one: it is adopted, without the other's usage.
        os.environ.update(FAKE_MODE="replay,other_session", FAKE_FIXTURE=fixture("empty_answer.jsonl"))
        _, t1 = self.run_and_wait("--session", "fy")
        self.assertEqual((t1["state"], t1["failure_reason"], t1["followup"], t1["premium_requests"]),
                         ("failed", "no_answer", None, None))
        self.assertTrue(any("the cost is uncertain" in w for w in t1["warnings"]), t1["warnings"])
        self.assertEqual(self.conversation("fy"), {"uuid": t1["session_uuid"]})
        os.environ.update(FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(4))
        _, t2 = self.run_and_wait("--session", "fy")
        self.assert_session_continues("fy", t1, t2, 4, 4)

    def test_first_result_in_another_conversation_without_a_saved_one_leaves_none(self):
        # The only result names another conversation and Copilot saved none: the session has no conversation.
        os.environ.update(FAKE_MODE="nostate,replay,other_session", FAKE_FIXTURE=fixture("empty_answer.jsonl"))
        _, t1 = self.run_and_wait("--session", "fn")
        self.assertEqual((t1["state"], t1["failure_reason"], t1["followup"], t1["premium_requests"]),
                         ("failed", "no_answer", None, None))
        self.assertEqual((self.conversation("fn"), self.conversation_saved(t1)), ({}, False))
        self.assert_needs_brief("fn")
        os.environ.update(FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(4))
        _, t2 = self.run_and_wait("--session", "fn")
        self.assert_starts_anew("fn", t1, t2, 4)

    def test_session_turn_with_followup_is_resumed_by_the_next_turn(self):
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_FIXTURE=self.fixture_with_total(30))
        _, t1 = self.run_and_wait("--session", "fu")
        self.assertEqual((t1["state"], t1["followup"]["answered"], t1["premium_requests"]), ("done", True, 30))
        self.assertEqual(self.conversation("fu"), {"uuid": t1["session_uuid"], "premium_total": 30})
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(37.5))
        _, t2 = self.run_and_wait("--session", "fu")
        self.assertEqual((t2["state"], t2["resumed"], t2["followup"], t2["premium_requests"]),
                         ("done", True, None, 7.5))
        calls = self.recorded()
        self.assertEqual(len(calls), 3)
        sid = calls[0]["argv"][calls[0]["argv"].index("--session-id") + 1]
        self.assertEqual([c["argv"][c["argv"].index("--resume") + 1] for c in calls[1:]], [sid, sid])
        self.assertEqual([c["argv"][-1] == cd.FOLLOWUP_PROMPT for c in calls], [False, True, False])
        self.assertEqual(len({c["env"]["COPILOT_HOME"] for c in calls}), 1)

    def test_resumed_session_turn_gets_a_followup_in_the_same_conversation(self):
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(2))
        _, t1 = self.run_and_wait("--session", "fu4")
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(10, "empty_answer.jsonl"),
                          FAKE_FOLLOWUP_FIXTURE=self.fixture_with_total(12))
        _, t2 = self.run_and_wait("--session", "fu4")
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(13))
        _, t3 = self.run_and_wait("--session", "fu4")
        turns = (t1, t2, t3)
        self.assertEqual([t["state"] for t in turns], ["done"] * 3)
        self.assertEqual([t["followup"] for t in turns],
                         [None, {"attempted": True, "reason": "no_answer", "answered": True}, None])
        self.assertEqual([t["resumed"] for t in turns], [False, True, True])
        self.assertEqual([t["premium_requests"] for t in turns], [2, 10, 1])
        calls = self.recorded()
        self.assertEqual([sum(c["env"]["COPILOT_DELEGATE_RUN"] == t["run_id"] for c in calls) for t in turns],
                         [1, 2, 1])
        sid = calls[0]["argv"][calls[0]["argv"].index("--session-id") + 1]
        self.assertEqual([c["argv"][c["argv"].index("--resume") + 1] for c in calls[1:]], [sid, sid, sid])
        self.assertEqual([c["argv"][-1] == cd.FOLLOWUP_PROMPT for c in calls], [False, False, True, False])
        self.assertEqual({t["session_uuid"] for t in turns}, {sid})

    def test_failed_followup_still_leaves_a_resumable_conversation(self):
        os.environ.update(FAKE_FIXTURE=fixture("empty_answer.jsonl"), FAKE_FOLLOWUP_MODE="crash")
        _, t1 = self.run_and_wait("--session", "fu2")
        self.assertEqual((t1["state"], t1["failure_reason"]), ("failed", "copilot_error"))
        self.assertEqual(t1["followup"], {"attempted": True, "reason": "no_answer", "answered": False})
        self.assertEqual(t1["premium_requests"], 15)
        self.assertTrue(any("follow-up ended without a result" in w for w in t1["warnings"]))
        # normal.jsonl reports 7.5 in total, less than the 15 already counted: no negative turn, no lower total.
        os.environ.update(FAKE_FIXTURE=fixture("normal.jsonl"), FAKE_FOLLOWUP_MODE="replay")
        _, t2 = self.run_and_wait("--session", "fu2")
        self.assertEqual((t2["state"], t2["resumed"], t2["session_uuid"]), ("done", True, t1["session_uuid"]))
        self.assertEqual(t2["premium_requests"], 0)
        sess = cd.read_json(os.path.join(self.state, "sessions", "fu2", "session.json"))
        self.assertEqual(sess["premium_total"], 15)

    def test_runs_without_session_name_their_conversation(self):
        _, s = self.run_and_wait()
        _, s2 = self.run_and_wait()
        first, second = self.recorded()
        sid = first["argv"][first["argv"].index("--session-id") + 1]
        self.assertEqual(str(uuid.UUID(sid)), sid)
        self.assertNotIn("--resume", first["argv"])
        self.assertEqual((s["session_uuid"], s["session"], s["resumed"]), (sid, None, False))
        meta = cd.read_json(os.path.join(s["run_dir"], "run.json"))
        self.assertEqual(meta["session_uuid"], sid)
        self.assertEqual(meta["followup_argv"][meta["followup_argv"].index("--resume") + 1], sid)
        self.assertNotEqual(second["argv"][second["argv"].index("--session-id") + 1], sid)


class Resumes(Env):
    def conversation_prompts(self, s):
        with open(os.path.join(cd.conversation_state(self.meta(s)), "events.jsonl")) as f:
            return [json.loads(line)["prompt"] for line in f]

    def resume(self, run_id, *extra, wait=30):
        code, out = self.cli("resume", run_id, "--wait", str(wait), *extra)
        return code, self.quiet(out)

    def run_count(self):
        return len(os.listdir(cd.runs_dir()))

    def wait_for_conversation(self, out):
        for _ in range(100):
            meta = self.meta(out)
            if "options" in meta and os.path.isdir(cd.conversation_state(meta)):
                return
            time.sleep(0.1)
        self.fail("Copilot did not start the conversation")

    @staticmethod
    def age(s):
        cd.write_json_atomic(os.path.join(s["run_dir"], "run.json"), dict(Env.meta(s), created=1))

    def assert_continues(self, brief):
        """The brief of a resume without --prompt-file: go on from where it stopped, redo nothing, answer as asked."""
        self.assertTrue(brief.startswith("Continue the task from where your previous turn stopped"), brief)
        for promise in ("do not redo work that is already done", "finish whatever is left", "complete final answer",
                        "in the format the original instructions asked for"):
            self.assertIn(promise, brief)

    def test_run_prints_session_uuid(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="1")
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        sid = self.meta(out)["session_uuid"]
        self.assertEqual((code, out["state"], out["session_uuid"], out["resumed_from"]), (0, "running", sid, None))
        code, st = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--wait", "0")
        self.assertEqual((code, st["state"], st["session_uuid"]), (124, "running", self.meta(st)["session_uuid"]))
        for run in (out, st):
            code, s = self.cli("wait", run["run_id"], "30")
            self.assertEqual((code, s["state"], s["session_uuid"], s["resumed_from"]),
                             (0, "done", self.meta(run)["session_uuid"], None))

    def test_timed_out_run_continues_its_conversation_with_its_options(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        code, a = self.run_and_wait("--timeout", "3", "--effort", "high", "--tools", "read",
                                    "--deny-shell", "rm", "--add-dir", self.tmp, "--subagents", "off",
                                    "--long-context", "--no-instructions", wait=40)
        self.assertEqual((code, a["state"]), (2, "timeout"))
        os.environ.update(FAKE_MODE="replay")
        code, b = self.resume(a["run_id"], "--timeout", "30")
        self.assertEqual((code, b["state"], b["failure_reason"]), (0, "done", None))
        self.assertNotEqual((b["run_id"], b["run_dir"]), (a["run_id"], a["run_dir"]))
        self.assertEqual((b["resumed"], b["resumed_from"], b["session_uuid"]), (True, a["run_id"], a["session_uuid"]))
        first, second = self.recorded()
        self.assertEqual(self.flag(first, "--session-id"), a["session_uuid"])
        self.assertEqual(self.flag(second, "--resume"), a["session_uuid"])
        self.assertNotIn("--session-id", second["argv"])
        self.assertEqual(Followups.without_conversation(second["argv"]), Followups.without_conversation(first["argv"]))
        self.assertEqual((second["cwd"], sorted(second["env"])), (first["cwd"], sorted(first["env"])))
        self.assertEqual(second["env"]["COPILOT_HOME"], os.path.join(a["run_dir"], "home"))
        self.assertEqual(second["env"]["COPILOT_HOME"], first["env"]["COPILOT_HOME"])
        self.assertEqual(second["env"]["COPILOT_DELEGATE_RUN"], b["run_id"])
        self.assertTrue(second["env"]["TMPDIR"].startswith(b["run_dir"]))
        prompt = self.flag(second, "-p")
        self.assertTrue(prompt.startswith("Constraint from the caller: do not push"))
        self.assertIn("Also do not run: rm.", prompt)
        self.assert_continues(prompt.split("\n\n", 1)[1])
        self.assertEqual(self.conversation_prompts(b), [self.flag(first, "-p"), prompt])
        opts_a, opts_b = self.meta(a)["options"], self.meta(b)["options"]
        self.assertEqual((opts_a["timeout"], opts_b["timeout"]), (3, 30))
        self.assertEqual(dict(opts_b, timeout=3), opts_a)

    def test_only_timeout_wait_brief_and_followup_may_differ(self):
        _, a = self.run_and_wait()
        pol = os.path.join(self.tmp, "p.json")
        with open(pol, "w") as f:
            json.dump({"tools": "read"}, f)
        for extra in (["--model", "m2"], ["--effort", "low"], ["--allow-shell", "make"],
                      ["--deny-shell", "rm"], ["--cwd", self.tmp], ["--add-dir", self.tmp], ["--isolate"],
                      ["--sandbox"], ["--deny-path", self.tmp], ["--env", "HOME"], ["--subagents", "off"],
                      ["--long-context"], ["--no-instructions"], ["--session", "x"], ["--policy", pol],
                      ["--timeout", "0"], ["--prompt-file", ""]):
            code, out = self.cli("resume", a["run_id"], *extra)
            self.assertEqual((code, out.get("kind")), (3, "usage"), extra)
        self.assertEqual((self.run_count(), len(self.recorded())), (1, 1))
        # --tools may narrow the recorded level on either engine (R3-09), never widen it or name a removed level.
        code, b = self.resume(a["run_id"], "--tools", "read")
        self.assertEqual((code, self.meta(b)["options"]["tools"]), (0, "read"), b)
        for extra in (["--tools", "all"], ["--tools", "auto"], ["--tools", "edit"]):
            code, out = self.cli("resume", b["run_id"], *extra)
            self.assertEqual((code, out.get("kind")), (3, "usage"), extra)
        # From 1.0.0 edit is gone on the CLI engine too (X8), and auto needs the SDK engine.
        for level, text in (("edit", cd.EDIT_REMOVED), ("auto", "--tools auto needs the SDK engine")):
            code, out = self.cli("resume", a["run_id"], "--tools", level)
            self.assertEqual((code, out.get("kind")), (3, "usage"), level)
            self.assertIn(text, out["error"])
        self.assertEqual(self.run_count(), 2)

    def test_prompt_file_timeout_and_no_followup(self):
        _, a = self.run_and_wait("--timeout", "50")
        code, b = self.resume(a["run_id"])
        meta = self.meta(b)
        self.assertEqual((code, meta["options"]["timeout"], meta["options"]["followup"]), (0, 50, True))
        self.assertEqual(self.flag({"argv": meta["followup_argv"]}, "--resume"), a["session_uuid"])
        with open(os.path.join(b["run_dir"], "brief.md")) as f:
            self.assert_continues(f.read())
        code, c = self.resume(b["run_id"], "--prompt-file", self.brief("Now also check the tests."), "--timeout",
                              "40", "--no-followup")
        meta = self.meta(c)
        self.assertEqual((code, c["resumed_from"], meta["options"]["timeout"], meta["options"]["followup"]),
                         (0, b["run_id"], 40, False))
        self.assertIsNone(meta["followup_argv"])
        self.assertTrue(self.flag(self.recorded()[-1], "-p").endswith("\n\nNow also check the tests."))

    def test_premium_requests_count_only_each_runs_usage_along_a_chain(self):
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(10))
        _, a = self.run_and_wait()
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(25))
        _, b = self.resume(a["run_id"])
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(30))
        _, c = self.resume(b["run_id"])  # a resume of a resumed run
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(33))
        _, d = self.resume(a["run_id"])  # the conversation has moved on since a: d continues after c
        runs = (a, b, c, d)
        self.assertEqual([r["state"] for r in runs], ["done"] * 4)
        self.assertEqual([r["premium_requests"] for r in runs], [10, 15, 5, 3])
        self.assertEqual([r["resumed_from"] for r in runs], [None, a["run_id"], b["run_id"], a["run_id"]])
        self.assertEqual({r["session_uuid"] for r in runs}, {a["session_uuid"]})
        calls = self.recorded()
        self.assertEqual({c["env"]["COPILOT_HOME"] for c in calls}, {os.path.join(a["run_dir"], "home")})
        self.assertEqual([self.flag(c, "--resume") for c in calls], [None] + [a["session_uuid"]] * 3)
        self.assertEqual(self.conversation_prompts(d), [self.flag(c, "-p") for c in calls])
        self.assertTrue(any(f"continued since by run {c['run_id']}" in w for w in d["warnings"]), d["warnings"])
        self.assertFalse(any("continued since" in w for w in b["warnings"] + c["warnings"]))

    def test_runs_are_ordered_by_when_they_took_the_conversation(self):
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(10))
        _, a = self.run_and_wait()
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(25))
        _, b = self.resume(a["run_id"])
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(30))
        _, c = self.resume(a["run_id"])
        cd.write_json_atomic(os.path.join(b["run_dir"], "run.json"),  # as if the clock had stepped back before c
                             dict(self.meta(b), created=self.meta(c)["created"] + 60))
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(33))
        _, d = self.resume(a["run_id"])
        self.assertEqual([r["premium_requests"] for r in (a, b, c, d)], [10, 15, 5, 3])
        self.assertEqual([self.meta(r)["conversation_seq"] for r in (a, b, c, d)], [0, 1, 2, 3])
        self.assertTrue(any(f"continued since by run {b['run_id']}" in w for w in c["warnings"]), c["warnings"])
        self.assertTrue(any(f"continued since by run {c['run_id']}" in w for w in d["warnings"]), d["warnings"])

    def test_runs_of_other_conversations_neither_block_nor_count(self):
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(10))
        _, a = self.run_and_wait()
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(25))
        _, b = self.resume(a["run_id"])
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(4))
        _, p = self.run_and_wait()
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        _, other = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        os.environ.update(FAKE_MODE="replay", FAKE_FIXTURE=self.fixture_with_total(7))
        code, q = self.resume(p["run_id"])
        self.cli("stop", other["run_id"])
        self.assertEqual((code, q["state"], q["premium_requests"], self.meta(q)["conversation_seq"]), (0, "done", 3, 1))
        self.assertFalse(any("continued since" in w for w in q["warnings"]), q["warnings"])

    def test_sandbox_deny_paths_and_a_disabled_followup_are_inherited(self):
        secret = os.path.join(self.tmp, "secret")
        os.makedirs(secret)
        _, a = self.run_and_wait("--sandbox", "--deny-path", secret, "--no-followup")
        code, b = self.resume(a["run_id"])
        self.assertEqual((code, b["state"]), (0, "done"))
        meta = self.meta(b)
        self.assertEqual(meta["options"], self.meta(a)["options"])
        self.assertEqual((meta["options"]["sandbox"], meta["options"]["followup"], meta["followup_argv"]),
                         (True, False, None))
        self.assertIn("--experimental", self.recorded()[-1]["argv"])
        settings = cd.read_json(os.path.join(meta["home"], "settings.json"))
        self.assertTrue(settings["sandbox"]["enabled"])
        self.assertEqual(settings["sandbox"]["userPolicy"]["filesystem"]["deniedPaths"], [secret])

    def test_resume_prints_what_run_prints(self):
        _, a = self.run_and_wait()
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        code, b = self.cli("resume", a["run_id"], "--wait", "0")
        self.assertEqual((code, b["state"], b["resumed_from"], b["session_uuid"]),
                         (124, "running", a["run_id"], a["session_uuid"]))
        self.cli("stop", b["run_id"])
        os.environ.update(FAKE_MODE="replay")
        with mock.patch("sys.stdin", io.StringIO("Read from stdin.")):
            code, c = self.resume(a["run_id"], "--prompt-file", "-")
        self.assertEqual((code, c["state"], c["resumed_from"]), (0, "done", a["run_id"]))
        self.assertTrue(self.flag(self.recorded()[-1], "-p").endswith("\n\nRead from stdin."))

    def test_usage_of_a_run_without_result_is_counted_before_its_resume(self):
        # Unlike a session's first turn, a run that ended without a result is resumed: its usage is the base.
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(12, result=False), FAKE_EXIT="1")
        _, a = self.run_and_wait()
        self.assertEqual((a["state"], a["failure_reason"], a["premium_requests"]), ("failed", "copilot_error", 12))
        os.environ.pop("FAKE_EXIT")
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(20))
        _, b = self.resume(a["run_id"])
        self.assertEqual((b["state"], b["premium_requests"]), ("done", 8))

    def test_followup_of_a_resumed_run_stays_in_the_conversation(self):
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(2))
        _, a = self.run_and_wait()
        os.environ.update(FAKE_FIXTURE=self.fixture_with_total(10, "empty_answer.jsonl"),
                          FAKE_FOLLOWUP_FIXTURE=self.fixture_with_total(12))
        code, b = self.resume(a["run_id"])
        self.assertEqual((code, b["state"], b["premium_requests"]), (0, "done", 10))
        self.assertEqual(b["followup"], {"attempted": True, "reason": "no_answer", "answered": True})
        calls = self.recorded()
        self.assertEqual([self.flag(c, "--resume") for c in calls], [None] + [a["session_uuid"]] * 2)
        self.assertTrue(self.flag(calls[-1], "-p").startswith("Your previous turn ended without a final answer"))

    def test_refusals(self):
        code, out = self.cli("resume", "20990101-000000-abcdef")
        self.assertEqual(code, 3)
        self.assertIn("unknown run", out["error"])
        _, named = self.run_and_wait("--session", "named")
        code, out = self.cli("resume", named["run_id"])
        self.assertEqual(code, 3)
        self.assertIn("run --session named", out["error"])
        os.environ.update(FAKE_MODE="crash")
        _, crashed = self.run_and_wait()
        self.assertEqual(crashed["failure_reason"], "copilot_error")
        code, out = self.cli("resume", crashed["run_id"])
        self.assertEqual(code, 3)
        self.assertIn("no conversation to resume", out["error"])
        rid = "20200101-000000-abcdef"  # the launcher died before Copilot started
        os.makedirs(os.path.join(cd.runs_dir(), rid))
        cd.write_json_atomic(os.path.join(cd.runs_dir(), rid, "run.json"),
                             {"run_id": rid, "created": 1})
        code, out = self.cli("resume", rid)
        self.assertEqual(code, 3)
        self.assertIn("no conversation to resume", out["error"])
        self.assertEqual((self.run_count(), len(self.recorded())), (3, 2))

    def test_refused_when_a_run_recorded_no_conversation(self):
        _, a = self.run_and_wait()
        rid = "20200101-000000-bbbbbb"  # a run from before session_uuid
        os.makedirs(os.path.join(cd.runs_dir(), rid))
        cd.write_json_atomic(os.path.join(cd.runs_dir(), rid, "run.json"), {
            "options": self.meta(a)["options"], "run_id": rid, "created": 1})
        cd.write_json_atomic(os.path.join(cd.runs_dir(), rid, "summary.json"), {"run_id": rid, "state": "done"})
        code, out = self.cli("resume", rid)
        self.assertEqual((code, out["kind"]), (3, "usage"))
        self.assertIn(f"run {rid} has no conversation to resume (Copilot never started it)", out["error"])

    def test_refused_when_its_directory_or_conversation_is_gone(self):
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        _, a = self.run_and_wait(cwd=work)
        _, b = self.resume(a["run_id"])
        shutil.rmtree(work)
        code, out = self.cli("resume", b["run_id"])
        self.assertEqual(code, 3)
        self.assertIn(f"the directory run {b['run_id']} worked in is gone", out["error"])
        _, c = self.run_and_wait()
        _, d = self.resume(c["run_id"])
        shutil.rmtree(c["run_dir"])  # the run that started the conversation, and with it the conversation
        code, out = self.cli("resume", d["run_id"])
        self.assertEqual(code, 3)
        self.assertIn(f"the conversation of run {d['run_id']} no longer exists", out["error"])
        _, e = self.run_and_wait()
        _, f = self.resume(e["run_id"])
        shutil.rmtree(cd.conversation_state(self.meta(e)))  # only Copilot's state
        code, out = self.cli("resume", f["run_id"])
        self.assertEqual(code, 3)
        self.assertIn(f"run {f['run_id']} has no conversation to resume (Copilot saved none, or it was deleted)",
                      out["error"])
        self.assertEqual((self.run_count(), len(self.recorded())), (5, 6))

    def test_running_runs_and_a_second_resume_are_refused(self):
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        _, a = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        self.wait_for_conversation(a)
        code, out = self.cli("resume", a["run_id"])
        self.assertEqual(code, 3)
        self.assertIn("still running", out["error"])
        self.assertEqual(self.cli("stop", a["run_id"])[1]["state"], "aborted")
        _, b = self.cli("resume", a["run_id"])
        self.assertEqual((b["state"], b["resumed_from"], b["session_uuid"]),
                         ("running", a["run_id"], a["session_uuid"]))
        code, out = self.cli("resume", b["run_id"])
        self.assertEqual(code, 3)
        self.assertIn("still running", out["error"])
        code, out = self.cli("resume", a["run_id"])
        self.assertEqual(code, 3)
        self.assertIn(f"run {b['run_id']} is still continuing the conversation of run {a['run_id']}", out["error"])
        self.assertEqual(self.run_count(), 2)
        self.wait_for_calls(2)  # a stop before b's Copilot starts would leave b unrecorded
        self.cli("stop", b["run_id"])
        os.environ.update(FAKE_MODE="replay")
        code, c = self.resume(a["run_id"])
        self.assertEqual((code, c["state"], c["session_uuid"]), (0, "done", a["session_uuid"]))
        self.assertEqual(len(self.recorded()), 3)

    def test_a_resume_waits_for_another_to_start_then_is_refused_not_queued(self):
        # Only the other's setup is waited for, which holds the gc lock; then that run is found running.
        _, a = self.run_and_wait()
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        prepare, other, waited = cd.prepare_run, [], []

        def c_meanwhile(*args):
            other.append(self.spawn("resume", a["run_id"]))
            waited.append(self.still_waiting(other[0], 2))
            return prepare(*args)

        with mock.patch.object(cd, "prepare_run", c_meanwhile):
            code, b = self.cli("resume", a["run_id"])
        self.assertEqual((code, b["state"], waited), (0, "running", [True]))
        code, out = self.result(other[0], timeout=20)  # b sleeps for 60 s
        self.assertEqual(code, 3)
        self.assertIn(f"run {b['run_id']} is still continuing the conversation of run {a['run_id']}", out["error"])
        self.cli("stop", b["run_id"])
        self.assertEqual(self.run_count(), 2)

    def test_a_run_whose_supervisor_is_still_exiting_does_not_block(self):
        # The summary is its supervisor's last write, after Copilot stopped: what is left of it holds nothing.
        _, a = self.run_and_wait()
        cd.write_json_atomic(os.path.join(a["run_dir"], "supervisor.json"),
                             {"pid": os.getpid(), "start": cd.proc_start(os.getpid())})
        code, b = self.resume(a["run_id"])
        self.assertEqual((code, b["state"]), (0, "done"))

    def test_a_resume_whose_supervisor_died_is_stopped_before_the_next(self):
        _, a = self.run_and_wait()
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="120")
        _, b = self.cli("resume", a["run_id"])
        sup = self.wait_for_copilot(b["run_dir"])
        os.kill(sup["pid"], signal.SIGKILL)
        time.sleep(0.3)
        os.environ.update(FAKE_MODE="replay")
        code, c = self.resume(a["run_id"])  # no status call in between
        self.assertEqual((code, c["state"]), (0, "done"))
        prev = cd.read_json(os.path.join(b["run_dir"], "summary.json"))
        self.assertEqual(prev["failure_reason"], "supervisor_lost")
        self.assertFalse(pid_alive(sup["copilot_pid"]))

    def test_a_resume_whose_launcher_died_before_its_supervisor_recorded_itself_is_refused_at_once(self):
        # b's supervisor holds b's run lock until it has recorded itself, so b is starting whatever happened to its
        # launcher: the next resume is refused without waiting for that supervisor, and gc keeps b.
        _, a = self.run_and_wait()
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        reached, release = self.gate_supervisors()
        b = self.spawn("resume", a["run_id"])
        reached()
        b.kill()
        b.wait()
        [rid] = set(os.listdir(cd.runs_dir())) - {a["run_id"]}
        c = self.spawn("resume", a["run_id"])
        self.assertFalse(self.still_waiting(c, 5))
        code, out = self.result(c)
        self.assertEqual(code, 3, out)
        self.assertIn(f"run {rid} is still continuing the conversation of run {a['run_id']}", out["error"])
        self.assertEqual(self.cli("status", rid)[1]["state"], "starting")
        self.assertEqual(self.cli("gc", "--older-than", "0", "--purge-after", "0")[1]["removed"], [])
        release()
        self.assertEqual(self.cli("stop", rid)[1]["state"], "aborted")
        os.environ.update(FAKE_MODE="replay")
        code, d = self.resume(a["run_id"])
        self.assertEqual((code, d["state"], self.run_count()), (0, "done", 3))

    def test_isolated_run_continues_in_its_clone(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="one.txt")
        _, a = self.run_and_wait("--isolate", cwd=os.path.join(r, "sub"))
        os.environ.update(FAKE_CREATE="two.txt")
        code, b = self.resume(a["run_id"])
        self.assertEqual((code, b["state"], b["cwd"], b["pre_tree"]), (0, "done", a["cwd"], a["post_tree"]))
        self.assertEqual(b["files_changed"], [{"status": "A", "path": "sub/two.txt"}])
        self.assertIsNone(b["undo_cmd"])
        self.assertFalse(os.path.exists(os.path.join(b["run_dir"], "work")))
        self.assertEqual({c["cwd"] for c in self.recorded()}, {a["cwd"]})
        self.assertFalse(os.path.exists(os.path.join(r, "sub", "one.txt")))
        for s in (a, b):
            subprocess.run(s["apply_cmd"], shell=True, check=True)
        self.assertTrue(all(os.path.exists(os.path.join(r, "sub", n)) for n in ("one.txt", "two.txt")))

    def test_in_place_resume_reports_and_undoes_only_its_own_changes(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="edit,sleep,replay", FAKE_EDIT="a.txt", FAKE_SLEEP="60")
        _, a = self.run_and_wait("--timeout", "3", cwd=r, wait=40)
        self.assertEqual((a["state"], a["files_changed"]), ("timeout", [{"status": "M", "path": "a.txt"}]))
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="new.txt")
        code, b = self.resume(a["run_id"], "--timeout", "30")
        self.assertEqual((code, b["state"], b["apply_cmd"]), (0, "done", None))
        self.assertEqual(b["files_changed"], [{"status": "A", "path": "new.txt"}])
        subprocess.run(b["undo_cmd"], shell=True, check=True)
        self.assertFalse(os.path.exists(os.path.join(r, "new.txt")))
        with open(os.path.join(r, "a.txt")) as f:
            self.assertEqual(f.read(), "one\nedited by fake copilot\n")

    def test_no_run_of_a_pruned_conversation_is_resumed(self):
        _, a = self.run_and_wait()
        _, b = self.resume(a["run_id"])
        before = self.meta(b)
        day, later = (int(time.mktime((2026, 10, d, 12, 0, 0, 0, 0, -1))) for d in (20, 25))
        cd.mark_pruned(b["run_dir"], day)
        cd.mark_pruned(b["run_dir"], later)  # marked once: the first time stays
        self.assertEqual(self.meta(b), dict(before, pruned=day))
        cd.mark_pruned(a["run_dir"], later)
        for s in (a, b):
            code, out = self.resume(s["run_id"])
            self.assertEqual((code, out), (3, {"error": PRUNED.format(s["run_id"], "2026-10-20"), "kind": "usage"}))
        self.assertEqual((self.run_count(), len(self.recorded())), (2, 2))
        code, st = self.cli("status", b["run_id"])
        self.assertEqual((code, st), (0, dict(cd.read_json(os.path.join(b["run_dir"], "summary.json")), pruned=True)))
        self.assertEqual(self.cli("result", b["run_id"]), (0, cd.read_json(os.path.join(b["run_dir"], "summary.json"))))
        _, listed = self.cli("status")
        self.assertEqual([r.get("pruned") for r in listed["runs"]], [True, True])

    def test_a_pruned_mark_is_reported_only_where_it_is(self):
        _, a = self.run_and_wait()
        _, b = self.run_and_wait()
        cd.mark_pruned(a["run_dir"], 1)
        self.assertNotIn("pruned", self.cli("status", b["run_id"])[1])
        self.assertEqual({r["run_id"]: r.get("pruned") for r in self.cli("status")[1]["runs"]},
                         {a["run_id"]: True, b["run_id"]: None})
        os.environ.update(FAKE_MODE="replay")
        code, c = self.resume(b["run_id"])
        self.assertEqual((code, c["state"]), (0, "done"))

    def test_a_pruned_session_turn_is_continued_through_its_session(self):
        _, t1 = self.run_and_wait("--session", "ps")
        _, t2 = self.run_and_wait("--session", "ps")
        cd.mark_pruned(t1["run_dir"], 1)
        code, out = self.resume(t2["run_id"])
        self.assertEqual((code, out["error"]),
                         (3, f"run {t2['run_id']} is a turn of session ps: continue it with run --session ps"))

    def test_gc_keeps_a_conversation_while_a_resume_of_it_is_running_or_recent(self):
        _, a = self.run_and_wait()
        _, b = self.resume(a["run_id"])
        _, other = self.run_and_wait()
        for s in (a, other):
            self.age(s)
        _, out = self.cli("gc")
        self.assertEqual(out["removed"], [other["run_id"]])  # b is recent, so a stays
        self.age(b)
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        _, c = self.cli("resume", b["run_id"])
        _, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")  # every run is old now, but c is running
        self.assertEqual(out["removed"], [])
        self.cli("stop", c["run_id"])
        _, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual(out["removed"][0], a["run_id"])  # the one holding the home first
        self.assertEqual(sorted(out["removed"]), sorted([a["run_id"], b["run_id"], c["run_id"]]))
        self.assertEqual((self.run_count(), os.listdir(os.path.join(cd.state_dir(), "trash"))), (0, []))

    def test_gc_waits_for_a_resume_to_check_and_record_its_run(self):
        _, a = self.run_and_wait()
        self.age(a)
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        source, gc, waited = cd.resume_source, [], []

        def gc_meanwhile(run_id):
            gc.append(self.spawn("gc", "--older-than", "0", "--purge-after", "0"))
            waited.append(self.still_waiting(gc[0], 2))
            return source(run_id)

        with mock.patch.object(cd, "resume_source", gc_meanwhile):
            code, b = self.cli("resume", a["run_id"])
        self.assertEqual((code, b.get("state"), waited), (0, "running", [True]), b)
        self.assertEqual(self.result(gc[0]),  # b runs in a's home
                         (0, {"removed": [], "pruned": [], "warnings": [], "freed_bytes": 0}))
        self.assertTrue(os.path.isdir(cd.conversation_state(self.meta(a))))
        self.cli("stop", b["run_id"])

    def test_a_resume_waits_for_gcs_whole_pass(self):
        # Never reads, let alone finalizes, a run gc is removing.
        _, a = self.run_and_wait()
        cd.write_json_atomic(os.path.join(a["run_dir"], "run.json"),
                             dict(self.meta(a), created=1))
        rename, resume, waited = os.rename, [], []

        def resume_meanwhile(src, dst):
            if os.path.basename(src) == a["run_id"] and not resume:
                for name in ("summary.json", "supervisor.json"):
                    os.unlink(os.path.join(src, name))
                resume.append(self.spawn("resume", a["run_id"]))
                waited.append(self.still_waiting(resume[0], 3))
                waited.append(os.path.exists(os.path.join(src, "summary.json")))
            return rename(src, dst)

        with mock.patch.object(cd.os, "rename", resume_meanwhile):
            code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual((code, out["removed"], waited), (0, [a["run_id"]], [True, False]))
        code, out = self.result(resume[0])
        self.assertEqual(code, 3)
        self.assertIn(f"unknown run: {a['run_id']}", out["error"])
        self.assertEqual((self.run_count(), len(self.recorded())), (0, 1))

    def test_a_resume_waits_for_gc_whatever_gc_read(self):
        # gc read a's run.json before its complete write (no conversation yet), and a ended since.
        _, a = self.run_and_wait()
        os.environ.update(FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        read_json, resume, waited = cd.read_json, [], []
        first = {"run_id": a["run_id"], "created": 1}

        def first_write(path, *args, **kw):
            if path == os.path.join(a["run_dir"], "run.json") and not resume:
                resume.append(self.spawn("resume", a["run_id"]))
                waited.append(self.still_waiting(resume[0], 3))
                return dict(first)
            return read_json(path, *args, **kw)

        with mock.patch.object(cd, "read_json", first_write):
            code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual((code, out["removed"], waited), (0, [a["run_id"]], [True]))
        code, out = self.result(resume[0])
        self.assertEqual(code, 3)
        self.assertIn(f"unknown run: {a['run_id']}", out["error"])
        self.assertEqual((self.run_count(), len(self.recorded())), (0, 1))

    def test_a_gc_stopped_half_way_leaves_nothing_resumable(self):
        _, a = self.run_and_wait()
        _, b = self.resume(a["run_id"])
        for s in (a, b):
            self.age(s)
        rename, moved = os.rename, []

        def stopped(src, dst):
            if os.path.dirname(src) == cd.runs_dir():
                if moved:
                    raise OSError("killed")
                moved.append(os.path.basename(src))
            return rename(src, dst)

        with mock.patch.object(cd.os, "rename", stopped):
            code, _ = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual((code, moved), (1, [a["run_id"]]))
        code, out = self.cli("resume", b["run_id"])
        self.assertEqual(code, 3)
        self.assertIn(f"the conversation of run {b['run_id']} no longer exists", out["error"])
        self.assertEqual(os.listdir(cd.runs_dir()), [b["run_id"]])
        _, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual((out["removed"], self.run_count(), os.listdir(os.path.join(cd.state_dir(), "trash"))),
                         ([b["run_id"]], 0, []))

    def test_the_gc_lock_is_free_while_a_resume_waits_for_its_run(self):
        _, a = self.run_and_wait()
        wait_for, free = cd.wait_for, []

        def check(*args):
            fd = cd.flock(cd.gc_lock_path(), blocking=False)
            free.append(fd is not None)
            if fd is not None:
                os.close(fd)
            return wait_for(*args)

        with mock.patch.object(cd, "wait_for", check):
            code, b = self.resume(a["run_id"])
        self.assertEqual((code, b.get("state"), free), (0, "done", [True]), b)

    def test_gc_deletes_what_it_removes_after_releasing_its_lock(self):
        # Under the lock it only decides and renames, so a resume waits for that, not for the deletion.
        _, a = self.run_and_wait()
        self.age(a)
        size = self.du(a["run_dir"])
        rmtree, free = shutil.rmtree, []

        def check(path, *args, **kw):
            fd = cd.flock(cd.gc_lock_path(), blocking=False)
            free.append(fd is not None)
            if fd is not None:
                os.close(fd)
            return rmtree(path, *args, **kw)

        with mock.patch.object(cd.shutil, "rmtree", check):
            code, out = self.cli("gc")
        self.assertEqual((code, out, free), (0, {"removed": [a["run_id"]], "pruned": [], "warnings": [],
                                                 "freed_bytes": size}, [True]))
        self.assertEqual((self.run_count(), os.listdir(os.path.join(cd.state_dir(), "trash"))), (0, []))

    def test_what_gc_cannot_delete_is_reported_and_left_for_the_next(self):
        _, a = self.run_and_wait()
        _, b = self.run_and_wait()
        for s in (a, b):
            self.age(s)
        trash = os.path.join(cd.state_dir(), "trash")
        stuck = os.path.join(trash, "stuck")
        os.makedirs(os.path.join(stuck, "sub"))
        with open(os.path.join(stuck, "sub", "f"), "w") as f:
            f.write("0123456789")
        rmtree = shutil.rmtree

        def stuck_fails(path, *args, **kw):
            if path == stuck:
                raise PermissionError(13, "Permission denied", os.path.join(stuck, "sub"))
            rmtree(path, *args, **kw)

        for removed in (sorted([a["run_id"], b["run_id"]]), []):
            with mock.patch.object(cd.shutil, "rmtree", stuck_fails):
                code, out = self.cli("gc")
            self.assertEqual((code, sorted(out["removed"]), len(out["warnings"])), (0, removed, 1), out)
            self.assertIn(f"could not delete {stuck} (", out["warnings"][0])
            self.assertEqual((self.run_count(), os.listdir(trash)), (0, ["stuck"]))
        code, out = self.cli("gc")
        self.assertEqual((code, out, os.listdir(trash)),
                         (0, {"removed": [], "pruned": [], "warnings": [], "freed_bytes": 10}, []))

    def test_gc_removes_a_sessions_old_turns_alone(self):
        _, t1 = self.run_and_wait("--session", "g")
        _, t2 = self.run_and_wait("--session", "g")
        self.assertEqual(t1["session_uuid"], t2["session_uuid"])
        self.age(t1)
        _, out = self.cli("gc")
        self.assertEqual(out["removed"], [t1["run_id"]])


class Pruning(Env):
    """gc's parts, each alone: grouping, the classifiers, what a prune drops, compression and emptying the trash."""
    OLDER, PURGE = 1000, 100  # cutoffs: born before 100 is due for the purge, before 1000 for the prune

    @staticmethod
    def rec(born=500, state="ended", files=(), diff="d.patch", **meta):
        """A run as classify_runs sees it; meta options=None leaves out its options (Copilot never started)."""
        meta = {k: v for k, v in dict({"options": {}}, **meta).items() if v is not None}
        summary = {"files_changed": None if files is None else list(files), "diff_file": diff} \
            if state == "ended" and "options" in meta else None
        return {"meta": meta, "summary": summary, "born": born, "state": state}

    def test_runs_are_grouped_by_conversation_and_session_turns_alone(self):
        runs = [{"id": "a", "meta": {"session_uuid": "u1"}},
                {"id": "t1", "meta": {"session": "s", "session_uuid": "u2"}},
                {"id": "b", "meta": {"session_uuid": "u1", "resumed_from": "a"}},
                {"id": "t2", "meta": {"session": "s", "session_uuid": "u2"}}, {"id": "x", "meta": {}},
                {"id": "y", "meta": {"run_id": "y", "created": 1}}, {"id": "c", "meta": {"session_uuid": "u3"}}]
        self.assertEqual([[r["id"] for r in g] for g in cd.group_runs(runs)],
                         [["a", "b"], ["t1"], ["t2"], ["x"], ["y"], ["c"]])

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
            ([rec(session="s", isolate_source="/r", files=None, diff=None)], "prune"),  # the clone is the session's
            ([dict(rec(isolate_source="/r", pruned=1), summary=None)], "prune"),  # marked, its summary deleted since
        ]
        self.assertEqual([cd.classify_runs(runs, self.OLDER, self.PURGE) for runs, _ in cases],
                         [outcome for _, outcome in cases])
        self.assertEqual([cd.classify_runs(runs, self.OLDER, None) for runs in ([rec(born=1)], [rec(born=1, pruned=1)],
                                                                                [rec(born=1, options=None)])],
                         ["prune", "prune", "launch_failed"])

    def test_what_gc_does_with_a_session(self):
        iso, untracked, tracked = {"isolate_source": "/r"}, {"files_changed": None, "diff_file": None}, \
            {"files_changed": [{"status": "A", "path": "x"}], "diff_file": "d.patch"}
        flagged = dict(iso, untracked_changes=True)
        cases = [
            ({}, 1000, "ended", [], "leave"),
            ({}, 999, "ended", [], "prune"),
            ({}, 100, "ended", [], "prune"),
            ({}, 99, "ended", [], "purge"),
            ({}, 500, "active", [], "leave"),
            ({}, 50, "active", [], "leave"),
            ({}, 500, "unknown", [], "unresolved"),
            ({}, 1000, "unknown", [], "unresolved"),  # whatever its age
            (flagged, 500, "ended", [], "kept_whole"),
            (iso, 500, "ended", [tracked, untracked], "kept_whole"),  # a turn that ended before the flag existed
            (iso, 500, "ended", [tracked], "prune"),
            (flagged, 99, "ended", [], "purge"),
            ({"untracked_changes": True}, 500, "ended", [untracked], "prune"),  # in place
        ]
        self.assertEqual([cd.classify_session(s, t, st, turns, self.OLDER, self.PURGE) for s, t, st, turns, _ in cases],
                         [outcome for *_, outcome in cases])
        self.assertEqual(cd.classify_session({}, 1, "ended", [], self.OLDER, None), "prune")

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
                                          "stdout.raw": b"raw", "stderr.log": b"", "brief.md": b"b"})
        dropped = dict(self.DROPPED_FROM_HOME, **{"tmp/cache/blob": b"t", "work/a.txt": b"w", "work.tmp/b": b"w",
                                                  "git-config.json": b"{}", "caller-dirty.patch": b"p",
                                                  "stdout.raw.xz.tmp": b"partial"})
        rdir = write_tree(os.path.join(self.tmp, "run"), dict(kept, **dropped))
        os.symlink(outside, os.path.join(rdir, "home", "session-state", "linked"))
        os.symlink(outside, os.path.join(rdir, self.CONV, "linked"))
        parts = cd.dropped_parts(rdir, cd.RUN_DROPPED)
        expected = ["tmp", "work", "work.tmp", "git-config.json", "caller-dirty.patch", "stdout.raw.xz.tmp",
                    "home/config.json", "home/logs", self.CONV + "events.jsonl", self.CONV + "linked",
                    self.CONV + "rewind-file-snapshots", self.CONV + "session.db", "home/session-state/linked",
                    "home/session-state/stray.txt", "home/session-store.db"]
        self.assertEqual(parts, [os.path.join(rdir, p) for p in expected])
        warnings = []
        cd.drop(parts, warnings)
        trash = os.path.join(self.state, "trash")
        self.assertEqual((warnings, read_tree(rdir), len(os.listdir(trash))), ([], kept, len(expected)))
        self.assertTrue(all(re.fullmatch("[0-9a-f]{32}", n) for n in os.listdir(trash)))
        self.assertEqual(read_tree(outside), {"events.jsonl": b"not ours"})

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

    def test_an_archived_session_drops_its_clone_and_the_home_outside_the_allowlist(self):
        kept = dict(self.KEPT_IN_HOME, **{"session.json": b"{}", "session.patch": b"p"})
        dropped = dict(self.DROPPED_FROM_HOME, **{"work/a.txt": b"w", "work.tmp/b": b"w", "caller-dirty.patch": b"p"})
        sdir = write_tree(os.path.join(self.tmp, "s-1"), dict(kept, **dropped, **{"tmp/x": b"kept: not a session's"}))
        cd.drop(cd.dropped_parts(sdir, cd.SESSION_DROPPED), [])
        self.assertEqual(read_tree(sdir), dict(kept, **{"tmp/x": b"kept: not a session's"}))

    def test_a_part_that_cannot_be_dropped_is_reported_and_the_rest_dropped(self):
        rdir = write_tree(os.path.join(self.tmp, "run"), {"tmp/x": b"t", "git-config.json": b"{}"})
        rename = os.rename

        def refused(src, dst):
            if src.endswith("git-config.json"):
                raise PermissionError(13, "Permission denied", src)
            return rename(src, dst)

        warnings = []
        with mock.patch.object(cd.os, "rename", refused):
            cd.drop(cd.dropped_parts(rdir, cd.RUN_DROPPED), warnings)
        self.assertEqual(warnings, [f"could not drop {rdir}/git-config.json ([Errno 13] Permission denied: "
                                    f"'{rdir}/git-config.json'); the next gc tries again"])
        self.assertEqual(read_tree(rdir), {"git-config.json": b"{}"})

    def test_compression_replaces_the_stream_losslessly(self):
        raw = b"".join(json.dumps({"type": "assistant.message_delta", "data": {"deltaContent": f"word {i} "}}).encode()
                       + b"\n" for i in range(3000))
        rdir = write_tree(os.path.join(self.tmp, "run"),
                          {"stdout.raw": raw, "stdout.raw.xz.tmp": b"left by a stopped gc"})
        saved = cd.compress_stream(rdir)
        with open(os.path.join(rdir, "stdout.raw.xz"), "rb") as f:
            xz = f.read()
        self.assertEqual((lzma.decompress(xz), xz, saved), (raw, lzma.compress(raw, preset=6), len(raw) - len(xz)))
        self.assertEqual(sorted(os.listdir(rdir)), ["stdout.raw.xz"])
        self.assertEqual(cd.compress_stream(rdir), 0)  # nothing left to compress
        with open(os.path.join(rdir, "stdout.raw.xz"), "rb") as f:
            self.assertEqual(f.read(), xz)
        self.assertEqual(cd.compress_stream(os.path.join(self.tmp, "gone")), 0)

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
    BUSY = dict(NOTHING, warnings=["another gc is running"])
    MODELS_FILES = ("files/shot.png", "files/deep/log.txt", "checkpoints/1.md", "research/r.md", "plan.md")
    PRUNED_AWAY = {"tmp", "work", "work.tmp", "git-config.json", "caller-dirty.patch", "stdout.raw",
                   "stdout.raw.xz.tmp"}

    def aged(self, days, *runs):
        """Make runs `days` old: their run.json's created."""
        for s in runs:
            cd.write_json_atomic(os.path.join(s["run_dir"], "run.json"),
                                 dict(self.meta(s), created=time.time() - days * 86400))

    def age_session(self, name, days):
        """Make session `name` `days` old: its directory and its entries. Returns their mtime in ns."""
        sdir, t = os.path.join(self.state, "sessions", name), time.time() - days * 86400
        for p in [os.path.join(sdir, f) for f in os.listdir(sdir)] + [sdir]:
            os.utime(p, (t, t))
        return os.stat(sdir).st_mtime_ns

    def resume_run(self, s):
        code, out = self.cli("resume", s["run_id"], "--wait", "30")
        return code, self.quiet(out)

    def assert_refused(self, s, when):
        """`resume` of s is refused: its conversation was pruned at unix time `when`; no run is started."""
        runs = sorted(os.listdir(cd.runs_dir()))
        day = time.strftime("%Y-%m-%d", time.localtime(when))
        self.assertEqual(self.resume_run(s), (3, {"error": PRUNED.format(s["run_id"], day), "kind": "usage"}))
        self.assertEqual(sorted(os.listdir(cd.runs_dir())), runs)

    def raw(self, s):
        """The run's stream as stdout.raw (see uncompressed): what gc compresses when it prunes the run."""
        return self.uncompressed(s["run_dir"])

    def assert_trimmed(self, s, raw):
        """A pruned run: marked, its dropped parts and its home's conversation state gone, its stream compressed."""
        rdir = s["run_dir"]
        self.assertIn("pruned", self.meta(s))
        self.assertEqual(set(os.listdir(rdir)) & self.PRUNED_AWAY, set())
        self.assertEqual([k for k in read_tree(rdir) if k.startswith("home/")], [])
        with open(os.path.join(rdir, "stdout.raw.xz"), "rb") as f:
            self.assertEqual(lzma.decompress(f.read()), raw)

    def kept(self, files, conv):
        """What a prune keeps of a directory's files (relative path: bytes), stdout.raw aside."""
        return {k: v for k, v in files.items() if k.split("/")[0] not in self.PRUNED_AWAY
                and (not k.startswith("home/") or k.startswith(tuple(conv + p for p in (
                    "files/", "checkpoints/", "research/", "plan.md"))))}

    def test_a_due_run_is_pruned_to_its_record_and_the_models_files(self):
        r = self.repo()
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("the caller's own edit\n")
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="one.txt")
        _, a = self.run_and_wait("--isolate", "--sandbox", cwd=r)
        rdir, conv = a["run_dir"], f"home/session-state/{a['session_uuid']}/"
        self.raw(a)
        write_tree(rdir, dict({conv + p: p.encode() for p in self.MODELS_FILES}, **{
            "home/logs/copilot.log": b"log", conv + "rewind-file-snapshots/x": b"x", "tmp/cache/blob": b"x" * 5000,
            "work.tmp/left": b"w", "stdout.raw.xz.tmp": b"left by a stopped gc"}))
        self.aged(8, a)
        before, meta = read_tree(rdir), self.meta(a)
        self.assertLessEqual({"work/one.txt", "git-config.json", "caller-dirty.patch", conv + "events.jsonl",
                              "diff.patch", "answer.md", "messages.md", "summary.json"}, set(before))
        kept = self.kept(before, conv)
        linked = {k for k in before if os.lstat(os.path.join(rdir, k)).st_nlink > 1}
        self.assertTrue(linked and all(k.startswith("work/.git/objects/") for k in linked), linked)  # the clone's
        dropped = sum(len(v) for k, v in before.items() if k not in kept and k not in linked and k != "stdout.raw")
        start = int(time.time())
        code, out = self.cli("gc")
        after = read_tree(rdir)
        xz, marked = after.pop("stdout.raw.xz"), json.loads(after.pop("run.json"))
        self.assertEqual((code, out), (0, dict(self.NOTHING, pruned=[a["run_id"]],
                                               freed_bytes=dropped + len(before["stdout.raw"]) - len(xz))))
        self.assertEqual(lzma.decompress(xz), before["stdout.raw"])
        self.assertEqual(marked, dict(meta, pruned=marked["pruned"]))
        self.assertTrue(start <= marked["pruned"] <= time.time(), marked["pruned"])
        del kept["run.json"]
        self.assertEqual(after, kept)
        summary = json.loads(before["summary.json"])
        self.assertEqual(self.cli("status", a["run_id"]), (0, dict(summary, pruned=True)))
        self.assertEqual(self.cli("result", a["run_id"]), (0, summary))
        self.assert_refused(a, marked["pruned"])
        subprocess.run(summary["apply_cmd"], shell=True, check=True, capture_output=True)
        with open(os.path.join(r, "one.txt")) as f:
            self.assertEqual(f.read(), "new file\n")
        whole = read_tree(rdir)
        self.assertEqual((self.cli("gc"), read_tree(rdir)), ((0, self.NOTHING), whole))

    def test_a_pruned_in_place_runs_diff_still_undoes_it(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="edit,replay", FAKE_EDIT="a.txt")
        _, a = self.run_and_wait(cwd=r)
        self.aged(8, a)
        self.assertEqual(self.cli("gc")[1]["pruned"], [a["run_id"]])
        self.assert_refused(a, self.meta(a)["pruned"])
        subprocess.run(a["undo_cmd"], shell=True, check=True, capture_output=True)
        with open(os.path.join(r, "a.txt")) as f:
            self.assertEqual(f.read(), "one\n")

    def test_an_isolated_conversation_with_untracked_changes_is_kept_whole_until_the_purge(self):
        r = self.repo()
        _, a = self.run_and_wait("--isolate", cwd=r)
        with self.unreadable(os.path.join(a["run_dir"], "work", "unreadable")):
            _, b = self.resume_run(a)
        self.assertEqual((b["state"], b["files_changed"], b["diff_file"]), ("done", None, None))
        self.aged(8, a, b)
        before = {s["run_id"]: read_tree(s["run_dir"]) for s in (a, b)}
        ids = sorted([a["run_id"], b["run_id"]])
        kept_whole = dict(self.NOTHING, warnings=[f"kept whole: isolated changes not fully tracked: {', '.join(ids)}"])
        self.assertEqual(self.cli("gc"), (0, kept_whole))
        self.assertEqual({s["run_id"]: read_tree(s["run_dir"]) for s in (a, b)}, before)
        self.aged(181, a, b)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]),
                         (0, [a["run_id"], b["run_id"]], [], []))
        self.assertEqual(os.listdir(cd.runs_dir()), [])

    def test_an_isolated_conversation_whose_changes_have_no_diff_is_kept_whole_until_the_purge(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="one.txt")
        rdir = self.prepare_here("--isolate", cwd=r)
        with mock.patch.object(cd, "tree_patch", return_value=b""):  # git found changes but wrote no patch
            summary = self.supervise_here(rdir)
        self.assertEqual((summary["state"], summary["files_changed"], summary["diff_file"]),
                         ("done", [{"status": "A", "path": "one.txt"}], None))
        self.as_exited(rdir)
        a = {"run_id": os.path.basename(rdir), "run_dir": rdir}
        self.aged(8, a)
        before = read_tree(rdir)
        self.assertEqual(before["work/one.txt"], b"new file\n")
        warning = f"kept whole: isolated changes not fully tracked: {a['run_id']}"
        self.assertEqual(self.cli("gc"), (0, dict(self.NOTHING, warnings=[warning])))
        self.assertEqual(read_tree(rdir), before)
        self.aged(181, a)
        size = self.du(rdir)
        self.assertEqual(self.cli("gc"), (0, dict(self.NOTHING, removed=[a["run_id"]], freed_bytes=size)))
        self.assertEqual(os.listdir(cd.runs_dir()), [])

    def test_an_isolated_session_with_untracked_changes_is_kept_whole_until_the_purge(self):
        r, sdir = self.repo(), os.path.join(self.state, "sessions", "k")
        _, t1 = self.run_and_wait("--session", "k", "--isolate", cwd=r)
        t2 = self.untracked_turn("k", r, os.path.join(sdir, "work", "unreadable"), "--isolate")
        self.assertIs(cd.read_json(os.path.join(sdir, "session.json"))["untracked_changes"], True)
        self.aged(8, t1, t2)
        self.age_session("k", 8)
        before, turns = read_tree(sdir), sorted([t1["run_id"], t2["run_id"]])
        warning = ["kept whole: isolated changes not fully tracked: session:k"]
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], sorted(out["pruned"]), out["warnings"]), (0, [], turns, warning))
        self.assertEqual(read_tree(sdir), before)
        self.aged(181, t1, t2)  # the turns that showed it go first
        code, out = self.cli("gc")
        self.assertEqual((code, sorted(out["removed"]), out["pruned"], out["warnings"]), (0, turns, [], warning))
        self.assertEqual(read_tree(sdir), before)
        self.age_session("k", 181)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, ["session:k"], [], []))
        self.assertEqual(os.listdir(os.path.join(self.state, "sessions")), [])

    def test_gc_flags_an_isolated_session_whose_turn_ended_before_the_flag_existed(self):
        r, sdir = self.repo(), os.path.join(self.state, "sessions", "f")
        path = os.path.join(sdir, "session.json")
        _, t1 = self.run_and_wait("--session", "f", "--isolate", cwd=r)
        t2 = self.untracked_turn("f", r, os.path.join(sdir, "work", "unreadable"), "--isolate")
        sess = cd.read_json(path)
        del sess["untracked_changes"]
        cd.write_json_atomic(path, sess)
        aged = self.age_session("f", 8)
        warning = ["kept whole: isolated changes not fully tracked: session:f"]
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [], warning))
        self.assertEqual(cd.read_json(path), dict(sess, untracked_changes=True))
        self.assertEqual([os.stat(p).st_mtime_ns for p in (sdir, path)], [aged, aged])  # it keeps its age
        self.aged(181, t1, t2)
        code, out = self.cli("gc")
        self.assertEqual((code, sorted(out["removed"]), out["warnings"]),
                         (0, sorted([t1["run_id"], t2["run_id"]]), warning))
        self.age_session("f", 181)
        self.assertEqual(self.cli("gc")[1]["removed"], ["session:f"])

    def test_the_turns_of_a_session_gc_did_not_settle_are_not_purged(self):
        # h is locked, i has a turn running as gc sees it: neither is flagged from its turns this pass, which keep
        # their summaries until one that settles them does.
        r, held = self.repo(), {}
        for name in ("h", "i"):
            sdir = os.path.join(self.state, "sessions", name)
            _, t1 = self.run_and_wait("--session", name, "--isolate", cwd=r)
            t2 = self.untracked_turn(name, r, os.path.join(sdir, "work", "unreadable"), "--isolate")
            sess = cd.read_json(os.path.join(sdir, "session.json"))
            del sess["untracked_changes"]
            cd.write_json_atomic(os.path.join(sdir, "session.json"), sess)
            self.aged(181, t1, t2)
            self.age_session(name, 8)
            held[name] = (sdir, sess, [t1, t2])
        turns = sorted(t["run_id"] for _, _, ts in held.values() for t in ts)
        current_state, running = cd.current_state, held["i"][2][1]["run_dir"]

        def turn_running(run_dir, session_locked=False):
            return {"state": "running"} if run_dir == running else current_state(run_dir, session_locked)

        lock = cd.flock(cd.session_lock_path("h"))
        try:
            with mock.patch.object(cd, "current_state", turn_running):
                code, out = self.cli("gc")
        finally:
            os.close(lock)
        self.assertEqual((code, out["removed"], sorted(out["pruned"]), out["warnings"]), (0, [], turns, []))
        for sdir, sess, ts in held.values():
            self.assertEqual(cd.read_json(os.path.join(sdir, "session.json")), sess)
            for t in ts:
                self.assertTrue(os.path.exists(os.path.join(t["run_dir"], "summary.json")))
        code, out = self.cli("gc")
        self.assertEqual((code, sorted(out["removed"]), out["pruned"], out["warnings"]),
                         (0, turns, [], [f"kept whole: isolated changes not fully tracked: session:{n}" for n in "hi"]))
        for sdir, sess, _ in held.values():
            self.assertEqual(cd.read_json(os.path.join(sdir, "session.json")), dict(sess, untracked_changes=True))

    def test_a_turn_under_a_conversation_the_session_never_adopted_holds_it(self):
        # The first turn could not track its changes and saved no conversation; the second started the one the
        # session adopted. Both worked in the one clone, which may have the first turn's only copy.
        r, sdir = self.repo(), os.path.join(self.state, "sessions", "a")
        path, work = os.path.join(sdir, "session.json"), os.path.join(sdir, "work")
        reached, release = self.gate_supervisors()
        os.environ.update(FAKE_MODE="crash")
        launcher = self.spawn("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", r, "--session", "a",
                              "--isolate", "--wait", "30")
        reached()  # the clone is made; its pre-run snapshot is not taken yet
        with self.unreadable(os.path.join(work, "unreadable")):
            release()
            _, t1 = self.result(launcher)
        self.assertEqual((t1["state"], t1["files_changed"], t1["diff_file"]), ("failed", None, None))
        self.assertTrue(any(w.startswith("pre-run snapshot failed") for w in t1["warnings"]), t1["warnings"])
        self.assertEqual((self.conversation("a"), self.conversation_saved(t1)), ({}, False))
        os.environ.update(FAKE_MODE="replay")
        _, t2 = self.run_and_wait("--session", "a", "--isolate", cwd=r)
        self.assertEqual((t2["state"], t2["resumed"], t2["files_changed"]), ("done", False, []))
        self.assertIn(self.NEW_CONVERSATION, t2["warnings"])
        sess = cd.read_json(path)
        self.assertEqual((sess["uuid"], self.meta(t2)["snapshot_root"]), (t2["session_uuid"], work))
        self.assertNotEqual(t1["session_uuid"], sess["uuid"])
        del sess["untracked_changes"]  # as in a session whose turns ended before the flag existed
        cd.write_json_atomic(path, sess)
        self.age_session("a", 8)
        before = read_tree(work)
        warning = ["kept whole: isolated changes not fully tracked: session:a"]
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [], warning))
        self.assertEqual(cd.read_json(path), dict(sess, untracked_changes=True))
        self.aged(181, t1, t2)  # the flag holds it once the turns that showed it are gone
        code, out = self.cli("gc")
        self.assertEqual((code, sorted(out["removed"]), out["pruned"], out["warnings"]),
                         (0, sorted([t1["run_id"], t2["run_id"]]), [], warning))
        self.assertEqual(read_tree(work), before)

    def test_turns_of_an_earlier_isolated_session_of_the_name_hold_the_new_one(self):
        # gc cannot tell them from turns of this session under a conversation it never adopted (above), so the new
        # session is kept whole until the purge rather than risk dropping a clone with the only copy of a change.
        r, sdir = self.repo(), os.path.join(self.state, "sessions", "n")
        self.run_and_wait("--session", "n", "--isolate", cwd=r)
        old = self.untracked_turn("n", r, os.path.join(sdir, "work", "unreadable"), "--isolate")
        shutil.rmtree(sdir)  # gone, its turns still in runs/
        _, new = self.run_and_wait("--session", "n", "--isolate", cwd=r)
        self.assertEqual((new["files_changed"], self.meta(new)["isolate_source"]),
                         ([], self.meta(old)["isolate_source"]))
        self.assertNotEqual(new["session_uuid"], old["session_uuid"])
        self.age_session("n", 8)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]),
                         (0, [], [], ["kept whole: isolated changes not fully tracked: session:n"]))
        self.assertIs(cd.read_json(os.path.join(sdir, "session.json"))["untracked_changes"], True)

    def test_runs_whose_changes_are_in_the_callers_tree_are_pruned(self):
        _, plain = self.run_and_wait()  # not in a git repository
        r = self.repo()
        with self.unreadable(os.path.join(r, "unreadable")):
            _, in_place = self.run_and_wait(cwd=r)
        self.assertEqual([s["files_changed"] for s in (plain, in_place)], [None, None])
        self.aged(8, plain, in_place)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], sorted(out["pruned"]), out["warnings"]),
                         (0, [], sorted([plain["run_id"], in_place["run_id"]]), []))

    def test_a_second_gc_exits_at_once_while_one_runs(self):
        _, a = self.run_and_wait()
        self.aged(8, a)
        before = read_tree(a["run_dir"])
        held = cd.flock(os.path.join(self.state, "gc-pass.lock"))
        try:
            self.assertEqual(self.cli("gc"), (0, self.BUSY))
        finally:
            os.close(held)
        self.assertEqual(read_tree(a["run_dir"]), before)
        compress, during = cd.compress_stream, []

        def second_gc(rdir):  # also after the first released the gc lock, which a resume then gets
            fd = cd.flock(cd.gc_lock_path(), blocking=False)
            during.append((fd is not None, self.result(self.spawn("gc"))))
            if fd is not None:
                os.close(fd)
            return compress(rdir)

        with mock.patch.object(cd, "compress_stream", second_gc):
            code, out = self.cli("gc")
        self.assertEqual((code, out["pruned"], during), (0, [a["run_id"]], [(True, (0, self.BUSY))]))

    def conversation_of_two(self):
        _, a = self.run_and_wait()
        _, b = self.resume_run(a)
        self.aged(8, a, b)
        return a, b

    def test_a_gc_stopped_after_marking_some_runs_is_completed_by_the_next(self):
        a, b = self.conversation_of_two()
        raws, mark, marked = {s["run_id"]: self.raw(s) for s in (a, b)}, cd.mark_pruned, []

        def stopped(rdir, now):
            if marked:
                raise Killed()
            marked.append(rdir)
            return mark(rdir, now)

        with mock.patch.object(cd, "mark_pruned", stopped):
            code, out = self.cli("gc")
        self.assertEqual((code, out["kind"]), (1, "internal"))
        [first] = [s for s in (a, b) if s["run_dir"] == marked[0]]
        [other] = [s for s in (a, b) if s["run_dir"] != marked[0]]
        self.assertNotIn("pruned", self.meta(other))
        self.assertTrue(os.path.exists(os.path.join(cd.conversation_state(self.meta(a)), "events.jsonl")))
        for s in (a, b):
            self.assert_refused(s, self.meta(first)["pruned"])
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [other["run_id"]], []))
        for s in (a, b):
            self.assert_trimmed(s, raws[s["run_id"]])

    def test_a_gc_stopped_after_dropping_some_parts_is_completed_by_the_next(self):
        _, a = self.run_and_wait()
        write_tree(a["run_dir"], {"git-config.json": b"{}", "tmp/x": b"x"})
        self.aged(8, a)
        raw, rename, renamed = self.raw(a), os.rename, []

        def stopped(src, dst):
            if os.path.dirname(dst) == os.path.join(self.state, "trash"):
                if renamed:
                    raise Killed()
                renamed.append(src)
            return rename(src, dst)

        with mock.patch.object(cd.os, "rename", stopped):
            code, _ = self.cli("gc")
        self.assertEqual((code, renamed), (1, [os.path.join(a["run_dir"], "tmp")]))
        self.assertEqual(set(os.listdir(a["run_dir"])) & self.PRUNED_AWAY, {"git-config.json", "stdout.raw"})
        self.assert_refused(a, self.meta(a)["pruned"])
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [], []))
        self.assert_trimmed(a, raw)
        self.assertEqual(os.listdir(os.path.join(self.state, "trash")), [])

    def test_a_gc_stopped_while_compressing_is_completed_by_the_next(self):
        _, a = self.run_and_wait()
        self.aged(8, a)
        raw = self.raw(a)

        def stopped(src, dst, *args):
            dst.write(src.read(100))
            raise Killed()

        with mock.patch.object(cd.shutil, "copyfileobj", stopped):
            code, _ = self.cli("gc")
        self.assertEqual(code, 1)
        self.assertEqual(sorted(n for n in os.listdir(a["run_dir"]) if n.startswith("stdout")),
                         ["stdout.raw", "stdout.raw.xz.tmp"])
        self.assertEqual(self.raw(a), raw)
        self.assert_refused(a, self.meta(a)["pruned"])
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [], []))
        self.assert_trimmed(a, raw)

    def test_a_stream_that_cannot_be_compressed_is_left_whole_and_the_trash_still_emptied(self):
        _, a = self.run_and_wait()
        self.aged(8, a)
        rdir, raw, conv = a["run_dir"], self.raw(a), f"home/session-state/{a['session_uuid']}/"
        before = read_tree(rdir)
        kept = self.kept(before, conv)
        dropped = sum(len(v) for k, v in before.items() if k not in kept and k != "stdout.raw")
        self.assertGreater(dropped, 0)

        def no_space(src, dst, *args):
            dst.write(src.read(100))
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(cd.shutil, "copyfileobj", no_space):
            code, out = self.cli("gc")
        warning = f"could not compress {rdir}/stdout.raw ([Errno {errno.ENOSPC}] No space left on device); the next " \
                  "gc tries again"
        self.assertEqual((code, out), (0, dict(self.NOTHING, pruned=[a["run_id"]], warnings=[warning],
                                               freed_bytes=dropped)))
        self.assertEqual(os.listdir(os.path.join(self.state, "trash")), [])
        self.assertEqual(sorted(n for n in os.listdir(rdir) if n.startswith("stdout")), ["stdout.raw"])
        self.assertEqual(self.raw(a), raw)
        code, out = self.cli("gc")
        self.assert_trimmed(a, raw)
        saved = len(raw) - os.path.getsize(os.path.join(rdir, "stdout.raw.xz"))
        self.assertEqual((code, out), (0, dict(self.NOTHING, freed_bytes=saved)))

    def test_a_gc_stopped_after_archiving_a_session_is_completed_by_the_next(self):
        _, t = self.run_and_wait("--session", "z")
        conv = f"home/session-state/{t['session_uuid']}/"
        write_tree(os.path.join(self.state, "sessions", "z"), {conv + "plan.md": b"plan"})
        self.age_session("z", 8)
        with mock.patch.object(cd, "gc_archives", side_effect=Killed):
            code, _ = self.cli("gc")
        [name] = os.listdir(os.path.join(self.state, "pruned-sessions"))
        adir = os.path.join(self.state, "pruned-sessions", name)
        self.assertEqual(code, 1)
        self.assertIn(conv + "events.jsonl", read_tree(adir))
        self.assertEqual(self.resume_run(t), (3, {"error": f"run {t['run_id']} is a turn of session z: continue it "
                                                           "with run --session z", "kind": "usage"}))
        self.assert_needs_brief("z")  # the name starts a new session
        archived = read_tree(adir)
        kept = {k: v for k, v in archived.items() if k in ("session.json", conv + "plan.md")}
        self.assertEqual(len(kept), 2)
        dropped = sum(len(v) for k, v in archived.items() if k not in kept)
        self.assertEqual(self.cli("gc"), (0, dict(self.NOTHING, freed_bytes=dropped)))
        self.assertEqual(read_tree(adir), kept)

    def test_a_pruned_session_is_archived_and_its_name_starts_a_new_session(self):
        r, sdir = self.repo(), os.path.join(self.state, "sessions", "p")
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="one.txt")
        _, t1 = self.run_and_wait("--session", "p", "--isolate", cwd=r)
        conv = f"home/session-state/{t1['session_uuid']}/"
        write_tree(sdir, {conv + p: p.encode() for p in self.MODELS_FILES})
        before = read_tree(sdir)
        self.assertLessEqual({"session.patch", "work/one.txt", conv + "events.jsonl"}, set(before))
        self.age_session("p", 8)
        start = int(time.time())
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], ["session:p"], []))
        [name] = os.listdir(os.path.join(self.state, "pruned-sessions"))
        self.assertTrue(name.startswith("p-") and start <= int(name[2:]) <= time.time(), name)
        adir = os.path.join(self.state, "pruned-sessions", name)
        kept = self.kept(before, conv)
        self.assertEqual(read_tree(adir), kept)
        self.assertIn("session.patch", kept)
        self.assertFalse(os.path.exists(sdir))
        os.environ.update(FAKE_MODE="replay")
        self.assert_needs_brief("p")
        _, n1 = self.run_and_wait("--session", "p", "--isolate", cwd=r)
        self.assertEqual((n1["state"], n1["resumed"]), ("done", False))
        self.assertNotEqual(n1["session_uuid"], t1["session_uuid"])
        self.assertFalse(os.path.exists(t1["session_patch"]))  # an old turn's paths point at nothing now
        self.assertEqual(read_tree(adir), kept)

    def test_turns_of_an_earlier_in_place_session_of_the_name_do_not_hold_an_isolated_one(self):
        _, old = self.run_and_wait("--session", "n")  # not in a git repository: its changes are untracked
        self.assertIsNone(old["files_changed"])
        shutil.rmtree(os.path.join(self.state, "sessions", "n"))  # gone, its turn still in runs/
        r = self.repo()
        _, new = self.run_and_wait("--session", "n", "--isolate", cwd=r)
        self.assertEqual(new["files_changed"], [])
        self.age_session("n", 8)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], ["session:n"], []))

    def test_pruning_an_old_turn_leaves_its_session_alone(self):
        sdir = os.path.join(self.state, "sessions", "l")
        _, t1 = self.run_and_wait("--session", "l")
        _, t2 = self.run_and_wait("--session", "l")
        self.aged(8, t1)
        before = (read_tree(sdir), os.stat(sdir).st_mtime_ns)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [t1["run_id"]], []))
        self.assertEqual((read_tree(sdir), os.stat(sdir).st_mtime_ns), before)
        _, t3 = self.run_and_wait("--session", "l")
        self.assertEqual((t3["state"], t3["resumed"], t3["session_uuid"]), ("done", True, t1["session_uuid"]))

    def test_a_session_is_settled_before_gc_decides_on_it(self):
        out, sup = self.lose_turn("lost", "checkpoint_hang")
        self.age_session("lost", 8)
        code, res = self.cli("gc")  # the turn's summary is written into the session now: it is not idle
        self.assertEqual((code, res["removed"], res["pruned"]), (0, [], []))
        self.assertTrue(os.path.isdir(os.path.join(self.state, "sessions", "lost")))
        self.assertFalse(pid_alive(sup["copilot_pid"]))
        self.assertEqual(cd.read_json(os.path.join(out["run_dir"], "summary.json"))["failure_reason"],
                         "supervisor_lost")
        shutil.rmtree(out["run_dir"])  # its current run was purged
        self.age_session("lost", 8)
        code, res = self.cli("gc")
        self.assertEqual((code, res["removed"], res["pruned"]), (0, [], ["session:lost"]))

    def test_a_conversation_is_pruned_only_when_all_its_runs_are_due(self):
        _, a = self.run_and_wait()
        _, b = self.resume_run(a)
        self.aged(8, a)
        self.assertEqual(self.cli("gc"), (0, self.NOTHING))
        self.assertNotIn("pruned", self.meta(a))
        code, c = self.resume_run(b)
        self.assertEqual((code, c["state"]), (0, "done"))

    def test_a_marked_run_is_not_settled_again(self):
        r = self.repo()
        _, a = self.run_and_wait("--isolate", cwd=r)
        self.aged(8, a)
        self.assertEqual(self.cli("gc")[1]["pruned"], [a["run_id"]])
        os.unlink(os.path.join(a["run_dir"], "summary.json"))
        before = read_tree(a["run_dir"])
        with mock.patch.object(cd, "settle", side_effect=AssertionError("settled")):
            self.assertEqual(self.cli("gc"), (0, self.NOTHING))
        self.assertEqual(read_tree(a["run_dir"]), before)

    def test_a_run_compressed_when_it_ended_is_pruned_with_its_stream_as_it_is(self):
        _, a = self.run_and_wait()
        rdir, conv = a["run_dir"], f"home/session-state/{a['session_uuid']}/"
        stream = self.ended_stream(rdir)
        self.aged(8, a)
        before = read_tree(rdir)
        xz, kept = before["stdout.raw.xz"], self.kept(before, conv)
        dropped = sum(len(v) for k, v in before.items() if k not in kept)
        code, out = self.cli("gc")
        self.assertEqual((code, out), (0, dict(self.NOTHING, pruned=[a["run_id"]], freed_bytes=dropped)))
        self.assertEqual(self.streams(rdir), ["stdout.raw.xz"])
        with open(os.path.join(rdir, "stdout.raw.xz"), "rb") as f:
            self.assertEqual(f.read(), xz)
        self.assertEqual(lzma.decompress(xz), stream)

    def test_a_codec_error_in_gc_is_a_warning_and_the_pass_completes(self):
        _, a = self.run_and_wait()
        self.aged(8, a)
        rdir = a["run_dir"]
        self.raw(a)
        with mock.patch.object(cd.shutil, "copyfileobj", side_effect=lzma.LZMAError("bad")):
            code, out = self.cli("gc")
        self.assertEqual((code, out["pruned"], out["warnings"]),
                         (0, [a["run_id"]], [f"could not compress {rdir}/stdout.raw (bad); the next gc tries again"]))
        self.assertEqual((self.streams(rdir), os.listdir(os.path.join(self.state, "trash"))), (["stdout.raw"], []))

    def test_a_run_settled_by_gc_is_checked_against_a_table_taken_after_it(self):
        _, a = self.run_and_wait()
        _, b = self.run_and_wait()
        self.aged(8, a, b)
        path = os.path.join(b["run_dir"], "supervisor.json")
        cd.write_json_atomic(path, dict(cd.read_json(path), pid=os.getpid(), start=cd.proc_start(os.getpid())))
        records = [cd.gc_record(a["run_dir"]), dict(cd.gc_record(b["run_dir"]), state="unknown")]
        out, real, tables = {"removed": [], "pruned": [], "warnings": []}, cd.ps_table, []

        def table():  # the first table is taken before b's supervisor started
            tables.append(real() if tables else {})
            return tables[-1]

        with mock.patch.object(cd, "ps_table", table):
            cd.gc_runs(records, time.time() - 7 * 86400, None, set(), int(time.time()), out)
        self.assertEqual((out["pruned"], len(tables)), ([a["run_id"]], 2))

    def test_runs_already_pruned_are_not_looked_up_again(self):
        _, a = self.run_and_wait()
        self.aged(8, a)
        self.assertEqual(self.cli("gc")[1]["pruned"], [a["run_id"]])
        with mock.patch.object(cd, "ps_table", side_effect=AssertionError("ps for a pruned run")):
            self.assertEqual(self.cli("gc"), (0, self.NOTHING))

    def test_a_run_whose_supervisor_still_runs_is_left_until_it_exits(self):
        _, a = self.run_and_wait()
        self.aged(8, a)
        path = os.path.join(a["run_dir"], "supervisor.json")
        sup = cd.read_json(path)
        cd.write_json_atomic(path, dict(sup, pid=os.getpid(), start=cd.proc_start(os.getpid())))
        before = read_tree(a["run_dir"])
        code, out = self.cli("gc")
        self.assertEqual((code, out), (0, self.NOTHING))
        self.assertEqual(read_tree(a["run_dir"]), before)
        cd.write_json_atomic(path, sup)
        code, out = self.cli("gc")
        self.assertEqual((code, out["pruned"]), (0, [a["run_id"]]))

    def test_a_lost_run_is_settled_before_anything_is_dropped(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="one.txt")
        _, a = self.run_and_wait("--isolate", cwd=r)
        self.assertEqual(a["files_changed"], [{"status": "A", "path": "one.txt"}])
        with open(a["answer_file"]) as f:
            answer = f.read()
        raw = self.raw(a)
        for name in ("summary.json", "answer.md"):  # supervisor.json stays: it has the snapshot from before the run
            os.unlink(os.path.join(a["run_dir"], name))
        self.aged(8, a)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [a["run_id"]], []))
        with open(a["answer_file"]) as f:
            self.assertEqual(f.read(), answer)
        summary = cd.read_json(os.path.join(a["run_dir"], "summary.json"))  # its clone was still there
        self.assertEqual((summary["run_id"], summary["files_changed"], summary["diff_file"]),
                         (a["run_id"], a["files_changed"], a["diff_file"]))
        self.assert_trimmed(a, raw)
        subprocess.run(summary["apply_cmd"], shell=True, check=True, capture_output=True)
        with open(os.path.join(r, "one.txt")) as f:
            self.assertEqual(f.read(), "new file\n")

    def test_gc_settles_only_the_runs_past_the_prune_age(self):
        _, young = self.run_and_wait()
        _, old = self.run_and_wait()
        for s in (young, old):
            self.raw(s)  # a lost run: its supervisor died before compressing
            for name in ("summary.json", "supervisor.json"):
                os.unlink(os.path.join(s["run_dir"], name))
        self.aged(6, young)
        self.aged(8, old)
        before = read_tree(young["run_dir"])
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [old["run_id"]], []))
        self.assertEqual(read_tree(young["run_dir"]), before)  # no summary written: it is lost, but not due
        summary = cd.read_json(os.path.join(old["run_dir"], "summary.json"))
        self.assertEqual((summary["run_id"], summary["state"]), (old["run_id"], "done"))  # its stream is complete

    def test_marking_writes_what_it_reads_then_not_what_gc_enumerated(self):
        _, a = self.run_and_wait()
        self.aged(8, a)
        meta = self.meta(a)
        record = dict(cd.gc_record(a["run_dir"]), meta={k: meta[k] for k in ("run_id", "created", "options")})
        out, now = {"removed": [], "pruned": [], "warnings": []}, int(time.time())
        compress = cd.gc_runs([record], time.time() - 7 * 86400, None, set(), now, out)
        self.assertEqual((out, compress), ({"removed": [], "pruned": [a["run_id"]], "warnings": []}, [a["run_dir"]]))
        self.assertEqual(self.meta(a), dict(meta, pruned=now))

    def test_gc_never_writes_what_it_read_before_a_run_was_recorded(self):
        _, a = self.run_and_wait()
        self.aged(8, a)
        meta, read_json = self.meta(a), cd.read_json
        early = {os.path.join(a["run_dir"], "summary.json"): None,  # its launcher had just written run.json
                 os.path.join(a["run_dir"], "run.json"): {"run_id": a["run_id"], "created": meta["created"]}}

        def enumerated_early(path, *args, **kw):
            return early.pop(path) if path in early else read_json(path, *args, **kw)

        with mock.patch.object(cd, "read_json", enumerated_early):
            code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], early), (0, [], [a["run_id"]], {}))
        self.assertEqual(self.meta(a), dict(meta, pruned=self.meta(a)["pruned"]))

    def test_a_run_copilot_never_started_is_removed_whole_at_the_prune_age(self):
        old, young = (os.path.join(self.state, "runs", f"20200101-000000-{x}") for x in ("aaaaaa", "bbbbbb"))
        for rdir, days in ((old, 8), (young, 6)):
            write_tree(rdir, {"tmp/x": b"12345"})
            cd.write_json_atomic(os.path.join(rdir, "run.json"),
                                 {"run_id": os.path.basename(rdir), "created": time.time() - days * 86400})
        size = self.du(old)
        self.assertEqual(self.cli("gc"), (0, dict(self.NOTHING, removed=[os.path.basename(old)], freed_bytes=size)))
        self.assertEqual(os.listdir(cd.runs_dir()), [os.path.basename(young)])

    def test_runs_are_purged_after_180_days_by_default(self):
        runs = {days: self.run_and_wait()[1] for days in (6, 179.9, 180.1)}
        for days, s in runs.items():
            self.aged(days, s)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"]), (0, [runs[180.1]["run_id"]], [runs[179.9]["run_id"]]))
        self.assertNotIn("pruned", self.meta(runs[6]))

    def archive(self, name, t, mtime=None):
        """An archived session named `name`-`t`, with a session.json and Copilot's logs in its home."""
        adir = write_tree(os.path.join(self.state, "pruned-sessions", f"{name}-{int(t)}"),
                          {"session.json": b"{}", "home/logs/l.txt": b"log"})
        if mtime is not None:
            os.utime(adir, (mtime, mtime))
        return os.path.basename(adir)

    def test_purge_after_never_only_prunes(self):
        _, a = self.run_and_wait()
        self.aged(1000, a)
        archived = self.archive("old", 1)
        code, out = self.cli("gc", "--purge-after", "never")
        self.assertEqual((code, out["removed"], out["pruned"]), (0, [], [a["run_id"]]))
        self.assertEqual(read_tree(os.path.join(self.state, "pruned-sessions", archived)), {"session.json": b"{}"})

    def test_purge_after_0_removes_whole_what_is_due(self):
        _, a = self.run_and_wait()
        _, b = self.run_and_wait()
        _, t = self.run_and_wait("--session", "s")
        self.aged(8, a)
        self.age_session("s", 8)
        due, young = self.archive("due", time.time() - 8 * 86400), self.archive("young", time.time() - 6 * 86400)
        code, out = self.cli("gc", "--purge-after", "0")
        self.assertEqual((code, sorted(out["removed"]), out["pruned"]),
                         (0, sorted([a["run_id"], "session:s", f"pruned-sessions/{due}"]), []))
        self.assertEqual(sorted(os.listdir(cd.runs_dir())), sorted([b["run_id"], t["run_id"]]))
        self.assertEqual(os.listdir(os.path.join(self.state, "pruned-sessions")), [young])
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual((code, sorted(out["removed"]), out["pruned"]),
                         (0, sorted([b["run_id"], t["run_id"], f"pruned-sessions/{young}"]), []))

    def test_the_purge_age_can_come_from_the_environment(self):
        runs = {days: self.run_and_wait()[1] for days in (9, 11, 20)}
        for days, s in runs.items():
            self.aged(days, s)
        os.environ["COPILOT_DELEGATE_PURGE_AFTER"] = "10"
        code, out = self.cli("gc", "--purge-after", "never")  # the option wins
        self.assertEqual((code, out["removed"], sorted(out["pruned"])),
                         (0, [], sorted(s["run_id"] for s in runs.values())))
        code, out = self.cli("gc")
        self.assertEqual((code, sorted(out["removed"]), out["pruned"]),
                         (0, sorted([runs[11]["run_id"], runs[20]["run_id"]]), []))

    def test_a_purge_age_below_the_prune_age_is_refused(self):
        _, a = self.run_and_wait()
        self.aged(8, a)
        before = read_tree(a["run_dir"])
        below = "must be 0 or at least --older-than ({} days), not {}"
        number = "must be a number of days or never, not "
        env = "$COPILOT_DELEGATE_PURGE_AFTER "
        for argv, value, error in (
                (["--purge-after", "3"], None, "--purge-after " + below.format(7, 3)),
                (["--purge-after", "6.9"], None, "--purge-after " + below.format(7, 6.9)),
                (["--older-than", "10", "--purge-after", "7"], None, "--purge-after " + below.format(10, 7)),
                ([], "3", env + below.format(7, 3)),
                (["--older-than", "200"], None, "the default --purge-after " + below.format(200, 180)),
                (["--purge-after", "soon"], None, "--purge-after " + number + "'soon'"),
                (["--purge-after", "-1"], None, "--purge-after " + number + "'-1'"),
                (["--purge-after", "nan"], None, "--purge-after " + number + "'nan'"),
                ([], "180 days", env + number + "'180 days'")):
            with mock.patch.dict(os.environ, {} if value is None else {"COPILOT_DELEGATE_PURGE_AFTER": value}):
                self.assertEqual(self.cli("gc", *argv), (3, {"error": error, "kind": "usage"}), argv)
        self.assertEqual(read_tree(a["run_dir"]), before)
        self.assertEqual(self.cli("gc", "--purge-after", "7")[1]["removed"], [a["run_id"]])  # = --older-than

    def test_archived_sessions_are_purged_by_the_time_in_their_name(self):
        now = time.time()
        old = self.archive("my-name", now - 181 * 86400, mtime=now)
        recent = self.archive("other", now - 179 * 86400, mtime=1)
        write_tree(os.path.join(self.state, "pruned-sessions"), {"notes.txt": b"mine"})
        code, out = self.cli("gc")
        notes = os.path.join(self.state, "pruned-sessions", "notes.txt")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]),
                         (0, [f"pruned-sessions/{old}"], [], [f"not an archived session, left alone: {notes}"]))
        self.assertEqual(read_tree(os.path.join(self.state, "pruned-sessions")),
                         {f"{recent}/session.json": b"{}", "notes.txt": b"mine"})


class Watchdog(Env):
    """A supervisor never outlives its run's deadline by more than six hours (COPILOT_DELEGATE_WATCHDOG_SECONDS)."""

    @staticmethod
    def lifetime(sup, until):
        """Watch the supervisor `sup` until it is gone or `until` has passed, looking at least once: (the last time
        it was seen alive or None, the first time it was seen gone or None)."""
        last = None
        while True:
            seen = time.time()
            if not cd.alive(sup["pid"], sup["start"]):
                return last, time.time()
            last = seen
            if seen >= until:
                return last, None
            time.sleep(0.05)

    def test_a_supervisor_hung_past_its_deadline_is_ended_and_its_turn_settled_as_lost(self):
        # The run lock held here keeps the supervisor in finalize_once after the deadline, once it has stopped
        # Copilot: its watchdog ends it at the deadline plus the margin. The turn is then settled like one whose
        # supervisor died, and the session's next turn continues its conversation.
        os.environ.update(COPILOT_DELEGATE_WATCHDOG_SECONDS="2", FAKE_MODE="sleep,replay", FAKE_SLEEP="60")
        _, t1 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--session", "w",
                         "--timeout", "4")
        summary, deadline = os.path.join(t1["run_dir"], "summary.json"), self.meta(t1)["created"] + 4
        held = cd.flock(os.path.join(t1["run_dir"], "lock"))
        try:
            self.assertLess(time.time(), deadline, "the run lock was taken after the deadline")
            cutoff = deadline + 2
            sup = self.wait_for_copilot(t1["run_dir"])
            last, gone = self.lifetime(sup, cutoff + 2)
            # Seen alive less than 0.5 s before the cutoff, gone less than 1 s after it.
            self.assertIsNotNone(last, "the supervisor was never seen alive")
            self.assertGreater(last, cutoff - 0.5)
            self.assertLess(gone or float("inf"), cutoff + 1)
            self.assertFalse(cd.alive(sup["copilot_pid"], sup["copilot_start"]))
            self.assertFalse(os.path.exists(summary))
            log = cd.read_text(os.path.join(t1["run_dir"], "supervisor.log"))
            self.assertRegex(log, r"(?m)^Timeout \(0:00:0\d")
            self.assertRegex(log, r'File ".*copilot_delegate\.py", line \d+ in finalize_once')
        finally:
            os.close(held)
        code, st = self.cli("status", t1["run_id"])
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "supervisor_lost"))
        os.environ.update(FAKE_MODE="replay")
        code, t2 = self.run_and_wait("--session", "w")
        self.assertEqual((code, t2["state"], t2["resumed"], t2["session_uuid"]),
                         (0, "done", True, t1["session_uuid"]))

    def test_a_supervisor_that_ends_normally_takes_its_watchdog_with_it(self):
        # The turn outlasts the margin alone: the cutoff counts from the deadline. The re-arming thread keeps nothing
        # alive: the supervisor is gone right after its summary, so the session's next turn starts.
        os.environ.update(COPILOT_DELEGATE_WATCHDOG_SECONDS="3", FAKE_MODE="sleep,replay", FAKE_SLEEP="5")
        code, t1 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--wait", "30",
                            "--session", "n", "--timeout", "600")  # not run_and_wait: its own wait would hide this
        self.assertEqual((code, t1["state"]), (0, "done"))
        sup = cd.read_json(os.path.join(t1["run_dir"], "supervisor.json"))
        _, gone = self.lifetime(sup, os.path.getmtime(os.path.join(t1["run_dir"], "summary.json")) + 2)
        self.assertIsNotNone(gone, "the supervisor outlived its summary by 2 s")
        self.assertEqual(cd.read_text(os.path.join(t1["run_dir"], "supervisor.log")), "")
        os.environ.update(FAKE_MODE="replay")
        code, t2 = self.run_and_wait("--session", "n")
        self.assertEqual((code, t2["state"], t2["resumed"]), (0, "done", True))

    def test_the_cutoff_is_the_runs_deadline_plus_six_hours(self):
        # Counted from the run's creation, as its deadline: the time its setup took is no extra budget.
        run_dir = self.prepare_here("--timeout", "100")
        path = os.path.join(run_dir, "run.json")
        meta = cd.read_json(path)
        meta["created"] -= 5000
        cd.write_json_atomic(path, meta)
        self.assertEqual(cd.watchdog_cutoff(run_dir), meta["created"] + 100 + 6 * 3600)
        os.environ["COPILOT_DELEGATE_WATCHDOG_SECONDS"] = "3"
        self.assertEqual(cd.watchdog_cutoff(run_dir), meta["created"] + 100 + 3)

    def test_without_a_complete_run_json_the_cutoff_is_six_hours_from_now(self):
        run_dir = self.prepare_here()
        path = os.path.join(run_dir, "run.json")
        meta = cd.read_json(path)

        def assert_from_now(margin, how):
            before = time.time()
            cutoff = cd.watchdog_cutoff(run_dir)
            self.assertTrue(before + margin <= cutoff <= time.time() + margin, how)

        for how, text in (("corrupt", "{"), ("as first written", json.dumps({"run_id": "x", "created": 1})),
                          ("without a timeout", json.dumps(dict(meta, options={})))):
            with open(path, "w") as f:
                f.write(text)
            assert_from_now(6 * 3600, how)
        with self.unreadable(path):
            assert_from_now(6 * 3600, "unreadable")
        os.unlink(path)
        assert_from_now(6 * 3600, "missing")
        os.environ["COPILOT_DELEGATE_WATCHDOG_SECONDS"] = "3"
        assert_from_now(3, "missing, with the margin overridden")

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

    def test_a_timeout_beyond_what_the_timer_can_count_arms_its_longest_interval(self):
        run_dir = self.prepare_here("--timeout", str(10 ** 13))
        with mock.patch.object(cd.faulthandler, "dump_traceback_later") as arm:
            cd.arm_watchdog(cd.watchdog_cutoff(run_dir))
        self.assertEqual(arm.call_args_list, [mock.call(threading.TIMEOUT_MAX, exit=True)])
        # The timer takes that interval: were arming to raise, a supervisor would run without its watchdog.
        try:
            faulthandler.dump_traceback_later(threading.TIMEOUT_MAX, exit=True)
        finally:
            faulthandler.cancel_dump_traceback_later()

    def test_supervise_called_in_process_never_arms_it(self):
        run_dir = self.prepare_here()
        with mock.patch.object(cd.faulthandler, "dump_traceback_later") as arm:
            s = self.supervise_here(run_dir)
        self.assertEqual((s["state"], arm.call_args_list), ("done", []))

    def test_a_watchdog_that_cannot_be_armed_leaves_the_supervisor_to_its_run(self):
        # main arms it outside supervise's handler: the failure is one line in supervisor.log, and nothing is left to
        # re-arm.
        run_dir, err, th = self.prepare_here(), io.StringIO(), mock.Mock(TIMEOUT_MAX=threading.TIMEOUT_MAX)
        with mock.patch.object(cd, "faulthandler") as fh, mock.patch.object(cd, "threading", th), \
                contextlib.redirect_stderr(err):
            fh.dump_traceback_later.side_effect = RuntimeError("no timer")
            s = self.supervise_here(run_dir, through_main=True)
        self.assertEqual((s["state"], err.getvalue(), th.Thread.call_args_list),
                         ("done", "copilot-delegate watchdog not armed: RuntimeError: no timer\n", []))
        # Nor when even that line cannot be written.
        closed = io.StringIO()
        closed.close()
        with mock.patch.object(cd, "faulthandler") as fh, mock.patch.object(cd, "threading", th), \
                contextlib.redirect_stderr(closed):
            fh.dump_traceback_later.side_effect = RuntimeError("no timer")
            cd.start_watchdog(run_dir)

    def test_a_watchdog_whose_rearming_cannot_start_stays_armed_and_leaves_the_supervisor_to_its_run(self):
        run_dir, err, th = self.prepare_here(), io.StringIO(), mock.Mock(TIMEOUT_MAX=threading.TIMEOUT_MAX)
        th.Thread.return_value.start.side_effect = RuntimeError("can't start new thread")
        with mock.patch.object(cd, "faulthandler") as fh, mock.patch.object(cd, "threading", th), \
                contextlib.redirect_stderr(err):
            s = self.supervise_here(run_dir, through_main=True)
        line = "copilot-delegate watchdog armed once, never re-armed: RuntimeError: can't start new thread\n"
        self.assertEqual((s["state"], err.getvalue()), ("done", line))
        self.assertEqual(fh.mock_calls, [mock.call.dump_traceback_later(mock.ANY, exit=True)])  # not cancelled

    def test_a_rearming_that_fails_ends_its_thread_and_keeps_the_last_arming(self):
        run_dir, err, th = self.prepare_here(), io.StringIO(), mock.Mock(TIMEOUT_MAX=threading.TIMEOUT_MAX)
        with mock.patch.object(cd, "faulthandler") as fh, mock.patch.object(cd, "threading", th), \
                mock.patch.object(cd.time, "sleep") as sleeps, contextlib.redirect_stderr(err):
            fh.dump_traceback_later.side_effect = [None, None, RuntimeError("timer gone")]
            cd.start_watchdog(run_dir)
            th.Thread.call_args.kwargs["target"](*th.Thread.call_args.kwargs["args"])  # returns: the thread ends
        self.assertEqual(err.getvalue(), "copilot-delegate watchdog no longer re-armed (its last arming stays): "
                                         "RuntimeError: timer gone\n")
        self.assertEqual((fh.mock_calls, sleeps.call_args_list),
                         ([mock.call.dump_traceback_later(mock.ANY, exit=True)] * 3, [mock.call(600)] * 2))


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

    def test_what_has_the_dir_only_in_its_environment_and_its_descendants_are_stopped(self):
        ignorer, pid = self.leftover("signal.signal(signal.SIGTERM, signal.SIG_IGN)\nready(os.getpid())\n"
                                     "time.sleep(300)")
        self.assertEqual(pid, ignorer.pid)
        gc_file = os.path.join(self.tmp, "gc.pid")
        fake = subprocess.Popen([sys.executable, FAKE], env=dict(os.environ, FAKE_MODE="grandchild,bare_env,sleep",
                                                                  FAKE_SLEEP="300", FAKE_GRANDCHILD=gc_file))
        self.addCleanup(lambda: (fake.kill(), fake.wait()))
        grandchild = self.wait_pid_file(gc_file)
        start = cd.proc_start(grandchild)
        self.addCleanup(lambda: cd.alive(grandchild, start) and os.kill(grandchild, signal.SIGKILL))
        # The ignorer has the dir in its environment only; the grandchild runs without it, so it is found only as the
        # fake's child. Not relying on a platform binary hiding its environment: that depends on SIP, and the hosted
        # macOS runner shows it.
        with_env = self.ps("-A", "-E", "-ww")
        self.assertIn(self.tmp, with_env[ignorer.pid])
        self.assertNotIn(self.tmp, self.ps("-ww", "-p", str(ignorer.pid))[ignorer.pid])
        self.assertNotIn(self.tmp, with_env[grandchild])
        began = time.time()
        stop_leftovers(self.tmp, grace=1)
        # The ignorer is killed once the grace has passed, not before.
        self.assertTrue(1 <= time.time() - began < 5, time.time() - began)
        self.assertEqual((ignorer.wait(timeout=5), fake.wait(timeout=5)), (-signal.SIGKILL, -signal.SIGTERM))
        self.assertFalse(pid_alive(grandchild))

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

    def test_a_supervisor_stopping_its_copilot_finishes_before_anything_is_killed(self):
        # The supervisor gives its Copilot, which ignores TERM, 10 s before killing it; the helper waits longer before
        # it kills, so the run still ends with the supervisor's own summary.
        gc_file = os.path.join(self.tmp, "gc.pid")
        os.environ.update(FAKE_MODE="ignore_term,grandchild,sleep,replay", FAKE_SLEEP="120", FAKE_GRANDCHILD=gc_file)
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        grandchild = self.wait_pid_file(gc_file)  # written once the fake ignores TERM
        sup = self.wait_for_copilot(out["run_dir"])
        stop_leftovers(self.tmp)
        s = cd.read_json(os.path.join(out["run_dir"], "summary.json"), {})
        self.assertEqual(s.get("state"), "aborted")
        for pid, start in ((sup["pid"], sup["start"]), (sup["copilot_pid"], sup["copilot_start"])):
            self.assertFalse(cd.alive(pid, start))
        self.assertFalse(pid_alive(grandchild))


if __name__ == "__main__":
    unittest.main()

"""Isolate, snapshots, gc, the watchdog and leftover processes end to end: gc of runs, resumed chains and isolated
chains (AC-E8), and of the shared models home and call dirs."""
from sdk_helpers import cd  # noqa: F401 (first: offline guard)

import contextlib
import errno
import faulthandler
import io
import json
import lzma
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
from unittest import mock

from helpers import stop_leftovers
from sdk_helpers import JUDGE_APPROVES
from test_lifecycle import PRUNED, Killed, read_tree, write_tree
from test_sdk_resume import SdkConversationEnv


def git_out(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout


class SdkIsolate(SdkConversationEnv):
    """--isolate on runs, resumes and follow-ups."""

    def test_isolate_returns_apply_cmd_and_leaves_checkout(self):
        r = self.repo()
        self.save_scenario(turn=[{"tool": {"name": "bash", "args": {"command": "touch made.txt"},
                                           "effect": "made.txt"}}, {"message": "made"}])
        code, s = self.run_sdk("--tools", "auto", "--isolate", cwd=os.path.join(r, "sub"))
        self.assertEqual((code, s["state"]), (0, "done"), s)
        work = os.path.join(s["run_dir"], "work")
        self.assertEqual(s["cwd"], os.path.join(work, "sub"))
        roots = self.meta(s)["policy_roots"]  # the whole clone: a read run drops PATH entries in it
        self.assertIn(work, roots)
        self.assertNotIn(r, roots)
        self.assertEqual(self.create_params()[0]["workingDirectory"], s["cwd"])
        self.assertFalse(os.path.exists(os.path.join(r, "sub", "made.txt")))
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "sub/made.txt"}])
        self.assertIsNone(s["undo_cmd"])
        self.assertTrue(s["apply_cmd"].startswith(f"git -C {r} apply"))
        subprocess.run(s["apply_cmd"], shell=True, check=True, cwd=self.tmp)
        self.assertTrue(os.path.exists(os.path.join(r, "sub", "made.txt")))

    def test_apply_and_undo_commands_quote_paths(self):
        r = self.repo("my repo")
        self.save_scenario(turn=[{"append": {"path": "made.txt", "text": "new file\n"}}, {"message": "made"}])
        _, s = self.run_sdk("--tools", "auto", "--isolate", cwd=r)
        subprocess.run(s["apply_cmd"], shell=True, check=True, capture_output=True)
        self.assertEqual(cd.read_text(os.path.join(r, "made.txt")), "new file\n")
        self.save_scenario(turn=[{"append": {"path": "a.txt", "text": "edit\n"}}, {"message": "edited"}])
        _, s = self.run_sdk("--tools", "auto", cwd=r)
        self.assertEqual(s["state"], "done", s)
        subprocess.run(s["undo_cmd"], shell=True, check=True, capture_output=True)
        self.assertEqual(cd.read_text(os.path.join(r, "a.txt")), "one\n")

    def test_concurrent_in_place_writers_are_warned_and_ended_runs_are_not_read(self):
        r = self.repo()
        _, ended = self.run_sdk("--tools", "auto", cwd=r)
        self.save_scenario(turn=[{"wait": 60}])
        _, first = self.cli("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(), "--cwd", r)
        self.save_scenario(turn=[{"message": "the answer"}])
        writers, read_json, read = cd.concurrent_writers, cd.read_json, []

        def recording(top, own_run):
            def reading(path, *args, **kw):
                read.append(os.path.relpath(path, cd.runs_dir()))
                return read_json(path, *args, **kw)
            with mock.patch.object(cd, "read_json", reading):
                return writers(top, own_run)

        with mock.patch.object(cd, "concurrent_writers", recording):
            _, second = self.run_sdk("--tools", "auto", cwd=r)
        self.assertEqual(second["concurrent_writers"], [first["run_id"]])
        self.assertIn(os.path.join(first["run_id"], "run.json"), read)
        self.assertEqual([p for p in read if p.startswith(ended["run_id"])], [])
        self.cli("stop", first["run_id"])

    def test_parallel_isolated_runs_on_one_repository_complete_independently(self):
        # AC-E6: each in its own clone, neither a concurrent writer of the other.
        r = self.repo()
        self.save_scenario(turn=[{"wait": 2}, {"append": {"path": "same.txt", "text": "x\n"}}, {"message": "ok"}])
        started = [self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", r, "--tools", "auto",
                            "--isolate")[1] for _ in range(2)]
        done = [self.quiet(self.cli("wait", o["run_id"], "180")[1]) for o in started]
        self.assertEqual([(s["state"], s["files_changed"], s["concurrent_writers"]) for s in done],
                         [("done", [{"status": "A", "path": "same.txt"}], [])] * 2, done)
        self.assertEqual(len({s["cwd"] for s in done}), 2)
        self.assertFalse(os.path.exists(os.path.join(r, "same.txt")))

    def test_an_isolated_run_may_start_in_an_empty_subdirectory(self):
        r = self.repo()
        os.makedirs(os.path.join(r, "src", "new"))
        self.save_scenario(turn=[{"append": {"path": "first.py", "text": "x = 1\n"}}, {"message": "made"}])
        code, s = self.run_sdk("--tools", "auto", "--isolate", cwd=os.path.join(r, "src", "new"))
        self.assertEqual((code, s["state"], s["cwd"]), (0, "done", os.path.join(s["run_dir"], "work", "src", "new")), s)
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "src/new/first.py"}])

    def test_an_isolated_read_run_is_sandboxed_in_the_clone(self):
        r = self.repo()
        code, s = self.run_sdk("--tools", "read", "--isolate", cwd=os.path.join(r, "sub"))
        self.assertEqual((code, s["state"]), (0, "done"), s)
        work = os.path.join(s["run_dir"], "work")
        fs = self.create_params()[0]["permissions"]["sandbox"]["userPolicy"]["filesystem"]
        self.assertEqual(fs["readonlyPaths"][0], os.path.join(work, "sub"))
        # The clone's toplevel (and its git dir inside it) is a grant: git works from the subdirectory.
        self.assertEqual(s["sandbox_git_grants"], [work])
        self.assertIn(work, fs["readonlyPaths"])
        self.assertFalse([p for p in fs["readonlyPaths"] + fs["readwritePaths"] if p == r or p.startswith(r + "/")])
        self.assertEqual(self.meta(s)["copilot_cwd"], os.path.join(work, "sub"))

    def test_an_isolated_run_is_resumed_in_its_clone(self):
        r = self.repo()
        self.save_scenario(turn=[{"append": {"path": "one.txt", "text": "new file\n"}}, {"message": "one"}])
        code, a = self.run_sdk("--tools", "auto", "--isolate", cwd=os.path.join(r, "sub"))
        self.assertEqual((code, a["state"]), (0, "done"), a)
        self.save_scenario(turn=[{"append": {"path": "two.txt", "text": "new file\n"}}, {"message": "two"}])
        code, b = self.resume(a)
        self.assertEqual((code, b["state"], b["cwd"], b["pre_tree"]), (0, "done", a["cwd"], a["post_tree"]), b)
        self.assertEqual(b["files_changed"], [{"status": "A", "path": "sub/two.txt"}])
        self.assertFalse(os.path.exists(os.path.join(b["run_dir"], "work")))
        self.assertEqual(self.params_of(b, "session.resume")[0]["workingDirectory"], a["cwd"])
        self.assertFalse(os.path.exists(os.path.join(r, "sub", "one.txt")))
        for s in (a, b):
            subprocess.run(s["apply_cmd"], shell=True, check=True)
        self.assertTrue(all(os.path.exists(os.path.join(r, "sub", n)) for n in ("one.txt", "two.txt")))

    def test_followups_of_isolated_runs_look_at_the_clone(self):
        r = self.repo()
        # Changes in the clone and no answer: no follow-up.
        self.save_scenario(turns=[[{"append": {"path": "one.txt", "text": "x\n"}}], [{"message": "late"}]])
        code, s = self.run_sdk("--tools", "auto", "--isolate", cwd=r)
        self.assertEqual((s["state"], s["followup"], s["files_changed"]),
                         ("done", None, [{"status": "A", "path": "one.txt"}]), s)
        self.assertEqual(len(self.prompts_of(s)), 1)
        # No change and no answer: the follow-up, on the same session in the clone.
        self.save_scenario(turns=[[], [{"message": "final"}]])
        code, s = self.run_sdk("--tools", "auto", "--isolate", cwd=r)
        self.assertEqual((code, s["state"], s["followup"]),
                         (0, "done", {"attempted": True, "reason": "no_answer", "answered": True}), s)
        self.assertEqual(self.prompts_of(s), ["Do the task.", cd.FOLLOWUP_PROMPT])


class SdkSnapshots(SdkConversationEnv):
    """test_snapshot.py's cases end to end through SDK runs, whose snapshots the engine's supervisor takes."""

    def test_an_in_place_run_reports_and_undoes_only_its_own_edit(self):
        r = self.repo()
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("caller edit\n")
        with open(os.path.join(self.tmp, "gitconfig"), "w") as f:
            f.write("[diff]\n\tnoprefix = true\n")
        # The caller's git variables and diff settings never reach the snapshot or the patch.
        os.environ.update(GIT_DIR=os.path.join(self.tmp, "elsewhere"), GIT_INDEX_FILE=os.path.join(self.tmp, "idx"),
                          GIT_CONFIG_GLOBAL=os.path.join(self.tmp, "gitconfig"))
        self.save_scenario(turn=[{"append": {"path": "a.txt", "text": "copilot edit\n"}},
                                 {"append": {"path": "new.txt", "text": "n\n"}}, {"message": "edited"}])
        code, s = self.run_sdk("--tools", "auto", cwd=r)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(sorted(s["files_changed"], key=lambda c: c["path"]),
                         [{"status": "M", "path": "a.txt"}, {"status": "A", "path": "new.txt"}])
        patch = cd.read_text(s["diff_file"])
        self.assertIn("+copilot edit", patch)
        self.assertNotIn("+caller edit", patch)
        self.assertIn("a/a.txt", patch)
        for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_CONFIG_GLOBAL"):
            del os.environ[name]
        subprocess.run(s["undo_cmd"], shell=True, check=True, cwd=self.tmp)
        self.assertEqual(cd.read_text(os.path.join(r, "a.txt")), "one\ncaller edit\n")
        self.assertFalse(os.path.exists(os.path.join(r, "new.txt")))

    def test_non_git_and_submodule_warnings(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        code, s = self.run_sdk("--tools", "auto", cwd=plain)
        self.assertEqual((s["files_changed"], s["diff_file"]), (None, None))
        self.assertIn("cwd is not a git repository: files_changed cannot be determined", s["warnings"])
        r = self.repo()
        with open(os.path.join(r, ".gitmodules"), "w") as f:
            f.write("")
        code, s = self.run_sdk("--tools", "auto", cwd=r)
        self.assertTrue(any(w.startswith("changes inside submodules are not tracked") for w in s["warnings"]), s)

    def test_the_clone_reproduces_the_callers_state_and_leaves_it_alone(self):
        r = self.repo()
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("dirty\n")
        with open(os.path.join(r, "staged.txt"), "w") as f:
            f.write("staged\n")
        subprocess.run(["git", "-C", r, "add", "staged.txt"], check=True)
        with open(os.path.join(r, "untracked.txt"), "w") as f:
            f.write("u\n")
        status = git_out(r, "status", "--porcelain")
        head = git_out(r, "rev-parse", "HEAD")
        code, s = self.run_sdk("--tools", "auto", "--isolate", cwd=r)
        self.assertEqual((code, s["state"], s["files_changed"]), (0, "done", []), s)
        work = os.path.join(s["run_dir"], "work")
        for name, text in (("a.txt", "one\ndirty\n"), ("staged.txt", "staged\n"), ("untracked.txt", "u\n")):
            self.assertEqual(cd.read_text(os.path.join(work, name)), text)
        self.assertEqual(git_out(work, "remote"), "")
        self.assertEqual((git_out(r, "status", "--porcelain"), git_out(r, "rev-parse", "HEAD")), (status, head))


class SdkGc(SdkConversationEnv):
    """gc of runs and conversations, and of the shared models home and call dirs."""
    PRUNED_AWAY = {"tmp", "work", "work.tmp", "caller-dirty.patch", "events.jsonl",
                   "events.jsonl.xz.tmp", cd.RUNTIME_ENV, "control", "progress.json", "waiting.json"}
    MODELS_FILES = ("files/shot.png", "checkpoints/1.md", "research/r.md", "plan.md")

    def aged(self, days, *runs):
        for s in runs:
            cd.write_json_atomic(os.path.join(s["run_dir"], "run.json"),
                                 dict(self.meta(s), created=time.time() - days * 86400))

    def assert_refused(self, s):
        runs = sorted(os.listdir(cd.runs_dir()))
        day = time.strftime("%Y-%m-%d", time.localtime(self.meta(s)["pruned"]))
        code, out = self.cli("send", s["run_id"], "Go on.")
        self.assertEqual((code, out), (3, {"error": PRUNED.format(s["run_id"], day), "kind": "usage"}))
        self.assertEqual(sorted(os.listdir(cd.runs_dir())), runs)

    def assert_trimmed(self, s, stream):
        rdir = s["run_dir"]
        self.assertIn("pruned", self.meta(s))
        self.assertEqual(set(os.listdir(rdir)) & self.PRUNED_AWAY, set())
        conv = f"home/session-state/{s['session_uuid']}/"
        self.assertEqual([k for k in read_tree(rdir) if k.startswith("home/") and not k.startswith(
            tuple(conv + p for p in ("files/", "checkpoints/", "research/", "plan.md")))], [])
        with open(os.path.join(rdir, "events.jsonl.xz"), "rb") as f:
            self.assertEqual(f.read(), stream)

    def stream(self, s):
        with open(os.path.join(s["run_dir"], "events.jsonl.xz"), "rb") as f:
            return f.read()

    def test_a_due_sdk_run_is_pruned_to_its_record_and_the_models_files(self):
        r = self.repo()
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("the caller's own edit\n")
        self.save_scenario(turn=[{"append": {"path": "one.txt", "text": "new file\n"}}, {"message": "one"}])
        code, a = self.run_sdk("--tools", "auto", "--isolate", cwd=r)
        self.assertEqual((code, a["state"]), (0, "done"), a)
        rdir, conv = a["run_dir"], f"home/session-state/{a['session_uuid']}/"
        # What later phases' runs also leave (control inbox, progress and waiting files), and the runtime's logs.
        write_tree(rdir, dict({conv + p: p.encode() for p in self.MODELS_FILES}, **{
            "home/logs/process-1.log": b"log", "control/done/x.json": b"{}", "progress.json": b"{}",
            "waiting.json": b"{}", cd.RUNTIME_ENV: b"{}", "events.jsonl.xz.tmp": b"left by a stopped gc"}))
        before, stream = read_tree(rdir), self.stream(a)
        self.assertLessEqual({"work/one.txt", "caller-dirty.patch", conv + "events.jsonl",
                              "diff.patch", "answer.md", "summary.json", "events.jsonl.xz"}, set(before))
        self.aged(8, a)
        code, out = self.cli("gc")
        self.assertEqual((code, out["pruned"], out["removed"], out["warnings"]), (0, [a["run_id"]], [], []), out)
        self.assertGreater(out["freed_bytes"], 0)
        self.assert_trimmed(a, stream)
        after = read_tree(rdir)
        for k in ("summary.json", "answer.md", "diff.patch", "messages.md", *(conv + p for p in self.MODELS_FILES)):
            self.assertEqual(after[k], before[k], k)
        summary = json.loads(before["summary.json"])
        code, st = self.cli("status", a["run_id"])  # the end report of a pruned run
        self.assertEqual((code, {k: st[k] for k in summary}), (0, summary))
        self.assert_refused(a)
        subprocess.run(summary["apply_cmd"], shell=True, check=True, capture_output=True)
        self.assertEqual(cd.read_text(os.path.join(r, "one.txt")), "new file\n")
        whole = read_tree(rdir)
        self.assertEqual((self.cli("gc")[1]["pruned"], read_tree(rdir)), ([], whole))

    def test_a_gc_stopped_after_dropping_some_parts_is_completed_by_the_next(self):
        code, a = self.run_sdk("--tools", "auto")
        write_tree(a["run_dir"], {"progress.json": b"{}", "tmp/x": b"x"})
        self.aged(8, a)
        stream, rename, renamed = self.stream(a), os.rename, []

        def stopped(src, dst):
            if os.path.dirname(dst) == os.path.join(self.state, "trash"):
                if renamed:
                    raise Killed()
                renamed.append(src)
            return rename(src, dst)

        with mock.patch.object(cd.os, "rename", stopped):
            code, _ = self.cli("gc")
        self.assertEqual((code, len(renamed)), (1, 1))
        self.assertTrue(set(os.listdir(a["run_dir"])) & self.PRUNED_AWAY)  # precondition: parts left to drop
        self.assert_refused(a)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [], []))
        self.assert_trimmed(a, stream)
        self.assertEqual(os.listdir(os.path.join(self.state, "trash")), [])

    def test_runs_and_chains_are_pruned_and_purged_by_one_rule(self):
        # AC-E8: a run, a resumed chain and an isolated chain with untracked changes.
        r = self.repo()
        _, one = self.run_sdk("--tools", "auto", cwd=r)
        _, first = self.run_sdk("--tools", "auto", cwd=r)
        _, nxt = self.resume(first)
        _, iso = self.run_sdk("--tools", "auto", "--isolate", cwd=r)
        with self.unreadable(os.path.join(iso["run_dir"], "work", "unreadable")):
            _, iso_next = self.resume(iso)
        _, young = self.run_sdk("--tools", "auto")
        self.assertEqual([s["state"] for s in (one, first, nxt, iso, iso_next, young)], ["done"] * 6)
        self.assertEqual((iso_next["files_changed"], iso_next["diff_file"]), (None, None))
        old = (one, first, nxt, iso, iso_next)
        self.aged(8, *old)
        code, out = self.cli("gc")
        iso_ids = sorted([iso["run_id"], self.turn_id(iso_next)])
        self.assertEqual((code, sorted(out["pruned"]), out["removed"], out["warnings"]),
                         (0, sorted([one["run_id"], first["run_id"], self.turn_id(nxt)]), [],
                          [f"kept whole: isolated changes not fully tracked: {', '.join(iso_ids)}"]), out)
        for s in (one, first, nxt):
            self.assert_refused(s)
            self.assertEqual(self.cli("status", s["run_id"])[1]["state"], "done")
        self.assertTrue(os.path.exists(os.path.join(iso["run_dir"], "work")))
        self.assertNotIn("pruned", self.meta(young))
        # At the purge age everything old goes whole, the kept-whole chain too; the young run stays.
        self.aged(181, *old)
        code, out = self.cli("gc")
        self.assertEqual((code, sorted(out["removed"])), (0, sorted(self.turn_id(s) for s in old)), out)
        self.assertEqual(sorted(os.listdir(cd.runs_dir())), [young["run_id"]])

    def test_the_shared_models_home_and_call_dirs_lose_what_is_past_the_prune_age(self):
        home, calls = os.path.join(self.state, "models-home"), os.path.join(self.state, "sdk-calls")
        files = {"config.json": b"{}", "settings.json": b"{}", "logs/process-old.log": b"o" * 100,
                 "logs/process-new.log": b"n", "logs/.copilot-log.lock": b"",
                 "session-state/old-conv/workspace.yaml": b"o" * 50, "session-state/new-conv/workspace.yaml": b"n",
                 "session-state/.session-operation-locks/x": b""}
        write_tree(home, files)
        write_tree(calls, {"call-old/tmp/x": b"o" * 25, "call-new/runtime.pid": b"1"})

        def age(path, seconds):
            t = time.time() - seconds
            for d, dirs, names in os.walk(path):
                for n in dirs + names:
                    os.utime(os.path.join(d, n), (t, t))
            os.utime(path, (t, t))

        for p in ("logs/process-old.log", "logs/.copilot-log.lock", "session-state/old-conv",
                  "session-state/.session-operation-locks"):
            age(os.path.join(home, p), 8 * 86400)
        age(os.path.join(calls, "call-old"), 8 * 86400)
        code, out = self.cli("gc")
        self.assertEqual((code, out["warnings"], out["freed_bytes"]), (0, [], 100 + 50 + 25), out)
        kept = {k: v for k, v in files.items() if "old" not in k or "lock" in k}
        self.assertEqual(read_tree(home), kept)
        self.assertEqual(os.listdir(calls), ["call-new"])
        # --older-than 0 spares what a live call may still use (under SHARED_MIN_AGE), and takes what is older.
        code, out = self.cli("gc", "--older-than", "0")
        self.assertEqual(read_tree(home), kept)
        age(os.path.join(home, "logs", "process-new.log"), cd.SHARED_MIN_AGE + 60)
        code, out = self.cli("gc", "--older-than", "0")
        self.assertNotIn("logs/process-new.log", read_tree(home))
        self.assertEqual(os.listdir(calls), ["call-new"])

    # --- ported from the CLI-engine suite: gc's locks, its interplay with resume, and the purge age

    NOTHING = {"removed": [], "pruned": [], "warnings": [], "freed_bytes": 0}
    BUSY = dict(NOTHING, warnings=["another gc is running"])

    def start(self, *argv):
        """A run whose turn waits, returned at once; `argv` default: a new run in the tmp dir."""
        self.save_scenario(turn=[{"wait": 60}])
        code, out = self.cli(*(argv or ("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(),
                                        "--cwd", self.tmp)))
        self.assertEqual(code, 0, out)
        return out

    def run_count(self):
        return len(os.listdir(cd.runs_dir()))

    def test_a_codec_error_in_gc_is_a_warning_and_the_pass_completes(self):
        _, a = self.run_sdk("--tools", "auto")
        self.aged(8, a)
        rdir = a["run_dir"]
        raw = self.uncompressed(a)
        with mock.patch.object(cd.shutil, "copyfileobj", side_effect=lzma.LZMAError("bad")):
            code, out = self.cli("gc")
        self.assertEqual((code, out["pruned"], out["warnings"]),
                         (0, [a["run_id"]], [f"could not compress {rdir}/events.jsonl (bad); the next gc tries again"]))
        self.assertEqual(cd.read_text(os.path.join(rdir, "events.jsonl")), raw.decode())
        self.assertEqual(os.listdir(os.path.join(self.state, "trash")), [])

    def test_a_gc_stopped_while_compressing_is_completed_by_the_next(self):
        _, a = self.run_sdk("--tools", "auto")
        self.aged(8, a)
        raw = self.uncompressed(a)

        def stopped(src, dst, *args):
            dst.write(src.read(100))
            raise Killed()

        with mock.patch.object(cd.shutil, "copyfileobj", stopped):
            code, _ = self.cli("gc")
        self.assertEqual(code, 1)
        self.assertEqual(sorted(n for n in os.listdir(a["run_dir"]) if n.startswith("events")),
                         ["events.jsonl", "events.jsonl.xz.tmp"])
        self.assert_refused(a)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [], []))
        self.assert_trimmed(a, lzma.compress(raw, preset=6))

    def test_a_stream_that_cannot_be_compressed_is_left_whole_and_the_trash_still_emptied(self):
        _, a = self.run_sdk("--tools", "auto")
        self.aged(8, a)
        rdir, raw = a["run_dir"], self.uncompressed(a)

        def no_space(src, dst, *args):
            dst.write(src.read(100))
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(cd.shutil, "copyfileobj", no_space):
            code, out = self.cli("gc")
        warning = f"could not compress {rdir}/events.jsonl ([Errno {errno.ENOSPC}] No space left on device); the " \
                  "next gc tries again"
        self.assertEqual((code, out["pruned"], out["warnings"]), (0, [a["run_id"]], [warning]))
        self.assertEqual(os.listdir(os.path.join(self.state, "trash")), [])
        self.assertEqual(sorted(n for n in os.listdir(rdir) if n.startswith("events")), ["events.jsonl"])
        code, out = self.cli("gc")
        xz = lzma.compress(raw, preset=6)
        self.assert_trimmed(a, xz)
        self.assertEqual((code, out), (0, dict(self.NOTHING, freed_bytes=len(raw) - len(xz))))

    def uncompressed(self, s):
        """Put the run's stream back as the raw events.jsonl a supervisor that could not compress it leaves."""
        xz = os.path.join(s["run_dir"], "events.jsonl.xz")
        with open(xz, "rb") as f:
            raw = lzma.decompress(f.read())
        with open(os.path.join(s["run_dir"], "events.jsonl"), "wb") as f:
            f.write(raw)
        os.unlink(xz)
        return raw

    def test_a_marked_run_is_not_settled_again(self):
        r = self.repo()
        _, a = self.run_sdk("--tools", "auto", "--isolate", cwd=r)
        self.aged(8, a)
        self.assertEqual(self.cli("gc")[1]["pruned"], [a["run_id"]])
        os.unlink(os.path.join(a["run_dir"], "summary.json"))
        before = read_tree(a["run_dir"])
        with mock.patch.object(cd, "settle", side_effect=AssertionError("settled")):
            self.assertEqual(self.cli("gc"), (0, self.NOTHING))
        self.assertEqual(read_tree(a["run_dir"]), before)

    def test_a_pruned_in_place_runs_diff_still_undoes_it(self):
        r = self.repo()
        self.save_scenario(turn=[{"append": {"path": "a.txt", "text": "edit\n"}}, {"message": "edited"}])
        _, a = self.run_sdk("--tools", "auto", cwd=r)
        self.aged(8, a)
        self.assertEqual(self.cli("gc")[1]["pruned"], [a["run_id"]])
        self.assert_refused(a)
        subprocess.run(a["undo_cmd"], shell=True, check=True, capture_output=True)
        self.assertEqual(cd.read_text(os.path.join(r, "a.txt")), "one\n")

    def test_a_pruned_mark_stays_where_it_is(self):
        _, a = self.run_sdk("--tools", "auto")
        _, b = self.run_sdk("--tools", "auto")
        cd.mark_pruned(a["run_dir"], 1)
        _, c = self.resume(b)
        self.assertEqual(c["state"], "done")

    def test_a_run_whose_supervisor_is_still_exiting_does_not_block(self):
        # The summary is its supervisor's last write, after the runtime stopped: what is left of it holds nothing.
        _, a = self.run_sdk("--tools", "auto")
        cd.write_json_atomic(os.path.join(a["run_dir"], "supervisor.json"),
                             {"pid": os.getpid(), "start": cd.proc_start(os.getpid())})
        _, b = self.resume(a)
        self.assertEqual(b["state"], "done")

    def test_a_run_whose_supervisor_still_runs_is_left_until_it_exits(self):
        _, a = self.run_sdk("--tools", "auto")
        self.aged(8, a)
        path = os.path.join(a["run_dir"], "supervisor.json")
        sup = cd.read_json(path)
        cd.write_json_atomic(path, dict(sup, pid=os.getpid(), start=cd.proc_start(os.getpid())))
        before = read_tree(a["run_dir"])
        self.assertEqual(self.cli("gc"), (0, self.NOTHING))
        self.assertEqual(read_tree(a["run_dir"]), before)
        cd.write_json_atomic(path, sup)
        code, out = self.cli("gc")
        self.assertEqual((code, out["pruned"]), (0, [a["run_id"]]))

    def test_gc_deletes_what_it_removes_after_releasing_its_lock(self):
        # Under the lock it only decides and renames, so a resume waits for that, not for the deletion.
        _, a = self.run_sdk("--tools", "auto")
        self.aged(1000, a)
        rmtree, free = cd.shutil.rmtree, []

        def check(path, *args, **kw):
            fd = cd.flock(cd.gc_lock_path(), blocking=False)
            free.append(fd is not None)
            if fd is not None:
                os.close(fd)
            return rmtree(path, *args, **kw)

        with mock.patch.object(cd.shutil, "rmtree", check):
            code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], free), (0, [a["run_id"]], [True]))
        self.assertEqual((self.run_count(), os.listdir(os.path.join(cd.state_dir(), "trash"))), (0, []))

    def test_gc_settles_only_the_runs_past_the_prune_age(self):
        _, young = self.run_sdk("--tools", "auto")
        _, old = self.run_sdk("--tools", "auto")
        for s in (young, old):
            self.uncompressed(s)  # a lost run: its supervisor died before compressing
            for name in ("summary.json", "supervisor.json"):
                os.unlink(os.path.join(s["run_dir"], name))
        self.aged(6, young)
        self.aged(8, old)
        before = read_tree(young["run_dir"])
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [old["run_id"]], []))
        self.assertEqual(read_tree(young["run_dir"]), before)  # no summary written: it is lost, but not due
        summary = cd.read_json(os.path.join(old["run_dir"], "summary.json"))
        self.assertEqual((summary["run_id"], summary["state"]), (old["run_id"], "done"))

    def test_a_run_settled_by_gc_is_checked_against_a_table_taken_after_it(self):
        _, a = self.run_sdk("--tools", "auto")
        _, b = self.run_sdk("--tools", "auto")
        self.aged(8, a, b)
        path = os.path.join(b["run_dir"], "supervisor.json")
        cd.write_json_atomic(path, dict(cd.read_json(path), pid=os.getpid(), start=cd.proc_start(os.getpid())))
        records = [cd.gc_record(a["run_dir"]), dict(cd.gc_record(b["run_dir"]), state="unknown")]
        out, real, tables = {"removed": [], "pruned": [], "warnings": []}, cd.ps_table, []

        def table():  # the first table is taken before b's supervisor started
            tables.append(real() if tables else {})
            return tables[-1]

        with mock.patch.object(cd, "ps_table", table):
            cd.gc_runs(records, time.time() - 7 * 86400, None, int(time.time()), out)
        self.assertEqual((out["pruned"], len(tables)), ([a["run_id"]], 2))

    def test_runs_already_pruned_are_not_looked_up_again(self):
        _, a = self.run_sdk("--tools", "auto")
        self.aged(8, a)
        self.assertEqual(self.cli("gc")[1]["pruned"], [a["run_id"]])
        with mock.patch.object(cd, "ps_table", side_effect=AssertionError("ps for a pruned run")):
            self.assertEqual(self.cli("gc"), (0, self.NOTHING))

    def test_marking_writes_what_it_reads_then_not_what_gc_enumerated(self):
        _, a = self.run_sdk("--tools", "auto")
        self.aged(8, a)
        meta = self.meta(a)
        enumerated = ("run_id", "created", "options", "format_version", "engine")
        record = dict(cd.gc_record(a["run_dir"]), meta={k: meta[k] for k in enumerated})
        out, now = {"removed": [], "pruned": [], "warnings": []}, int(time.time())
        compress = cd.gc_runs([record], time.time() - 7 * 86400, None, now, out)
        self.assertEqual((out, compress), ({"removed": [], "pruned": [a["run_id"]], "warnings": []}, [a["run_dir"]]))
        self.assertEqual(self.meta(a), dict(meta, pruned=now))

    def test_runs_whose_changes_are_in_the_callers_tree_are_pruned(self):
        _, plain = self.run_sdk("--tools", "auto")  # not in a git repository
        r = self.repo()
        with self.unreadable(os.path.join(r, "unreadable")):
            _, in_place = self.run_sdk("--tools", "auto", cwd=r)
        self.assertEqual([s["files_changed"] for s in (plain, in_place)], [None, None])
        self.aged(8, plain, in_place)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], sorted(out["pruned"]), out["warnings"]),
                         (0, [], sorted([plain["run_id"], in_place["run_id"]]), []))

    def test_a_second_gc_exits_at_once_while_one_runs(self):
        _, a = self.run_sdk("--tools", "auto")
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

    def test_gc_keeps_running_runs(self):
        running = self.start()
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertNotIn(running["run_id"], out["removed"] + out["pruned"])
        self.cli("stop", running["run_id"])

    def test_gc_keeps_a_run_whose_launch_completed_after_gc_read_it(self):
        # gc read the run while its launcher was preparing it (run.json without options, no supervisor), and the
        # launch completed before gc took the run lock: gc decides on what it re-reads under that lock.
        self.save_scenario(turn=[{"wait": 60}])
        reached, release = self.gate("git", '[ -n "$HOLD_LAUNCHER" ]')
        with mock.patch.dict(os.environ, HOLD_LAUNCHER="1"):
            launcher = self.spawn("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(),
                                  "--cwd", self.tmp)
        reached()
        [rid] = os.listdir(cd.runs_dir())
        rdir, flock, launched = os.path.join(cd.runs_dir(), rid), cd.flock, []

        def launched_meanwhile(path, *args, **kw):
            if path == os.path.join(rdir, "lock") and not launched:
                before = (sorted(cd.read_json(os.path.join(rdir, "run.json"))),
                          os.path.exists(os.path.join(rdir, "supervisor.json")))
                release()
                launched.append((before, self.result(launcher, timeout=60)[0]))
            return flock(path, *args, **kw)

        with mock.patch.object(cd, "flock", launched_meanwhile):
            code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual(launched, [((["created", "engine", "format_version", "run_id"], False), 0)])
        self.assertEqual((code, out["removed"], out["pruned"]), (0, [], []))
        self.assertEqual(self.cli("status", rid)[1]["state"], "running")
        self.assertEqual(self.cli("stop", rid)[1]["state"], "aborted")

    def test_gc_never_writes_what_it_read_before_a_run_was_recorded(self):
        _, a = self.run_sdk("--tools", "auto")
        self.aged(8, a)
        meta, read_json = self.meta(a), cd.read_json
        early = {os.path.join(a["run_dir"], "summary.json"): None,  # its launcher had just written run.json
                 os.path.join(a["run_dir"], "run.json"): {"run_id": a["run_id"], "created": meta["created"],
                                                          "format_version": cd.FORMAT_VERSION, "engine": "sdk"}}

        def enumerated_early(path, *args, **kw):
            return early.pop(path) if path in early else read_json(path, *args, **kw)

        with mock.patch.object(cd, "read_json", enumerated_early):
            code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], early), (0, [], [a["run_id"]], {}))
        self.assertEqual(self.meta(a), dict(meta, pruned=self.meta(a)["pruned"]))

    def test_gc_keeps_a_conversation_while_a_turn_of_it_is_running_or_recent(self):
        _, a = self.run_sdk("--tools", "auto")
        _, b = self.resume(a)
        _, other = self.run_sdk("--tools", "auto")
        self.aged(1000, a, other)
        _, out = self.cli("gc")
        self.assertEqual(out["removed"], [other["run_id"]])  # b is recent, so a stays
        self.aged(1000, b)
        c = self.start("send", a["run_id"], "Go on.")
        _, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")  # every run is old now, but c is running
        self.assertEqual(out["removed"], [])
        self.cli("stop", c["run_id"])
        _, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual(out["removed"][0], a["run_id"])  # the one holding the home first
        self.assertEqual(sorted(out["removed"]), sorted(self.turn_id(r) for r in (a, b, c)))
        self.assertEqual((self.run_count(), os.listdir(os.path.join(cd.state_dir(), "trash"))), (0, []))

    def test_gc_waits_for_a_send_to_check_and_record_its_turn(self):
        _, a = self.run_sdk("--tools", "auto")
        self.aged(1000, a)
        self.save_scenario(turn=[{"wait": 60}])
        source, gc, waited = cd.continue_source, [], []

        def gc_meanwhile(rdir):
            gc.append(self.spawn("gc", "--older-than", "0", "--purge-after", "0"))
            waited.append(self.waiting_on_lock(gc[0], cd.gc_lock_path()))
            return source(rdir)

        with mock.patch.object(cd, "continue_source", gc_meanwhile):
            code, b = self.cli("send", a["run_id"], "Go on.")
        self.assertEqual((code, b.get("state"), waited), (0, "running", [True]), b)
        self.assertEqual(self.result(gc[0], timeout=60), (0, self.NOTHING))  # b runs in a's home
        self.assertTrue(os.path.isdir(cd.conversation_state(self.meta(a))))
        self.cli("stop", b["run_id"])

    def test_a_send_waits_for_gcs_whole_pass(self):
        # Never reads, let alone finalizes, a run gc is removing.
        _, a = self.run_sdk("--tools", "auto")
        self.aged(1000, a)
        rename, resume, waited = os.rename, [], []

        def resume_meanwhile(src, dst):
            if os.path.basename(src) == a["run_id"] and not resume:
                for name in ("summary.json", "supervisor.json"):
                    os.unlink(os.path.join(src, name))
                resume.append(self.spawn("send", a["run_id"], "Go on."))
                waited.append(self.waiting_on_lock(resume[0], cd.gc_lock_path()))
                waited.append(os.path.exists(os.path.join(src, "summary.json")))
            return rename(src, dst)

        with mock.patch.object(cd.os, "rename", resume_meanwhile):
            code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        # the send's continuation waits for the whole pass (its delivery attempt may settle the run first, as
        # `status` may)
        self.assertEqual((code, out["removed"], waited[0]), (0, [a["run_id"]], True))
        code, out = self.result(resume[0])
        self.assertEqual(code, 3)
        self.assertIn(f"unknown run: {a['run_id']}", out["error"])
        self.assertEqual((self.run_count(), len(self.starts())), (0, 1))

    def test_a_send_waits_for_gc_whatever_gc_read(self):
        # gc read a's run.json as its launcher first wrote it (no conversation yet), and a ended since.
        _, a = self.run_sdk("--tools", "auto")
        read_json, resume, waited = cd.read_json, [], []
        first = {"run_id": a["run_id"], "created": 1, "format_version": cd.FORMAT_VERSION, "engine": "sdk"}

        def first_write(path, *args, **kw):
            if path == os.path.join(a["run_dir"], "run.json") and not resume:
                resume.append(self.spawn("send", a["run_id"], "Go on."))
                waited.append(self.waiting_on_lock(resume[0], cd.gc_lock_path()))
                return dict(first)
            return read_json(path, *args, **kw)

        with mock.patch.object(cd, "read_json", first_write):
            code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual((code, out["removed"], waited), (0, [a["run_id"]], [True]))
        code, out = self.result(resume[0])
        self.assertEqual(code, 3)
        self.assertIn(f"unknown run: {a['run_id']}", out["error"])
        self.assertEqual((self.run_count(), len(self.starts())), (0, 1))

    def test_a_gc_stopped_half_way_leaves_nothing_resumable(self):
        _, a = self.run_sdk("--tools", "auto")
        _, b = self.resume(a)
        self.aged(1000, a, b)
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
        code, out = self.cli("send", self.turn_id(b), "Go on.")
        self.assertEqual(code, 3)
        self.assertIn(f"the conversation of run {a['run_id']} no longer exists", out["error"])
        self.assertEqual(os.listdir(cd.runs_dir()), [self.turn_id(b)])
        _, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual((out["removed"], self.run_count(), os.listdir(os.path.join(cd.state_dir(), "trash"))),
                         ([self.turn_id(b)], 0, []))

    def test_a_gc_stopped_after_marking_some_runs_is_completed_by_the_next(self):
        _, a = self.run_sdk("--tools", "auto")
        _, b = self.resume(a)
        self.aged(8, a, b)
        streams, mark, marked = {self.turn_id(s): self.stream(s) for s in (a, b)}, cd.mark_pruned, []

        def stopped(rdir, now):
            if marked:
                raise Killed()
            marked.append(rdir)
            return mark(rdir, now)

        with mock.patch.object(cd, "mark_pruned", stopped):
            code, out = self.cli("gc")
        self.assertEqual((code, out["kind"]), (1, "internal"))
        [other] = [s for s in (a, b) if s["run_dir"] != marked[0]]
        self.assertNotIn("pruned", self.meta(other))
        for s in (a, b):
            code, out = self.cli("send", self.turn_id(s), "Go on.")
            self.assertEqual((code, out["kind"]), (3, "usage"), out)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [self.turn_id(other)], []))
        for s in (a, b):
            self.assert_trimmed(s, streams[self.turn_id(s)])

    def test_what_gc_cannot_delete_is_reported_and_left_for_the_next(self):
        _, a = self.run_sdk("--tools", "auto")
        _, b = self.run_sdk("--tools", "auto")
        self.aged(1000, a, b)
        trash = os.path.join(cd.state_dir(), "trash")
        stuck = os.path.join(trash, "stuck")
        write_tree(stuck, {"sub/f": b"0123456789"})
        rmtree = cd.shutil.rmtree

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
        self.assertEqual((code, out, os.listdir(trash)), (0, dict(self.NOTHING, freed_bytes=10), []))

    def test_a_lost_run_is_settled_before_anything_is_dropped(self):
        r = self.repo()
        self.save_scenario(turn=[{"append": {"path": "one.txt", "text": "new file\n"}}, {"message": "one"}])
        _, a = self.run_sdk("--tools", "auto", "--isolate", cwd=r)
        self.assertEqual(a["files_changed"], [{"status": "A", "path": "one.txt"}])
        answer, stream = cd.read_text(a["answer_file"]), self.stream(a)
        for name in ("summary.json", "answer.md"):  # supervisor.json stays: it has the snapshot from before the run
            os.unlink(os.path.join(a["run_dir"], name))
        self.aged(8, a)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"], out["warnings"]), (0, [], [a["run_id"]], []))
        self.assertEqual(cd.read_text(a["answer_file"]), answer)
        summary = cd.read_json(os.path.join(a["run_dir"], "summary.json"))  # its clone was still there
        self.assertEqual((summary["run_id"], summary["files_changed"], summary["diff_file"]),
                         (a["run_id"], a["files_changed"], a["diff_file"]))
        self.assert_trimmed(a, stream)
        subprocess.run(summary["apply_cmd"], shell=True, check=True, capture_output=True)
        self.assertEqual(cd.read_text(os.path.join(r, "one.txt")), "new file\n")

    def test_runs_are_purged_after_180_days_by_default(self):
        runs = {days: self.run_sdk("--tools", "auto")[1] for days in (6, 179.9, 180.1)}
        for days, s in runs.items():
            self.aged(days, s)
        code, out = self.cli("gc")
        self.assertEqual((code, out["removed"], out["pruned"]), (0, [runs[180.1]["run_id"]], [runs[179.9]["run_id"]]))
        self.assertNotIn("pruned", self.meta(runs[6]))

    def test_purge_after_never_only_prunes(self):
        _, a = self.run_sdk("--tools", "auto")
        self.aged(1000, a)
        code, out = self.cli("gc", "--purge-after", "never")
        self.assertEqual((code, out["removed"], out["pruned"]), (0, [], [a["run_id"]]))

    def test_purge_after_0_removes_whole_what_is_due(self):
        _, a = self.run_sdk("--tools", "auto")
        _, b = self.run_sdk("--tools", "auto")
        self.aged(8, a)
        code, out = self.cli("gc", "--purge-after", "0")
        self.assertEqual((code, out["removed"], out["pruned"]), (0, [a["run_id"]], []))
        self.assertEqual(os.listdir(cd.runs_dir()), [b["run_id"]])
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual((code, out["removed"], out["pruned"]), (0, [b["run_id"]], []))

    def test_the_purge_age_can_come_from_the_environment(self):
        runs = {days: self.run_sdk("--tools", "auto")[1] for days in (9, 11, 20)}
        for days, s in runs.items():
            self.aged(days, s)
        os.environ["COPILOT_DELEGATE_PURGE_AFTER"] = "10"
        self.addCleanup(os.environ.pop, "COPILOT_DELEGATE_PURGE_AFTER", None)
        code, out = self.cli("gc", "--purge-after", "never")  # the option wins
        self.assertEqual((code, out["removed"], sorted(out["pruned"])),
                         (0, [], sorted(s["run_id"] for s in runs.values())))
        code, out = self.cli("gc")
        self.assertEqual((code, sorted(out["removed"]), out["pruned"]),
                         (0, sorted([runs[11]["run_id"], runs[20]["run_id"]]), []))

    def test_a_purge_age_below_the_prune_age_is_refused(self):
        _, a = self.run_sdk("--tools", "auto")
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
        self.assertEqual(self.cli("gc", "--purge-after", "7")[1]["removed"], [a["run_id"]])

class SdkLaunch(SdkConversationEnv):
    """The launcher, the supervisor and the run lock between them: who holds it when, and what a failure leaves."""

    def setUp(self):
        super().setUp()
        self.save_scenario(judge=JUDGE_APPROVES)

    def test_a_run_is_locked_before_anything_can_read_it(self):
        write, gc = cd.write_json_atomic, []

        def gc_meanwhile(path, obj):
            write(path, obj)
            if os.path.basename(path) == "run.json" and not gc:
                gc.append(self.result(self.spawn("gc", "--older-than", "0", "--purge-after", "0"), timeout=60))

        with mock.patch.object(cd, "write_json_atomic", gc_meanwhile):
            code, s = self.run_sdk("--tools", "auto")
        self.assertEqual((gc, code, s["state"]),
                         ([(0, {"removed": [], "pruned": [], "warnings": [], "freed_bytes": 0})], 0, "done"))

    def test_a_run_whose_first_write_fails_leaves_no_directory(self):
        write = cd.write_json_atomic

        def disk_full(path, obj):
            if os.path.basename(path) == "run.json":
                raise OSError(28, "No space left on device")
            write(path, obj)

        with mock.patch.object(cd, "write_json_atomic", disk_full):
            code, out = self.cli("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(),
                                 "--cwd", self.tmp)
        self.assertEqual((code, out["kind"], os.listdir(cd.runs_dir())), (1, "internal", []))

    def test_a_launch_that_gives_up_leaves_its_supervisor_the_run_lock_and_a_stop(self):
        # The run lock passes to the supervisor before it exists, so with the launcher gone and nothing recorded the
        # run is starting, not lost. The stop the launcher left keeps that supervisor from starting the runtime.
        reached, release = self.gate_supervisors()
        with mock.patch.object(cd, "LAUNCH_TIMEOUT", 1):
            code, out = self.cli("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(),
                                 "--cwd", self.tmp)
        reached()
        self.assertEqual((code, out["kind"]), (1, "internal"))
        [rid] = os.listdir(cd.runs_dir())
        self.assertEqual(self.cli("status", rid)[1]["state"], "starting")
        release()
        code, s = self.cli("wait", rid, "60")
        self.assertEqual((code, s["state"]), (2, "aborted"))
        self.assertEqual(self.starts(), [])

    def test_a_supervisor_records_itself_before_it_gives_up_the_run_lock(self):
        run_dir, held = self.prepare_here("--tools", "auto"), []
        write = cd.write_json_atomic

        def check(path, obj):
            write(path, obj)
            if path == os.path.join(run_dir, "supervisor.json") and not held:
                fd = cd.flock(os.path.join(run_dir, "lock"), blocking=False)
                held.append(fd is None)
                if fd is not None:
                    os.close(fd)

        open(os.path.join(run_dir, "stop-requested"), "w").close()  # ends before the SDK, which tests lack
        with mock.patch.object(cd, "write_json_atomic", check):
            s = self.supervise_here(run_dir)
        self.assertEqual((held, s["state"]), ([True], "aborted"))

    def test_a_supervisor_that_fails_before_recording_itself_ends_the_run_failed_then_gives_up_the_run_lock(self):
        run_dir, write, flock = self.prepare_here("--tools", "auto"), cd.write_json_atomic, cd.flock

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
        self.assertEqual((s["state"], s["failure_reason"], self.starts(), held, seen),
                         ("failed", "copilot_error", [], [True], ["copilot_error"]))

    def test_a_signal_during_the_handoff_comes_after_ready(self):
        run_dir, held, real_ready = self.prepare_here("--tools", "auto"), [], cd.mark_ready

        def term(rdir):  # between the check and the rename
            held.append(signal.SIGTERM in signal.pthread_sigmask(signal.SIG_BLOCK, []))
            os.kill(os.getpid(), signal.SIGTERM)
            real_ready(rdir)

        self.save_scenario(turn=[{"wait": 60}])
        with mock.patch.object(cd, "mark_ready", term):
            s = self.supervise_here(run_dir)
        self.assertEqual(held, [True])
        self.assertTrue(os.path.exists(os.path.join(run_dir, "ready")))
        self.assertEqual(s["state"], "aborted")

    def test_a_lost_run_finalized_by_another_before_its_lock_is_taken_keeps_that_summary(self):
        _, s = self.run_sdk("--tools", "auto")
        os.unlink(os.path.join(s["run_dir"], "summary.json"))
        cd.write_json_atomic(os.path.join(s["run_dir"], "supervisor.json"), {"pid": 999999, "start": "x"})
        lock, flock, other = os.path.join(s["run_dir"], "lock"), cd.flock, dict(s, state="aborted")

        def finalized_first(path, *args, **kw):
            if path == lock:
                cd.write_json_atomic(os.path.join(s["run_dir"], "summary.json"), other)
            return flock(path, *args, **kw)

        with mock.patch.object(cd, "flock", finalized_first):
            code, st = self.cli("status", s["run_id"])
        del st["report"], other["report"]
        self.assertEqual((code, st), (2, other))

    def test_a_failed_supervisor_leaves_the_stream_uncompressed(self):
        run_dir, write, writes = self.prepare_here("--tools", "auto"), cd.write_json_atomic, []
        write_tree(run_dir, {"events.jsonl": b"{}\n"})
        open(os.path.join(run_dir, "stop-requested"), "w").close()

        def second_record_fails(path, obj):
            if path == os.path.join(run_dir, "supervisor.json"):
                writes.append(path)
                if len(writes) == 2:
                    raise OSError("boom")
            write(path, obj)

        with mock.patch.object(cd, "write_json_atomic", second_record_fails):
            with self.assertRaisesRegex(OSError, "boom"):
                self.supervise_here(run_dir)
        self.assertEqual(cd.read_json(os.path.join(run_dir, "summary.json"))["state"], "failed")
        self.assertEqual(sorted(n for n in os.listdir(run_dir) if n.startswith("events")), ["events.jsonl"])

    def test_a_brief_is_required_and_never_empty(self):
        code, out = self.cli("run", "--model", "m1", "--tools", "auto", "--cwd", self.tmp)
        self.assertEqual((code, out), (3, {"error": "--prompt-file F or --prompt-file - is required", "kind": "usage"}))
        code, out = self.cli("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(""),
                             "--cwd", self.tmp)
        self.assertEqual((code, out), (3, {"error": "the brief is empty", "kind": "usage"}))
        self.assertEqual((os.listdir(cd.runs_dir()) if os.path.isdir(cd.runs_dir()) else [], self.starts()), ([], []))

    def test_a_run_is_settled_on_what_its_files_say_under_its_lock(self):
        # status read the run while its launcher prepared it; before status took the run lock, the launch completed
        # and the supervisor died after starting the runtime: a lost run, whose runtime is stopped.
        self.save_scenario(turn=[{"wait": 60}])
        reached, release = self.gate("git", '[ -n "$HOLD_LAUNCHER" ]')
        with mock.patch.dict(os.environ, HOLD_LAUNCHER="1"):
            launcher = self.spawn("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(),
                                  "--cwd", self.tmp)
        reached()
        [rid] = os.listdir(cd.runs_dir())
        lock, flock, sup = os.path.join(cd.runs_dir(), rid, "lock"), cd.flock, {}

        def lost_meanwhile(path, *args, **kw):
            if path == lock and not sup:
                release()
                self.result(launcher, timeout=60)
                sup.update(self.wait_for_copilot(os.path.join(cd.runs_dir(), rid)))
                os.kill(sup["pid"], signal.SIGKILL)
                while cd.alive(sup["pid"], sup["start"]):
                    time.sleep(0.05)
            return flock(path, *args, **kw)

        with mock.patch.object(cd, "flock", lost_meanwhile):
            st = self.cli("status", rid)[1]
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "supervisor_lost"))
        deadline = time.time() + 10
        while cd.alive(sup["copilot_pid"], sup["copilot_start"]) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(cd.alive(sup["copilot_pid"], sup["copilot_start"]))

    def test_a_supervisor_that_fails_before_recording_the_runtime_still_stops_it_and_ends_the_run_under_its_lock(self):
        # It fails right after starting the runtime, before recording it: the runtime carries the run marker from its
        # start. The supervisor has given up the lease by then, so it takes the run lock again, here held by another
        # process meanwhile. A stub sdk_engine starts the "runtime" in this process, which has no SDK.
        run_dir, real_start, started = self.prepare_here("--tools", "auto"), cd.proc_start, []
        rid, unlocked, holder, finalize, written = os.path.basename(run_dir), os.path.join(self.tmp, "unlocked"), \
            [], cd.finalize, []
        hold = ("import fcntl, os, sys, time\nfd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
                "fcntl.flock(fd, fcntl.LOCK_EX)\nprint(flush=True)\ntime.sleep(1)\nopen(sys.argv[2], 'w').close()\n"
                "fcntl.flock(fd, fcntl.LOCK_UN)")

        async def supervise(req, host):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                    env=dict(os.environ, **{cd.RUN_MARKER: rid}))
            self.addCleanup(lambda: (proc.kill(), proc.wait()))
            started.append(proc)
            host.runtime_started(proc.pid)

        def failing(pid):
            if pid != os.getpid():
                if not holder:
                    holder.append(subprocess.Popen([sys.executable, "-c", hold, os.path.join(run_dir, "lock"),
                                                    unlocked], stdout=subprocess.PIPE, text=True))
                    holder[0].stdout.readline()
                raise OSError("ps failed")
            return real_start(pid)

        def finalized(*args, **kw):
            written.append(os.path.exists(unlocked))
            return finalize(*args, **kw)

        stub = types.ModuleType("sdk_engine")
        stub.supervise = supervise
        with mock.patch.dict(sys.modules, sdk_engine=stub), mock.patch.object(cd, "proc_start", failing), \
                mock.patch.object(cd, "finalize", finalized):
            with self.assertRaisesRegex(OSError, "ps failed"):
                self.supervise_here(run_dir)
        holder[0].communicate(timeout=5)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].wait(timeout=5), -signal.SIGTERM)
        s = cd.read_json(os.path.join(run_dir, "summary.json"))
        self.assertEqual((s["state"], written), ("failed", [True]))

    def test_a_launcher_killed_after_writing_the_token_wrapper_leaves_no_wrapper(self):
        rid = "20200101-000000-aaaaaa"
        rdir = os.path.join(cd.runs_dir(), rid)
        os.makedirs(rdir)
        lock = os.path.join(rdir, "lock")
        launcher = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time; f = open(sys.argv[1], 'w'); "
                                     "fcntl.flock(f, fcntl.LOCK_EX); print(flush=True); time.sleep(60)", lock],
                                    stdout=subprocess.PIPE)
        self.addCleanup(launcher.stdout.close)
        self.addCleanup(launcher.kill)
        launcher.stdout.readline()
        cd.write_json_atomic(os.path.join(rdir, "run.json"), {"run_id": rid, "created": 1,
                                                              "format_version": cd.FORMAT_VERSION, "engine": "sdk"})
        with mock.patch.dict(os.environ, {"GH_TOKEN": "dummy-token"}):
            cd.write_shell_wrapper(os.path.join(rdir, cd.SHELL_WRAPPER))
        self.assertIsNone(cd.settle(rdir))  # its launcher holds the lock
        launcher.kill()
        launcher.wait(timeout=5)
        self.assertEqual(cd.settle(rdir)["failure_reason"], "launch_failed")
        self.assertFalse(os.path.exists(os.path.join(rdir, cd.SHELL_WRAPPER)))

    def test_launch_failed_and_gc(self):
        def made(name, run_json=None, lock=None):
            rdir = os.path.join(cd.runs_dir(), name)
            os.makedirs(rdir)
            if lock is not None:
                open(os.path.join(rdir, "lock"), "w").close()
            if run_json is not None:
                cd.write_json_atomic(os.path.join(rdir, "run.json"), dict(
                    {"run_id": name, "created": 1, "format_version": cd.FORMAT_VERSION, "engine": "sdk"}, **run_json))
            return rdir

        rid = "20200101-000000-abcdef"
        made(rid, {})
        st = self.cli("status", rid)[1]
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "launch_failed"))
        empty = made("20200101-000000-eeeeee", lock=True)  # died before writing run.json
        os.utime(empty, (1, 1))
        fresh = made("20200101-000000-ffffff")  # between its directory and its lock
        self.assertEqual(self.cli("status", os.path.basename(fresh))[1]["state"], "starting")
        opened = made("20200101-000000-cccccc", lock=True)  # its lock created, not yet taken
        self.assertEqual(self.cli("status", os.path.basename(opened))[1]["state"], "starting")
        starting = made("20200101-000000-bbbbbb", lock=True)
        self.addCleanup(os.close, cd.flock(os.path.join(starting, "lock")))  # its launcher is still at work
        _, done = self.run_sdk("--tools", "auto")
        _, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        for name in (rid, done["run_id"], os.path.basename(empty)):
            self.assertIn(name, out["removed"])
        for d in (starting, fresh, opened):
            self.assertNotIn(os.path.basename(d), out["removed"])

class SdkWatchdog(SdkConversationEnv):
    """AC-E3 (c): the supervisor's watchdog."""

    @staticmethod
    def lifetime(sup, until):
        last = None
        while True:
            seen = time.time()
            if not cd.alive(sup["pid"], sup["start"]):
                return last, time.time()
            last = seen
            if seen >= until:
                return last, None
            time.sleep(0.05)

    def test_a_supervisor_hung_past_its_deadline_is_ended_and_its_run_settled_as_lost(self):
        # A turn that never ends times out; the run lock held here then keeps the supervisor in finalize_once, once
        # it has stopped the runtime, and its watchdog ends it at the deadline plus the margin. The run, which has no
        # result, is settled as lost, and a resume continues its conversation. The margin covers the bounded shutdown
        # after the timeout.
        timeout, margin = 5, 4
        os.environ["COPILOT_DELEGATE_WATCHDOG_SECONDS"] = str(margin)
        self.save_scenario(turn=[{"no_idle": True}])
        code, t1 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--tools",
                            "auto", "--timeout", str(timeout))
        self.assertEqual(code, 0, t1)
        summary, deadline = os.path.join(t1["run_dir"], "summary.json"), self.meta(t1)["created"] + timeout
        held = cd.flock(os.path.join(t1["run_dir"], "lock"))
        try:
            self.assertLess(time.time(), deadline, "the run lock was taken after the deadline")
            sup = self.wait_for_copilot(t1["run_dir"])
            self.started("session.send")
            cutoff = deadline + margin
            last, gone = self.lifetime(sup, cutoff + 2)
            self.assertIsNotNone(last, "the supervisor was never seen alive")
            self.assertGreater(last, cutoff - 0.5)
            self.assertLess(gone or float("inf"), cutoff + 1)
            self.assertFalse(cd.alive(sup["copilot_pid"], sup["copilot_start"]))
            self.assertFalse(os.path.exists(summary))
            log = cd.read_text(os.path.join(t1["run_dir"], "supervisor.log"))
            self.assertRegex(log, r"(?m)^Timeout \(0:00:\d\d")
            self.assertRegex(log, r'File ".*copilot_delegate\.py", line \d+ in finalize_once')
        finally:
            os.close(held)
        code, st = self.cli("status", t1["run_id"])
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "supervisor_lost"))
        self.save_scenario(turn=[{"message": "the answer"}])
        code, t2 = self.resume(t1)
        self.assertEqual((code, t2["state"], t2["resumed"], t2["session_uuid"]), (0, "done", True, t1["session_uuid"]))

    def test_a_supervisor_that_ends_normally_takes_its_watchdog_with_it(self):
        # The turn outlasts the margin alone: the cutoff counts from the deadline.
        os.environ["COPILOT_DELEGATE_WATCHDOG_SECONDS"] = "3"
        self.save_scenario(turn=[{"wait": 4}, {"message": "the answer"}])
        code, s = self.run_sdk("--tools", "auto", "--timeout", "600")
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertGreater(s["duration_s"], 3)
        sup = cd.read_json(os.path.join(s["run_dir"], "supervisor.json"))
        _, gone = self.lifetime(sup, os.path.getmtime(os.path.join(s["run_dir"], "summary.json")) + 2)
        self.assertIsNotNone(gone, "the supervisor outlived its summary by 2 s")
        self.assertNotIn("Timeout", cd.read_text(os.path.join(s["run_dir"], "supervisor.log")))


class SdkWatchdogUnits(SdkConversationEnv):
    """The watchdog's cutoff, its arming and what a failure to arm or re-arm it leaves. A supervisor run in this
    process is stopped before it starts the runtime: the tests' Python has no SDK."""

    def stopped_here(self, *extra):
        run_dir = self.prepare_here("--tools", "auto", *extra)
        open(os.path.join(run_dir, "stop-requested"), "w").close()
        return run_dir

    def test_the_cutoff_is_the_runs_deadline_plus_six_hours(self):
        # Counted from the run's creation, as its deadline: the time its setup took is no extra budget.
        run_dir = self.prepare_here("--tools", "auto", "--timeout", "100")
        path = os.path.join(run_dir, "run.json")
        meta = cd.read_json(path)
        meta["created"] -= 5000
        cd.write_json_atomic(path, meta)
        self.assertEqual(cd.watchdog_cutoff(run_dir), meta["created"] + 100 + 6 * 3600)
        with mock.patch.dict(os.environ, COPILOT_DELEGATE_WATCHDOG_SECONDS="3"):
            self.assertEqual(cd.watchdog_cutoff(run_dir), meta["created"] + 100 + 3)

    def test_without_a_complete_run_json_the_cutoff_is_six_hours_from_now(self):
        run_dir = self.prepare_here("--tools", "auto")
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
        with mock.patch.dict(os.environ, COPILOT_DELEGATE_WATCHDOG_SECONDS="3"):
            assert_from_now(3, "missing, with the margin overridden")

    def test_a_timeout_beyond_what_the_timer_can_count_arms_its_longest_interval(self):
        run_dir = self.prepare_here("--tools", "auto", "--timeout", str(10 ** 13))
        with mock.patch.object(cd.faulthandler, "dump_traceback_later") as arm:
            cd.arm_watchdog(cd.watchdog_cutoff(run_dir))
        self.assertEqual(arm.call_args_list, [mock.call(threading.TIMEOUT_MAX, exit=True)])
        # The timer takes that interval: were arming to raise, a supervisor would run without its watchdog.
        try:
            faulthandler.dump_traceback_later(threading.TIMEOUT_MAX, exit=True)
        finally:
            faulthandler.cancel_dump_traceback_later()

    def test_supervise_called_in_process_never_arms_it(self):
        run_dir = self.stopped_here()
        with mock.patch.object(cd.faulthandler, "dump_traceback_later") as arm:
            s = self.supervise_here(run_dir)
        self.assertEqual((s["state"], arm.call_args_list), ("aborted", []))

    def test_a_watchdog_that_cannot_be_armed_leaves_the_supervisor_to_its_run(self):
        # main arms it outside supervise's handler: the failure is one line in supervisor.log, and nothing is left to
        # re-arm.
        run_dir, err, th = self.stopped_here(), io.StringIO(), mock.Mock(TIMEOUT_MAX=threading.TIMEOUT_MAX)
        with mock.patch.object(cd, "faulthandler") as fh, mock.patch.object(cd, "threading", th), \
                contextlib.redirect_stderr(err):
            fh.dump_traceback_later.side_effect = RuntimeError("no timer")
            s = self.supervise_here(run_dir, through_main=True)
        self.assertEqual((s["state"], err.getvalue(), th.Thread.call_args_list),
                         ("aborted", "copilot-delegate watchdog not armed: RuntimeError: no timer\n", []))
        # Nor when even that line cannot be written.
        closed = io.StringIO()
        closed.close()
        with mock.patch.object(cd, "faulthandler") as fh, mock.patch.object(cd, "threading", th), \
                contextlib.redirect_stderr(closed):
            fh.dump_traceback_later.side_effect = RuntimeError("no timer")
            cd.start_watchdog(run_dir)

    def test_a_watchdog_whose_rearming_cannot_start_stays_armed_and_leaves_the_supervisor_to_its_run(self):
        run_dir, err, th = self.stopped_here(), io.StringIO(), mock.Mock(TIMEOUT_MAX=threading.TIMEOUT_MAX)
        th.Thread.return_value.start.side_effect = RuntimeError("can't start new thread")
        with mock.patch.object(cd, "faulthandler") as fh, mock.patch.object(cd, "threading", th), \
                contextlib.redirect_stderr(err):
            s = self.supervise_here(run_dir, through_main=True)
        line = "copilot-delegate watchdog armed once, never re-armed: RuntimeError: can't start new thread\n"
        self.assertEqual((s["state"], err.getvalue()), ("aborted", line))
        self.assertEqual(fh.mock_calls, [mock.call.dump_traceback_later(mock.ANY, exit=True)])

    def test_a_rearming_that_fails_ends_its_thread_and_keeps_the_last_arming(self):
        run_dir, err, th = self.stopped_here(), io.StringIO(), mock.Mock(TIMEOUT_MAX=threading.TIMEOUT_MAX)
        with mock.patch.object(cd, "faulthandler") as fh, mock.patch.object(cd, "threading", th), \
                mock.patch.object(cd.time, "sleep") as sleeps, contextlib.redirect_stderr(err):
            fh.dump_traceback_later.side_effect = [None, None, RuntimeError("timer gone")]
            cd.start_watchdog(run_dir)
            th.Thread.call_args.kwargs["target"](*th.Thread.call_args.kwargs["args"])  # returns: the thread ends
        self.assertEqual(err.getvalue(), "copilot-delegate watchdog no longer re-armed (its last arming stays): "
                                         "RuntimeError: timer gone\n")
        self.assertEqual((fh.mock_calls, sleeps.call_args_list),
                         ([mock.call.dump_traceback_later(mock.ANY, exit=True)] * 3,
                          [mock.call(cd.WATCHDOG_REARM_SECONDS)] * 2))

    def test_the_watchdog_thread_leaves_handoff_signals_to_the_main_thread(self):
        run_dir, real_sleep, seen = self.prepare_here("--tools", "auto"), time.sleep, []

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
            self.skipTest(f"other threads alive: {others}")
        pending, real_ready = [], cd.mark_ready

        def term(rdir):  # in the handoff window, with the watchdog's thread running
            os.kill(os.getpid(), signal.SIGTERM)
            real_sleep(0.2)
            pending.append(signal.SIGTERM in signal.sigpending())
            real_ready(rdir)

        with mock.patch.object(cd, "mark_ready", term):
            s = self.supervise_here(run_dir)
        self.assertEqual(pending, [True])  # handled only once ready existed
        self.assertEqual((os.path.exists(os.path.join(run_dir, "ready")), s["state"]), (True, "aborted"))

class SdkLeftovers(SdkConversationEnv):
    def test_a_supervisor_stopping_its_runtime_finishes_before_anything_is_killed(self):
        # The runtime's child ignores TERM; the supervisor stops it within its own grace, before the helper's KILL,
        # so the run still ends with the supervisor's own summary.
        pid_file = os.path.join(self.tmp, "child.pid")
        self.save_scenario(turn=[{"child": pid_file}, {"wait": 120}])
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "auto")
        self.assertEqual(code, 0, out)
        child = self.wait_pid_file(pid_file)
        sup = self.wait_for_copilot(out["run_dir"])
        stop_leftovers(self.tmp)
        s = cd.read_json(os.path.join(out["run_dir"], "summary.json"), {})
        self.assertEqual(s.get("state"), "aborted", s)
        for pid, start in ((sup["pid"], sup["start"]), (sup["copilot_pid"], sup["copilot_start"])):
            self.assertFalse(cd.alive(pid, start))
        self.assertIsNone(cd.proc_start(child))

    def test_a_run_started_inside_another_is_stopped_with_it(self):
        self.save_scenario(turn=[{"wait": 60}])
        _, outer = self.cli("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(), "--cwd", self.tmp)
        # As a run started by the outer run's runtime: its supervisor inherits the outer run's marker.
        with mock.patch.dict(os.environ, {cd.RUN_MARKER: outer["run_id"]}):
            _, inner = self.cli("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(),
                                "--cwd", self.tmp)
        sup = self.wait_for_copilot(inner["run_dir"])
        self.assertEqual(self.cli("stop", outer["run_id"])[1]["state"], "aborted")
        code, s = self.cli("wait", inner["run_id"], "30")
        self.assertEqual((code, s["state"]), (2, "aborted"))
        self.assertFalse(cd.alive(sup["copilot_pid"], sup["copilot_start"]))


class SdkLostAndResumed(SdkConversationEnv):
    """Lost supervisors, stops, and resumes of a conversation another run still holds."""

    def started(self, *argv):
        """A run whose turn waits, once its supervisor has recorded the runtime: (start output, supervisor.json)."""
        self.save_scenario(turn=[{"wait": 120}])
        code, out = self.cli(*(argv or ("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(),
                                        "--cwd", self.tmp)))
        self.assertEqual(code, 0, out)
        return out, self.wait_for_copilot(out["run_dir"])

    def gone(self, pid, start):
        deadline = time.time() + 10
        while cd.alive(pid, start) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(cd.alive(pid, start))

    def test_wait_returns_124_while_running(self):
        out, _ = self.started()
        code, st = self.cli("wait", out["run_id"], "1")
        self.assertEqual((code, st["state"]), (124, "running"))
        self.assertEqual(self.cli("status", out["run_id"])[0], 124)
        self.cli("stop", out["run_id"])

    def test_stop_immediately_after_run(self):
        self.save_scenario(turn=[{"wait": 60}])
        _, out = self.cli("run", "--model", "m1", "--tools", "auto", "--prompt-file", self.brief(), "--cwd", self.tmp)
        code, st = self.cli("stop", out["run_id"])
        self.assertEqual((code, st["state"]), (0, "aborted"))

    def test_stopping_a_lost_run_ends_it_aborted(self):
        out, sup = self.started()
        os.kill(sup["pid"], signal.SIGKILL)
        self.gone(sup["pid"], sup["start"])
        self.assertEqual(self.cli("stop", out["run_id"]), (0, {"run_id": out["run_id"], "state": "aborted"}))
        self.gone(sup["copilot_pid"], sup["copilot_start"])

    def test_a_lost_supervisor_that_never_recorded_the_runtime_still_has_it_stopped(self):
        # It died between starting the runtime and recording its pid: the runtime is found by the run marker.
        out, sup = self.started()
        os.kill(sup["pid"], signal.SIGKILL)
        self.gone(sup["pid"], sup["start"])
        cd.write_json_atomic(os.path.join(out["run_dir"], "supervisor.json"),
                             {"pid": sup["pid"], "start": sup["start"]})
        st = self.cli("status", out["run_id"])[1]
        self.assertEqual((st["state"], st["failure_reason"]), ("failed", "supervisor_lost"))
        self.gone(sup["copilot_pid"], sup["copilot_start"])

    def test_a_send_racing_another_sends_new_turn_is_queued_to_it(self):
        # The other's setup holds the gc lock; once it is recorded, its turn is running and takes the message.
        _, a = self.run_sdk("--tools", "auto")
        self.save_scenario(turn=[{"wait": 60}])
        prepare, other, waited = cd.prepare_run, [], []

        def c_meanwhile(*args):
            other.append(self.spawn("send", a["run_id"], "And this."))
            waited.append(self.waiting_on_lock(other[0], cd.gc_lock_path()))
            return prepare(*args)

        with mock.patch.object(cd, "prepare_run", c_meanwhile):
            code, b = self.cli("send", a["run_id"], "Go on.")
        self.assertEqual((code, b["state"], b["turn"], waited), (0, "running", 2, [True]))
        code, out = self.result(other[0], timeout=60)
        self.assertEqual((code, out["run_id"], out["delivery"]), (0, a["run_id"], "queued"), out)
        self.cli("stop", a["run_id"])
        self.assertEqual(len(os.listdir(cd.runs_dir())), 2)

    def test_a_turn_whose_supervisor_died_is_stopped_before_the_next(self):
        _, a = self.run_sdk("--tools", "auto")
        b, sup = self.started("send", a["run_id"], "Go on.")
        os.kill(sup["pid"], signal.SIGKILL)
        self.gone(sup["pid"], sup["start"])
        self.save_scenario(turn=[{"message": "the answer"}])
        _, c = self.resume(a)  # no status call in between
        self.assertEqual((c["state"], c["turn"]), ("done", 3))
        self.assertEqual(cd.read_json(os.path.join(b["run_dir"], "summary.json"))["failure_reason"], "supervisor_lost")
        self.gone(sup["copilot_pid"], sup["copilot_start"])

    def test_a_send_to_a_turn_whose_launcher_died_before_its_supervisor_recorded_itself(self):
        # b's supervisor holds b's run lock until it has recorded itself, so b is starting whatever happened to its
        # launcher: a send to it is delivered to b's inbox, and gc keeps b.
        _, a = self.run_sdk("--tools", "auto")
        self.save_scenario(turn=[{"wait": 60}])
        reached, release = self.gate_supervisors()
        b = self.spawn("send", a["run_id"], "--prompt-file", self.brief("Go on."))
        reached()
        b.kill()
        b.wait()
        [rid] = set(os.listdir(cd.runs_dir())) - {a["run_id"]}
        os.environ["COPILOT_DELEGATE_CONTROL_TIMEOUT"] = "1"
        c = self.spawn("send", a["run_id"], "--prompt-file", self.brief("Go on."))
        self.assertFalse(self.still_waiting(c, 10))
        code, out = self.result(c)
        self.assertEqual((code, out["state"], out["kind"]), (1, "starting", "internal"), out)
        self.assertEqual(self.cli("status", a["run_id"])[1]["state"], "starting")
        self.assertEqual(self.cli("gc", "--older-than", "0", "--purge-after", "0")[1]["removed"], [])
        release()
        self.assertEqual(self.cli("stop", a["run_id"])[1]["state"], "aborted")
        self.save_scenario(turn=[{"message": "the answer"}])
        _, d = self.resume(a)
        self.assertEqual((d["state"], len(os.listdir(cd.runs_dir())), self.turn_id(d) not in (a["run_id"], rid)),
                         ("done", 3, True))

    def test_refused_when_its_directory_or_conversation_is_gone(self):
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        _, a = self.run_sdk("--tools", "auto", cwd=work)
        _, b = self.resume(a)
        shutil.rmtree(work)
        code, out = self.cli("send", b["run_id"], "Go on.")
        self.assertEqual(code, 3)
        self.assertIn(f"the directory run {a['run_id']} worked in is gone", out["error"])
        _, c = self.run_sdk("--tools", "auto")
        _, d = self.resume(c)
        shutil.rmtree(c["run_dir"])  # the conversation's first turn, and with it the conversation
        code, out = self.cli("send", self.turn_id(d), "Go on.")
        self.assertEqual(code, 3)
        self.assertIn(f"the conversation of run {c['run_id']} no longer exists", out["error"])
        _, e = self.run_sdk("--tools", "auto")
        _, f = self.resume(e)
        shutil.rmtree(cd.conversation_state(self.meta(e)))  # only the runtime's state
        code, out = self.cli("send", f["run_id"], "Go on.")
        self.assertEqual(code, 3)
        self.assertIn(f"run {e['run_id']} has no conversation to continue (Copilot saved none, or it was deleted)",
                      out["error"])
        self.assertEqual((len(os.listdir(cd.runs_dir())), len(self.starts())), (5, 6))

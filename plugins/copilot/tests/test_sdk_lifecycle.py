"""Isolate, snapshots, gc, the watchdog and leftover processes on the SDK engine (phase 6): the SDK counterparts of
test_lifecycle's isolate cases, Gc, Watchdog and Leftovers and of test_snapshot.py, gc of a state directory that
mixes both engines (AC-E8), and gc of the shared models home and call dirs."""
from sdk_helpers import cd  # noqa: F401 (first: offline guard)

import json
import os
import subprocess
import time
from unittest import mock

from helpers import stop_leftovers
from test_lifecycle import PRUNED, Killed, read_tree, write_tree
from test_sdk_sessions import SdkConversationEnv


def git_out(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout


class SdkIsolate(SdkConversationEnv):
    """--isolate on SDK runs, session turns, resumes and follow-ups."""

    def test_isolate_returns_apply_cmd_and_leaves_checkout(self):
        r = self.repo()
        self.save_scenario(turn=[{"tool": {"name": "bash", "args": {"command": "touch made.txt"},
                                           "effect": "made.txt"}}, {"message": "made"}])
        code, s = self.run_sdk("--tools", "all", "--isolate", cwd=os.path.join(r, "sub"))
        self.assertEqual((code, s["state"]), (0, "done"), s)
        work = os.path.join(s["run_dir"], "work")
        self.assertEqual(s["cwd"], os.path.join(work, "sub"))
        roots = self.meta(s)["policy_roots"]  # the rest of the clone is read without the judge at auto
        self.assertIn(work, roots)
        self.assertNotIn(r, roots)
        self.assertEqual(self.create_params()[0]["workingDirectory"], s["cwd"])
        self.assertFalse(os.path.exists(os.path.join(r, "sub", "made.txt")))
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "sub/made.txt"}])
        self.assertIsNone(s["undo_cmd"])
        self.assertTrue(s["apply_cmd"].startswith(f"git -C {r} apply"))
        subprocess.run(s["apply_cmd"], shell=True, check=True, cwd=self.tmp)
        self.assertTrue(os.path.exists(os.path.join(r, "sub", "made.txt")))

    def test_parallel_isolated_runs_on_one_repository_complete_independently(self):
        # AC-E6: each in its own clone, neither a concurrent writer of the other.
        r = self.repo()
        self.save_scenario(turn=[{"wait": 2}, {"append": {"path": "same.txt", "text": "x\n"}}, {"message": "ok"}])
        started = [self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", r, "--tools", "all",
                            "--isolate")[1] for _ in range(2)]
        done = [self.quiet(self.cli("wait", o["run_id"], "180")[1]) for o in started]
        self.assertEqual([(s["state"], s["files_changed"], s["concurrent_writers"]) for s in done],
                         [("done", [{"status": "A", "path": "same.txt"}], [])] * 2, done)
        self.assertEqual(len({s["cwd"] for s in done}), 2)
        self.assertFalse(os.path.exists(os.path.join(r, "same.txt")))

    def test_a_deny_path_in_the_checkout_is_denied_in_the_clone_too(self):
        r = self.repo()
        with open(os.path.join(r, "private.txt"), "w") as f:
            f.write("private\n")
        subprocess.run(["git", "-C", r, "add", "private.txt"], check=True)
        subprocess.run(["git", "-C", r, "commit", "-qm", "private"], check=True)
        given = [os.path.join(r, "private.txt"), "/elsewhere/x"]
        deny = [x for d in given for x in ("--deny-path", d)]
        for level in (("--tools", "all", "--sandbox"), ("--tools", "read")):
            code, s = self.run_sdk(*level, "--isolate", *deny, cwd=r)
            self.assertEqual((code, s["state"]), (0, "done"), s)
            clone = os.path.join(s["run_dir"], "work", "private.txt")
            self.assertTrue(os.path.exists(clone))  # precondition: the clone has the file
            fs = self.create_params()[-1]["permissions"]["sandbox"]["userPolicy"]["filesystem"]
            self.assertEqual(fs["deniedPaths"], given + [clone], level)
            self.assertEqual(self.meta(s)["options"]["deny_paths"], given)  # recorded as given
        # The CLI engine's settings.json too.
        os.environ["COPILOT_DELEGATE_ENGINE"] = "cli"
        _, c = self.run_and_wait("--tools", "all", "--isolate", "--sandbox", *deny, cwd=r)
        settings = cd.read_json(os.path.join(self.meta(c)["home"], "settings.json"))
        self.assertEqual(settings["sandbox"]["userPolicy"]["filesystem"]["deniedPaths"],
                         given + [os.path.join(c["run_dir"], "work", "private.txt")])

    def test_an_isolated_run_may_start_in_an_empty_subdirectory(self):
        r = self.repo()
        os.makedirs(os.path.join(r, "src", "new"))
        self.save_scenario(turn=[{"append": {"path": "first.py", "text": "x = 1\n"}}, {"message": "made"}])
        code, s = self.run_sdk("--tools", "all", "--isolate", cwd=os.path.join(r, "src", "new"))
        self.assertEqual((code, s["state"], s["cwd"]), (0, "done", os.path.join(s["run_dir"], "work", "src", "new")), s)
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "src/new/first.py"}])

    def test_a_cli_engine_isolated_run_is_resumed_in_its_clone_on_the_sdk_engine(self):
        r = self.repo()
        os.environ.update(COPILOT_DELEGATE_ENGINE="cli", FAKE_MODE="create,replay", FAKE_CREATE="one.txt")
        _, a = self.run_and_wait("--tools", "all", "--isolate", cwd=os.path.join(r, "sub"))
        self.assertEqual((a["state"], self.meta(a)["engine"], a["files_changed"]),
                         ("done", "cli", [{"status": "A", "path": "sub/one.txt"}]), a)
        os.environ["COPILOT_DELEGATE_ENGINE"] = "sdk"
        self.save_scenario(turn=[{"append": {"path": "two.txt", "text": "new file\n"}}, {"message": "two"}])
        code, b = self.resume(a)
        self.assertEqual((code, b["state"], b["engine"], b["cwd"], b["pre_tree"]),
                         (0, "done", "sdk", a["cwd"], a["post_tree"]), b)
        self.assertEqual(self.params_of(b, "session.resume")[0]["workingDirectory"], a["cwd"])
        self.assertEqual(b["files_changed"], [{"status": "A", "path": "sub/two.txt"}])
        for s in (a, b):
            subprocess.run(s["apply_cmd"], shell=True, check=True, cwd=self.tmp)
        self.assertTrue(all(os.path.exists(os.path.join(r, "sub", n)) for n in ("one.txt", "two.txt")))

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
        self.assertFalse(os.path.exists(os.path.join(s["run_dir"], "git-config.json")))  # read: no backup

    def test_an_isolated_sandboxed_run_restores_the_clones_config(self):
        # AC-C8 with --isolate: the opt-in sandbox at `all`, the clone's config restored before the snapshot.
        r = self.repo()
        with open(os.path.join(r, ".git", "config")) as f:
            caller_config = f.read()
        self.save_scenario(turn=[{"append": {"path": ".git/config", "text": "[core]\n\tfsmonitor = true\n"}},
                                 {"tool": {"name": "bash", "args": {"command": "touch one.txt"}, "effect": "one.txt"}},
                                 {"message": "done"}])
        code, s = self.run_sdk("--tools", "all", "--isolate", "--sandbox", "--deny-path", "/secret", cwd=r)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        work = os.path.join(s["run_dir"], "work")
        sb = self.create_params()[0]["permissions"]["sandbox"]
        self.assertEqual((sb["enabled"], sb["allowBypass"], sb["userPolicy"]["filesystem"]["deniedPaths"]),
                         (True, False, ["/secret"]))
        self.assertIn(f"Copilot changed {os.path.join(work, '.git', 'config')}; restored it before reading the result",
                      s["warnings"])
        self.assertNotIn("fsmonitor", cd.read_text(os.path.join(work, ".git", "config")))
        self.assertEqual(cd.read_text(os.path.join(r, ".git", "config")), caller_config)
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "one.txt"}])
        subprocess.run(s["apply_cmd"], shell=True, check=True)
        self.assertTrue(os.path.exists(os.path.join(r, "one.txt")))

    def test_an_isolated_session_keeps_its_clone_and_a_cumulative_patch(self):
        r = self.repo()
        work = os.path.join(self.state, "sessions", "iso", "work")
        self.save_scenario(turn=[{"append": {"path": "one.txt", "text": "new file\n"}}, {"message": "one"}])
        code, t1 = self.session_turn("iso", "--tools", "all", "--isolate", cwd=r)
        self.assertEqual((code, t1["state"], t1["cwd"]), (0, "done", work), t1)
        self.save_scenario(turn=[{"append": {"path": "two.txt", "text": "new file\n"}}, {"message": "two"}])
        code, t2 = self.session_turn("iso", "--tools", "all", "--isolate", cwd=r)
        self.assertEqual((code, t2["state"], t2["cwd"], t2["resumed"]), (0, "done", work, True), t2)
        self.assertEqual(t2["files_changed"], [{"status": "A", "path": "two.txt"}])
        self.assertEqual([self.params_of(t, m)[0]["workingDirectory"] for t, m in
                          ((t1, "session.create"), (t2, "session.resume"))], [work, work])
        # --isolate is pinned (AC-A9).
        code, out = self.session_turn("iso", "--tools", "all", cwd=r)
        self.assertEqual((code, out.get("kind")), (cd.EXIT_USAGE, "usage"), out)
        self.assertIn("pinned", out["error"])
        subprocess.run(t2["session_apply_cmd"], shell=True, check=True)
        self.assertEqual(git_out(r, "status", "--porcelain", "--untracked-files=all"), "?? one.txt\n?? two.txt\n")

    def test_an_isolated_session_recovers_from_an_interrupted_clone(self):
        r = self.repo()
        sdir = os.path.join(self.state, "sessions", "iso2")
        os.makedirs(os.path.join(sdir, "work", "junk"))
        cd.write_json_atomic(os.path.join(sdir, "session.json"), {"attempted": True})
        self.save_scenario(turn=[{"append": {"path": "n.txt", "text": "n\n"}}, {"message": "n"}])
        code, t = self.session_turn("iso2", "--tools", "all", "--isolate", cwd=r)
        self.assertEqual((code, t["state"], t["files_changed"]), (0, "done", [{"status": "A", "path": "n.txt"}]), t)

    def test_an_isolated_turn_with_untracked_changes_marks_its_session(self):
        r = self.repo()
        sess = lambda: cd.read_json(os.path.join(self.state, "sessions", "u", "session.json"))  # noqa: E731
        code, t1 = self.session_turn("u", "--tools", "all", "--isolate", cwd=r)
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        self.assertNotIn("untracked_changes", sess())
        with self.unreadable(os.path.join(self.state, "sessions", "u", "work", "unreadable")):
            code, t2 = self.session_turn("u", "--tools", "all", "--isolate", cwd=r)
        self.assertEqual((t2["state"], t2["files_changed"], t2["diff_file"]), ("done", None, None), t2)
        self.assertIs(sess()["untracked_changes"], True)

    def test_an_isolated_run_is_resumed_in_its_clone(self):
        r = self.repo()
        self.save_scenario(turn=[{"append": {"path": "one.txt", "text": "new file\n"}}, {"message": "one"}])
        code, a = self.run_sdk("--tools", "all", "--isolate", cwd=os.path.join(r, "sub"))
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
        code, s = self.run_sdk("--tools", "all", "--isolate", cwd=r)
        self.assertEqual((s["state"], s["followup"], s["files_changed"]),
                         ("done", None, [{"status": "A", "path": "one.txt"}]), s)
        self.assertEqual(len(self.prompts_of(s)), 1)
        # No change and no answer: the follow-up, on the same session in the clone.
        self.save_scenario(turns=[[], [{"message": "final"}]])
        code, s = self.run_sdk("--tools", "all", "--isolate", cwd=r)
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
        code, s = self.run_sdk("--tools", "all", cwd=r)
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
        code, s = self.run_sdk("--tools", "all", cwd=plain)
        self.assertEqual((s["files_changed"], s["diff_file"]), (None, None))
        self.assertIn("cwd is not a git repository: files_changed cannot be determined", s["warnings"])
        r = self.repo()
        with open(os.path.join(r, ".gitmodules"), "w") as f:
            f.write("")
        code, s = self.run_sdk("--tools", "all", cwd=r)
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
        code, s = self.run_sdk("--tools", "all", "--isolate", cwd=r)
        self.assertEqual((code, s["state"], s["files_changed"]), (0, "done", []), s)
        work = os.path.join(s["run_dir"], "work")
        for name, text in (("a.txt", "one\ndirty\n"), ("staged.txt", "staged\n"), ("untracked.txt", "u\n")):
            self.assertEqual(cd.read_text(os.path.join(work, name)), text)
        self.assertEqual(git_out(work, "remote"), "")
        self.assertEqual((git_out(r, "status", "--porcelain"), git_out(r, "rev-parse", "HEAD")), (status, head))


class SdkGc(SdkConversationEnv):
    """gc of SDK-engine runs and sessions, of a state dir with both engines' records, and of the shared models
    home and call dirs."""
    PRUNED_AWAY = {"tmp", "work", "work.tmp", "git-config.json", "caller-dirty.patch", "events.jsonl",
                   "events.jsonl.xz.tmp", cd.RUNTIME_ENV, "control", "progress.json", "waiting.json"}
    MODELS_FILES = ("files/shot.png", "checkpoints/1.md", "research/r.md", "plan.md")

    def aged(self, days, *runs):
        for s in runs:
            cd.write_json_atomic(os.path.join(s["run_dir"], "run.json"),
                                 dict(self.meta(s), created=time.time() - days * 86400))

    def age_session(self, name, days):
        sdir, t = os.path.join(self.state, "sessions", name), time.time() - days * 86400
        for p in [os.path.join(sdir, f) for f in os.listdir(sdir)] + [sdir]:
            os.utime(p, (t, t))

    def assert_refused(self, s):
        runs = sorted(os.listdir(cd.runs_dir()))
        day = time.strftime("%Y-%m-%d", time.localtime(self.meta(s)["pruned"]))
        code, out = self.cli("resume", s["run_id"], "--wait", "30")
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
        code, a = self.run_sdk("--tools", "all", "--isolate", "--sandbox", cwd=r)
        self.assertEqual((code, a["state"]), (0, "done"), a)
        rdir, conv = a["run_dir"], f"home/session-state/{a['session_uuid']}/"
        # What later phases' runs also leave (control inbox, progress and waiting files), and the runtime's logs.
        write_tree(rdir, dict({conv + p: p.encode() for p in self.MODELS_FILES}, **{
            "home/logs/process-1.log": b"log", "control/done/x.json": b"{}", "progress.json": b"{}",
            "waiting.json": b"{}", cd.RUNTIME_ENV: b"{}", "events.jsonl.xz.tmp": b"left by a stopped gc"}))
        before, stream = read_tree(rdir), self.stream(a)
        self.assertLessEqual({"work/one.txt", "git-config.json", "caller-dirty.patch", conv + "events.jsonl",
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
        self.assertEqual(self.cli("status", a["run_id"]), (0, dict(summary, pruned=True)))
        self.assertEqual(self.cli("result", a["run_id"]), (0, summary))
        self.assert_refused(a)
        subprocess.run(summary["apply_cmd"], shell=True, check=True, capture_output=True)
        self.assertEqual(cd.read_text(os.path.join(r, "one.txt")), "new file\n")
        whole = read_tree(rdir)
        self.assertEqual((self.cli("gc")[1]["pruned"], read_tree(rdir)), ([], whole))

    def test_a_gc_stopped_after_dropping_some_parts_is_completed_by_the_next(self):
        code, a = self.run_sdk("--tools", "all")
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

    def test_a_state_dir_with_both_engines_records_is_pruned_and_purged_by_one_rule(self):
        # AC-E8: old-engine and SDK-engine runs, a resumed chain, an isolated chain with untracked changes, sessions.
        r = self.repo()
        os.environ["COPILOT_DELEGATE_ENGINE"] = "cli"
        _, cli_run = self.run_and_wait(cwd=r)
        _, cli_turn = self.run_and_wait("--session", "c", cwd=r)
        os.environ["COPILOT_DELEGATE_ENGINE"] = "sdk"
        self.assertEqual((cli_run["state"], cli_turn["state"], "engine" in self.meta(cli_run)), ("done", "done", True))
        self.assertEqual(self.meta(cli_run)["engine"], "cli")
        _, sdk_run = self.run_sdk("--tools", "all", cwd=r)
        _, sdk_next = self.resume(sdk_run)
        _, sdk_turn = self.session_turn("s", "--tools", "all")
        _, iso = self.run_sdk("--tools", "all", "--isolate", cwd=r)
        with self.unreadable(os.path.join(iso["run_dir"], "work", "unreadable")):
            _, iso_next = self.resume(iso)
        _, young = self.run_sdk("--tools", "all")
        self.assertEqual([s["state"] for s in (sdk_run, sdk_next, sdk_turn, iso, iso_next, young)], ["done"] * 6)
        self.assertEqual((iso_next["files_changed"], iso_next["diff_file"]), (None, None))
        old = (cli_run, cli_turn, sdk_run, sdk_next, sdk_turn, iso, iso_next)
        self.aged(8, *old)
        for name in ("c", "s"):
            self.age_session(name, 8)
        code, out = self.cli("gc")
        iso_ids = sorted([iso["run_id"], iso_next["run_id"]])
        self.assertEqual((code, sorted(out["pruned"]), out["removed"], out["warnings"]),
                         (0, sorted([cli_run["run_id"], cli_turn["run_id"], sdk_run["run_id"], sdk_next["run_id"],
                                     sdk_turn["run_id"], "session:c", "session:s"]), [],
                          [f"kept whole: isolated changes not fully tracked: {', '.join(iso_ids)}"]), out)
        for s in (cli_run, sdk_run, sdk_next):
            self.assert_refused(s)
        self.assertTrue(os.path.exists(os.path.join(iso["run_dir"], "work")))
        self.assertNotIn("pruned", self.meta(young))
        self.assertEqual(sorted(n.split("-")[0] for n in os.listdir(os.path.join(self.state, "pruned-sessions"))),
                         ["c", "s"])
        for s in (cli_run, sdk_run, sdk_turn):
            self.assertEqual(self.cli("result", s["run_id"])[1]["state"], "done")
        # At the purge age everything old goes whole, the kept-whole chain too; the young run stays.
        self.aged(181, *old)
        code, out = self.cli("gc")
        self.assertEqual((code, sorted(out["removed"])), (0, sorted(s["run_id"] for s in old)), out)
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


class SdkWatchdog(SdkConversationEnv):
    """AC-E3 (c) on the SDK engine: the supervisor's watchdog."""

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

    def test_a_supervisor_hung_past_its_deadline_is_ended_and_its_turn_settled_as_lost(self):
        # A turn that never ends times out; the run lock held here then keeps the supervisor in finalize_once, once
        # it has stopped the runtime, and its watchdog ends it at the deadline plus the margin. The turn, which has no
        # result, is settled as lost, and the session's next turn continues its conversation. The margin covers the
        # bounded shutdown after the timeout.
        timeout, margin = 20, 10
        os.environ["COPILOT_DELEGATE_WATCHDOG_SECONDS"] = str(margin)
        self.save_scenario(turn=[{"no_idle": True}])
        code, t1 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--tools",
                            "all", "--session", "w", "--timeout", str(timeout))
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
        code, t2 = self.session_turn("w", "--tools", "all")
        self.assertEqual((code, t2["state"], t2["resumed"], t2["session_uuid"]), (0, "done", True, t1["session_uuid"]))

    def test_a_supervisor_that_ends_normally_takes_its_watchdog_with_it(self):
        # The turn outlasts the margin alone: the cutoff counts from the deadline.
        os.environ["COPILOT_DELEGATE_WATCHDOG_SECONDS"] = "3"
        self.save_scenario(turn=[{"wait": 4}, {"message": "the answer"}])
        code, s = self.run_sdk("--tools", "all", "--timeout", "600")
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertGreater(s["duration_s"], 3)
        sup = cd.read_json(os.path.join(s["run_dir"], "supervisor.json"))
        _, gone = self.lifetime(sup, os.path.getmtime(os.path.join(s["run_dir"], "summary.json")) + 2)
        self.assertIsNotNone(gone, "the supervisor outlived its summary by 2 s")
        self.assertNotIn("Timeout", cd.read_text(os.path.join(s["run_dir"], "supervisor.log")))


class SdkLeftovers(SdkConversationEnv):
    def test_a_supervisor_stopping_its_runtime_finishes_before_anything_is_killed(self):
        # The runtime's child ignores TERM; the supervisor stops it within its own grace, before the helper's KILL,
        # so the run still ends with the supervisor's own summary.
        pid_file = os.path.join(self.tmp, "child.pid")
        self.save_scenario(turn=[{"child": pid_file}, {"wait": 120}])
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "all")
        self.assertEqual(code, 0, out)
        child = self.wait_pid_file(pid_file)
        sup = self.wait_for_copilot(out["run_dir"])
        stop_leftovers(self.tmp)
        s = cd.read_json(os.path.join(out["run_dir"], "summary.json"), {})
        self.assertEqual(s.get("state"), "aborted", s)
        for pid, start in ((sup["pid"], sup["start"]), (sup["copilot_pid"], sup["copilot_start"])):
            self.assertFalse(cd.alive(pid, start))
        self.assertIsNone(cd.proc_start(child))

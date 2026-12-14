"""Sessions, follow-ups and resume on the SDK engine (phase 5): the SDK counterparts of test_lifecycle's Sessions,
Followups and Resumes, against tests/fake_runtime.py."""
from sdk_helpers import cd  # noqa: F401 (first: offline guard)

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from unittest import mock

from test_sdk_runs import SdkRunEnv

READ_TF = cd.READ_SHELL_LINE + "\n" + cd.TF_READONLY_LINE
MODE_CALLS = ["session.permissions.getMode", "session.permissions.clearResumeEscalation", "session.permissions.setMode",
              "session.permissions.getMode"]


class SdkConversationEnv(SdkRunEnv):
    def calls(self, run):
        """The runtime records of one run: from the start of the runtime that carries its marker to the next start."""
        out, mine = [], False
        for e in self.runtime_calls():
            if "start" in e:
                mine = e["start"]["env"].get(cd.RUN_MARKER) == run["run_id"]
            if mine:
                out.append(e)
        return out

    def methods_of(self, run):
        return [e["method"] for e in self.calls(run) if "method" in e]

    def params_of(self, run, method):
        return [e["params"] for e in self.calls(run) if e.get("method") == method]

    def prompts_of(self, run):
        return [p["prompt"] for p in self.params_of(run, "session.send")]

    def conversation_prompts(self, run):
        meta = self.meta(run)
        with open(os.path.join(cd.conversation_state(meta), "events.jsonl")) as f:
            return [json.loads(line)["prompt"] for line in f]

    def skips_instructions(self, run):
        """Whether the SDK's options update after create/resume turned custom instructions off."""
        return any(json.dumps(p).find('"skipCustomInstructions": true') >= 0
                   for p in self.params_of(run, "session.options.update"))

    def session_turn(self, name="s1", *extra, brief="Do the task.", wait=180, cwd=None):
        args = ["--prompt-file", self.brief(brief)] if brief is not None else []
        code, out = self.cli("run", "--model", "m1", "--cwd", cwd or self.tmp, "--session", name, "--wait", str(wait),
                             *args, *extra)
        return code, self.quiet(out)

    def conversation(self, name):
        sess = cd.read_json(os.path.join(self.state, "sessions", name, "session.json"))
        return {k: sess[k] for k in ("uuid", "premium_total") if k in sess}

    def resume(self, run, *extra, brief="Go on.", wait=180):
        args = ["--prompt-file", self.brief(brief)] if brief is not None else []
        code, out = self.cli("resume", run["run_id"], "--wait", str(wait), *args, *extra)
        return code, self.quiet(out)

    def assert_resumed(self, run, sid, home):
        """`run` resumed conversation `sid` in `home` with the resume payload of plan §3 and the mode reset of §1."""
        [start] = [e["start"] for e in self.calls(run) if "start" in e]
        self.assertEqual(start["env"]["COPILOT_HOME"], home)
        methods = self.methods_of(run)
        self.assertNotIn("session.create", methods)
        [p] = self.params_of(run, "session.resume")
        self.assertEqual(p["sessionId"], sid)
        self.assertIs(p["continuePendingWork"], False)
        self.assertNotIn("permissionMode", p)
        self.assertNotIn("mode", p.get("permissions") or {})
        self.assertTrue(p["permissions"]["request"])
        # C11: the grouped payload on resume, as on create.
        self.assertEqual((p["skills"], p["extensions"], p["enableConfigDiscovery"]),
                         ({"enabled": False}, {"enabled": False}, False))
        self.assertEqual((p["hooks"]["enableRepositoryHooks"], p["hooks"]["enableHostHooks"]), (False, False))
        self.assertEqual(p["mcp"].get("disabledServers"), ["github-mcp-server"])
        # The SDK's own session.options.update may come in between.
        after = [m for m in methods[methods.index("session.resume") + 1:methods.index("session.send")]
                 if m != "session.options.update"]
        self.assertEqual(after, MODE_CALLS + ["session.usage.getMetrics"])  # the mode reset, then the baseline
        [set_mode] = self.params_of(run, "session.permissions.setMode")
        self.assertEqual(set_mode["mode"], "assisted" if self.meta(run)["options"]["tools"] == "auto" else "manual")
        self.assertEqual((run["resumed"], run["session_uuid"]), (True, sid))
        return p


class SdkSessions(SdkConversationEnv):
    def test_two_turns_continue_one_conversation(self):
        code, t1 = self.session_turn(brief="First.")
        self.assertEqual((code, t1["state"], t1["resumed"]), (0, "done", False), t1)
        home = os.path.join(self.state, "sessions", "s1", "home")
        sid = t1["session_uuid"]
        self.assertEqual(self.params_of(t1, "session.create")[0]["sessionId"], sid)
        self.assertEqual(self.conversation("s1"), {"uuid": sid, "premium_total": 1})
        self.save_scenario(usage=[1, 2.5])  # the runtime reports the conversation's total, also after a resume
        code, t2 = self.session_turn(brief="Second.")
        self.assertEqual((code, t2["state"]), (0, "done"), t2)
        self.assert_resumed(t2, sid, home)
        self.assertEqual(self.prompts_of(t2), ["Second."])
        self.assertEqual(self.conversation_prompts(t2), ["First.", "Second."])
        self.assertEqual((t1["premium_requests"], t2["premium_requests"]), (1, 1.5))
        self.assertEqual(self.conversation("s1"), {"uuid": sid, "premium_total": 2.5})
        with open(t2["answer_file"]) as f:
            self.assertEqual(f.read(), "the answer")

    def test_a_turn_keeps_the_level_of_the_turn_it_continues(self):
        code, t1 = self.session_turn("lv", "--tools", "all")
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        sess = os.path.join(self.state, "sessions", "lv", "session.json")
        self.assertEqual(cd.read_json(sess)["last_tools"], "all")
        real, other = cd.read_brief, []

        def slow_stdin(args):  # another turn ends while the brief is still being read
            with mock.patch.object(cd, "read_brief", real):
                other.append(self.session_turn("lv", "--tools", "read"))
            return real(args)
        with mock.patch.object(cd, "read_brief", slow_stdin):
            code, t3 = self.session_turn("lv")
        self.assertEqual([(c, t["state"]) for c, t in other], [(0, "done")], other)
        self.assertEqual((code, t3["state"]), (0, "done"), t3)
        self.assertEqual(self.meta(t3)["options"]["tools"], "read")
        self.assertEqual(cd.read_json(sess)["last_tools"], "read")

    def test_an_inherited_level_is_checked_after_the_brief(self):
        code, t1 = self.session_turn("lv", "--tools", "all")
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        code, e = self.session_turn("lv", "--allow-shell", "cat")  # all takes no --allow-shell
        self.assertEqual((code, e["kind"]), (3, "usage"), e)
        real, other = cd.read_brief, []

        def slow_stdin(args):
            with mock.patch.object(cd, "read_brief", real):
                other.append(self.session_turn("lv", "--tools", "read"))
            return real(args)
        with mock.patch.object(cd, "read_brief", slow_stdin):
            code, t3 = self.session_turn("lv", "--allow-shell", "cat")
        self.assertEqual([(c, t["state"]) for c, t in other], [(0, "done")], other)
        self.assertEqual((code, t3["state"], self.meta(t3)["options"]["tools"]), (0, "done", "read"), t3)

    def test_a_turn_that_fails_to_launch_leaves_the_session_as_it_was(self):
        code, t1 = self.session_turn("lv", "--tools", "read")
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        sess = os.path.join(self.state, "sessions", "lv", "session.json")
        before = cd.read_json(sess)
        with mock.patch.object(cd, "prepare_sdk_run", side_effect=RuntimeError("launch failed")):
            code, _ = self.session_turn("lv", "--tools", "all")
        self.assertNotEqual(code, 0)
        self.assertEqual(cd.read_json(sess), before)
        code, t3 = self.session_turn("lv")
        self.assertEqual((code, t3["state"], self.meta(t3)["options"]["tools"]), (0, "done", "read"), t3)
        with mock.patch.object(cd, "prepare_sdk_run", side_effect=RuntimeError("launch failed")):
            code, _ = self.session_turn("fresh", "--tools", "all")
        self.assertNotEqual(code, 0)
        self.assertFalse(os.path.exists(os.path.join(self.state, "sessions", "fresh", "session.json")))

    def test_a_supervisor_that_never_takes_over_leaves_the_level(self):
        code, t1 = self.session_turn("lv", "--tools", "read")
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        sess = os.path.join(self.state, "sessions", "lv", "session.json")
        real = subprocess.Popen
        for launcher_exit in (1, 0):  # the launcher fails, or exits as if it forked a supervisor that never starts

            def popen(argv, *a, **kw):
                if "_supervise" not in argv:
                    return real(argv, *a, **kw)
                kw.pop("pass_fds", None)
                return real([sys.executable, "-c", f"raise SystemExit({launcher_exit})"], *a, **kw)
            with mock.patch.object(cd.subprocess, "Popen", popen), mock.patch.object(cd, "LAUNCH_TIMEOUT", 1):
                code, _ = self.session_turn("lv", "--tools", "all")
            self.assertNotEqual(code, 0)
            self.assertEqual({k: cd.read_json(sess)[k] for k in ("current_run", "last_tools")},
                             {"current_run": t1["run_id"], "last_tools": "read"})
        code, t3 = self.session_turn("lv")
        self.assertEqual((code, t3["state"], self.meta(t3)["options"]["tools"]), (0, "done", "read"), t3)

    def test_a_launcher_that_sees_ready_late_does_not_undo_a_later_turn(self):
        code, t1 = self.session_turn("lv", "--tools", "read")
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        real, later = cd.wait_ready, []

        def slow_launcher(run_dir):  # the turn ends and the next one runs before this launcher goes on
            real(run_dir)
            deadline = time.time() + 60
            while not os.path.exists(os.path.join(run_dir, "summary.json")) and time.time() < deadline:
                time.sleep(0.05)
            while time.time() < deadline:  # the supervisor gives the session lock up after the summary
                fd = cd.flock(cd.session_lock_path("lv"), blocking=False)
                if fd is not None:
                    os.close(fd)
                    break
                time.sleep(0.05)
            with mock.patch.object(cd, "wait_ready", real):
                later.append(self.session_turn("lv", "--tools", "read"))
        with mock.patch.object(cd, "wait_ready", slow_launcher):
            code, t2 = self.session_turn("lv", "--tools", "all")
        self.assertEqual((code, t2["state"]), (0, "done"), t2)
        self.assertEqual(later[0][0], 0, later)
        sess = cd.read_json(os.path.join(self.state, "sessions", "lv", "session.json"))
        self.assertEqual((sess["current_run"], sess["last_tools"]), (later[0][1]["run_id"], "read"))

    def test_a_turn_that_reached_ready_keeps_its_level_when_the_launcher_gives_up(self):
        code, t1 = self.session_turn("lv", "--tools", "read")
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        path, real = os.path.join(self.state, "sessions", "lv", "session.json"), cd.wait_ready
        for failure in (KeyboardInterrupt, RuntimeError("supervisor did not start in time")):

            def gives_up(run_dir):  # Ctrl-C or the deadline, just after ready
                real(run_dir)
                raise failure
            out = {}
            with mock.patch.object(cd, "wait_ready", gives_up), contextlib.suppress(KeyboardInterrupt):
                code, out = self.session_turn("lv", "--tools", "all")
                self.assertNotEqual(code, 0)
            if failure is not KeyboardInterrupt:
                self.assertIn("had already started", out.get("error", ""), out)
            deadline = time.time() + 60
            while True:  # the next turn, once the stopped one has ended
                code, nxt = self.session_turn("lv")
                if not (code == 3 and "busy" in nxt.get("error", "")) or time.time() > deadline:
                    break
                time.sleep(0.05)
            self.assertEqual((code, nxt["state"], self.meta(nxt)["options"]["tools"]), (0, "done", "all"), nxt)
            code, back = self.session_turn("lv", "--tools", "read")
            self.assertEqual((code, back["state"]), (0, "done"), back)
            self.assertEqual(cd.read_json(path)["last_tools"], "read")

    def test_a_turn_stopped_before_ready_is_reported_at_once(self):
        code, t1 = self.session_turn("lv", "--tools", "read")
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        real = subprocess.Popen

        def popen(argv, *a, **kw):  # a stop arrives before the supervisor's handoff
            if "_supervise" in argv:
                open(os.path.join(argv[argv.index("_supervise") + 1], "stop-requested"), "w").close()
            return real(argv, *a, **kw)
        started = time.time()
        with mock.patch.object(cd.subprocess, "Popen", popen):
            code, out = self.session_turn("lv", "--tools", "all")
        self.assertNotEqual(code, 0)
        self.assertIn("stopped or failed before it started", out.get("error", ""), out)
        self.assertLess(time.time() - started, cd.LAUNCH_TIMEOUT / 2)
        sess = cd.read_json(os.path.join(self.state, "sessions", "lv", "session.json"))
        self.assertEqual((sess["current_run"], sess["last_tools"]), (t1["run_id"], "read"))

    def test_an_inherited_level_takes_its_read_paths_under_the_lock(self):
        code, t1 = self.session_turn("lv", "--tools", "read")
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        cfg = cd.read_json(cd.config_path(), {}) or {}
        cd.write_json_atomic(cd.config_path(), dict(cfg, sandbox_read_paths=["relative"]))  # an error at read only
        real, other = cd.read_brief, []

        def slow_stdin(args):  # a turn at all ends while the brief is still being read
            with mock.patch.object(cd, "read_brief", real):
                other.append(self.session_turn("lv", "--tools", "all"))
            return real(args)
        with mock.patch.object(cd, "read_brief", slow_stdin):
            code, t3 = self.session_turn("lv")
        self.assertEqual([(c, t["state"]) for c, t in other], [(0, "done")], other)
        self.assertEqual((code, t3["state"], self.meta(t3)["options"]["tools"]), (0, "done", "all"), t3)

    def test_the_turns_options_are_re_supplied(self):
        # R5-14: context_tier only with --long-context; each turn takes its own options.
        self.session_turn("s1", "--tools", "all")
        _, t2 = self.session_turn("s1", "--tools", "all", "--long-context", "--effort", "high", "--no-instructions")
        _, t3 = self.session_turn("s1", "--tools", "read")
        p2 = self.params_of(t2, "session.resume")[0]
        self.assertEqual(p2["inference"], {"contextTier": "long_context", "reasoningEffort": "high"})
        self.assertTrue(self.skips_instructions(t2))
        self.assertEqual(p2["tools"], {"excludedTools": ["skill", "ask_user"]})
        p3 = self.assert_resumed(t3, t2["session_uuid"], os.path.join(self.state, "sessions", "s1", "home"))
        self.assertNotIn("contextTier", p3.get("inference") or {})
        self.assertFalse(self.skips_instructions(t3))
        self.assertEqual(p3["tools"], {"availableTools": list(cd.policy.READ_TOOLS + cd.policy.AGENT_TOOLS)})
        self.assertTrue(p3["permissions"]["sandbox"]["enabled"])
        self.assertEqual(t3["tools"], "read")

    def test_sandbox_sessions_mix_read_and_all(self):
        # --sandbox is recorded as given at read too, so the pin holds whichever level a turn takes.
        repo = self.repo()
        turns = []
        for level in ("all", "read", "all"):
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", repo, "--session",
                                 "sb", "--tools", level, "--sandbox", "--wait", "180")
            self.quiet(out)
            self.assertEqual((code, out["state"]), (0, "done"), (level, out))
            turns.append(out)
        sandboxes = [(self.params_of(t, "session.create") or self.params_of(t, "session.resume"))[0]["permissions"]
                     ["sandbox"] for t in turns]
        self.assertEqual([sb["userPolicy"]["filesystem"].get("readonlyPaths", [])[:1] for sb in sandboxes],
                         [[], [repo], []])  # the opt-in sandbox at all, the read sandbox at read
        self.assertEqual([os.path.exists(os.path.join(t["run_dir"], "git-config.json")) for t in turns],
                         [True, False, True])
        self.assertEqual(cd.read_json(os.path.join(self.state, "sessions", "sb", "session.json"))["pinned"]["sandbox"],
                         True)

    def test_a_turn_without_brief_continues_with_the_resume_prompt(self):
        code, out = self.session_turn("fresh", brief=None)
        self.assertEqual((code, out["kind"]), (3, "usage"))
        self.assertFalse(os.path.exists(os.path.join(self.state, "sessions", "fresh")))
        self.session_turn("s1")
        code, t2 = self.session_turn("s1", brief=None)
        self.assertEqual((code, t2["state"], t2["resumed"]), (0, "done", True), t2)
        self.assertEqual(self.prompts_of(t2), [cd.RESUME_PROMPT])

    def test_pinned_options_are_refused(self):
        self.session_turn("s1")
        other = self.repo("other")
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", other, "--session", "s1")
        self.assertEqual((code, out["kind"]), (3, "usage"))
        self.assertIn("is pinned to", out["error"])

    def test_a_second_turn_while_one_runs_is_refused(self):
        self.save_scenario(turn=[{"wait": 120}])
        code, t1 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                            "--session", "busy")
        self.assertEqual(code, 0, t1)
        self.started()
        code, out = self.session_turn("busy")
        self.assertEqual((code, out["error"]), (3, "session busy is busy (a turn is running)"))
        self.cli("stop", t1["run_id"])

    def test_a_stopped_turn_is_continued(self):
        self.save_scenario(turn=[{"wait": 120}])
        _, t1 = self.cli("run", "--model", "m1", "--prompt-file", self.brief("First."), "--cwd", self.tmp,
                         "--session", "s1")
        self.started()
        code, stopped = self.cli("stop", t1["run_id"])
        self.quiet(stopped)
        self.assertEqual((code, stopped["state"]), (0, "aborted"), stopped)
        self.save_scenario(turn=[{"message": "the answer"}])
        code, t2 = self.session_turn(brief="Second.")
        self.assertEqual((code, t2["state"]), (0, "done"), t2)
        self.assert_resumed(t2, t1["session_uuid"], os.path.join(self.state, "sessions", "s1", "home"))
        self.assertEqual(self.conversation_prompts(t2), ["First.", "Second."])

    def test_a_lost_turn_is_settled_and_continued(self):
        self.session_turn("s1")
        self.save_scenario(turn=[{"wait": 120}])
        _, t2 = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--session", "s1")
        self.started()
        self.assertTrue(self.wait_for(lambda: "session.send" in self.methods_of(t2)))
        sup = cd.read_json(os.path.join(t2["run_dir"], "supervisor.json"))
        self.assertTrue(sup.get("copilot_pid"))
        os.kill(sup["pid"], signal.SIGKILL)
        self.assertTrue(self.wait_for(lambda: not cd.alive(sup["pid"], sup["start"])))
        self.save_scenario(turn=[{"message": "the answer"}], usage=[1, 2])
        code, t3 = self.session_turn("s1")  # no status call in between
        self.assertEqual((code, t3["state"], t3["resumed"]), (0, "done", True), t3)
        prev = cd.read_json(os.path.join(t2["run_dir"], "summary.json"))
        self.assertEqual(prev["failure_reason"], "supervisor_lost")
        self.assertFalse(cd.alive(sup["copilot_pid"], sup["copilot_start"]))

    def test_turns_that_saved_no_conversation_are_not_adopted(self):
        # A gate before the session (unknown model), and a session created but never sent to (the runtime has its
        # state directory, not yet its events.jsonl): the next turn starts a new conversation.
        code, t1 = self.cli("run", "--model", "no-such-model", "--prompt-file", self.brief(), "--cwd", self.tmp,
                            "--session", "s1", "--wait", "180")
        self.quiet(t1)
        self.assertEqual((code, t1["failure_reason"]), (3, "invalid_request"))
        self.save_scenario(mode_result={"success": False, "mode": "assisted"})
        code, t2 = self.session_turn("s1", "--tools", "all")  # manual not applied is fatal
        self.assertEqual((code, t2["failure_reason"]), (2, "engine_mismatch"), t2)
        self.assertTrue(os.path.isdir(cd.conversation_state(self.meta(t2))))
        self.assertFalse(cd.conversation_saved(self.meta(t2)))
        self.assertEqual(self.conversation("s1"), {})
        self.scenario.pop("mode_result")
        self.save_scenario()
        code, t3 = self.session_turn("s1")
        self.assertEqual((code, t3["state"], t3["resumed"]), (0, "done", False), t3)
        self.assertNotIn(t3["session_uuid"], (t1["session_uuid"], t2["session_uuid"]))
        self.assertIn(self.NEW_CONVERSATION, t3["warnings"])
        self.assertEqual(self.conversation("s1"), {"uuid": t3["session_uuid"], "premium_total": 1})

    NEW_CONVERSATION = "this session has no conversation to continue yet: this turn starts a new conversation"

    def test_a_failed_turn_with_a_saved_conversation_is_continued(self):
        self.save_scenario(turn=[{"message": "part"}, {"exit": 3}])
        code, t1 = self.session_turn(brief="First.")
        self.assertEqual((code, t1["failure_reason"]), (2, "copilot_error"), t1)
        self.save_scenario(turn=[{"message": "the answer"}])
        code, t2 = self.session_turn(brief="Second.")
        self.assertEqual((code, t2["state"], t2["resumed"]), (0, "done", True), t2)
        self.assertEqual(self.conversation_prompts(t2), ["First.", "Second."])

    def test_a_cli_engine_session_is_continued_on_the_sdk_engine(self):
        os.environ.update(COPILOT_DELEGATE_ENGINE="cli", FAKE_MODE="replay")
        code, t1 = self.session_turn("mixed", "--tools", "all", brief="First.")
        self.assertEqual((code, t1["state"]), (0, "done"), t1)
        os.environ["COPILOT_DELEGATE_ENGINE"] = "sdk"
        code, t2 = self.session_turn("mixed", "--tools", "all", "--no-instructions", brief="Second.")
        self.assertEqual((code, t2["state"]), (0, "done"), t2)
        self.assertEqual(self.meta(t2)["engine"], "sdk")
        self.assert_resumed(t2, t1["session_uuid"], os.path.join(self.state, "sessions", "mixed", "home"))
        self.assertTrue(self.skips_instructions(t2))
        self.assertEqual(self.conversation_prompts(t2)[-1], "Second.")
        self.assertEqual(self.conversation("mixed")["uuid"], t1["session_uuid"])

    def test_the_baseline_failing_on_resume_leaves_the_cost_unknown(self):
        # AC-G2 (R3-19): a later sample alone does not measure the turn.
        self.session_turn("s1")
        self.save_scenario(usage=["error", 2])
        code, t2 = self.session_turn("s1")
        self.assertEqual((code, t2["state"]), (0, "done"), t2)
        self.assertIsNone(t2["premium_requests"])
        self.assertIn("premium_requests unknown: no baseline usage sample", t2["warnings"])
        self.assertEqual(self.conversation("s1")["premium_total"], 1)


class SdkFollowups(SdkConversationEnv):
    def setUp(self):
        super().setUp()
        self.save_scenario(turns=[[], [{"message": "final"}]])  # an empty first turn, then an answer

    def usage_stages(self, run):
        return [e["data"]["stage"] for e in self.events(run["run_dir"]) if e["type"] == cd.sdk_events.USAGE]

    def test_an_empty_answer_gets_one_followup_on_the_same_session(self):
        self.save_scenario(usage=[0, 1, 1, 2])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": True})
        methods = self.methods_of(s)
        self.assertEqual((methods.count("session.create"), methods.count("session.resume")), (1, 0))
        self.assertEqual(len([e for e in self.calls(s) if "start" in e]), 1)
        self.assertEqual(self.prompts_of(s), ["Do the task.", cd.FOLLOWUP_PROMPT])
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), "final")
        self.assertEqual(self.usage_stages(s), ["baseline", "idle", "followup", "idle", "end"])
        self.assertEqual((s["premium_requests"], s["turns"]), (2, 2))

    def test_a_followup_without_answer_stays_no_answer(self):
        self.save_scenario(turns=[[]])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "failed", "no_answer"), s)
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": False})
        self.assertEqual(len(self.prompts_of(s)), 2)

    def test_an_answer_or_another_failure_gets_no_followup(self):
        self.save_scenario(turns=[[{"message": "the answer"}]])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"], s["followup"]), (0, "done", None), s)
        self.assertEqual(len(self.prompts_of(s)), 1)
        self.save_scenario(turns=[[{"event": {"type": "session.error", "data": {"errorType": "x",
                                                                                "message": "boom"}}}]])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["failure_reason"], s["followup"]), (2, "copilot_error", None), s)
        self.assertEqual(len(self.prompts_of(s)), 1)

    def test_an_empty_answer_with_changes_gets_no_followup(self):
        repo = self.repo()
        self.save_scenario(turns=[[{"tool": {"name": "bash", "args": {"command": "touch n.txt"},
                                             "effect": os.path.join(repo, "n.txt")}}]])
        code, s = self.run_sdk("--tools", "all", cwd=repo)
        self.assertEqual((code, s["state"], s["followup"]), (0, "done", None), s)
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "n.txt"}])
        self.assertEqual(len(self.prompts_of(s)), 1)

    def test_no_followup_flag_and_policy(self):
        code, s = self.run_sdk("--tools", "all", "--no-followup")
        self.assertEqual((code, s["failure_reason"], s["followup"]), (2, "no_answer", None), s)
        self.assertEqual(len(self.prompts_of(s)), 1)
        policy = os.path.join(self.tmp, "p.json")
        with open(policy, "w") as f:
            json.dump({"followup": False}, f)
        code, s = self.run_sdk("--tools", "all", "--policy", policy)
        self.assertEqual((code, s["followup"]), (2, None), s)
        self.assertEqual(len(self.prompts_of(s)), 1)

    def test_too_little_time_left_skips_the_followup(self):
        os.environ["COPILOT_DELEGATE_FOLLOWUP_MIN_SECONDS"] = str(10 ** 6)
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["failure_reason"]), (2, "no_answer"), s)
        self.assertEqual(s["followup"], {"attempted": False, "reason": "no_answer", "skipped": "insufficient time"})
        self.assertEqual(len(self.prompts_of(s)), 1)
        self.assertTrue(any(w.startswith("no follow-up after the empty answer: insufficient time")
                            for w in s["warnings"]))

    def test_a_sandboxed_followup_check_runs_no_git_and_restores_the_config(self):
        # A sandboxed run that adds a clean filter and a file: the check takes no snapshot (which would find the file
        # and skip the follow-up), so the follow-up is sent from a restored config and the filter never runs.
        repo = self.repo()
        sentinel = os.path.join(self.tmp, "filter-ran")
        self.save_scenario(turns=[[{"append": {"path": os.path.join(repo, ".git", "config"),
                                               "text": f'[filter "evil"]\n\tclean = touch {sentinel}; cat\n'}},
                                   {"append": {"path": os.path.join(repo, ".git", "info", "attributes"),
                                               "text": "* filter=evil\n"}},
                                   {"append": {"path": os.path.join(repo, "n.txt"), "text": "new\n"}}],
                                  [{"message": "final"}]])
        os.makedirs(os.path.join(repo, ".git", "info"), exist_ok=True)
        code, s = self.run_sdk("--tools", "all", "--sandbox", cwd=repo)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": True})
        self.assertEqual(self.prompts_of(s), ["Do the task.", cd.FOLLOWUP_PROMPT])
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "n.txt"}])
        self.assertFalse(os.path.exists(sentinel))
        self.assertTrue(any(w.startswith("Copilot changed ") and w.endswith("restored it before reading the result")
                            for w in s["warnings"]), s["warnings"])
        with open(os.path.join(repo, ".git", "config")) as f:
            self.assertNotIn("evil", f.read())

    def test_the_config_restore_never_writes_through_a_link(self):
        repo = self.repo()
        config = os.path.join(repo, ".git", "config")
        with open(config) as f:
            saved = f.read()
        run_dir = os.path.join(self.tmp, "r")
        os.makedirs(run_dir)
        cd.save_git_config(repo, os.path.join(run_dir, "git-config.json"))
        target = os.path.join(self.tmp, "elsewhere")
        with open(target, "w") as f:
            f.write("untouched\n")
        os.unlink(config)
        os.symlink(target, config)
        warnings = cd.restore_config_warnings(run_dir)
        self.assertFalse(os.path.islink(config))
        with open(config) as f:
            self.assertEqual(f.read(), saved)
        with open(target) as f:
            self.assertEqual(f.read(), "untouched\n")
        self.assertTrue(any("link" in w for w in warnings), warnings)
        self.assertEqual(cd.restore_config_warnings(run_dir), [])

    def test_a_stop_seen_between_the_turns_ends_the_run_aborted(self):
        # The run itself asks for the stop during its empty turn; whoever sees it first (the monitor or the check
        # before the follow-up), the run ends aborted with no follow-up sent.
        self.save_scenario(turns=[[{"run_file": "stop-requested"}], [{"message": "final"}]])
        code, s = self.run_sdk("--tools", "all")
        self.assertTrue(os.path.exists(os.path.join(s["run_dir"], "stop-requested")))
        self.assertEqual((code, s["state"], s["failure_reason"], s["followup"]), (2, "aborted", "aborted", None), s)
        self.assertEqual(self.prompts_of(s), ["Do the task."])

    def test_a_followup_reporting_less_does_not_lower_the_cost(self):
        self.save_scenario(usage=[0, 2, 1, 1])
        _, s = self.run_sdk("--tools", "all")
        self.assertEqual((s["state"], s["premium_requests"]), ("done", 2), s)

    def test_stop_during_the_followup(self):
        self.save_scenario(turns=[[], [{"wait": 120}]])
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "all")
        self.assertTrue(self.wait_for(lambda: self.methods().count("session.send") == 2))
        code, stopped = self.cli("stop", out["run_id"])
        self.assertEqual((code, stopped["state"]), (0, "aborted"), stopped)
        code, s = self.cli("result", out["run_id"])
        self.quiet(s)
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "aborted", "aborted"), s)
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": False})
        self.assertIn("session.abort", self.methods())

    def test_a_supervisor_lost_during_the_followup_keeps_the_measured_cost(self):
        # AC-G2: killed after one idle; settle reads the samples written so far.
        self.save_scenario(turns=[[], [{"wait": 120}]], usage=[0, 1])
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--tools", "all")
        self.assertTrue(self.wait_for(lambda: self.methods().count("session.send") == 2))
        sup = cd.read_json(os.path.join(out["run_dir"], "supervisor.json"))
        os.kill(sup["pid"], signal.SIGKILL)
        self.assertTrue(self.wait_for(lambda: not cd.alive(sup["pid"], sup["start"])))
        code, s = self.cli("result", out["run_id"])
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "failed", "supervisor_lost"), s)
        self.assertEqual(s["premium_requests"], 1)
        self.assertFalse(cd.alive(sup["copilot_pid"], sup["copilot_start"]))

    def test_a_session_turn_with_a_followup_is_resumed_by_the_next_turn(self):
        _, t1 = self.session_turn("s1", "--tools", "all")
        self.assertEqual((t1["state"], t1["followup"]["attempted"]), ("done", True), t1)
        self.save_scenario(turns=[[{"message": "next"}]])
        _, t2 = self.session_turn("s1", "--tools", "all", brief="Next.")
        self.assertEqual((t2["state"], t2["followup"]), ("done", None), t2)
        self.assertEqual(self.conversation_prompts(t2), ["Do the task.", cd.FOLLOWUP_PROMPT, "Next."])

    def test_a_resumed_run_gets_a_followup_in_the_same_conversation(self):
        self.save_scenario(turns=[[{"message": "first"}]])
        _, r1 = self.run_sdk("--tools", "all")
        self.save_scenario(turns=[[], [{"message": "final"}]], usage=[1, 2, 2, 3])
        code, r2 = self.resume(r1)
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        self.assertEqual(r2["followup"], {"attempted": True, "reason": "no_answer", "answered": True})
        self.assertEqual(self.prompts_of(r2), ["Go on.", cd.FOLLOWUP_PROMPT])
        self.assertEqual(self.methods_of(r2).count("session.resume"), 1)
        self.assertEqual(r2["premium_requests"], 2)


class SdkResumes(SdkConversationEnv):
    def test_resume_continues_the_conversation_with_the_runs_options(self):
        repo = self.repo()
        code, r1 = self.run_sdk("--tools", "read", "--allow-shell", "tf-readonly", "--subagents", "off", cwd=repo,
                                brief="First.")
        self.assertEqual((code, r1["state"]), (0, "done"), r1)
        self.save_scenario(usage=[1, 3])
        code, r2 = self.resume(r1, "--timeout", "900", brief="Second.")
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        meta1, meta2 = self.meta(r1), self.meta(r2)
        p = self.assert_resumed(r2, r1["session_uuid"], meta1["home"])
        self.assertNotIn("contextTier", p.get("inference") or {})
        self.assertEqual(p["tools"]["availableTools"], list(cd.policy.READ_TOOLS + cd.policy.SHELL_TOOLS))
        self.assertTrue(p["permissions"]["sandbox"]["enabled"])
        self.assertIn(os.path.join(meta1["home"], "session-state", r1["session_uuid"]),
                      p["permissions"]["sandbox"]["userPolicy"]["filesystem"]["readonlyPaths"])
        self.assertEqual(self.prompts_of(r2), [READ_TF + "\n\nSecond."])
        self.assertEqual(self.conversation_prompts(r2), [READ_TF + "\n\nFirst.",
                                                         READ_TF + "\n\nSecond."])
        self.assertEqual((meta2["options"]["tools"], meta2["options"]["allow_shell"], meta2["options"]["timeout"]),
                         ("read", ["tf-readonly"], 900))
        self.assertEqual((r2["resumed_from"], r2["premium_requests"], meta2["engine"]), (r1["run_id"], 2, "sdk"))

    def test_resume_supplies_context_tier_only_with_long_context(self):
        _, r1 = self.run_sdk("--tools", "all", "--long-context")
        _, r2 = self.resume(r1)
        _, r3 = self.run_sdk("--tools", "all")
        _, r4 = self.resume(r3)
        self.assertEqual(self.params_of(r2, "session.resume")[0]["inference"], {"contextTier": "long_context"})
        self.assertNotIn("inference", self.params_of(r4, "session.resume")[0])

    def test_resumed_history_is_not_replayed_into_the_answer(self):
        _, r1 = self.run_sdk("--tools", "all")
        old = [{"type": "user.message", "data": {"content": "Do the task."}},
               {"type": "assistant.message", "data": {"messageId": "x", "content": "the old answer", "model": "m1"}},
               {"type": "session.idle", "data": {}, "ephemeral": True}]
        self.save_scenario(resume_history=old, turn=[{"message": "the new answer"}])
        code, r2 = self.resume(r1)
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        with open(r2["answer_file"]) as f:
            self.assertEqual(f.read(), "the new answer")

    def test_a_chain_counts_each_runs_own_usage(self):
        # AC-G2: the runtime's total includes the earlier runs; each run reports its high-water mark minus its own
        # baseline.
        _, r1 = self.run_sdk("--tools", "all")
        self.save_scenario(usage=[1, 3])
        _, r2 = self.resume(r1)
        self.save_scenario(usage=[3, 3.5])
        _, r3 = self.resume(r2)
        self.assertEqual([r["premium_requests"] for r in (r1, r2, r3)], [1, 2, 0.5])
        self.assertEqual((r3["resumed_from"], r3["session_uuid"]), (r2["run_id"], r1["session_uuid"]))
        self.assertEqual(self.meta(r3)["conversation_seq"], 2)

    def test_the_baseline_failing_on_resume_leaves_the_cost_unknown(self):
        _, r1 = self.run_sdk("--tools", "all")
        self.save_scenario(usage=["error", 2])
        _, r2 = self.resume(r1)
        self.assertEqual(r2["state"], "done", r2)
        self.assertIsNone(r2["premium_requests"])
        self.assertIn("premium_requests unknown: no baseline usage sample", r2["warnings"])

    def test_a_restored_escalation_is_cleared(self):
        _, r1 = self.run_sdk("--tools", "read")
        self.save_scenario(restored_mode="allow-all")
        code, r2 = self.resume(r1)
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        self.assert_resumed(r2, r1["session_uuid"], self.meta(r1)["home"])
        [mode] = [e["data"] for e in self.events(r2["run_dir"]) if e["type"] == cd.sdk_events.MODE]
        self.assertEqual(mode, {"on": "resume", "restored": "allow-all", "cleared": True, "mode": "manual",
                                "success": True, "reported": "manual"})
        [create] = [e["data"] for e in self.events(r1["run_dir"]) if e["type"] == cd.sdk_events.MODE]
        self.assertEqual(create, {"on": "create", "mode": "manual", "success": True})

    def test_mode_checks_on_resume(self):
        _, r1 = self.run_sdk("--tools", "read")
        _, a1 = self.run_sdk("--tools", "all")
        cases = [({"clear_result": {"success": False}}, r1),
                 ({"set_mode_result": {"success": True, "mode": "allow-all"}}, r1),
                 ({"set_mode_result": {"success": False, "mode": "manual"}}, r1),
                 ({"get_mode": {"mode": "assisted"}}, r1),
                 ({"set_mode_result": {"success": True, "mode": "allow-all"}}, a1)]
        for change, run in cases:
            with self.subTest(change):
                for k in ("clear_result", "set_mode_result", "get_mode"):
                    self.scenario.pop(k, None)
                self.save_scenario(**change)
                code, r = self.resume(run)
                self.assertEqual((code, r["state"], r["failure_reason"]), (2, "failed", "engine_mismatch"), r)
                self.assertNotIn("session.send", self.methods_of(r))
                self.assertEqual(r["premium_requests"], 0)

    def test_a_cli_engine_run_is_resumed_on_the_sdk_engine(self):
        os.environ.update(COPILOT_DELEGATE_ENGINE="cli", FAKE_MODE="replay")
        code, r1 = self.run_and_wait("--tools", "all", "--no-instructions")
        self.assertEqual((code, r1["state"]), (0, "done"), r1)
        code, r2 = self.resume(r1, "--engine", "sdk", brief="Second.")
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        self.assertEqual(self.meta(r2)["engine"], "sdk")
        self.assert_resumed(r2, r1["session_uuid"], self.meta(r1)["home"])
        self.assertTrue(self.skips_instructions(r2))
        self.assertEqual(self.conversation_prompts(r2)[-1], "Second.")
        self.assertEqual(r2["resumed_from"], r1["run_id"])

    def test_options_the_target_engine_cannot_run_are_refused(self):
        os.environ.update(COPILOT_DELEGATE_ENGINE="cli", FAKE_MODE="replay")
        _, read = self.run_and_wait("--tools", "read")
        code, out = self.resume(read, "--engine", "sdk", "--tools", "all")
        self.assertEqual((code, out["kind"]), (3, "usage"), out)
        self.assertIn("may only narrow", out["error"])
        os.environ["COPILOT_DELEGATE_ENGINE"] = "sdk"
        _, rs = self.run_sdk("--tools", "read", "--allow-shell", "tf-readonly")
        code, out = self.resume(rs, "--engine", "cli")
        self.assertEqual((code, out["kind"]), (3, "usage"), out)
        self.assertIn("cannot be resumed on the CLI engine (read-shell needs the SDK engine: --allow-shell with "
                      f"--tools read ({cd.TO_SDK})); resume it on the SDK engine ({cd.TO_SDK})", out["error"])
        _, dp = self.run_sdk("--tools", "read", "--deny-path", "/secret")
        code, out = self.resume(dp, "--engine", "cli")
        self.assertEqual((code, out["kind"]), (3, "usage"), out)
        self.assertIn("--deny-path is only valid with --sandbox", out["error"])
        self.assertIn("resume it on the SDK engine", out["error"])
        self.assertEqual(len(os.listdir(cd.runs_dir())), 3)
        # Refused before the engine is looked at: no setup starts for a record that cannot run.
        os.environ["COPILOT_DELEGATE_ENGINE_DIR"] = empty = os.path.join(self.tmp, "no-engine")
        code, out = self.resume(read, "--engine", "sdk", "--tools", "all")
        self.assertEqual((code, out["kind"]), (3, "usage"), out)
        self.assertFalse(os.path.exists(empty) and os.listdir(empty))

    def test_sandbox_and_deny_paths_survive_a_resume_across_engines(self):
        os.environ.update(COPILOT_DELEGATE_ENGINE="cli", FAKE_MODE="replay")
        repo = self.repo()
        code, c1 = self.run_and_wait("--tools", "read", "--sandbox", "--deny-path", "/secret", cwd=repo)
        self.assertEqual((code, c1["state"]), (0, "done"), c1)
        code, s2 = self.resume(c1, "--engine", "sdk")
        self.assertEqual((code, s2["state"]), (0, "done"), s2)
        o2 = self.meta(s2)["options"]
        self.assertEqual((o2["sandbox"], o2["deny_paths"]), (True, ["/secret"]))
        fs = self.params_of(s2, "session.resume")[0]["permissions"]["sandbox"]["userPolicy"]["filesystem"]
        self.assertEqual((fs["readonlyPaths"][0], fs["deniedPaths"]), (repo, ["/secret"]))
        code, c3 = self.resume(s2, "--engine", "cli")
        self.assertEqual((code, c3["state"]), (0, "done"), c3)
        m3 = self.meta(c3)
        self.assertEqual((m3["engine"], m3["options"]["sandbox"], m3["options"]["deny_paths"]),
                         ("cli", True, ["/secret"]))
        settings = cd.read_json(os.path.join(m3["home"], "settings.json"))
        self.assertEqual(settings["sandbox"]["userPolicy"]["filesystem"]["deniedPaths"], ["/secret"])

    def test_refusals(self):
        _, t = self.session_turn("s1")
        code, out = self.resume(t)
        self.assertEqual((code, out["kind"]), (3, "usage"))
        self.assertIn("is a turn of session s1", out["error"])
        # Never sent: the runtime made the state directory but saved no conversation.
        self.save_scenario(mode_result={"success": False, "mode": "manual"})
        _, never = self.run_sdk("--tools", "all")
        self.assertEqual(never["failure_reason"], "engine_mismatch")
        code, out = self.resume(never)
        self.assertEqual((code, out["kind"]), (3, "usage"))
        self.assertIn("has no conversation to resume", out["error"])
        # Gated before the session: nothing at all.
        self.scenario.pop("mode_result")
        self.save_scenario(auth=dict(self.scenario["auth"], login="other"))
        _, gated = self.run_sdk("--tools", "all")
        self.assertEqual(gated["failure_reason"], "account_mismatch")
        code, out = self.resume(gated)
        self.assertEqual((code, out["kind"]), (3, "usage"))

    def test_a_running_run_and_a_second_resume_are_refused(self):
        _, r1 = self.run_sdk("--tools", "all")
        self.save_scenario(turn=[{"wait": 120}])
        code, r2 = self.cli("resume", r1["run_id"], "--prompt-file", self.brief())
        self.assertEqual(code, 0, r2)
        self.assertTrue(self.wait_for(lambda: "session.send" in self.methods_of(r2)))
        for target in (r1, r2):
            code, out = self.resume(target)
            self.assertEqual((code, out["kind"]), (3, "usage"), out)
        self.cli("stop", r2["run_id"])


if __name__ == "__main__":
    import unittest
    unittest.main()

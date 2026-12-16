"""Follow-ups and the next turns of a conversation, against tests/fake_runtime.py."""
from sdk_helpers import cd  # noqa: F401 (first: offline guard)

import json
import os
import signal

from test_sdk_runs import SdkRunEnv

MODE_CALLS = ["session.permissions.getMode", "session.permissions.clearResumeEscalation", "session.permissions.setMode",
              "session.permissions.getMode"]


class SdkConversationEnv(SdkRunEnv):
    def calls(self, run):
        """The runtime records of one run: from the start of the runtime that carries its marker to the next start."""
        out, mine = [], False
        for e in self.runtime_calls():
            if "start" in e:
                mine = e["start"]["env"].get(cd.RUN_MARKER) == self.turn_id(run)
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

    def resume(self, run, *extra, brief="Go on.", wait=180):
        return self.send_and_wait(run["run_id"], *extra, brief=brief, wait=wait)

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
        # the mode reset, the judge's instructions again, then the baseline
        self.assertEqual(after, MODE_CALLS + ["session.permissions.configure", "session.usage.getMetrics"])
        [set_mode] = self.params_of(run, "session.permissions.setMode")
        self.assertEqual(set_mode["mode"], "assisted")
        self.assertEqual((run["resumed"], run["session_uuid"]), (True, sid))
        return p


class SdkFollowups(SdkConversationEnv):
    def setUp(self):
        super().setUp()
        self.save_scenario(turns=[[], [{"message": "final"}]])  # an empty first turn, then an answer

    def usage_stages(self, run):
        return [e["data"]["stage"] for e in self.events(run["run_dir"]) if e["type"] == cd.sdk_events.USAGE]

    def test_an_empty_answer_gets_one_followup_on_the_same_session(self):
        self.save_scenario(usage=[0, 1, 1, 2])
        code, s = self.run_sdk("--tools", "auto")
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
        code, s = self.run_sdk("--tools", "auto")
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "failed", "no_answer"), s)
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": False})
        self.assertEqual(len(self.prompts_of(s)), 2)

    def test_an_answer_or_another_failure_gets_no_followup(self):
        self.save_scenario(turns=[[{"message": "the answer"}]])
        code, s = self.run_sdk("--tools", "auto")
        self.assertEqual((code, s["state"], s["followup"]), (0, "done", None), s)
        self.assertEqual(len(self.prompts_of(s)), 1)
        self.save_scenario(turns=[[{"event": {"type": "session.error", "data": {"errorType": "x",
                                                                                "message": "boom"}}}]])
        code, s = self.run_sdk("--tools", "auto")
        self.assertEqual((code, s["failure_reason"], s["followup"]), (2, "copilot_error", None), s)
        self.assertEqual(len(self.prompts_of(s)), 1)

    def test_an_empty_answer_with_changes_gets_no_followup(self):
        repo = self.repo()
        self.save_scenario(turns=[[{"tool": {"name": "bash", "args": {"command": "touch n.txt"},
                                             "effect": os.path.join(repo, "n.txt")}}]])
        code, s = self.run_sdk("--tools", "auto", cwd=repo)
        self.assertEqual((code, s["state"], s["followup"]), (0, "done", None), s)
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "n.txt"}])
        self.assertEqual(len(self.prompts_of(s)), 1)

    def test_too_little_time_left_skips_the_followup(self):
        os.environ["COPILOT_DELEGATE_FOLLOWUP_MIN_SECONDS"] = str(10 ** 6)
        code, s = self.run_sdk("--tools", "auto")
        self.assertEqual((code, s["failure_reason"]), (2, "no_answer"), s)
        self.assertEqual(s["followup"], {"attempted": False, "reason": "no_answer", "skipped": "insufficient time"})
        self.assertEqual(len(self.prompts_of(s)), 1)
        self.assertTrue(any(w.startswith("no follow-up after the empty answer: insufficient time")
                            for w in s["warnings"]))

    def test_a_stop_seen_between_the_turns_ends_the_run_aborted(self):
        # The run itself asks for the stop during its empty turn; whoever sees it first (the monitor or the check
        # before the follow-up), the run ends aborted with no follow-up sent.
        self.save_scenario(turns=[[{"run_file": "stop-requested"}], [{"message": "final"}]])
        code, s = self.run_sdk("--tools", "auto")
        self.assertTrue(os.path.exists(os.path.join(s["run_dir"], "stop-requested")))
        self.assertEqual((code, s["state"], s["failure_reason"], s["followup"]), (2, "aborted", "aborted", None), s)
        self.assertEqual(self.prompts_of(s), ["Do the task."])

    def test_a_followup_reporting_less_does_not_lower_the_cost(self):
        self.save_scenario(usage=[0, 2, 1, 1])
        _, s = self.run_sdk("--tools", "auto")
        self.assertEqual((s["state"], s["premium_requests"]), ("done", 2), s)

    def test_stop_during_the_followup(self):
        self.save_scenario(turns=[[], [{"wait": 120}]])
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "auto")
        self.assertTrue(self.wait_for(lambda: self.methods().count("session.send") == 2))
        code, stopped = self.cli("stop", out["run_id"])
        self.assertEqual((code, stopped["state"]), (0, "aborted"), stopped)
        code, s = self.cli("status", out["run_id"])
        self.quiet(s)
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "aborted", "aborted"), s)
        self.assertEqual(s["followup"], {"attempted": True, "reason": "no_answer", "answered": False})
        self.assertIn("session.abort", self.methods())

    def test_a_supervisor_lost_during_the_followup_keeps_the_measured_cost(self):
        # AC-G2: killed after one idle; settle reads the samples written so far.
        self.save_scenario(turns=[[], [{"wait": 120}]], usage=[0, 1])
        _, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--tools", "auto")
        self.assertTrue(self.wait_for(lambda: self.methods().count("session.send") == 2))
        sup = cd.read_json(os.path.join(out["run_dir"], "supervisor.json"))
        os.kill(sup["pid"], signal.SIGKILL)
        self.assertTrue(self.wait_for(lambda: not cd.alive(sup["pid"], sup["start"])))
        code, s = self.cli("status", out["run_id"])
        self.assertEqual((code, s["state"], s["failure_reason"]), (2, "failed", "supervisor_lost"), s)
        self.assertEqual(s["premium_requests"], 1)
        self.assertFalse(cd.alive(sup["copilot_pid"], sup["copilot_start"]))

    def test_a_resumed_run_gets_a_followup_in_the_same_conversation(self):
        self.save_scenario(turns=[[{"message": "first"}]])
        _, r1 = self.run_sdk("--tools", "auto")
        self.save_scenario(turns=[[], [{"message": "final"}]], usage=[1, 2, 2, 3])
        code, r2 = self.resume(r1)
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        self.assertEqual(r2["followup"], {"attempted": True, "reason": "no_answer", "answered": True})
        self.assertEqual(self.prompts_of(r2), ["Go on.", cd.FOLLOWUP_PROMPT])
        self.assertEqual(self.methods_of(r2).count("session.resume"), 1)
        self.assertEqual(r2["premium_requests"], 2)


class SdkResumes(SdkConversationEnv):
    def test_send_continues_the_conversation_with_the_runs_options(self):
        repo = self.repo()
        code, r1 = self.run_sdk("--tools", "read", "--timeout", "900", cwd=repo, brief="First.")
        self.assertEqual((code, r1["state"]), (0, "done"), r1)
        self.save_scenario(usage=[1, 3])
        code, r2 = self.resume(r1, brief="Second.")
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        meta1, meta2 = self.meta(r1), self.meta(r2)
        p = self.assert_resumed(r2, r1["session_uuid"], meta1["home"])
        self.assertNotIn("contextTier", p.get("inference") or {})
        self.assertEqual(p["tools"]["availableTools"],
                         list(cd.policy.READ_TOOLS + cd.policy.SHELL_TOOLS + cd.policy.AGENT_TOOLS) + ["ask_user"])
        self.assertTrue(p["permissions"]["sandbox"]["enabled"])
        self.assertIn(os.path.join(meta1["home"], "session-state", r1["session_uuid"]),
                      p["permissions"]["sandbox"]["userPolicy"]["filesystem"]["readonlyPaths"])
        line = cd.READ_SHELL_LINE + "\n\n"
        self.assertEqual(self.prompts_of(r2), [line + "Second."])
        self.assertEqual(self.conversation_prompts(r2), [line + "First.", line + "Second."])
        self.assertEqual((meta2["options"]["tools"], meta2["options"]["timeout"]), ("read", 900))
        self.assertEqual((r2["run_id"], r2["conversation_id"], r2["turn"]), (r1["run_id"], r1["run_id"], 2))
        self.assertEqual((r2["resumed_from"], r2["premium_requests"]), (self.turn_id(r1), 2))

    def test_resumed_history_is_not_replayed_into_the_answer(self):
        _, r1 = self.run_sdk("--tools", "auto")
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
        _, r1 = self.run_sdk("--tools", "auto")
        self.save_scenario(usage=[1, 3])
        _, r2 = self.resume(r1)
        self.save_scenario(usage=[3, 3.5])
        _, r3 = self.resume(r2)
        self.assertEqual([r["premium_requests"] for r in (r1, r2, r3)], [1, 2, 0.5])
        self.assertEqual((r3["resumed_from"], r3["session_uuid"]), (self.turn_id(r2), r1["session_uuid"]))
        self.assertEqual((self.meta(r3)["conversation_seq"], r3["turn"], r3["run_id"]), (2, 3, r1["run_id"]))
        # status names the conversation and shows its latest turn; any turn's id names the same conversation
        for rid in (r1["run_id"], self.turn_id(r2), self.turn_id(r3)):
            code, st = self.cli("status", rid)
            self.assertEqual((code, st["run_id"], st["run_dir"]), (0, r1["run_id"], r3["run_dir"]))

    def test_the_baseline_failing_on_resume_leaves_the_cost_unknown(self):
        _, r1 = self.run_sdk("--tools", "auto")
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
        self.assertEqual(mode, {"on": "resume", "restored": "allow-all", "cleared": True, "mode": "assisted",
                                "success": True, "reported": "assisted"})
        [create] = [e["data"] for e in self.events(r1["run_dir"]) if e["type"] == cd.sdk_events.MODE]
        self.assertEqual(create, {"on": "create", "mode": "assisted", "success": True})

    def test_mode_checks_on_resume(self):
        _, r1 = self.run_sdk("--tools", "read")
        _, a1 = self.run_sdk("--tools", "auto")
        cases = [({"clear_result": {"success": False}}, r1),
                 ({"set_mode_result": {"success": True, "mode": "allow-all"}}, r1),
                 ({"get_mode": {"mode": "allow-all"}}, r1),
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

    def test_refusals(self):
        _, a = self.run_sdk("--tools", "read")
        code, out = self.resume(a, "--tools", "auto")
        self.assertEqual((code, out["kind"]), (3, "usage"), out)
        # Never sent: the runtime made the state directory but saved no conversation.
        self.save_scenario(mode_result={"success": True, "mode": "allow-all"})
        _, never = self.run_sdk("--tools", "read")
        self.assertEqual(never["failure_reason"], "engine_mismatch")
        code, out = self.resume(never)
        self.assertEqual((code, out["kind"]), (3, "usage"))
        self.assertIn("has no conversation to continue", out["error"])
        # Gated before the session: nothing at all.
        self.scenario.pop("mode_result")
        self.save_scenario(auth=dict(self.scenario["auth"], login="other"))
        _, gated = self.run_sdk("--tools", "auto")
        self.assertEqual(gated["failure_reason"], "account_mismatch")
        code, out = self.resume(gated)
        self.assertEqual((code, out["kind"]), (3, "usage"))

    def test_send_to_a_running_turn_queues(self):
        _, r1 = self.run_sdk("--tools", "auto")
        self.save_scenario(turns=[[{"wait": 3}, {"message": "first"}], [{"message": "second"}]])
        code, r2 = self.cli("send", r1["run_id"], "--prompt-file", self.brief())
        self.assertEqual((code, r2["run_id"], r2["turn"]), (0, r1["run_id"], 2), r2)
        self.assertTrue(self.wait_for(lambda: "session.send" in self.methods_of(r2)))
        code, out = self.cli("send", r1["run_id"], "And this.")
        self.assertEqual((code, out["accepted"], out["delivery"], out["queued"]), (0, True, "queued", 1), out)
        code, s = self.cli("wait", r1["run_id"], "60")
        self.assertEqual((code, s["state"], s["run_dir"], s["turn"]), (0, "done", r2["run_dir"], 2), s)
        self.assertEqual(self.prompts_of(s), ["Do the task.", "And this."])


if __name__ == "__main__":
    import unittest
    unittest.main()

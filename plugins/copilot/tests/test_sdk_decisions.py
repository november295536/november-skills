"""The caller's decisions on the SDK engine (phase 9): ask_user questions and `answer`, pending approvals and
`approve` / `deny`, the waiting states in `wait`, `status` and `result`, the `auto` level's judge, and resume levels,
end to end through tests/fake_runtime.py."""
from sdk_helpers import cd  # noqa: F401 (first: offline guard)

import json
import os
import time
import unittest

from test_sdk_runs import SdkRunEnv
import state_v1

SHELL = ("--allow-shell", "tf-readonly")  # offers shell at read
FALLBACK = cd.policy.FALLBACK_ANSWER


def bash(command, tcid, **extra):
    return {"tool": {"name": "bash", "args": {"command": command}, "id": tcid, **extra}}


def ask(question="Which colour?", choices=("red", "blue"), **extra):
    return {"ask": {"question": question, "choices": list(choices), **extra}}


def assessment(status, **fields):
    return {"status": status, **fields}


class DecisionEnv(SdkRunEnv):
    def start(self, *extra, turn, cwd=None, **scenario):
        self.save_scenario(turn=turn, **scenario)
        code, out = self.run_sdk(*extra, cwd=cwd, wait=60)
        return out

    def status_of(self, rid):
        return self.cli("status", rid)[1]

    def until(self, rid, check, seconds=60):
        """status of the run once `check(status)` holds (asserted)."""
        deadline = time.monotonic() + seconds
        st = self.status_of(rid)
        while not check(st) and time.monotonic() < deadline:
            time.sleep(0.1)
            st = self.status_of(rid)
        self.assertTrue(check(st), st)
        return st

    def until_state(self, rid, state, seconds=60):
        return self.until(rid, lambda st: st["state"] == state, seconds)

    def until_pending(self, rid, ids, seconds=60):
        return self.until(rid, lambda st: [a["id"] for a in st.get("approvals") or []] == ids, seconds)

    def finish(self, rid):
        return self.until_ended({"run_id": rid, "state": "running"})

    def own(self, run_dir, kind):
        return [e["data"] for e in self.events(run_dir) if e.get("type") == kind]

    def feedback(self, tcid):
        return [a["result"].get("feedback") for a in self.answers()
                if "permission" in a and a["permission"].get("toolCallId") == tcid]

    def user_inputs(self):
        return [a for a in self.answers() if "user_input" in a]


class Questions(DecisionEnv):
    """AC-B3, AC-B4, V12."""

    def test_answer_by_text_at_read_and_auto(self):
        for level in ("read", "auto"):
            with self.subTest(level=level):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                out = self.start("--tools", level, "--ask", turn=[ask(), {"message": "picked {answer}"}])
                rid = out["run_id"]
                self.assertEqual(out["state"], "waiting_input", out)
                # wait and result return at once (exit 124); status shows the same with exit 0.
                t0 = time.monotonic()
                code, w = self.cli("wait", rid, "60")
                self.assertLess(time.monotonic() - t0, 2)
                self.assertEqual((code, w["state"], w["pending_kinds"]), (124, "waiting_input", ["question"]))
                q = w["question"]
                self.assertEqual({k: q[k] for k in ("id", "text", "choices", "allow_freeform")},
                                 {"id": "q1", "text": "Which colour?", "choices": ["red", "blue"],
                                  "allow_freeform": True})
                self.assertTrue(q["deadline"].endswith("Z"))
                self.assertEqual(w["approvals"], [])
                self.assertEqual(self.cli("result", rid)[0], 124)
                code, st = self.cli("status", rid)
                self.assertEqual((code, st["state"], st["question"]["id"]), (0, "waiting_input", "q1"))
                self.assertEqual(st["progress"]["phase"], "waiting_input")
                code, a = self.cli("answer", rid, "--text", "green")
                self.assertEqual((code, a["answered"], a["question_id"]), (0, True, "q1"), a)
                code, s = self.finish(rid)
                self.assertEqual((code, s["state"]), (0, "done"), s)
                with open(s["answer_file"]) as f:
                    self.assertEqual(f.read(), "picked green")
                self.assertEqual(s["questions"], [{"id": "q1", "text": "Which colour?", "choices": ["red", "blue"],
                                                   "answer": "green", "answered_by": "caller"}])
                self.assertEqual(self.user_inputs()[0]["result"], {"answer": "green", "wasFreeform": True})
                tools = self.create_params()[-1]["tools"]
                if level == "read":
                    self.assertIn("ask_user", tools["availableTools"])
                else:
                    self.assertNotIn("ask_user", tools["excludedTools"])

    def test_choice_wrong_id_invalid_choice_and_resolved(self):
        out = self.start("--tools", "read", "--ask", *SHELL, "--approval-timeout", "1",
                         turn=[ask(), bash("curl https://example.com", "t1"), {"message": "picked {answer}"}])
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_input")
        for args, error in ((["--choice", "3"], "invalid choice"), (["--choice", "0"], "invalid choice"),
                            (["--choice", "1", "--id", "q9"], "unknown question id")):
            code, r = self.cli("answer", rid, *args)
            self.assertEqual((code, r["error"]), (3, error), r)
        code, r = self.cli("answer", rid, "--text", "x", "--choice", "1")
        self.assertEqual((code, r["kind"]), (3, "usage"))
        self.assertEqual(self.status_of(rid)["state"], "waiting_input")  # still pending after the refusals
        code, r = self.cli("answer", rid, "--choice", "2", "--id", "q1")
        self.assertEqual((code, r["question_id"]), (0, "q1"), r)
        self.until_state(rid, "waiting_approval")
        code, r = self.cli("answer", rid, "--choice", "1", "--id", "q1")
        self.assertEqual((code, r["error"], r["resolution"]), (3, "question already resolved", "caller"), r)
        code, r = self.cli("answer", rid, "--text", "x")
        self.assertEqual((code, r["error"]), (3, "no question pending"), r)
        code, s = self.finish(rid)
        self.assertEqual(self.user_inputs()[0]["result"], {"answer": "blue", "wasFreeform": False})
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), "picked blue")
        code, r = self.cli("answer", rid, "--text", "late")
        self.assertEqual(code, 3, r)

    def test_ask_timeout_then_later_questions_at_once(self):
        out = self.start("--tools", "all", "--ask", "--ask-timeout", "1",
                         turn=[ask(), ask("Second?"), {"message": "got {answer}"}])
        self.assertEqual(out["state"], "waiting_input")
        code, s = self.finish(out["run_id"])
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual([(q["id"], q["answer"], q["answered_by"]) for q in s["questions"]],
                         [("q1", FALLBACK, "timeout"), ("q2", FALLBACK, "auto")])
        self.assertEqual([u["result"] for u in self.user_inputs()],
                         [{"answer": FALLBACK, "wasFreeform": True}] * 2)
        self.assertTrue(any("q1 was answered by the fallback with no caller answer (no answer in time)" in w for w in s["warnings"]), s["warnings"])
        added = [q for q in self.own(s["run_dir"], cd.sdk_events.QUESTION) if "text" in q]
        self.assertEqual([q["id"] for q in added], ["q1", "q2"])

    def test_after_five_questions_the_rest_get_the_fallback_at_once(self):
        out = self.start("--tools", "all", "--ask", turn=[ask(f"Q{i}?") for i in range(1, 7)] + [{"message": "ok"}])
        rid = out["run_id"]
        for i in range(1, 6):
            st = self.until(rid, lambda st, i=i: (st.get("question") or {}).get("id") == f"q{i}")
            self.assertEqual(self.cli("answer", rid, "--text", f"a{i}")[0], 0)
            del st
        code, s = self.finish(rid)
        self.assertEqual([q["answered_by"] for q in s["questions"]], ["caller"] * 5 + ["auto"])
        self.assertEqual(s["questions"][5]["answer"], FALLBACK)

    def test_stop_resolves_a_pending_question_first(self):
        out = self.start("--tools", "all", "--ask", turn=[ask(), {"message": "late"}])
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_input")
        code, st = self.cli("stop", rid)
        self.assertEqual((code, st["state"]), (0, "aborted"), st)
        calls = self.runtime_calls()
        answered = next(i for i, c in enumerate(calls) if "user_input" in c.get("answer", {}))
        self.assertEqual(calls[answered]["answer"]["result"], {"answer": FALLBACK, "wasFreeform": True})
        self.assertLess(answered, next(i for i, c in enumerate(calls) if c.get("method") == "session.abort"))
        s = self.cli("result", rid)[1]
        self.assertEqual((s["state"], s["failure_reason"]), ("aborted", "aborted"))
        self.assertEqual(s["questions"][0]["answered_by"], "timeout")
        ends = [q for q in self.own(s["run_dir"], cd.sdk_events.QUESTION) if "answered_by" in q]
        self.assertEqual([(q["answered_by"], q["resolution"]) for q in ends], [("timeout", "stop")])

    def test_interrupt_answers_a_question_queued_behind_another(self):
        # Two questions at once: the second waits behind the first. The interrupt answers both; the queued one
        # registers no question, and the continuation can ask again.
        out = self.start("--tools", "all", "--ask",
                         turns=[[{"parallel": [ask("First?"), ask("Second?")]}, {"wait": 30}],
                                [ask("Again?"), {"message": "got {answer}"}]], turn=None)
        rid = out["run_id"]
        self.assertEqual(out["question"]["id"], "q1")
        msg = os.path.join(self.tmp, "msg.md")
        with open(msg, "w") as f:
            f.write("Go on.")
        code, r = self.cli("interrupt", rid, "--prompt-file", msg)
        self.assertEqual((code, r["continues"]), (0, True), r)
        st = self.until(rid, lambda st: (st.get("question") or {}).get("text") == "Again?")
        self.assertEqual((st["state"], st["question"]["id"]), ("waiting_input", "q2"))
        self.assertEqual(self.cli("answer", rid, "--text", "green")[0], 0)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), "got green")
        self.assertEqual([(q["id"], q["text"], q["answered_by"]) for q in s["questions"]],
                         [("q1", "First?", "timeout"), ("q2", "Again?", "caller")])
        self.assertEqual([u["result"]["answer"] for u in self.user_inputs()], [FALLBACK, FALLBACK, "green"])

    def test_no_time_left_for_the_first_question(self):  # AC-B4
        out = self.start("--tools", "all", "--ask", "--timeout", "59", turn=[ask(), {"message": "got {answer}"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual([(q["answer"], q["answered_by"]) for q in s["questions"]], [(FALLBACK, "timeout")])
        self.assertIn("question q1 was answered by the fallback with no caller answer (less than 60 s of the run "
                      "were left); the model was told to decide itself", s["warnings"])

    def test_interrupt_resolves_a_pending_question_and_continues(self):
        out = self.start("--tools", "all", "--ask", turns=[[ask(), {"wait": 30}], [{"message": "continued"}]],
                         turn=None)
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_input")
        msg = os.path.join(self.tmp, "msg.md")
        with open(msg, "w") as f:
            f.write("Go on without the answer.")
        code, r = self.cli("interrupt", rid, "--prompt-file", msg)
        self.assertEqual((code, r["interrupted"], r["continues"]), (0, True, True), r)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(self.user_inputs()[0]["result"]["answer"], FALLBACK)
        self.assertEqual(s["questions"][0]["answered_by"], "timeout")


class Approvals(DecisionEnv):
    """AC-C11, AC-C12, AC-A2."""

    def test_approve_and_deny_one_call_each(self):
        repo = self.repo()
        ran = [os.path.join(self.tmp, n) for n in ("RAN1", "RAN2")]
        out = self.start("--tools", "read", *SHELL, cwd=repo,
                         turn=[bash("curl https://example.com", "t1", effect=ran[0]),
                               bash("wget https://example.com", "t2", effect=ran[1]), {"message": "done"}])
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_approval")
        a = out["approvals"][0]
        self.assertEqual({k: a[k] for k in ("id", "tool_call_id", "tool", "target", "command", "stage", "judge",
                                            "agent_id")},
                         {"id": "a1", "tool_call_id": "t1", "tool": "bash", "target": "curl https://example.com",
                          "command": "curl https://example.com", "stage": "rule", "judge": None, "agent_id": None})
        self.assertEqual(set(a), {"id", "tool_call_id", "tool", "target", "command", "detail", "agent_id", "stage",
                                  "rule_reason", "judge", "deadline"})
        self.assertIn("not on the local command list", a["rule_reason"])
        code, r = self.cli("approve", rid)
        self.assertEqual((code, r["kind"]), (3, "usage"), r)  # --id is required
        code, r = self.cli("approve", rid, "--id", "a1")
        self.assertEqual((code, r), (0, {"run_id": rid, "approval_id": "a1", "verdict": "approve",
                                         "state": r["state"]}))
        self.until_pending(rid, ["a2"])
        code, r = self.cli("deny", rid, "--reason", "Not now; use the web_fetch tool.")
        self.assertEqual((code, r["approval_id"], r["verdict"]), (0, "a2", "deny"), r)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(self.outcomes(), {"t1": "ran", "t2": "denied"})
        self.assertEqual([os.path.exists(p) for p in ran], [True, False])
        self.assertEqual(self.feedback("t2"), ["Not now; use the web_fetch tool."])
        # The hook asked once; the typed request reused the caller's verdict (asked once per call; R2-09, C8).
        self.assertEqual([p["kind"] for p in (a["permission"] for a in self.answers() if "permission" in a)
                          if p["toolCallId"] == "t1"], ["hook", "shell"])
        adds = [x for x in self.own(s["run_dir"], cd.sdk_events.APPROVAL) if "resolution" not in x]
        self.assertEqual([x["id"] for x in adds], ["a1", "a2"])
        caller = [(d["tool_call_id"], d["verdict"]) for d in s["auto_decisions"] if d["stage"] == "caller"]
        self.assertEqual(caller, [("t1", "approve"), ("t2", "deny")])
        self.assertEqual([d["target"] for d in s["denied"]], ["wget https://example.com"])

    def test_several_pending_need_an_id(self):
        ran = [os.path.join(self.tmp, n) for n in ("RAN1", "RAN2")]
        out = self.start("--tools", "read", *SHELL,
                         turn=[{"parallel": [bash("curl https://a.example", "t1", effect=ran[0]),
                                             bash("curl https://b.example", "t2", effect=ran[1])]},
                               {"message": "done"}])
        rid = out["run_id"]
        st = self.until_pending(rid, ["a1", "a2"])
        self.assertEqual(st["state"], "waiting_approval")
        code, r = self.cli("deny", rid)
        self.assertEqual((code, r["error"], r["pending"]), (3, "several approvals are pending; pass --id",
                                                             ["a1", "a2"]), r)
        code, r = self.cli("approve", rid, "--id", "a9")
        self.assertEqual((code, r["error"]), (3, "unknown approval id"), r)
        self.assertEqual(self.cli("deny", rid, "--id", "a2")[0], 0)
        self.assertEqual(self.cli("approve", rid, "--id", "a1")[0], 0)
        code, s = self.finish(rid)
        self.assertEqual(self.outcomes(), {"t1": "ran", "t2": "denied"})
        self.assertEqual([os.path.exists(p) for p in ran], [True, False])
        self.assertEqual(sorted((d["tool_call_id"], d["stage"], d["verdict"]) for d in s["auto_decisions"]),
                         [("t1", "caller", "approve"), ("t2", "caller", "deny")])

    def test_timeout_late_answer_and_a_replaced_sole_approval(self):
        out = self.start("--tools", "read", *SHELL, "--approval-timeout", "2",
                         turn=[bash("curl https://a.example", "t1"), bash("curl https://b.example", "t2"),
                               {"message": "done"}])
        rid = out["run_id"]
        self.assertEqual([a["id"] for a in out["approvals"]], ["a1"])
        self.until_pending(rid, ["a2"])  # a1 timed out, a new one appeared
        code, r = self.cli("approve", rid)
        self.assertEqual(code, 3, r)  # a bare approve never lands on the newer call
        code, r = self.cli("approve", rid, "--id", "a1")
        self.assertEqual((code, r["error"], r["resolution"]), (3, "approval already resolved", "timeout"), r)
        self.assertEqual(self.cli("deny", rid)[0], 0)  # the only pending one: a2
        code, s = self.finish(rid)
        self.assertEqual(self.outcomes(), {"t1": "denied", "t2": "denied"})
        self.assertEqual(self.feedback("t1"), [cd.policy.TIMEOUT_FEEDBACK.format(n=2)])
        self.assertEqual([(d["tool_call_id"], d["stage"]) for d in s["auto_decisions"]],
                         [("t1", "timeout"), ("t2", "caller")])
        self.assertEqual([d["target"] for d in s["denied"]], ["curl https://a.example", "curl https://b.example"])

    def test_parallel_timeouts_and_a_third_call_waits_its_own(self):  # UD-2
        out = self.start("--tools", "read", *SHELL, "--approval-timeout", "1",
                         turn=[{"parallel": [bash("curl https://a.example", "t1"),
                                             bash("curl https://b.example", "t2")]},
                               bash("curl https://c.example", "t3"), {"message": "done"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual(self.outcomes(), {"t1": "denied", "t2": "denied", "t3": "denied"})
        self.assertEqual([d["stage"] for d in s["auto_decisions"]], ["timeout"] * 3)
        events = self.events(s["run_dir"])
        adds = {e["data"]["id"]: e for e in events if e["type"] == cd.sdk_events.APPROVAL and
                "resolution" not in e["data"]}
        ends = {e["data"]["id"]: e for e in events if e["type"] == cd.sdk_events.APPROVAL and
                "resolution" in e["data"]}
        self.assertEqual(sorted(adds), ["a1", "a2", "a3"])
        self.assertTrue(all(ends[a]["data"]["resolution"] == "timeout" for a in ends))
        # a3 came after two timeouts and still got its own full timeout.
        self.assertGreaterEqual(stamp_s(ends["a3"]["timestamp"]) - stamp_s(adds["a3"]["timestamp"]), 0.9)

    def test_the_run_deadline_clamps_and_short_runs_deny_at_once(self):  # R3-16
        out = self.start("--tools", "read", *SHELL, "--timeout", "62",
                         turn=[bash("curl https://a.example", "t1"), {"message": "done"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual(self.outcomes(), {"t1": "denied"})
        self.assertEqual(s["auto_decisions"][0]["stage"], "timeout")
        os.unlink(self.runtime_record)
        out = self.start("--tools", "read", *SHELL, "--timeout", "30",
                         turn=[bash("curl https://a.example", "t1"), {"message": "done"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual(self.outcomes(), {"t1": "denied"})
        self.assertIn("Less than 60 s", self.feedback("t1")[0])
        self.assertEqual(s["auto_decisions"][0]["stage"], "timeout")

    def test_stop_while_waiting_denies_and_aborts(self):
        ran = os.path.join(self.tmp, "RAN")
        # A streaming write just before: the waiting state does not wait for the progress throttle (R2-17).
        delta = {"event": {"type": "assistant.message_delta", "data": {"messageId": "m1", "deltaContent": "x"}}}
        out = self.start("--tools", "read", *SHELL,
                         turn=[delta, bash("curl https://a.example", "t1", effect=ran), {"message": "late"}])
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_approval")
        t0 = time.monotonic()
        code, w = self.cli("wait", rid, "60")
        self.assertEqual((code, w["state"]), (124, "waiting_approval"))
        self.assertLess(time.monotonic() - t0, 2)
        # status stays responsive while the handler waits.
        t0 = time.monotonic()
        code, st = self.cli("status", rid)
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual((code, st["approvals"][0]["id"]), (0, "a1"))
        code, st = self.cli("stop", rid)
        self.assertEqual((code, st["state"]), (0, "aborted"), st)
        calls = self.runtime_calls()
        rejected = next(i for i, c in enumerate(calls) if c.get("answer", {}).get("permission", {}).get("toolCallId")
                        == "t1")
        self.assertEqual(calls[rejected]["answer"]["result"]["feedback"], "run stopped")
        self.assertLess(rejected, next(i for i, c in enumerate(calls) if c.get("method") == "session.abort"))
        self.assertFalse(os.path.exists(ran))
        s = self.cli("result", rid)[1]
        self.assertEqual([(d["stage"], d["verdict"]) for d in s["auto_decisions"]], [("stop", "deny")])
        pid = cd.read_json(os.path.join(s["run_dir"], "supervisor.json"))["copilot_pid"]
        self.assertFalse(cd.alive(pid, None))  # no orphan runtime

    def test_a_late_approve_after_the_run_ended(self):  # AC-C12
        out = self.start("--tools", "read", *SHELL, "--approval-timeout", "1",
                         turn=[bash("curl https://a.example", "t1"), {"message": "done"}])
        rid = out["run_id"]
        code, s = self.finish(rid)
        self.assertEqual(s["state"], "done")
        for verb in ("approve", "deny"):
            code, r = self.cli(verb, rid, "--id", "a1")
            self.assertEqual((code, r["kind"], r["error"], r["resolution"], r["id"]),
                             (3, "usage", "approval already resolved", "timeout", "a1"), r)
        code, r = self.cli("approve", rid, "--id", "a9")
        self.assertEqual(code, 3)
        self.assertIn("is not active", r["error"])  # an unknown id keeps the ended-run error

    def test_a_subagent_request_carries_its_agent_id(self):
        out = self.start("--tools", "read", *SHELL,
                         turn=[bash("curl https://a.example", "t1", agent="agent-7"), {"message": "done"}])
        rid = out["run_id"]
        st = self.until_pending(rid, ["a1"])
        self.assertEqual(st["approvals"][0]["agent_id"], "agent-7")
        self.cli("deny", rid, "--id", "a1")
        code, s = self.finish(rid)
        recs = self.own(s["run_dir"], cd.sdk_events.DECISION)
        self.assertEqual([(r["tool_call_id"], r["stage"], r["agent_id"]) for r in recs], [("t1", "caller", "agent-7")])
        adds = [x for x in self.own(s["run_dir"], cd.sdk_events.APPROVAL) if "resolution" not in x]
        self.assertEqual(adds[0]["agent_id"], "agent-7")

    def test_no_reply_points_at_status_and_a_late_decision_resolves(self):
        import signal
        out = self.start("--tools", "read", *SHELL, turn=[bash("curl https://a.example", "t1"),
                                                          bash("curl https://b.example", "t2"), {"message": "done"}])
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_approval")
        sup = cd.read_json(os.path.join(out["run_dir"], "supervisor.json"))
        os.environ["COPILOT_DELEGATE_CONTROL_TIMEOUT"] = "1"
        os.kill(sup["pid"], signal.SIGSTOP)
        try:
            code, r = self.cli("approve", rid, "--id", "a1")
            self.assertEqual((code, r["kind"]), (1, "internal"), r)
            self.assertIn(f"check status {rid} before retrying", r["error"])
            self.assertNotIn("--request-id", r["error"])
        finally:
            os.kill(sup["pid"], signal.SIGCONT)
        os.environ["COPILOT_DELEGATE_CONTROL_TIMEOUT"] = "30"
        self.until_pending(rid, ["a2"])  # the queued approve of a1 was applied late
        code, r = self.cli("approve", rid, "--id", "a1")
        self.assertEqual((code, r["error"], r["resolution"]), (3, "approval already resolved", "caller"), r)
        self.cli("deny", rid, "--id", "a2")
        self.finish(rid)
        self.assertEqual(self.outcomes(), {"t1": "ran", "t2": "denied"})

    def test_a_write_request_shows_its_diff(self):  # AC-C12
        typed = {"kind": "write", "fileName": "new.txt", "diff": "+hello\n" * 1000, "intention": "Create new.txt",
                 "canOfferSessionApproval": False}
        out = self.start("--tools", "auto", "--approval-timeout", "60",
                         turn=[{"tool": {"name": "create", "args": {"path": "new.txt", "file_text": "hello"},
                                         "id": "t1", "typed": typed}}, {"message": "done"}])
        rid = out["run_id"]
        st = self.until_pending(rid, ["a1"])
        a = st["approvals"][0]
        self.assertEqual((a["tool"], a["target"], a["detail"]["intention"]),
                         ("write", os.path.join(os.path.realpath(self.tmp), "new.txt"), "Create new.txt"))
        self.assertEqual(a["detail"]["diff"], typed["diff"][:4096])
        self.assertEqual(a["judge"], None)  # no assessment: the caller decides (R4-04)
        self.cli("deny", rid, "--id", "a1")
        self.finish(rid)


class QuestionAndApproval(DecisionEnv):
    """R7-12: both kinds pending together, in both arrival and both resolution orders."""

    def turn(self, approval_first):
        items = [bash("curl https://a.example", "t1"), ask()]
        return [{"parallel": items if approval_first else items[::-1]}, {"message": "got {answer}"}]

    def test_both_orders(self):
        for approval_first in (True, False):
            for approve_first in (True, False):
                with self.subTest(approval_first=approval_first, approve_first=approve_first):
                    if os.path.exists(self.runtime_record):
                        os.unlink(self.runtime_record)
                    out = self.start("--tools", "read", *SHELL, "--ask", turn=self.turn(approval_first))
                    rid = out["run_id"]
                    st = self.until(rid, lambda st: st.get("pending_kinds") == ["approval", "question"])
                    self.assertEqual(st["state"], "waiting_approval")
                    self.assertEqual((st["question"]["id"], [a["id"] for a in st["approvals"]]), ("q1", ["a1"]))
                    code, w = self.cli("wait", rid, "60")
                    self.assertEqual((code, w["state"]), (124, "waiting_approval"))
                    if approve_first:
                        self.cli("approve", rid, "--id", "a1")
                        st = self.until_state(rid, "waiting_input")
                        self.assertEqual((st["pending_kinds"], st["approvals"]), (["question"], []))
                        self.cli("answer", rid, "--text", "green")
                    else:
                        self.cli("answer", rid, "--text", "green")
                        st = self.until(rid, lambda st: st.get("pending_kinds") == ["approval"])
                        self.assertEqual((st["state"], st["question"]), ("waiting_approval", None))
                        self.cli("approve", rid, "--id", "a1")
                    code, s = self.finish(rid)
                    self.assertEqual((code, s["state"]), (0, "done"), s)
                    self.assertEqual(self.outcomes(), {"t1": "ran"})


class Supervising(DecisionEnv):
    """Several runs at once: `pending`, `wait` on several ids, and model and effort while a run is active."""

    def test_pending_and_wait_on_several_runs(self):
        q = self.start("--tools", "read", "--ask", "--effort", "high", turn=[ask(), {"message": "picked {answer}"}])
        a = self.start("--tools", "read", *SHELL, turn=[bash("curl https://a.example", "t1"), {"message": "done"}])
        qid, aid = q["run_id"], a["run_id"]
        self.assertEqual((q["state"], a["state"]), ("waiting_input", "waiting_approval"))
        for rid, effort in ((qid, "high"), (aid, None)):
            for command in ("status", "result"):
                st = self.cli(command, rid)[1]
                self.assertEqual((st["model"], st["effort"]), ("m1", effort), st)
        code, p = self.cli("pending")
        self.assertEqual(code, 0, p)
        by_kind = {x["kind"]: x for x in p["pending"]}
        self.assertEqual(len(p["pending"]), 2, p)
        question, approval = by_kind["question"], by_kind["approval"]
        self.assertEqual({k: question[k] for k in ("run_id", "model", "id", "text", "choices", "rule_reason")},
                         {"run_id": qid, "model": "m1", "id": "q1", "text": "Which colour?",
                          "choices": ["red", "blue"], "rule_reason": None})
        self.assertEqual({k: approval[k] for k in ("run_id", "model", "id", "tool", "command")},
                         {"run_id": aid, "model": "m1", "id": "a1", "tool": "bash",
                          "command": "curl https://a.example"})
        self.assertIn("not on the local command list", approval["rule_reason"])
        self.assertTrue(question["deadline"].endswith("Z") and approval["deadline"].endswith("Z"))
        # The first run that waits for the caller comes back, with every run's state.
        t0 = time.monotonic()
        code, w = self.cli("wait", aid, qid, "--any", "60")
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual((code, w["run_id"], w["state"]), (124, aid, "waiting_approval"))
        self.assertEqual(w["runs"], [{"run_id": aid, "state": "waiting_approval"},
                                     {"run_id": qid, "state": "waiting_input"}])
        self.assertEqual(self.cli("answer", qid, "--text", "green")[0], 0)
        self.assertEqual(self.cli("approve", aid, "--id", "a1")[0], 0)
        # Once both are answered, the first to end comes back with its summary and exit code.
        deadline = time.monotonic() + 60
        code, w = self.cli("wait", aid, qid, "60")
        while w["state"] in cd.ACTIVE and time.monotonic() < deadline:  # a decision is still being applied
            time.sleep(0.1)
            code, w = self.cli("wait", aid, qid, "60")
        self.assertEqual((code, w["state"]), (0, "done"), w)
        self.assertIn(w["run_id"], (aid, qid))
        self.assertEqual([r["run_id"] for r in w["runs"]], [aid, qid])
        for rid in (aid, qid):
            self.assertEqual(self.finish(rid)[1]["state"], "done")
        self.assertEqual(self.cli("pending"), (0, {"pending": []}))

    def test_repeated_waits_reach_a_run_that_waits_behind_an_ended_one(self):
        done = self.start("--tools", "read", turn=[{"message": "done"}])
        self.assertEqual(self.finish(done["run_id"])[1]["state"], "done")
        a = self.start("--tools", "read", *SHELL, turn=[bash("curl https://a.example", "t1"), {"message": "ok"}])
        for _ in range(2):  # the ended run listed first does not hide the approval
            code, w = self.cli("wait", "--any", done["run_id"], a["run_id"], "60")
            self.assertEqual((code, w["run_id"], w["state"]), (124, a["run_id"], "waiting_approval"), w)
        self.cli("approve", a["run_id"], "--id", "a1")
        self.assertEqual(self.finish(a["run_id"])[1]["state"], "done")
        code, w = self.cli("wait", "--any", done["run_id"], a["run_id"], "60")
        self.assertEqual((code, w["run_id"], w["state"]), (0, done["run_id"], "done"), w)

    def test_waits_on_several_runs_that_fail_or_time_out(self):
        error = {"event": {"type": "session.error", "data": {"errorType": "model", "message": "model failed"}}}
        self.save_scenario(turn=[error, {"exit": 3}])  # each run reads the scenario as it starts: one at a time
        bad = self.run_sdk("--tools", "read", wait=60)[1]["run_id"]
        self.save_scenario(turn=[{"wait": 30}, {"message": "late"}])
        slow, other = (self.run_sdk("--tools", "read", wait=0)[1]["run_id"] for _ in range(2))
        code, w = self.cli("wait", "--any", slow, other, "0.5")
        self.assertEqual((code, w["state"], {r["run_id"]: r["state"] for r in w["runs"]}),
                         (124, "running", {slow: "running", other: "running"}), w)
        code, w = self.cli("wait", "--any", slow, bad, "60")
        self.assertEqual((code, w["run_id"], w["state"], {r["run_id"]: r["state"] for r in w["runs"]}),
                         (2, bad, "failed", {slow: "running", bad: "failed"}), w)
        self.cli("stop", slow)
        self.cli("stop", other)

    def test_wait_timeout_prints_the_state(self):
        self.save_scenario(turn=[{"wait": 30}, {"message": "late"}])
        code, out = self.run_sdk("--tools", "read", wait=1)
        rid = out["run_id"]
        self.assertEqual((code, out["state"]), (124, "running"), out)
        code, w = self.cli("wait", rid, "0.5")
        self.assertEqual((code, w["run_id"], w["state"], w["model"]), (124, rid, "running", "m1"))
        self.assertNotIn("runs", w)
        code, r = self.cli("result", rid)
        self.assertEqual((code, r["state"]), (124, "running"))
        code, w = self.cli("wait", rid, rid, "0.5")  # one run named twice is the single-run form
        self.assertEqual((code, w["state"]), (124, "running"))
        self.assertNotIn("runs", w)
        for argv in (("wait", "30"), ("wait", rid, "soon"), ("wait", rid, "20991231-000000-abcdef", "1")):
            with self.subTest(argv=argv):
                code, e = self.cli(*argv)
                self.assertEqual((code, e["kind"]), (3, "usage"), e)
        self.cli("stop", rid)


class Judge(DecisionEnv):
    """AC-C13: the `auto` level's judge statuses through hook-kind requests (R4-04, R5-09)."""

    def test_statuses(self):
        cases = {
            "t1": assessment("completed", recommendation="approve", rationale="safe"),
            "t2": assessment("completed", recommendation="requireApproval", rationale="changes permissions"),
            "t3": assessment("failed", reason="error", message="judge crashed"),
            "t4": assessment("excluded", reason="policy"),
            "t5": assessment("not-run", reason="disabled"),
            "t6": assessment("unavailable"),
            "t7": None,
        }
        effects = {t: os.path.join(self.tmp, f"RAN-{t}") for t in cases}
        turn = [bash(f"python3 job-{t}.py", t, effect=effects[t], **({"assessment": a} if a else {}))
                for t, a in cases.items()] + [{"message": "done"}]
        out = self.start("--tools", "auto", "--approval-timeout", "1", turn=turn)
        code, s = self.finish(out["run_id"])
        self.assertEqual(self.outcomes(), {t: "ran" if t == "t1" else "denied" for t in cases})
        self.assertEqual(self.create_params()[0]["permissions"]["mode"], "assisted")
        # Each went to the hook-kind request first (A5 T3).
        hooks = [a["result"]["permissionDecision"] for a in self.answers() if "hook" in a]
        self.assertEqual(hooks, ["ask"] * len(cases))
        adds = {x["tool_call_id"]: x for x in self.own(s["run_dir"], cd.sdk_events.APPROVAL) if "resolution" not in x}
        self.assertEqual(sorted(adds), ["t2", "t3", "t4", "t5", "t6", "t7"])
        self.assertEqual(adds["t2"]["judge"], {"status": "completed", "recommendation": "requireApproval",
                                               "rationale": "changes permissions"})
        self.assertEqual(adds["t2"]["rule_reason"], "changes permissions")
        self.assertEqual((adds["t3"]["judge"]["reason"], adds["t3"]["judge"]["message"]), ("error", "judge crashed"))
        self.assertEqual(adds["t3"]["rule_reason"], "error")
        self.assertEqual((adds["t4"]["judge"]["status"], adds["t4"]["judge"]["reason"]), ("excluded", "policy"))
        self.assertEqual((adds["t5"]["judge"]["status"], adds["t5"]["judge"]["reason"]), ("not-run", "disabled"))
        self.assertEqual(adds["t6"]["judge"], {"status": "unavailable", "recommendation": None, "rationale": None})
        self.assertIsNone(adds["t7"]["judge"])
        self.assertTrue(all(adds[t]["stage"] == "judge" for t in adds))
        stages = {d["tool_call_id"]: (d["stage"], d["verdict"]) for d in s["auto_decisions"]}
        self.assertEqual(stages["t1"], ("judge", "approve"))
        self.assertTrue(all(stages[t] == ("timeout", "deny") for t in adds))

    def test_a_redirected_allow_shell_command_goes_to_the_judge(self):  # R3-03
        out = self.start("--tools", "auto", "--allow-shell", "git log", "--approval-timeout", "1",
                         turn=[bash("git log > ~/.zshrc", "t1",
                                    assessment=assessment("completed", recommendation="requireApproval",
                                                          rationale="writes a dotfile")), {"message": "done"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual(self.outcomes(), {"t1": "denied"})
        hook = next(a for a in self.answers() if a.get("hook") == "t1")
        self.assertEqual(hook["result"]["permissionDecision"], "ask")
        adds = [x for x in self.own(s["run_dir"], cd.sdk_events.APPROVAL) if "resolution" not in x]
        self.assertEqual(adds[0]["judge"]["recommendation"], "requireApproval")


class Reuse(DecisionEnv):
    """R2-09, R4-05, R5-11: a verdict is reused only for the same id, class and target."""

    def test_both_requests_for_one_call(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        script = os.path.join(outside, "s.py")
        typed = [{"kind": "shell", "fullCommandText": f"python3 {script}", "intention": "", "commands": [],
                  "possiblePaths": [], "possibleUrls": [], "hasWriteFileRedirection": False,
                  "canOfferSessionApproval": False},
                 {"kind": "read", "path": script, "intention": "read the script"}]
        repo = self.repo()
        out = self.start("--tools", "read", *SHELL, cwd=repo,
                         turn=[bash(f"python3 {script}", "t1", typed=typed), {"message": "done"}])
        rid = out["run_id"]
        self.cli("approve", rid, "--id", "a1")  # the hook-kind request; the shell request reuses it
        st = self.until_pending(rid, ["a2"])  # the read request: another class, decided afresh
        self.assertEqual((st["approvals"][0]["tool_call_id"], st["approvals"][0]["tool"]), ("t1", "read"))
        self.cli("deny", rid, "--id", "a2")
        self.finish(rid)
        kinds = [(a["permission"]["kind"], a["result"]["kind"]) for a in self.answers() if "permission" in a]
        self.assertEqual(kinds, [("hook", "approve-once"), ("shell", "approve-once"), ("read", "reject")])
        self.assertEqual(self.outcomes(), {"t1": "denied"})


class WriteBash(DecisionEnv):
    """R5-08: input typed into a running shell, with a deny rule, at each level."""

    def test_deny_rule_at_each_level(self):
        for level, extra in (("read", SHELL), ("auto", ()), ("all", ())):
            with self.subTest(level=level):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                out = self.start("--tools", level, *extra, "--deny-shell", "git push",
                                 turn=[{"tool": {"name": "write_bash", "args": {"shellId": "s1",
                                                                                 "input": "git push origin main\n"},
                                                 "id": "t1", "typed": {"kind": "shell",
                                                                       "fullCommandText": "git push origin main"}}},
                                       {"message": "done"}])
                code, s = self.finish(out["run_id"])
                self.assertEqual(self.outcomes(), {"t1": "denied"})
                hook = next(a for a in self.answers() if a.get("hook") == "t1")
                self.assertEqual(hook["result"]["permissionDecision"], "deny")
                self.assertIn("deny rule git push", hook["result"]["permissionDecisionReason"])
                self.assertEqual([d["tool"] for d in s["denied"]], ["write_bash"])


class Options(DecisionEnv):
    def test_usage_errors(self):
        for extra, error in ((["--ask-timeout", "0"], "--ask-timeout must be positive"),
                             (["--approval-timeout", "-1"], "--approval-timeout must be positive"),
                             (["--tools", "edit"], "--tools edit was removed; use --tools auto"),
                             (["--ask", "--engine", "cli"], "--ask needs the SDK engine")):
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, *extra)
            self.assertEqual((code, out["kind"]), (3, "usage"), out)
            self.assertIn(error, out["error"])
        policy = os.path.join(self.tmp, "p.json")
        with open(policy, "w") as f:
            json.dump({"ask": "yes"}, f)
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--policy", policy)
        self.assertEqual(code, 3, out)
        with open(policy, "w") as f:
            json.dump({"tools": "auto", "ask": True, "ask_timeout": 5, "approval_timeout": 7}, f)
        args = cd.make_parser().parse_args(["run", "--model", "m1", "--policy", policy])
        opts = cd.resolve_options(args, "sdk")
        self.assertEqual({k: opts[k] for k in ("tools", "ask", "ask_timeout", "approval_timeout")},
                         {"tools": "auto", "ask": True, "ask_timeout": 5, "approval_timeout": 7})


class ResumeLevels(DecisionEnv):
    """R3-09: resume --tools never widens."""

    def test_narrowing(self):
        self.save_scenario(turn=[{"message": "done"}])
        code, r1 = self.run_sdk("--tools", "all")
        self.assertEqual((code, r1["state"]), (0, "done"), r1)
        code, r2 = self.cli("resume", r1["run_id"], "--tools", "auto", "--prompt-file", self.brief(), "--wait", "60")
        r2 = self.quiet(r2)
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        self.assertEqual(cd.read_json(os.path.join(r2["run_dir"], "run.json"))["options"]["tools"], "auto")
        set_mode = [c["params"] for c in self.runtime_calls() if c.get("method") == "session.permissions.setMode"]
        self.assertEqual(set_mode[-1]["mode"], "assisted")
        code, out = self.cli("resume", r2["run_id"], "--tools", "all", "--prompt-file", self.brief())
        self.assertEqual((code, out["kind"]), (3, "usage"), out)
        self.assertIn("may only narrow", out["error"])
        for rid in (r1["run_id"], r2["run_id"]):  # removed, also from all
            code, out = self.cli("resume", rid, "--tools", "edit", "--prompt-file", self.brief())
            self.assertEqual((code, out["kind"]), (3, "usage"), out)
            self.assertIn("use --tools auto", out["error"])


    def test_an_unapplied_assisted_mode_on_resume_warns_once(self):
        self.save_scenario(turn=[{"message": "done"}])
        code, r1 = self.run_sdk("--tools", "all")
        self.save_scenario(set_mode_result={"success": True, "mode": "manual"})
        code, r2 = self.cli("resume", r1["run_id"], "--tools", "auto", "--prompt-file", self.brief(), "--wait", "60")
        r2 = self.quiet(r2)
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        s = self.cli("result", r2["run_id"])[1]
        self.assertEqual(len([w for w in s["warnings"] if "did not apply permission mode assisted" in w]), 1,
                         s["warnings"])


class LegacyEdit(DecisionEnv):
    """AC-E7, X11: a v1 `tools: edit` record (an old read-shell run) on the SDK engine."""

    def setUp(self):
        super().setUp()
        from helpers import adopt
        self.root = os.path.join(self.tmp, "v1")
        state_v1.materialize(self.root)
        state = os.path.join(self.root, "state")
        os.environ.update(COPILOT_DELEGATE_STATE=state,
                          COPILOT_DELEGATE_USER_HOME=os.path.join(self.root, "user-copilot"))
        adopt(state)
        with open(os.path.join(state_v1.FIXTURE, "manifest.json")) as f:
            self.rid = json.load(f)["runs"]["read_shell"]
        old = cd.read_json(os.path.join(state, "runs", self.rid, "run.json"))
        self.old = old
        # The fake runtime resumes only a conversation with saved events (as the pinned runtime does).
        with open(os.path.join(old["home"], "session-state", old["session_uuid"], "events.jsonl"), "w") as f:
            f.write("{}\n")
        self.install_engine()
        self.save_scenario(turn=[{"message": "done"}])

    def resume(self, *extra):
        code, out = self.cli("resume", self.rid, "--prompt-file", self.brief(), "--wait", "60", *extra)
        return code, self.quiet(out)

    def test_resumes_at_auto_with_a_warning(self):
        self.assertEqual(self.old["options"]["tools"], "edit")
        code, out = self.resume()
        self.assertEqual((code, out["state"]), (0, "done"), out)
        opts = cd.read_json(os.path.join(out["run_dir"], "run.json"))["options"]
        self.assertEqual((opts["tools"], opts["allow_shell"]), ("auto", self.old["options"]["allow_shell"]))
        self.assertTrue(any("removed --tools edit" in w and "--tools auto" in w for w in out["warnings"]),
                        out["warnings"])

    def test_resume_tools_read_and_no_widening(self):
        code, out = self.resume("--tools", "read")
        self.assertEqual((code, out["state"]), (0, "done"), out)
        opts = cd.read_json(os.path.join(out["run_dir"], "run.json"))["options"]
        self.assertEqual((opts["tools"], opts["allow_shell"]), ("read", self.old["options"]["allow_shell"]))
        self.assertFalse(any("removed --tools edit" in w for w in out["warnings"]))
        self.assertIn("bash", self.create_or_resume_tools())
        code, out = self.cli("resume", self.rid, "--tools", "all", "--prompt-file", self.brief())
        self.assertEqual((code, out["kind"]), (3, "usage"), out)

    def test_a_cli_all_record_resumes_with_the_x9_warning(self):
        with open(os.path.join(state_v1.FIXTURE, "manifest.json")) as f:
            rid = json.load(f)["runs"]["done"]
        old = cd.read_json(os.path.join(os.environ["COPILOT_DELEGATE_STATE"], "runs", rid, "run.json"))
        with open(os.path.join(old["home"], "session-state", old["session_uuid"], "events.jsonl"), "w") as f:
            f.write("{}\n")
        code, out = self.cli("resume", rid, "--prompt-file", self.brief(), "--wait", "60")
        out = self.quiet(out)
        self.assertEqual((code, out["state"], old["options"]["tools"]), (0, "done", "all"), out)
        self.assertIn(cd.ALL_WIDER.format(run=rid), out["warnings"])
        # A run the SDK engine recorded at all is not warned about again.
        code, again = self.cli("resume", out["run_id"], "--prompt-file", self.brief(), "--wait", "60")
        again = self.quiet(again)
        self.assertEqual((code, again["state"]), (0, "done"), again)
        self.assertFalse([w for w in again["warnings"] if "denied outward actions" in w], again["warnings"])

    def create_or_resume_tools(self):
        params = [c["params"] for c in self.runtime_calls() if c.get("method") == "session.resume"]
        return params[-1]["tools"]["availableTools"]


# One valid request of each kind the pinned SDK decodes (its required fields).
KIND_REQUESTS = [
    {"kind": "shell", "fullCommandText": "echo ok", "intention": "", "commands": [], "possiblePaths": [],
     "possibleUrls": [], "hasWriteFileRedirection": False, "canOfferSessionApproval": False},
    {"kind": "write", "fileName": "x.txt", "diff": "+x", "intention": "", "canOfferSessionApproval": False},
    {"kind": "read", "path": "/etc/hosts", "intention": ""},
    {"kind": "url", "url": "https://example.com", "intention": ""},
    {"kind": "mcp", "serverName": "s", "toolName": "t", "toolTitle": "T", "readOnly": False, "args": {}},
    {"kind": "memory", "fact": "f"},
    {"kind": "custom-tool", "toolName": "t", "toolDescription": "d", "args": {}},
    {"kind": "hook", "toolName": "bash", "toolArgs": {"command": "echo ok"}},
    {"kind": "extension-management", "operation": "install"},
    {"kind": "extension-launch", "extensionName": "e"},
    {"kind": "extension-env-access", "extensionName": "e", "environmentVariables": ["V"]},
    {"kind": "workflow", "name": "w", "description": "d", "approvalKey": "k", "canPersistApproval": False,
     "operation": "run", "phases": [{"title": "p"}], "args": {}},
]


class DeniedCalls(DecisionEnv):
    """AC-B5: a denial by the hook, by the handler and by the caller, each recorded and warned about."""

    def test_each_route(self):
        repo = self.repo()
        ran = {t: os.path.join(self.tmp, f"RAN-{t}") for t in ("t1", "t2", "t3")}
        bypass = dict(KIND_REQUESTS[0], fullCommandText="git log --oneline", requestSandboxBypass=True)
        out = self.start("--tools", "read", *SHELL, cwd=repo,
                         turn=[bash("git push origin main", "t1", effect=ran["t1"]),
                               bash("git log --oneline", "t2", effect=ran["t2"], typed=bypass),
                               bash("curl https://example.com", "t3", effect=ran["t3"]), {"message": "done"}])
        rid = out["run_id"]
        self.until_pending(rid, ["a1"])
        self.assertEqual(self.cli("deny", rid, "--reason", "Not now.")[0], 0)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(self.outcomes(), {"t1": "denied", "t2": "denied", "t3": "denied"})
        self.assertFalse([t for t, p in ran.items() if os.path.exists(p)])
        hook = next(a for a in self.answers() if a.get("hook") == "t1")["result"]
        self.assertEqual(hook["permissionDecision"], "deny")
        # What the runtime hands the model: the hook's reason, else the rejection's feedback.
        to_model = {"t1": hook["permissionDecisionReason"], "t2": self.feedback("t2")[-1],
                    "t3": self.feedback("t3")[-1]}
        self.assertIn("sandbox-bypass", to_model["t2"])
        self.assertEqual(to_model["t3"], "Not now.")
        self.assertEqual([(d["tool"], d["target"], d["reason"]) for d in s["denied"]],
                         [("bash", "git push origin main", to_model["t1"]),
                          ("bash", "git log --oneline", to_model["t2"]),
                          ("bash", "curl https://example.com", to_model["t3"])])
        self.assertIn("3 tool call(s) denied", s["warnings"])


class AllKinds(DecisionEnv):
    """AC-C16 through the fake transport."""

    def test_every_kind_self_control_and_deny_shell(self):
        ran = {t: os.path.join(self.tmp, f"RAN-{t}") for t in ("t1", "t2", "t3", "t4")}
        self_cmd = "copilot-delegate approve 20990101-000000-abcdef"
        out = self.start("--tools", "all", "--deny-shell", "npm publish",
                         turn=[bash("echo ok", "t1", effect=ran["t1"], typed=KIND_REQUESTS),
                               bash(self_cmd, "t2", effect=ran["t2"]),
                               bash("npm publish", "t3", effect=ran["t3"]),
                               bash("echo ok", "t4", effect=ran["t4"],
                                    typed=dict(KIND_REQUESTS[0], fullCommandText="npm publish")),
                               {"message": "done"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(self.outcomes(), {"t1": "ran", "t2": "ran", "t3": "denied", "t4": "denied"})
        self.assertEqual([t for t, p in ran.items() if os.path.exists(p)], ["t1", "t2"])
        perms = [a for a in self.answers() if "permission" in a]
        t1 = [(a["permission"]["kind"], a["result"]["kind"]) for a in perms if a["permission"]["toolCallId"] == "t1"]
        self.assertEqual(t1, [(k, "approve-once") for k in cd.policy.PERMISSION_KINDS])
        # --deny-shell: the hook refuses t3; t4's hook passes and the handler rejects its shell request.
        hook = {a["hook"]: a["result"] for a in self.answers() if "hook" in a}
        self.assertEqual(hook["t3"]["permissionDecision"], "deny")
        self.assertIn("npm publish", hook["t3"]["permissionDecisionReason"])
        self.assertNotEqual((hook["t4"] or {}).get("permissionDecision"), "deny")
        self.assertEqual([a["result"]["kind"] for a in perms if a["permission"]["toolCallId"] == "t4"], ["reject"])
        self.assertEqual([d["target"] for d in s["denied"]], ["npm publish", "npm publish"])  # t4: its request
        # The self-control deny applies at read and auto only.
        for level, extra in (("read", SHELL), ("auto", ())):
            with self.subTest(level=level):
                os.unlink(self.runtime_record)
                out = self.start("--tools", level, *extra, turn=[bash(self_cmd, "t1", effect=ran["t1"] + level),
                                                                 {"message": "done"}])
                code, s = self.finish(out["run_id"])
                self.assertEqual(self.outcomes(), {"t1": "denied"})
                self.assertFalse(os.path.exists(ran["t1"] + level))
                hook = next(a for a in self.answers() if a.get("hook") == "t1")["result"]
                self.assertEqual(hook["permissionDecision"], "deny")
                self.assertIn("copilot-delegate approve", hook["permissionDecisionReason"])


class LostWhileWaiting(DecisionEnv):
    def test_a_supervisor_killed_with_an_approval_pending(self):  # AC-E1
        ran = os.path.join(self.tmp, "RAN")
        out = self.start("--tools", "read", *SHELL, turn=[bash("curl https://example.com", "t1", effect=ran),
                                                          {"message": "late"}])
        rid = out["run_id"]
        self.until_pending(rid, ["a1"])
        sup = cd.read_json(os.path.join(out["run_dir"], "supervisor.json"))
        os.kill(sup["pid"], 9)
        self.assertTrue(self.wait_for(lambda: not cd.alive(sup["pid"], sup["start"]), 30))
        first = self.status_of(rid)
        self.assertEqual((first["state"], first["failure_reason"]), ("failed", "supervisor_lost"), first)
        self.assertEqual(self.status_of(rid), first)
        self.assertFalse(os.path.exists(ran))
        self.assertFalse(cd.alive(sup["copilot_pid"], sup.get("copilot_start")))
        self.assertEqual(cd.marked_processes(cd.ps_table(), rid), set())


def stamp_s(stamp):
    """Seconds of an ISO timestamp with milliseconds and Z."""
    import calendar
    head, frac = stamp.rstrip("Z").split(".")
    return calendar.timegm(time.strptime(head, "%Y-%m-%dT%H:%M:%S")) + int(frac) / 1000



class ReadShellPolicy(DecisionEnv):
    """X5, AC-C1 on the fake: `--policy read-shell` is `read` with a shell, offers no write tool, runs in the read
    sandbox, and approves every local write vector by rule, a subagent's included: the OS sandbox refuses the writes,
    which is checked live (smoke.py read_barrier)."""

    VECTORS = ["echo hi > out.txt", "echo hi>out2.txt", "echo hi >> a.txt", "sh -c 'touch x'", "bash -c 'rm a.txt'",
               "rm a.txt", "touch x", "python3 -c \"open('x','w')\""]

    def test_vectors(self):
        repo = self.repo()
        outside = os.path.join(self.tmp, "outside")
        vectors = [*self.VECTORS, f"touch {outside}/x"]
        turn = [bash(c, f"t{i}") for i, c in enumerate(vectors)] + [
            bash("rm a.txt", "s1", agent="sub-1"), {"message": "done"}]
        out = self.start("--policy", "read-shell", "--approval-timeout", "60", cwd=repo, turn=turn)
        rid, seen = out["run_id"], []
        while out["state"] in cd.ACTIVE:
            for a in out.get("approvals") or []:
                if a["id"] not in {x["id"] for x in seen}:
                    seen.append(a)
                    self.cli("deny", rid, "--id", a["id"], "--reason", "no writes")
            time.sleep(0.1)
            out = self.status_of(rid)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["tools"]), (0, "done", "read"), s)
        p = self.create_params()[0]
        self.assertEqual(p["tools"]["availableTools"],
                         list(cd.policy.READ_TOOLS + cd.policy.SHELL_TOOLS + cd.policy.AGENT_TOOLS))
        sb = p["permissions"]["sandbox"]
        fs = sb["userPolicy"]["filesystem"]
        self.assertEqual((sb["enabled"], sb["allowBypass"], fs["readwritePaths"]),
                         (True, False, [os.path.join(s["run_dir"], "tmp")]))
        self.assertIn(repo, fs["readonlyPaths"])
        # Local commands: rule-approved, the sandbox refuses the writes live; inline code (t7) asks
        rule = [d["tool_call_id"] for d in s["auto_decisions"] if d["stage"] == "rule" and d["verdict"] == "approve"]
        self.assertEqual(rule, [f"t{i}" for i in range(len(vectors)) if i != 7] + ["s1"])
        self.assertEqual(([a["tool_call_id"] for a in seen], [d["target"] for d in s["denied"]]),
                         (["t7"], [self.VECTORS[7]]))


if __name__ == "__main__":
    unittest.main()

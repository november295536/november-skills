"""The caller's decisions: ask_user questions and pending approvals resolved by `decide`, the waiting states in `wait`
and `status`, and the `auto` level's judge, end to end through tests/fake_runtime.py."""
from sdk_helpers import cd  # noqa: F401 (first: offline guard)

import os
import time
import unittest

from test_sdk_runs import SdkRunEnv

FALLBACK = cd.policy.FALLBACK_ANSWER


def bash(command, tcid, **extra):
    return {"tool": {"name": "bash", "args": {"command": command}, "id": tcid, **extra}}


def ask(question="Which colour?", choices=("red", "blue"), **extra):
    return {"ask": {"question": question, "choices": list(choices), **extra}}


def assessment(status, **fields):
    return {"status": status, **fields}


class DecisionEnv(SdkRunEnv):
    def setUp(self):
        super().setUp()
        self.save_scenario(judge=None)  # calls without an assessment of their own reach the caller

    def start(self, *extra, turn, cwd=None, decision=None, **scenario):
        """Start a run and wait until it ends or waits for the caller; `decision`: the caller's timeout (s)."""
        if decision is not None:
            os.environ["COPILOT_DELEGATE_DECISION_TIMEOUT"] = str(decision)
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
    """ask_user questions through `decide`: answers, choices, timeouts, the cap, and a stop or interrupt."""

    def test_answer_by_text_at_read_and_auto(self):
        for level in ("read", "auto"):
            with self.subTest(level=level):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                out = self.start("--tools", level, turn=[ask(), {"message": "picked {answer}"}])
                rid = out["run_id"]
                self.assertEqual(out["state"], "waiting_input", out)
                # wait and status return at once (exit 124).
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
                code, st = self.cli("status", rid)
                self.assertEqual((code, st["state"], st["question"]["id"]), (124, "waiting_input", "q1"))
                self.assertEqual(st["progress"]["phase"], "waiting_input")
                self.assertIn("question", [e["kind"] for e in st["events"]])
                code, a = self.cli("decide", rid, "q1", "answer", "green")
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

    def test_a_choice_a_wrong_id_and_resolved(self):
        out = self.start("--tools", "read",
                         turn=[ask(), bash("curl https://example.com", "t1"), {"message": "picked {answer}"}])
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_input")
        code, r = self.cli("decide", rid, "q9", "answer", "red")
        self.assertEqual((code, r["error"]), (3, "unknown question id"), r)
        for argv in (("q1", "approve"), ("q1", "deny"), ("a1", "answer", "red"), ("q1", "answer"),
                     ("q1", "answer", " "), ("x1", "approve"), ("q1", "maybe")):
            code, r = self.cli("decide", rid, *argv)
            self.assertEqual((code, r["kind"]), (3, "usage"), argv)
        self.assertEqual(self.status_of(rid)["state"], "waiting_input")  # still pending after the refusals
        code, r = self.cli("decide", rid, "q1", "answer", "blue")  # a listed choice is answered as that choice
        self.assertEqual((code, r["question_id"]), (0, "q1"), r)
        self.until_state(rid, "waiting_approval")
        code, r = self.cli("decide", rid, "q1", "answer", "red")
        self.assertEqual((code, r["error"], r["resolution"]), (3, "question already resolved", "caller"), r)
        self.cli("decide", rid, "a1", "deny")
        code, s = self.finish(rid)
        self.assertEqual(self.user_inputs()[0]["result"], {"answer": "blue", "wasFreeform": False})
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), "picked blue")
        code, r = self.cli("decide", rid, "q1", "answer", "late")
        self.assertEqual(code, 3, r)

    def test_a_choice_only_question_refuses_other_text(self):
        out = self.start("--tools", "auto", turn=[ask(allowFreeform=False), {"message": "picked {answer}"}])
        rid = out["run_id"]
        code, r = self.cli("decide", rid, "q1", "answer", "green")
        self.assertEqual((code, r["error"]), (3, "q1 takes one of its choices: red, blue"), r)
        self.assertEqual(self.cli("decide", rid, "q1", "answer", "red")[0], 0)
        code, s = self.finish(rid)
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), "picked red")

    def test_an_answer_from_stdin(self):
        import io
        from unittest import mock
        out = self.start("--tools", "auto", turn=[ask(), {"message": "picked {answer}"}])
        rid = out["run_id"]
        with mock.patch("sys.stdin", io.StringIO("green, with\na note")):
            code, r = self.cli("decide", rid, "q1", "answer", "-")
        self.assertEqual((code, r["question_id"]), (0, "q1"), r)
        code, s = self.finish(rid)
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), "picked green, with\na note")

    def test_a_choice_from_stdin_ends_with_a_newline(self):
        import io
        from unittest import mock
        out = self.start("--tools", "auto", turn=[ask(allowFreeform=False), {"message": "picked {answer}"}])
        with mock.patch("sys.stdin", io.StringIO("blue\n")):
            code, r = self.cli("decide", out["run_id"], "q1", "answer", "-")
        self.assertEqual((code, r["question_id"]), (0, "q1"), r)
        code, s = self.finish(out["run_id"])
        self.assertEqual(s["questions"][0]["answer"], "blue")

    def test_ask_timeout_then_later_questions_at_once(self):
        out = self.start("--tools", "auto",
                         decision=1, turn=[ask(), ask("Second?"), {"message": "got {answer}"}])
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
        out = self.start("--tools", "auto", turn=[ask(f"Q{i}?") for i in range(1, 7)] + [{"message": "ok"}])
        rid = out["run_id"]
        for i in range(1, 6):
            st = self.until(rid, lambda st, i=i: (st.get("question") or {}).get("id") == f"q{i}")
            self.assertEqual(self.cli("decide", rid, f"q{i}", "answer", f"a{i}")[0], 0)
            del st
        code, s = self.finish(rid)
        self.assertEqual([q["answered_by"] for q in s["questions"]], ["caller"] * 5 + ["auto"])
        self.assertEqual(s["questions"][5]["answer"], FALLBACK)

    def test_stop_resolves_a_pending_question_first(self):
        out = self.start("--tools", "auto", turn=[ask(), {"message": "late"}])
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_input")
        code, st = self.cli("stop", rid)
        self.assertEqual((code, st["state"]), (0, "aborted"), st)
        calls = self.runtime_calls()
        answered = next(i for i, c in enumerate(calls) if "user_input" in c.get("answer", {}))
        self.assertEqual(calls[answered]["answer"]["result"], {"answer": FALLBACK, "wasFreeform": True})
        self.assertLess(answered, next(i for i, c in enumerate(calls) if c.get("method") == "session.abort"))
        s = self.cli("status", rid)[1]
        self.assertEqual((s["state"], s["failure_reason"]), ("aborted", "aborted"))
        self.assertEqual(s["questions"][0]["answered_by"], "timeout")
        ends = [q for q in self.own(s["run_dir"], cd.sdk_events.QUESTION) if "answered_by" in q]
        self.assertEqual([(q["answered_by"], q["resolution"]) for q in ends], [("timeout", "stop")])

    def test_interrupt_answers_a_question_queued_behind_another(self):
        # Two questions at once: the second waits behind the first. The interrupt answers both; the queued one
        # registers no question, and the continuation can ask again.
        out = self.start("--tools", "auto",
                         turns=[[{"parallel": [ask("First?"), ask("Second?")]}, {"wait": 30}],
                                [ask("Again?"), {"message": "got {answer}"}]], turn=None)
        rid = out["run_id"]
        self.assertEqual(out["question"]["id"], "q1")
        code, r = self.cli("send", rid, "--now", "Go on.")
        self.assertEqual((code, r["delivery"]), (0, "interrupted"), r)
        st = self.until(rid, lambda st: (st.get("question") or {}).get("text") == "Again?")
        self.assertEqual((st["state"], st["question"]["id"]), ("waiting_input", "q2"))
        self.assertEqual(self.cli("decide", rid, "q2", "answer", "green")[0], 0)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), "got green")
        self.assertEqual([(q["id"], q["text"], q["answered_by"]) for q in s["questions"]],
                         [("q1", "First?", "timeout"), ("q2", "Again?", "caller")])
        self.assertEqual([u["result"]["answer"] for u in self.user_inputs()], [FALLBACK, FALLBACK, "green"])

    def test_no_time_left_for_the_first_question(self):
        out = self.start("--tools", "auto", "--timeout", "59", turn=[ask(), {"message": "got {answer}"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual([(q["answer"], q["answered_by"]) for q in s["questions"]], [(FALLBACK, "timeout")])
        self.assertIn("question q1 was answered by the fallback with no caller answer (less than 60 s of the run "
                      "were left); the model was told to decide itself", s["warnings"])

    def test_interrupt_resolves_a_pending_question_and_continues(self):
        out = self.start("--tools", "auto", turns=[[ask(), {"wait": 30}], [{"message": "continued"}]],
                         turn=None)
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_input")
        msg = os.path.join(self.tmp, "msg.md")
        with open(msg, "w") as f:
            f.write("Go on without the answer.")
        code, r = self.cli("send", rid, "--now", "--prompt-file", msg)
        self.assertEqual((code, r["accepted"], r["delivery"]), (0, True, "interrupted"), r)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(self.user_inputs()[0]["result"]["answer"], FALLBACK)
        self.assertEqual(s["questions"][0]["answered_by"], "timeout")


class Approvals(DecisionEnv):
    """Caller approvals through `decide`: each by its id, timeouts, late answers, the deadline and a stop."""

    def test_approve_and_deny_one_call_each(self):
        repo = self.repo()
        ran = [os.path.join(self.tmp, n) for n in ("RAN1", "RAN2")]
        out = self.start("--tools", "read", cwd=repo,
                         turn=[bash("curl https://example.com", "t1", effect=ran[0]),
                               bash("wget https://example.com", "t2", effect=ran[1]), {"message": "done"}])
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_approval")
        a = out["approvals"][0]
        self.assertEqual({k: a[k] for k in ("id", "tool_call_id", "tool", "target", "command", "stage", "judge",
                                            "agent_id")},
                         {"id": "a1", "tool_call_id": "t1", "tool": "bash", "target": "curl https://example.com",
                          "command": "curl https://example.com", "stage": "judge", "judge": None, "agent_id": None})
        self.assertEqual(set(a), {"id", "tool_call_id", "tool", "target", "command", "detail", "agent_id", "stage",
                                  "list", "reason", "judge", "deadline"})
        self.assertEqual(a["reason"], "no permissions entry matches")
        code, r = self.cli("decide", rid, "a1")
        self.assertEqual((code, r["kind"]), (3, "usage"), r)  # the verdict is required
        code, r = self.cli("decide", rid, "a1", "approve")
        self.assertEqual((code, r), (0, {"run_id": rid, "approval_id": "a1", "verdict": "approve",
                                         "state": r["state"]}))
        self.until_pending(rid, ["a2"])
        code, r = self.cli("decide", rid, "a2", "deny", "Not now; use the web_fetch tool.")
        self.assertEqual((code, r["approval_id"], r["verdict"]), (0, "a2", "deny"), r)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(self.outcomes(), {"t1": "ran", "t2": "denied"})
        self.assertEqual([os.path.exists(p) for p in ran], [True, False])
        self.assertEqual(self.feedback("t2"), ["Not now; use the web_fetch tool."])
        # The hook asked once; the typed request reused the caller's verdict (asked once per call).
        self.assertEqual([p["kind"] for p in (a["permission"] for a in self.answers() if "permission" in a)
                          if p["toolCallId"] == "t1"], ["hook", "shell"])
        adds = [x for x in self.own(s["run_dir"], cd.sdk_events.APPROVAL) if "resolution" not in x]
        self.assertEqual([x["id"] for x in adds], ["a1", "a2"])
        caller = [(d["tool_call_id"], d["verdict"]) for d in s["auto_decisions"] if d["stage"] == "caller"]
        self.assertEqual(caller, [("t1", "approve"), ("t2", "deny")])
        self.assertEqual([d["target"] for d in s["denied"]], ["wget https://example.com"])

    def test_several_pending_each_by_its_id(self):
        ran = [os.path.join(self.tmp, n) for n in ("RAN1", "RAN2")]
        out = self.start("--tools", "read",
                         turn=[{"parallel": [bash("curl https://a.example", "t1", effect=ran[0]),
                                             bash("curl https://b.example", "t2", effect=ran[1])]},
                               {"message": "done"}])
        rid = out["run_id"]
        st = self.until_pending(rid, ["a1", "a2"])
        self.assertEqual(st["state"], "waiting_approval")
        code, r = self.cli("decide", rid, "a9", "approve")
        self.assertEqual((code, r["error"]), (3, "unknown approval id"), r)
        self.assertEqual(self.cli("decide", rid, "a2", "deny")[0], 0)
        self.assertEqual(self.cli("decide", rid, "a1", "approve")[0], 0)
        code, s = self.finish(rid)
        self.assertEqual(self.outcomes(), {"t1": "ran", "t2": "denied"})
        self.assertEqual([os.path.exists(p) for p in ran], [True, False])
        self.assertEqual(sorted((d["tool_call_id"], d["stage"], d["verdict"]) for d in s["auto_decisions"]),
                         [("t1", "caller", "approve"), ("t2", "caller", "deny")])

    def test_timeout_late_answer_and_a_replaced_sole_approval(self):
        out = self.start("--tools", "read",
                         decision=2, turn=[bash("curl https://a.example", "t1"), bash("curl https://b.example", "t2"),
                               {"message": "done"}])
        rid = out["run_id"]
        self.assertEqual([a["id"] for a in out["approvals"]], ["a1"])
        self.until_pending(rid, ["a2"])  # a1 timed out, a new one appeared
        code, r = self.cli("decide", rid, "a1", "approve")
        self.assertEqual((code, r["error"], r["resolution"]), (3, "approval already resolved", "timeout"), r)
        self.assertEqual(self.cli("decide", rid, "a2", "deny")[0], 0)
        code, s = self.finish(rid)
        self.assertEqual(self.outcomes(), {"t1": "denied", "t2": "denied"})
        self.assertEqual(self.feedback("t1"), [cd.policy.TIMEOUT_FEEDBACK.format(n=2)])
        self.assertEqual([(d["tool_call_id"], d["stage"]) for d in s["auto_decisions"]],
                         [("t1", "timeout"), ("t2", "caller")])
        self.assertEqual([d["target"] for d in s["denied"]], ["curl https://a.example", "curl https://b.example"])

    def test_parallel_timeouts_and_a_third_call_waits_its_own(self):
        out = self.start("--tools", "read",
                         decision=1, turn=[{"parallel": [bash("curl https://a.example", "t1"),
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

    def test_the_run_deadline_clamps_and_short_runs_deny_at_once(self):
        out = self.start("--tools", "read", "--timeout", "62",
                         turn=[bash("curl https://a.example", "t1"), {"message": "done"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual(self.outcomes(), {"t1": "denied"})
        self.assertEqual(s["auto_decisions"][0]["stage"], "timeout")
        os.unlink(self.runtime_record)
        out = self.start("--tools", "read", "--timeout", "30",
                         turn=[bash("curl https://a.example", "t1"), {"message": "done"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual(self.outcomes(), {"t1": "denied"})
        self.assertIn("Less than 60 s", self.feedback("t1")[0])
        self.assertEqual(s["auto_decisions"][0]["stage"], "timeout")

    def test_stop_while_waiting_denies_and_aborts(self):
        ran = os.path.join(self.tmp, "RAN")
        # A streaming write just before: the waiting state does not wait for the progress throttle.
        delta = {"event": {"type": "assistant.message_delta", "data": {"messageId": "m1", "deltaContent": "x"}}}
        out = self.start("--tools", "read",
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
        self.assertEqual((code, st["approvals"][0]["id"]), (124, "a1"))
        code, st = self.cli("stop", rid)
        self.assertEqual((code, st["state"]), (0, "aborted"), st)
        calls = self.runtime_calls()
        rejected = next(i for i, c in enumerate(calls) if c.get("answer", {}).get("permission", {}).get("toolCallId")
                        == "t1")
        self.assertEqual(calls[rejected]["answer"]["result"]["feedback"], "run stopped")
        self.assertLess(rejected, next(i for i, c in enumerate(calls) if c.get("method") == "session.abort"))
        self.assertFalse(os.path.exists(ran))
        s = self.cli("status", rid)[1]
        self.assertEqual([(d["stage"], d["verdict"]) for d in s["auto_decisions"]], [("stop", "deny")])
        pid = cd.read_json(os.path.join(s["run_dir"], "supervisor.json"))["copilot_pid"]
        self.assertFalse(cd.alive(pid, None))  # no orphan runtime

    def test_a_late_approve_after_the_run_ended(self):
        out = self.start("--tools", "read",
                         decision=1, turn=[bash("curl https://a.example", "t1"), {"message": "done"}])
        rid = out["run_id"]
        code, s = self.finish(rid)
        self.assertEqual(s["state"], "done")
        for verb in ("approve", "deny"):
            code, r = self.cli("decide", rid, "a1", verb)
            self.assertEqual((code, r["kind"], r["error"], r["resolution"], r["id"]),
                             (3, "usage", "approval already resolved", "timeout", "a1"), r)
        code, r = self.cli("decide", rid, "a9", "approve")
        self.assertEqual(code, 3)
        self.assertIn("is not active", r["error"])  # an unknown id keeps the ended-run error

    def test_a_subagent_request_carries_its_agent_id(self):
        out = self.start("--tools", "read",
                         turn=[bash("curl https://a.example", "t1", agent="agent-7"), {"message": "done"}])
        rid = out["run_id"]
        st = self.until_pending(rid, ["a1"])
        self.assertEqual(st["approvals"][0]["agent_id"], "agent-7")
        self.cli("decide", rid, "a1", "deny")
        code, s = self.finish(rid)
        recs = self.own(s["run_dir"], cd.sdk_events.DECISION)
        self.assertEqual([(r["tool_call_id"], r["stage"], r["agent_id"]) for r in recs], [("t1", "caller", "agent-7")])
        adds = [x for x in self.own(s["run_dir"], cd.sdk_events.APPROVAL) if "resolution" not in x]
        self.assertEqual(adds[0]["agent_id"], "agent-7")

    def test_no_reply_points_at_status_and_a_late_decision_resolves(self):
        import signal
        out = self.start("--tools", "read", turn=[bash("curl https://a.example", "t1"),
                                                          bash("curl https://b.example", "t2"), {"message": "done"}])
        rid = out["run_id"]
        self.assertEqual(out["state"], "waiting_approval")
        sup = cd.read_json(os.path.join(out["run_dir"], "supervisor.json"))
        os.environ["COPILOT_DELEGATE_CONTROL_TIMEOUT"] = "1"
        os.kill(sup["pid"], signal.SIGSTOP)
        try:
            code, r = self.cli("decide", rid, "a1", "approve")
            self.assertEqual((code, r["kind"]), (1, "internal"), r)
            self.assertIn(f"check status {rid} before retrying", r["error"])
            self.assertNotIn("--request-id", r["error"])
        finally:
            os.kill(sup["pid"], signal.SIGCONT)
        os.environ["COPILOT_DELEGATE_CONTROL_TIMEOUT"] = "30"
        self.until_pending(rid, ["a2"])  # the queued approve of a1 was applied late
        code, r = self.cli("decide", rid, "a1", "approve")
        self.assertEqual((code, r["error"], r["resolution"]), (3, "approval already resolved", "caller"), r)
        self.cli("decide", rid, "a2", "deny")
        self.finish(rid)
        self.assertEqual(self.outcomes(), {"t1": "ran", "t2": "denied"})

    def test_a_write_call_shows_its_content(self):
        # The hook asks for every write, so the caller sees the tool's arguments; the typed write request that
        # follows reuses the verdict.
        typed = {"kind": "write", "fileName": "new.txt", "diff": "+hello\n", "intention": "Create new.txt",
                 "canOfferSessionApproval": False}
        out = self.start("--tools", "auto", decision=60,
                         turn=[{"tool": {"name": "create", "args": {"path": "new.txt", "file_text": "hello"},
                                         "id": "t1", "typed": typed}}, {"message": "done"}])
        rid = out["run_id"]
        st = self.until_pending(rid, ["a1"])
        a = st["approvals"][0]
        self.assertEqual((a["tool"], a["target"], a["detail"]["tool_args"]),
                         ("create", os.path.join(os.path.realpath(self.tmp), "new.txt"),
                          {"path": "new.txt", "file_text": "hello"}))
        self.assertEqual(a["judge"], None)  # no assessment: the caller decides
        self.cli("decide", rid, "a1", "deny")
        self.finish(rid)
        self.assertEqual(self.outcomes(), {"t1": "denied"})


class QuestionAndApproval(DecisionEnv):
    """Both kinds pending together, in both arrival and both resolution orders."""

    def turn(self, approval_first):
        items = [bash("curl https://a.example", "t1"), ask()]
        return [{"parallel": items if approval_first else items[::-1]}, {"message": "got {answer}"}]

    def test_both_orders(self):
        for approval_first in (True, False):
            for approve_first in (True, False):
                with self.subTest(approval_first=approval_first, approve_first=approve_first):
                    if os.path.exists(self.runtime_record):
                        os.unlink(self.runtime_record)
                    out = self.start("--tools", "read", turn=self.turn(approval_first))
                    rid = out["run_id"]
                    st = self.until(rid, lambda st: st.get("pending_kinds") == ["approval", "question"])
                    self.assertEqual(st["state"], "waiting_approval")
                    self.assertEqual((st["question"]["id"], [a["id"] for a in st["approvals"]]), ("q1", ["a1"]))
                    code, w = self.cli("wait", rid, "60")
                    self.assertEqual((code, w["state"]), (124, "waiting_approval"))
                    if approve_first:
                        self.cli("decide", rid, "a1", "approve")
                        st = self.until_state(rid, "waiting_input")
                        self.assertEqual((st["pending_kinds"], st["approvals"]), (["question"], []))
                        self.cli("decide", rid, "q1", "answer", "green")
                    else:
                        self.cli("decide", rid, "q1", "answer", "green")
                        st = self.until(rid, lambda st: st.get("pending_kinds") == ["approval"])
                        self.assertEqual((st["state"], st["question"]), ("waiting_approval", None))
                        self.cli("decide", rid, "a1", "approve")
                    code, s = self.finish(rid)
                    self.assertEqual((code, s["state"]), (0, "done"), s)
                    self.assertEqual(self.outcomes(), {"t1": "ran"})


class Supervising(DecisionEnv):
    """Several runs at once: `status` of each, `wait` on several ids, and model and effort while a run is active."""

    def test_status_and_wait_on_several_runs(self):
        q = self.start("--tools", "read", "--effort", "high", turn=[ask(), {"message": "picked {answer}"}])
        a = self.start("--tools", "read", turn=[bash("curl https://a.example", "t1"), {"message": "done"}])
        qid, aid = q["run_id"], a["run_id"]
        self.assertEqual((q["state"], a["state"]), ("waiting_input", "waiting_approval"))
        for rid, effort in ((qid, "high"), (aid, None)):
            st = self.cli("status", rid)[1]
            self.assertEqual((st["model"], st["effort"]), ("m1", effort), st)
        question, approval = self.status_of(qid)["question"], self.status_of(aid)["approvals"][0]
        self.assertEqual({k: question[k] for k in ("id", "text", "choices")},
                         {"id": "q1", "text": "Which colour?", "choices": ["red", "blue"]})
        self.assertEqual({k: approval[k] for k in ("id", "tool", "command", "reason")},
                         {"id": "a1", "tool": "bash", "command": "curl https://a.example",
                          "reason": "no permissions entry matches"})
        self.assertTrue(question["deadline"].endswith("Z") and approval["deadline"].endswith("Z"))
        # The first run that waits for the caller comes back, with every run's state.
        t0 = time.monotonic()
        code, w = self.cli("wait", aid, qid, "60")
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual((code, w["run_id"], w["state"]), (124, aid, "waiting_approval"))
        self.assertEqual(w["runs"], [{"run_id": aid, "state": "waiting_approval"},
                                     {"run_id": qid, "state": "waiting_input"}])
        self.assertEqual(self.cli("decide", qid, "q1", "answer", "green")[0], 0)
        self.assertEqual(self.cli("decide", aid, "a1", "approve")[0], 0)
        # Once both are answered, the first to end comes back with its end report and exit code.
        deadline = time.monotonic() + 60
        code, w = self.cli("wait", aid, qid, "60")
        while w["state"] in cd.ACTIVE and time.monotonic() < deadline:  # a decision is still being applied
            time.sleep(0.1)
            code, w = self.cli("wait", aid, qid, "60")
        self.assertEqual((code, w["state"]), (0, "done"), w)
        self.assertIn(w["run_id"], (aid, qid))
        for rid in (aid, qid):
            self.assertEqual(self.finish(rid)[1]["state"], "done")

    def test_repeated_waits_reach_a_run_that_waits_behind_an_ended_one(self):
        done = self.start("--tools", "read", turn=[{"message": "done"}])
        self.assertEqual(self.finish(done["run_id"])[1]["state"], "done")
        a = self.start("--tools", "read", turn=[bash("curl https://a.example", "t1"), {"message": "ok"}])
        for _ in range(2):  # the ended run listed first does not hide the approval
            code, w = self.cli("wait", done["run_id"], a["run_id"], "60")
            self.assertEqual((code, w["run_id"], w["state"]), (124, a["run_id"], "waiting_approval"), w)
        self.cli("decide", a["run_id"], "a1", "approve")
        self.assertEqual(self.finish(a["run_id"])[1]["state"], "done")
        code, w = self.cli("wait", done["run_id"], a["run_id"], "60")
        self.assertEqual((code, w["run_id"], w["state"]), (0, done["run_id"], "done"), w)

    def test_waits_on_several_runs_that_fail_or_time_out(self):
        error = {"event": {"type": "session.error", "data": {"errorType": "model", "message": "model failed"}}}
        self.save_scenario(turn=[error, {"exit": 3}])  # each run reads the scenario as it starts: one at a time
        bad = self.run_sdk("--tools", "read", wait=60)[1]["run_id"]
        self.save_scenario(turn=[{"wait": 30}, {"message": "late"}])
        slow, other = (self.run_sdk("--tools", "read", wait=0)[1]["run_id"] for _ in range(2))
        code, w = self.cli("wait", slow, other, "0.5")
        self.assertEqual((code, w["state"], {r["run_id"]: r["state"] for r in w["runs"]}),
                         (124, "running", {slow: "running", other: "running"}), w)
        code, w = self.cli("wait", slow, bad, "60")
        self.assertEqual((code, w["run_id"], w["state"]), (2, bad, "failed"), w)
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
        code, r = self.cli("status", rid)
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
    """The `auto` level's judge statuses through hook-kind requests."""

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
        out = self.start("--tools", "auto", decision=0.4, turn=turn)
        code, s = self.finish(out["run_id"])
        self.assertEqual(self.outcomes(), {t: "ran" if t == "t1" else "denied" for t in cases})
        self.assertEqual(self.create_params()[0]["permissions"]["mode"], "assisted")
        # Each went to the hook-kind request first.
        hooks = [a["result"]["permissionDecision"] for a in self.answers() if "hook" in a]
        self.assertEqual(hooks, ["ask"] * len(cases))
        adds = {x["tool_call_id"]: x for x in self.own(s["run_dir"], cd.sdk_events.APPROVAL) if "resolution" not in x}
        self.assertEqual(sorted(adds), ["t2", "t3", "t4", "t5", "t6", "t7"])
        self.assertEqual(adds["t2"]["judge"], {"status": "completed", "recommendation": "requireApproval",
                                               "rationale": "changes permissions"})
        self.assertEqual(adds["t2"]["reason"], "changes permissions")
        self.assertEqual((adds["t3"]["judge"]["reason"], adds["t3"]["judge"]["message"]), ("error", "judge crashed"))
        self.assertEqual(adds["t3"]["reason"], "error")
        self.assertEqual((adds["t4"]["judge"]["status"], adds["t4"]["judge"]["reason"]), ("excluded", "policy"))
        self.assertEqual((adds["t5"]["judge"]["status"], adds["t5"]["judge"]["reason"]), ("not-run", "disabled"))
        self.assertEqual(adds["t6"]["judge"], {"status": "unavailable", "recommendation": None, "rationale": None})
        self.assertIsNone(adds["t7"]["judge"])
        self.assertTrue(all(adds[t]["stage"] == "judge" for t in adds))
        stages = {d["tool_call_id"]: (d["stage"], d["verdict"]) for d in s["auto_decisions"]}
        self.assertEqual(stages["t1"], ("judge", "approve"))
        self.assertTrue(all(stages[t] == ("timeout", "deny") for t in adds))



class Reuse(DecisionEnv):
    """A verdict is reused only for the same id, class and target."""

    def test_both_requests_for_one_call(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        script = os.path.join(outside, "s.py")
        typed = [{"kind": "shell", "fullCommandText": f"python3 {script}", "intention": "", "commands": [],
                  "possiblePaths": [], "possibleUrls": [], "hasWriteFileRedirection": False,
                  "canOfferSessionApproval": False},
                 {"kind": "read", "path": script, "intention": "read the script"}]
        repo = self.repo()
        out = self.start("--tools", "read", cwd=repo,
                         turn=[bash(f"python3 {script}", "t1", typed=typed), {"message": "done"}])
        rid = out["run_id"]
        self.cli("decide", rid, "a1", "approve")  # the hook-kind request; the shell request reuses it
        st = self.until_pending(rid, ["a2"])  # the read request: another class, decided afresh
        self.assertEqual((st["approvals"][0]["tool_call_id"], st["approvals"][0]["tool"]), ("t1", "read"))
        self.cli("decide", rid, "a2", "deny")
        self.finish(rid)
        kinds = [(a["permission"]["kind"], a["result"]["kind"]) for a in self.answers() if "permission" in a]
        self.assertEqual(kinds, [("hook", "approve-once"), ("shell", "approve-once"), ("read", "reject")])
        self.assertEqual(self.outcomes(), {"t1": "denied"})


class NextTurn(DecisionEnv):
    """`send` to an ended run: the next turn keeps the run's options."""

    def test_options_carry_over(self):
        self.save_scenario(turn=[{"message": "done"}])
        code, r1 = self.run_sdk("--tools", "read", "--effort", "high")
        self.assertEqual((code, r1["state"]), (0, "done"), r1)
        code, r2 = self.send_and_wait(r1["run_id"], brief="Do the task.", wait=60)
        self.assertEqual((code, r2["state"], r2["run_id"], r2["turn"]), (0, "done", r1["run_id"], 2), r2)
        self.assertNotEqual(r2["run_dir"], r1["run_dir"])
        opts = cd.read_json(os.path.join(r2["run_dir"], "run.json"))["options"]
        self.assertEqual((opts["tools"], opts["effort"]), ("read", "high"))
        set_mode = [c["params"] for c in self.runtime_calls() if c.get("method") == "session.permissions.setMode"]
        self.assertEqual(set_mode[-1]["mode"], "assisted")
        for extra in (("--tools", "auto"), ("--timeout", "60"), ("--model", "m2")):
            code, out = self.cli("send", r1["run_id"], "Go on.", *extra)
            self.assertEqual((code, out["kind"]), (3, "usage"), out)

    def test_decision_ids_go_on_across_turns(self):
        # A late decide for turn 1's q1 must not answer the next turn's first question.
        out = self.start("--tools", "auto", turn=[ask("First?"), {"message": "got {answer}"}])
        rid = out["run_id"]
        self.assertEqual(out["question"]["id"], "q1")
        self.assertEqual(self.cli("decide", rid, "q1", "answer", "red")[0], 0)
        self.assertEqual(self.finish(rid)[0], 0)
        self.save_scenario(turn=[ask("Second?"), {"message": "got {answer}"}])
        code, out = self.cli("send", rid, "Go on.")
        self.assertEqual(code, 0, out)
        st = self.until(rid, lambda st: (st.get("question") or {}).get("text") == "Second?")
        self.assertEqual(st["question"]["id"], "q2")
        code, out = self.cli("decide", rid, "q1", "answer", "red")
        self.assertEqual((code, out["kind"]), (3, "usage"), out)
        self.assertEqual(self.cli("decide", rid, "q2", "answer", "blue")[0], 0)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["questions"][0]["id"]), (0, "done", "q2"), s)

    def test_an_unapplied_assisted_mode_on_resume_warns_once(self):
        self.save_scenario(turn=[{"message": "done"}])
        code, r1 = self.run_sdk("--tools", "auto")
        self.save_scenario(set_mode_result={"success": True, "mode": "manual"})
        code, r2 = self.send_and_wait(r1["run_id"], brief="Do the task.", wait=60)
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        s = self.cli("status", r2["run_id"])[1]
        self.assertEqual(len([w for w in s["warnings"] if "did not apply permission mode assisted" in w]), 1,
                         s["warnings"])


# A shell request with the fields the pinned SDK requires.
SHELL_REQUEST = {"kind": "shell", "fullCommandText": "echo ok", "intention": "", "commands": [], "possiblePaths": [],
                 "possibleUrls": [], "hasWriteFileRedirection": False, "canOfferSessionApproval": False}


class DeniedCalls(DecisionEnv):
    """A denial by the hook, by the handler and by the caller, each recorded and warned about."""

    def test_each_route(self):
        self.set_lists(allow=["git log"])  # the hook approves t2; its typed request asks for a sandbox bypass
        repo = self.repo()
        ran = {t: os.path.join(self.tmp, f"RAN-{t}") for t in ("t1", "t2", "t3")}
        bypass = dict(SHELL_REQUEST, fullCommandText="git log --oneline", requestSandboxBypass=True)
        out = self.start("--tools", "read", cwd=repo,
                         turn=[bash("copilot-delegate stop 20990101-000000-abcdef", "t1", effect=ran["t1"]),
                               bash("git log --oneline", "t2", effect=ran["t2"], typed=bypass),
                               bash("curl https://example.com", "t3", effect=ran["t3"]), {"message": "done"}])
        rid = out["run_id"]
        self.until_pending(rid, ["a1"])
        self.assertEqual(self.cli("decide", rid, "a1", "deny", "Not now.")[0], 0)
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
                         [("bash", "copilot-delegate stop 20990101-000000-abcdef", to_model["t1"]),
                          ("bash", "git log --oneline", to_model["t2"]),
                          ("bash", "curl https://example.com", to_model["t3"])])
        self.assertIn("3 tool call(s) denied", s["warnings"])


class AllKinds(DecisionEnv):
    """`--tools all` approves every permission kind the pinned SDK decodes, through the fake transport."""

    def test_self_control_is_denied(self):
        ran = {"t1": os.path.join(self.tmp, "RAN-t1")}
        self_cmd = "copilot-delegate decide 20990101-000000-abcdef a1 approve"
        for level in ("read", "auto"):
            with self.subTest(level=level):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                out = self.start("--tools", level, turn=[bash(self_cmd, "t1", effect=ran["t1"] + level),
                                                                 {"message": "done"}])
                code, s = self.finish(out["run_id"])
                self.assertEqual(self.outcomes(), {"t1": "denied"})
                self.assertFalse(os.path.exists(ran["t1"] + level))
                hook = next(a for a in self.answers() if a.get("hook") == "t1")["result"]
                self.assertEqual(hook["permissionDecision"], "deny")
                self.assertIn("copilot-delegate decide", hook["permissionDecisionReason"])


class LostWhileWaiting(DecisionEnv):
    def test_a_supervisor_killed_with_an_approval_pending(self):
        ran = os.path.join(self.tmp, "RAN")
        out = self.start("--tools", "read", turn=[bash("curl https://example.com", "t1", effect=ran),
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



class ReadShell(DecisionEnv):
    """`--tools read` offers a shell and no write tool and runs in the read sandbox. Local write vectors that the
    allow list matches are approved, a subagent's included: the OS sandbox refuses the writes, which is checked live
    (smoke.py read_barrier)."""

    VECTORS = ["echo hi > out.txt", "echo hi>out2.txt", "echo hi >> a.txt", "sh -c 'touch x'", "bash -c 'rm a.txt'",
               "rm a.txt", "touch x", "python3 -c \"open('x','w')\""]

    def test_vectors(self):
        self.set_lists(allow=["echo", "sh", "bash", "rm", "touch"])
        repo = self.repo()
        outside = os.path.join(self.tmp, "outside")
        vectors = [*self.VECTORS, f"touch {outside}/x"]
        turn = [bash(c, f"t{i}") for i, c in enumerate(vectors)] + [
            bash("rm a.txt", "s1", agent="sub-1"), {"message": "done"}]
        out = self.start("--tools", "read", cwd=repo, turn=turn)
        rid, seen = out["run_id"], []
        while out["state"] in cd.ACTIVE:
            for a in out.get("approvals") or []:
                if a["id"] not in {x["id"] for x in seen}:
                    seen.append(a)
                    self.cli("decide", rid, a["id"], "deny", "no writes")
            time.sleep(0.1)
            out = self.status_of(rid)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["tools"]), (0, "done", "read"), s)
        p = self.create_params()[0]
        self.assertEqual(p["tools"]["availableTools"],
                         [*cd.policy.READ_TOOLS, *cd.policy.SHELL_TOOLS, *cd.policy.AGENT_TOOLS, "ask_user"])
        sb = p["permissions"]["sandbox"]
        fs = sb["userPolicy"]["filesystem"]
        self.assertEqual((sb["enabled"], sb["allowBypass"], fs["readwritePaths"]),
                         (True, False, [os.path.join(s["run_dir"], "tmp")]))
        self.assertIn(repo, fs["readonlyPaths"])
        # Listed commands: approved, the sandbox refuses the writes live; python3 (t7) has no entry, so it asks
        listed = [d["tool_call_id"] for d in s["auto_decisions"] if d["stage"] == "list" and d["verdict"] == "approve"]
        self.assertEqual(listed, [f"t{i}" for i in range(len(vectors)) if i != 7] + ["s1"])
        self.assertEqual(([a["tool_call_id"] for a in seen], [d["target"] for d in s["denied"]]),
                         (["t7"], [self.VECTORS[7]]))


if __name__ == "__main__":
    unittest.main()

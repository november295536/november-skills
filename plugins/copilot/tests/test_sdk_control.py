"""The control channel on the SDK engine (phase 8, AC-B1, AC-B2): `send` (queued, and `--now` interrupting the turn),
request ids, the run-end rule in races, and a supervisor that does not reply."""
from test_sdk_runs import SdkRunEnv, cd  # noqa: F401 (first: offline guard)

import json
import os
import signal
import unittest


class SdkControl(SdkRunEnv):
    def gate(self, name):
        return os.path.join(self.tmp, name)

    def open_gate(self, name):
        open(self.gate(name), "w").close()

    def poll(self, check, what, seconds=30):
        self.assertTrue(self.wait_for(check, seconds), what)

    def start(self, *extra):
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "auto", *extra)
        self.assertEqual((code, out["state"]), (0, "running"), out)
        return out["run_id"], out["run_dir"]

    def main(self, run_dir, kind=None):
        """The run's main-agent events (optionally of one type), in order."""
        return [e for e in self.events(run_dir) if not e.get("agentId") and kind in (None, e.get("type"))]

    def turn_started(self, run_dir, n=1):
        self.poll(lambda: len(self.main(run_dir, "user.message")) >= n, f"user.message {n}")

    def sends(self):
        return [e["params"] for e in self.runtime_calls() if e.get("method") == "session.send"]

    def send(self, rid, text, *extra):
        return self.cli("send", rid, "--prompt-file", self.brief(text), *extra)

    def finish(self, rid):
        code, s = self.cli("wait", rid, "120")
        return code, self.quiet(s)

    def answer(self, s):
        with open(s["answer_file"]) as f:
            return f.read()

    def test_send_queues_the_next_turn_and_a_retry_gets_the_stored_reply(self):
        self.save_scenario(turns=[[{"until": self.gate("g1")}, {"message": "first"}], [{"message": "second"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, r = self.send(rid, "Then do this.", "--request-id", "q1")
        self.assertEqual(code, 0, r)
        self.assertEqual(r, {"run_id": rid, "request_id": "q1", "accepted": True, "delivery": "queued", "queued": 1,
                             "state": "running"})
        # The reply was lost: the retry gets the stored reply and nothing is queued again.
        code, again = self.send(rid, "Then do this.", "--request-id", "q1")
        self.assertEqual((code, again), (0, r))
        code, other = self.send(rid, "Something else.", "--request-id", "q1")
        self.assertEqual((code, other["kind"]), (3, "usage"), other)
        self.poll(lambda: (cd.read_json(os.path.join(rdir, "progress.json")) or {}).get("queued") == 1, "queued 1")
        code, st = self.cli("status", rid)
        self.assertEqual((st["state"], st["progress"]["queued"]), ("running", 1))
        self.assertEqual(len(self.sends()), 1)  # held by the supervisor while the turn runs
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], self.answer(s), s["turns"]), (0, "done", "second", 2), s)
        self.assertEqual([(p["prompt"], p.get("mode")) for p in self.sends()][1:], [("Then do this.", None)])
        kinds = [(e["type"], (e.get("data") or {}).get("kind")) for e in self.main(rdir)
                 if e["type"] in ("session.idle", cd.sdk_events.SEND)]
        self.assertEqual(kinds, [(cd.sdk_events.SEND, "initial"), ("session.idle", None),
                                 (cd.sdk_events.SEND, "enqueue"), ("session.idle", None)])
        self.assertEqual([(c["request_id"], c["mode"], c["dropped"]) for c in s["control"]], [("q1", "enqueue", False)])
        self.assertTrue(s["control"][0]["at"])
        self.assertEqual(cd.read_json(os.path.join(rdir, "progress.json"))["queued"], 0)
        # After the end: the stored reply still (R3-15); a new message starts the next turn.
        code, late = self.send(rid, "Then do this.", "--request-id", "q1")
        self.assertEqual((code, late["accepted"], late["state"]), (0, True, "done"), late)
        self.save_scenario(turns=[[{"message": "third"}]])
        code, nxt = self.send(rid, "One more.", "--request-id", "q2")
        self.assertEqual((code, nxt["run_id"], nxt["turn"]), (0, rid, 2), nxt)
        code, s2 = self.finish(rid)
        self.assertEqual((code, s2["state"], self.answer(s2), s2["turn"]), (0, "done", "third", 2), s2)

    def test_stop_during_a_queued_turn_drops_the_rest(self):
        self.save_scenario(turns=[[{"until": self.gate("g1")}, {"message": "first"}],
                                  [{"until": self.gate("g2")}, {"message": "second"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        for q in ("q1", "q2"):
            code, r = self.send(rid, f"Queued {q}.", "--request-id", q)
            self.assertEqual((code, r["accepted"]), (0, True), r)
        self.assertEqual(r["queued"], 2)
        self.open_gate("g1")
        self.turn_started(rdir, 2)  # q1's turn runs, q2 waits
        self.assertEqual(len(self.sends()), 2)
        code, st = self.cli("stop", rid)
        self.assertEqual((code, st["state"]), (0, "aborted"), st)
        s = self.cli("status", rid)[1]
        self.assertEqual((s["state"], s["failure_reason"]), ("aborted", "aborted"))
        self.assertEqual([(c["request_id"], c["dropped"]) for c in s["control"]], [("q1", False), ("q2", True)])
        self.assertEqual(len(self.sends()), 2)
        self.assertTrue(os.path.exists(os.path.join(rdir, "control", "closed")))

    def test_send_now_interrupts_the_turn_and_continues_the_run(self):
        self.save_scenario(turns=[[{"wait": 60}], [{"message": "continued"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, q = self.send(rid, "Queued first.", "--request-id", "q1")
        self.assertEqual((code, q["queued"]), (0, 1), q)
        code, r = self.send(rid, "Do this instead.", "--now", "--request-id", "i1")
        self.assertEqual(code, 0, r)
        self.assertEqual(r, {"run_id": rid, "request_id": "i1", "accepted": True, "delivery": "interrupted",
                             "queued": None, "state": r["state"]})
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], self.answer(s), s["interrupted"]), (0, "done", "continued", True), s)
        self.assertIn("session.abort", self.methods())
        self.assertEqual([p["prompt"] for p in self.sends()][1:], ["Do this instead."])
        # V5 order: the aborted turn ends (abort, aborted idle) before the queue is dropped and the continuation's
        # message is sent.
        order = [(e["type"], (e.get("data") or {}).get("aborted"), (e.get("data") or {}).get("kind"))
                 for e in self.main(rdir) if e["type"] in ("abort", "session.idle", "user.message",
                                                           cd.sdk_events.SEND, cd.sdk_events.CONTROL)]
        self.assertEqual(order, [(cd.sdk_events.SEND, None, "initial"), ("user.message", None, None),
                                 (cd.sdk_events.CONTROL, None, None),
                                 ("abort", None, None), ("session.idle", True, None),
                                 (cd.sdk_events.CONTROL, None, None), (cd.sdk_events.CONTROL, None, None),
                                 (cd.sdk_events.SEND, None, "interrupt"),
                                 ("user.message", None, None), ("session.idle", None, None)])
        self.assertEqual([(c["request_id"], c["type"], c["dropped"]) for c in s["control"]],
                         [("q1", "send", True), ("i1", "interrupt", False)])
        self.assertEqual(s["turns"], 2)

    def test_a_failed_abort_leaves_the_run_taking_requests(self):
        self.save_scenario(abort="error", turns=[[{"until": self.gate("g1")}, {"message": "the answer"}],
                                                 [{"message": "queued answer"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, r = self.send(rid, "Then this.")  # queued before the failed --now, and kept by it
        self.assertEqual((code, r["accepted"]), (0, True), r)
        code, r = self.send(rid, "Do this instead.", "--now")
        self.assertEqual((code, r["accepted"], r["kind"]), (1, False, "internal"), r)
        self.assertIn("abort failed", r["error"])
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["interrupted"], self.answer(s)), (0, "done", False, "queued answer"), s)
        self.assertEqual([c.get("dropped") for c in s["control"] if c["type"] == "send"], [False])

    def test_an_abort_that_never_answers_fails_the_interrupt_and_keeps_the_queue(self):
        self.save_scenario(hang="session.abort", turns=[[{"until": self.gate("g1")}, {"message": "the answer"}],
                                                        [{"message": "queued answer"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        self.assertEqual(self.send(rid, "Then this.")[0], 0)
        code, r = self.send(rid, "Do this instead.", "--now")
        self.assertEqual((code, r["accepted"], r["kind"]), (1, False, "internal"), r)
        self.assertIn("session.abort did not answer", r["error"])
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["interrupted"], self.answer(s)), (0, "done", False, "queued answer"), s)
        self.assertEqual([c.get("dropped") for c in s["control"] if c["type"] == "send"], [False])

    def test_a_continuation_that_fails_before_its_idle(self):
        error = {"event": {"type": "session.error", "data": {"errorType": "model", "message": "model failed"}}}
        self.save_scenario(turns=[[{"wait": 60}], [error, {"exit": 3}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, r = self.send(rid, "Do this instead.", "--now")
        self.assertEqual((code, r["delivery"]), (0, "interrupted"), r)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["failure_reason"], s["interrupted"]),
                         (2, "failed", "copilot_error", True), s)
        self.assertIn("model failed", s["error"])

    def test_a_supervisor_that_does_not_reply(self):
        os.environ["COPILOT_DELEGATE_CONTROL_TIMEOUT"] = "1"
        self.save_scenario(turns=[[{"until": self.gate("g1")}, {"message": "the answer"}], [{"message": "queued"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        sup = cd.read_json(os.path.join(rdir, "supervisor.json"))
        os.kill(sup["pid"], signal.SIGSTOP)
        try:
            code, r = self.send(rid, "Then this.", "--request-id", "s1")
            self.assertEqual((code, r["kind"], r["request_id"], r["state"]), (1, "internal", "s1", "running"), r)
            self.assertIn("retry with --request-id s1", r["error"])
        finally:
            os.kill(sup["pid"], signal.SIGCONT)
        os.environ["COPILOT_DELEGATE_CONTROL_TIMEOUT"] = "30"
        code, r = self.send(rid, "Then this.", "--request-id", "s1")
        self.assertEqual((code, r["accepted"], r["queued"]), (0, True, 1), r)
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["turns"]), (0, "done", 2), s)
        self.assertEqual([p["prompt"] for p in self.sends()][1:], ["Then this."])

    def test_a_dead_supervisor_leaves_an_ended_run_that_send_continues(self):
        self.save_scenario(turn=[{"until": self.gate("g1")}, {"message": "the answer"}])
        rid, rdir = self.start()
        self.turn_started(rdir)
        sup = cd.read_json(os.path.join(rdir, "supervisor.json"))
        os.kill(sup["pid"], signal.SIGKILL)
        self.poll(lambda: not cd.alive(sup["pid"], sup["start"]), "supervisor gone")
        self.save_scenario(turn=[{"message": "continued"}])
        code, r = self.send(rid, "Go on.")
        self.assertEqual((code, r["turn"]), (0, 2), r)
        self.assertEqual(cd.read_json(os.path.join(rdir, "summary.json"))["failure_reason"], "supervisor_lost")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], self.answer(s)), (0, "done", "continued"), s)

    def test_requests_the_supervisor_refuses(self):
        self.save_scenario(turn=[{"until": self.gate("g1")}, {"message": "the answer"}])
        rid, rdir = self.start()
        self.turn_started(rdir)
        inbox = os.path.join(rdir, "control")
        with open(os.path.join(inbox, f"{0:020d}-raw1.json"), "w") as f:
            json.dump({"v": 2, "request_id": "raw1", "type": "send", "mode": "later", "prompt": "x"}, f)
        receipt = os.path.join(inbox, "done", "raw1.json")
        self.poll(lambda: os.path.exists(receipt), "protocol receipt")
        self.assertEqual(cd.read_json(receipt)["reply"], {"accepted": False, "reason": "protocol"})
        self.assertFalse(os.path.exists(os.path.join(inbox, f"{0:020d}-raw1.json")))
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["control"]), (0, "done", []), s)


if __name__ == "__main__":
    unittest.main()

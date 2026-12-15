"""The control channel on the SDK engine (phase 8, AC-B1, AC-B2): `send` (immediate and enqueue), `interrupt` with
and without a message, request ids, the run-end rule in races, and a supervisor that does not reply."""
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

    def test_immediate_steers_into_the_running_turn_once(self):
        self.save_scenario(turn=[{"until": self.gate("g1")}, {"message": "the answer"}])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, r = self.send(rid, "Also say PINEAPPLE.", "--request-id", "s1")
        self.assertEqual(code, 0, r)
        self.assertEqual(set(r), {"run_id", "request_id", "accepted", "mode", "message_id", "queued", "state"})
        self.assertEqual((r["run_id"], r["request_id"], r["accepted"], r["mode"], r["queued"], r["state"]),
                         (rid, "s1", True, "immediate", 0, "running"))
        self.assertTrue(r["message_id"])
        # The reply was lost: the retry gets the stored reply and nothing is sent again.
        code, again = self.send(rid, "Also say PINEAPPLE.", "--request-id", "s1")
        self.assertEqual((code, again), (0, r))
        code, other = self.send(rid, "Something else.", "--request-id", "s1")
        self.assertEqual((code, other["kind"]), (3, "usage"), other)
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], self.answer(s)), (0, "done", "the answer"), s)
        immediate = [p for p in self.sends() if p.get("mode") == "immediate"]
        self.assertEqual([p["prompt"] for p in immediate], ["Also say PINEAPPLE."])
        steer = [e for e in self.main(rdir, "user.message") if (e.get("data") or {}).get("delivery") == "steering"]
        self.assertEqual([e["data"]["messageId"] for e in steer], [r["message_id"]])
        # The same turn: one idle, after the steering message.
        idles = [i for i, e in enumerate(self.main(rdir)) if e["type"] == "session.idle"]
        self.assertEqual(len(idles), 1)
        self.assertGreater(idles[0], self.main(rdir).index(steer[0]))
        self.assertEqual(s["turns"], 1)
        self.assertEqual([(c["request_id"], c["type"], c["mode"], c["dropped"]) for c in s["control"]],
                         [("s1", "send", "immediate", False)])
        self.assertTrue(s["control"][0]["at"])
        # After the end: the stored reply still (R3-15); a new request is refused.
        code, late = self.send(rid, "Also say PINEAPPLE.", "--request-id", "s1")
        self.assertEqual((code, late["accepted"], late["message_id"], late["state"]), (0, True, r["message_id"],
                                                                                       "done"))
        code, refused = self.send(rid, "One more.", "--request-id", "s2")
        self.assertEqual((code, refused["kind"]), (3, "usage"), refused)
        self.assertEqual(len([p for p in self.sends() if p.get("mode") == "immediate"]), 1)

    def test_enqueue_runs_as_the_next_turn(self):
        self.save_scenario(turns=[[{"until": self.gate("g1")}, {"message": "first"}], [{"message": "second"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, r = self.send(rid, "Then do this.", "--mode", "enqueue", "--request-id", "q1")
        self.assertEqual((code, r["accepted"], r["mode"], r["message_id"], r["queued"]), (0, True, "enqueue", None, 1),
                         r)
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
        self.assertEqual(cd.read_json(os.path.join(rdir, "progress.json"))["queued"], 0)

    def test_an_immediate_message_landing_after_the_idle_gets_its_own_turn(self):
        # The runtime starts the message's turn a second after the first turn's idle: the run must not end on that
        # idle while the message is unconfirmed.
        self.save_scenario(steer_after_idle=1.0,
                           turns=[[{"message": "first"}, {"until": self.gate("g1")}], [{"message": "second"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, r = self.send(rid, "Late steer.")
        self.assertEqual((code, r["accepted"]), (0, True), r)
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], self.answer(s), s["turns"]), (0, "done", "second", 2), s)
        events = self.main(rdir)
        first_idle = next(i for i, e in enumerate(events) if e["type"] == "session.idle")
        late = next(i for i, e in enumerate(events) if e["type"] == "user.message"
                    and e["data"].get("messageId") == r["message_id"])
        self.assertEqual(events[late]["data"]["delivery"], "idle")
        self.assertGreater(late, first_idle)
        self.assertEqual([i for i, e in enumerate(events) if e["type"] == "session.idle"][1:2] > [late], True)

    def test_stop_during_a_queued_turn_drops_the_rest(self):
        self.save_scenario(turns=[[{"until": self.gate("g1")}, {"message": "first"}],
                                  [{"until": self.gate("g2")}, {"message": "second"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        for q in ("q1", "q2"):
            code, r = self.send(rid, f"Queued {q}.", "--mode", "enqueue", "--request-id", q)
            self.assertEqual((code, r["accepted"]), (0, True), r)
        self.assertEqual(r["queued"], 2)
        self.open_gate("g1")
        self.turn_started(rdir, 2)  # q1's turn runs, q2 waits
        self.assertEqual(len(self.sends()), 2)
        code, st = self.cli("stop", rid)
        self.assertEqual((code, st["state"]), (0, "aborted"), st)
        s = self.cli("result", rid)[1]
        self.assertEqual((s["state"], s["failure_reason"]), ("aborted", "aborted"))
        self.assertEqual([(c["request_id"], c["dropped"]) for c in s["control"]], [("q1", False), ("q2", True)])
        self.assertEqual(len(self.sends()), 2)
        self.assertTrue(os.path.exists(os.path.join(rdir, "control", "closed")))
        code, late = self.send(rid, "After the end.", "--mode", "enqueue")
        self.assertEqual(code, 3, late)

    def test_interrupt_with_a_message_continues_the_run(self):
        self.save_scenario(turns=[[{"wait": 60}], [{"message": "continued"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, q = self.send(rid, "Queued first.", "--mode", "enqueue", "--request-id", "q1")
        self.assertEqual((code, q["queued"]), (0, 1), q)
        code, r = self.cli("interrupt", rid, "--prompt-file", self.brief("Do this instead."), "--request-id", "i1")
        self.assertEqual(code, 0, r)
        self.assertEqual(r, {"run_id": rid, "interrupted": True, "continues": True, "state": r["state"]})
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], self.answer(s), s["interrupted"]), (0, "done", "continued", True), s)
        self.assertIn("session.abort", self.methods())
        self.assertEqual([p["prompt"] for p in self.sends()][1:], ["Do this instead."])
        # V5 order: the aborted turn ends (abort, aborted idle) before the continuation's message.
        order = [(e["type"], (e.get("data") or {}).get("aborted"), (e.get("data") or {}).get("kind"))
                 for e in self.main(rdir) if e["type"] in ("abort", "session.idle", "user.message",
                                                           cd.sdk_events.SEND, cd.sdk_events.CONTROL)]
        self.assertEqual(order, [(cd.sdk_events.SEND, None, "initial"), ("user.message", None, None),
                                 (cd.sdk_events.CONTROL, None, None), (cd.sdk_events.CONTROL, None, None),
                                 ("abort", None, None), ("session.idle", True, None),
                                 (cd.sdk_events.CONTROL, None, None), (cd.sdk_events.SEND, None, "interrupt"),
                                 ("user.message", None, None), ("session.idle", None, None)])
        self.assertEqual([(c["request_id"], c["type"], c["dropped"]) for c in s["control"]],
                         [("q1", "send", True), ("i1", "interrupt", False)])
        self.assertEqual(s["turns"], 2)

    def test_interrupt_without_a_message_ends_the_run_and_resume_continues_it(self):
        self.save_scenario(turns=[[{"wait": 60}], [{"message": "resumed answer"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, r = self.cli("interrupt", rid, "--request-id", "i1")
        self.assertEqual((code, r["interrupted"], r["continues"]), (0, True, False), r)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["failure_reason"], s["interrupted"]),
                         (2, "aborted", "interrupted", True), s)
        self.assertEqual([(c["request_id"], c["type"]) for c in s["control"]], [("i1", "interrupt")])
        # The retry after the end gets the stored reply (R3-15).
        code, again = self.cli("interrupt", rid, "--request-id", "i1")
        self.assertEqual((code, again["interrupted"], again["continues"], again["state"]), (0, True, False, "aborted"))
        code, other = self.cli("interrupt", rid, "--request-id", "i2")
        self.assertEqual(code, 3, other)
        self.save_scenario(turns=[[{"message": "resumed answer"}]])  # the resumed run's runtime starts its turns anew
        code, out = self.resume_and_wait(rid, wait=120)
        self.assertEqual((code, out["state"], self.answer(out)), (0, "done", "resumed answer"), out)
        self.assertEqual(out["session_uuid"], s["session_uuid"])

    def test_an_interrupt_ends_the_run_when_the_turn_never_goes_idle(self):
        # The runtime answers abort (or never answers it) but the turn goes on: the run still ends interrupted, not
        # at the turn's end or the deadline.
        for abort in ("ignored", "hang"):
            changes = {"abort": "ignored"} if abort == "ignored" else {"hang": "session.abort"}
            self.save_scenario(turns=[[{"wait": 120}]], **changes)
            rid, rdir = self.start("--timeout", "600")
            self.turn_started(rdir)
            code, r = self.cli("interrupt", rid)
            self.assertEqual((code, r["interrupted"], r["continues"]), (0, True, False), r)
            code, s = self.finish(rid)
            self.assertEqual((code, s["state"], s["failure_reason"]), (2, "aborted", "interrupted"), (abort, s))
            self.assertNotIn("session.idle", [e["type"] for e in self.main(rdir)], abort)  # the turn never ended
            self.assertLess(s["duration_s"], 60, abort)
            if abort == "hang":
                self.assertIn("session.abort did not answer within 1 s", s["warnings"])
            self.save_scenario(abort=None, hang=None)

    def test_a_failed_abort_leaves_the_run_taking_requests(self):
        self.save_scenario(abort="error", turns=[[{"until": self.gate("g1")}, {"message": "the answer"}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, r = self.cli("interrupt", rid)
        self.assertEqual((code, r["interrupted"], r["kind"]), (1, False, "internal"), r)
        self.assertIn("abort failed", r["error"])
        code, r = self.send(rid, "Steer.")
        self.assertEqual((code, r["accepted"]), (0, True), r)
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["interrupted"]), (0, "done", False), s)

    def test_a_continuation_that_fails_before_its_idle(self):
        error = {"event": {"type": "session.error", "data": {"errorType": "model", "message": "model failed"}}}
        self.save_scenario(turns=[[{"wait": 60}], [error, {"exit": 3}]])
        rid, rdir = self.start()
        self.turn_started(rdir)
        code, r = self.cli("interrupt", rid, "--prompt-file", self.brief("Do this instead."))
        self.assertEqual((code, r["continues"]), (0, True), r)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["failure_reason"], s["interrupted"]),
                         (2, "failed", "copilot_error", True), s)
        self.assertIn("model failed", s["error"])

    def test_a_supervisor_that_does_not_reply(self):
        os.environ["COPILOT_DELEGATE_CONTROL_TIMEOUT"] = "1"
        self.save_scenario(turn=[{"until": self.gate("g1")}, {"message": "the answer"}])
        rid, rdir = self.start()
        self.turn_started(rdir)
        sup = cd.read_json(os.path.join(rdir, "supervisor.json"))
        os.kill(sup["pid"], signal.SIGSTOP)
        try:
            code, r = self.send(rid, "Steer.", "--request-id", "s1")
            self.assertEqual((code, r["kind"], r["request_id"], r["state"]), (1, "internal", "s1", "running"), r)
        finally:
            os.kill(sup["pid"], signal.SIGCONT)
        os.environ["COPILOT_DELEGATE_CONTROL_TIMEOUT"] = "30"
        code, r = self.send(rid, "Steer.", "--request-id", "s1")
        self.assertEqual((code, r["accepted"]), (0, True), r)
        self.assertEqual(len([p for p in self.sends() if p.get("mode") == "immediate"]), 1)
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"]), (0, "done"), s)

    def test_a_dead_supervisor_leaves_an_ended_run(self):
        self.save_scenario(turn=[{"until": self.gate("g1")}, {"message": "the answer"}])
        rid, rdir = self.start()
        self.turn_started(rdir)
        sup = cd.read_json(os.path.join(rdir, "supervisor.json"))
        os.kill(sup["pid"], signal.SIGKILL)
        self.poll(lambda: not cd.alive(sup["pid"], sup["start"]), "supervisor gone")
        code, r = self.send(rid, "Steer.")
        self.assertEqual((code, r["kind"]), (3, "usage"), r)
        self.assertEqual(self.cli("result", rid)[1]["failure_reason"], "supervisor_lost")

    def test_requests_the_supervisor_refuses(self):
        self.save_scenario(turn=[{"until": self.gate("g1")}, {"message": "the answer"}])
        rid, rdir = self.start()
        self.turn_started(rdir)
        inbox = os.path.join(rdir, "control")
        with open(os.path.join(inbox, f"{0:020d}-raw1.json"), "w") as f:
            json.dump({"v": 2, "request_id": "raw1", "type": "send", "mode": "immediate", "prompt": "x"}, f)
        receipt = os.path.join(inbox, "done", "raw1.json")
        self.poll(lambda: os.path.exists(receipt), "protocol receipt")
        self.assertEqual(cd.read_json(receipt)["reply"], {"accepted": False, "reason": "protocol"})
        self.assertFalse(os.path.exists(os.path.join(inbox, f"{0:020d}-raw1.json")))
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["control"]), (0, "done", []), s)


if __name__ == "__main__":
    unittest.main()

"""The control channel's protocol (lib/control.py) and the `send` / `interrupt` commands' checks, without a live run:
receipts, request ids, the close sequence and the receipt re-check after `closed` (R5-13)."""
from helpers import Env, cd  # noqa: F401 (first: offline guard)
from sdk_helpers import SdkEnv

import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

control = cd.control


def request(rid="r1", prompt="Steer.", type_="send", mode="enqueue"):
    return {"request_id": rid, "type": type_, "mode": mode, "prompt": prompt, "at": control.stamp(0)}


class Protocol(unittest.TestCase):
    def setUp(self):
        self.run_dir = tempfile.mkdtemp(prefix="cd-control-")
        self.addCleanup(shutil.rmtree, self.run_dir, True)

    def receipt(self, req, reply):
        control.prepare(self.run_dir)
        control.write_atomic(control.receipt_path(self.run_dir, req["request_id"]),
                             {"request_hash": control.request_hash(req), "reply": reply})

    def test_the_hash_covers_the_payload_not_the_time(self):
        a, b = request(), dict(request(), at="later")
        self.assertEqual(control.request_hash(a), control.request_hash(b))
        for change in ({"prompt": "Other."}, {"mode": None}, {"type": "interrupt"}):
            self.assertNotEqual(control.request_hash(a), control.request_hash(dict(a, **change)), change)

    def test_a_stored_reply_is_returned_and_another_payload_refused(self):
        req = request()
        self.assertIsNone(control.outcome(self.run_dir, "r1", control.request_hash(req)))
        self.receipt(req, {"accepted": True})
        self.assertEqual(control.outcome(self.run_dir, "r1", control.request_hash(req)), ("reply", {"accepted": True}))
        with self.assertRaises(control.Mismatch):
            control.outcome(self.run_dir, "r1", control.request_hash(request(prompt="Other.")))

    def test_the_receipt_is_read_again_after_closed(self):
        req = request()
        digest = control.request_hash(req)
        control.prepare(self.run_dir)
        real = control.closed

        def closing(run_dir):
            # The supervisor acts on the request and closes between the command's two looks (R5-13).
            self.receipt(req, {"accepted": True, "mode": "enqueue"})
            control.write_atomic(os.path.join(control.inbox(run_dir), control.CLOSED), {})
            return real(run_dir)

        self.assertFalse(os.path.exists(control.receipt_path(self.run_dir, "r1")))
        with mock.patch.object(control, "closed", closing):
            self.assertEqual(control.outcome(self.run_dir, "r1", digest),
                             ("reply", {"accepted": True, "mode": "enqueue"}))
        self.assertEqual(control.outcome(self.run_dir, "r2", control.request_hash(request("r2"))), ("closed", None))

    def test_submit_writes_once_and_refuses_another_payload_under_a_pending_id(self):
        control.submit(self.run_dir, request())
        control.submit(self.run_dir, request())
        files = control.pending_files(self.run_dir)
        self.assertEqual(len(files), 1)
        self.assertRegex(os.path.basename(files[0]), r"^[0-9]{20}-r1\.json$")
        self.assertEqual(control.read(files[0])["v"], control.VERSION)
        with self.assertRaises(control.Mismatch):
            control.submit(self.run_dir, request(prompt="Other."))
        control.submit(self.run_dir, request("r2"))
        self.assertEqual([os.path.basename(p).split("-", 1)[1] for p in control.pending_files(self.run_dir)],
                         ["r1.json", "r2.json"])

    def test_await_reply_ends_on_the_summary_or_the_timeout(self):
        req = request()
        digest = control.request_hash(req)
        self.assertEqual(control.await_reply(self.run_dir, "r1", digest, 30, lambda: True), ("ended", None))
        self.assertIsNone(control.await_reply(self.run_dir, "r1", digest, 0, lambda: False))
        self.receipt(req, {"accepted": True})
        self.assertEqual(control.await_reply(self.run_dir, "r1", digest, 30, lambda: True),
                         ("reply", {"accepted": True}))

    def test_close_answers_what_is_left_then_writes_closed(self):
        acted = request("a1")
        control.submit(self.run_dir, request("p1"))
        control.submit(self.run_dir, request("p2", type_="interrupt", mode=None, prompt="Instead."))
        control.submit(self.run_dir, acted)  # a second copy of a request already answered
        self.receipt(acted, {"accepted": True, "mode": "enqueue"})
        with open(os.path.join(control.inbox(self.run_dir), f"{1:020d}-bad.json"), "w") as f:
            f.write("{torn")
        written = []
        real = control.write_atomic

        def log(path, obj):
            written.append(os.path.relpath(path, control.inbox(self.run_dir)))
            real(path, obj)

        with mock.patch.object(control, "write_atomic", log):
            control.close(self.run_dir)
        self.assertEqual(written, ["done/p1.json", "done/p2.json", "closed"])
        self.assertEqual(control.pending_files(self.run_dir), [])
        self.assertEqual(control.read(control.receipt_path(self.run_dir, "p1"))["reply"],
                         {"accepted": False, "reason": "run ended"})
        self.assertEqual(control.read(control.receipt_path(self.run_dir, "p2"))["reply"],
                         {"accepted": False, "reason": "run ended", "interrupted": False, "continues": False})
        self.assertEqual(control.read(control.receipt_path(self.run_dir, "a1"))["reply"],
                         {"accepted": True, "mode": "enqueue"})
        self.assertTrue(control.closed(self.run_dir))
        written.clear()
        with mock.patch.object(control, "write_atomic", log):
            control.close(self.run_dir)  # idempotent
        self.assertEqual(written, [])


class TestScale(unittest.TestCase):
    def test_only_a_shortening_scale_is_honoured(self):
        for value, want in (("0.2", 2.0), ("1", 10.0), ("", 10.0), ("0", 10.0), ("-1", 10.0), ("5", 10.0),
                            ("nan", 10.0), ("inf", 10.0), ("x", 10.0)):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"COPILOT_DELEGATE_TEST_SCALE": value}):
                self.assertEqual(cd.control.scaled(10), want)


class Commands(SdkEnv):
    def setUp(self):
        super().setUp()
        self.install_engine()

    def ended_run(self):
        """An ended run against the fake runtime."""
        code, out = self.run_and_wait()
        self.assertEqual(code, 0, out)
        return out["run_id"], out["run_dir"]

    def send(self, run_id, *extra, text="Steer."):
        return self.cli("send", run_id, "--prompt-file", self.brief(text), *extra)

    def test_wait_words(self):
        rid, _ = self.ended_run()
        for argv in (("wait", rid, "nan"), ("wait", rid, "inf"), ("wait", rid, "-5"), ("wait", "--any", rid, "1")):
            with self.subTest(argv=argv):
                code, e = self.cli(*argv)
                self.assertEqual((code, e["kind"]), (3, "usage"), e)
        other, _ = self.ended_run()
        for argv in (("wait", rid, "30", other), ("wait", rid, other, "5"), ("wait", rid, other)):
            with self.subTest(argv=argv):
                code, w = self.cli(*argv)
                self.assertEqual((code, w["run_id"], w["state"]), (0, rid, "done"), w)

    def test_wait_keeps_the_order_given_and_defaults_below_bash_limit(self):
        a, _ = self.ended_run()
        b, _ = self.ended_run()
        for argv, seconds in ((("wait", a, b), cd.WAIT_SECONDS), (("wait", a, b, "5"), 5), (("wait", a, "5", b), 5)):
            with self.subTest(argv=argv), mock.patch.object(cd, "wait_for", return_value=0) as w:
                self.assertEqual(cd.main(list(argv)), 0)
                self.assertEqual([(os.path.basename(d), conv) for d, conv in w.call_args[0][0]], [(a, a), (b, b)])
                self.assertEqual(w.call_args[0][1], seconds)
        self.assertLess(cd.WAIT_SECONDS, 600)

    def test_the_message_may_follow_the_options(self):
        for argv in (["send", "r1", "--now", "Go on."], ["send", "--now", "r1", "Go on."],
                     ["send", "r1", "Go on.", "--now"]):
            args = cd.parse_args(argv)
            self.assertEqual((args.run, args.message, args.now), ("r1", "Go on.", True), argv)
        args = cd.parse_args(["send", "r1", "--now", "--", "-Go on."])
        self.assertEqual((args.run, args.message, args.now), ("r1", "-Go on.", True))

    def test_usage_errors_exit_3(self):
        code, out = self.run_and_wait()
        self.assertEqual(code, 0, out)
        rid = out["run_id"]
        for argv in (["send", rid, "--prompt-file", self.brief(), "--request-id", "bad id"],
                     ["send", rid, "--prompt-file", self.brief(), "--request-id", "x" * 65],
                     ["send", rid, "Go on.", "--now", "--request-id", "a/b"],
                     ["send", rid],
                     ["send", rid, " \n"],
                     ["send", rid, "Go on.", "--prompt-file", self.brief()],
                     ["send", rid, "--now", "Go on.", "And more."],
                     ["send", rid, "--prompt-file", self.brief(" \n")],
                     ["send", rid, "--now", "--prompt-file", self.brief("")],
                     ["send", rid, "--prompt-file", self.brief(), "--mode", "enqueue"],
                     ["send", rid, "--now", "--prompt-file", os.path.join(self.tmp, "missing.md")],
                     ["send", "20260101-000000-abcdef", "--prompt-file", self.brief()],
                     ["send", "nonsense", "--prompt-file", self.brief()],
                     ["interrupt", rid], ["result", rid], ["tail", rid], ["pending"], ["approve", rid],
                     ["decide", rid, "a1"], ["decide", rid, "a1", "allow"], ["decide", rid]):
            code, res = self.cli(*argv)
            self.assertEqual((code, res["kind"]), (3, "usage"), (argv, res))
        # An explicit empty --prompt-file is refused for itself.
        for argv in (["send", rid, "--prompt-file", ""], ["send", rid, "--now", "--prompt-file", ""]):
            code, res = self.cli(*argv)
            self.assertEqual((code, res["kind"]), (3, "usage"), (argv, res))
            self.assertIn("prompt-file", res["error"], (argv, res))

    def test_an_ended_run_returns_stored_replies_and_continues_on_a_new_request(self):
        rid, rdir = self.ended_run()
        req = {"type": "send", "mode": "enqueue", "prompt": "Steer."}
        control.prepare(rdir)
        control.write_atomic(control.receipt_path(rdir, "s1"), {"request_hash": control.request_hash(req), "reply": {
            "accepted": True, "mode": "enqueue", "message_id": None, "queued": 1}})
        control.write_atomic(os.path.join(control.inbox(rdir), control.CLOSED), {})
        code, res = self.send(rid, "--request-id", "s1")
        self.assertEqual((code, res), (0, {"run_id": rid, "request_id": "s1", "accepted": True, "delivery": "queued",
                                           "queued": 1, "state": "done"}))
        code, res = self.send(rid, "--request-id", "s1", text="Another.")
        self.assertEqual((code, res["kind"]), (3, "usage"), res)
        self.assertIn("another request", res["error"])
        before = sorted(os.walk(os.path.join(rdir, "control")))
        code, res = self.send(rid, "--request-id", "s2")
        self.assertEqual((code, res["run_id"], res["turn"], res["state"]), (0, rid, 2, "running"), res)
        self.assertEqual(sorted(os.walk(os.path.join(rdir, "control"))), before)  # nothing written to the ended turn
        self.assertEqual(self.cli("wait", rid, "60")[1]["turn"], 2)

    def test_a_send_refused_at_close_starts_the_next_turn(self):
        rid, rdir = self.ended_run()
        req = {"type": "send", "mode": "enqueue", "prompt": "Steer."}
        control.prepare(rdir)
        control.write_atomic(control.receipt_path(rdir, "s1"), {"request_hash": control.request_hash(req),
                                                               "reply": control.refusal(req, control.RUN_ENDED)})
        code, res = self.send(rid, "--request-id", "s1")
        self.assertEqual((code, res["run_id"], res["turn"]), (0, rid, 2), res)
        self.assertEqual(self.cli("wait", rid, "60")[1]["state"], "done")

    def test_a_retry_with_the_request_id_finds_the_turn_it_started(self):
        rid, _ = self.ended_run()
        code, res = self.send(rid, "--request-id", "c1")
        self.assertEqual((code, res["turn"], res["delivery"]), (0, 2, "new turn"), res)
        self.assertEqual(self.cli("wait", rid, "60")[1]["state"], "done")
        code, res = self.send(rid, "--request-id", "c1")
        self.assertEqual((code, res["turn"], res["delivery"], res["state"]), (0, 2, "new turn", "done"), res)
        self.assertEqual(self.cli("status", rid)[1]["turn"], 2)  # no third turn
        code, res = self.send(rid, "--request-id", "c1", text="Another.")
        self.assertEqual((code, res["kind"]), (3, "usage"), res)

    def test_a_retry_after_a_failed_launch_tries_again(self):
        rid, _ = self.ended_run()
        real = cd.wait_ready
        with mock.patch.object(cd, "wait_ready", side_effect=RuntimeError("the supervisor failed to start")):
            code, res = self.send(rid, "--request-id", "c1")
        self.assertEqual(code, 1, res)
        with mock.patch.object(cd, "wait_ready", side_effect=real):
            code, res = self.send(rid, "--request-id", "c1")
        self.assertEqual((code, res["delivery"], res["state"]), (0, "new turn", "running"), res)
        self.assertEqual(self.cli("wait", rid, "60")[1]["state"], "done")

    def test_a_send_to_a_closing_turn_waits_for_it_then_continues(self):
        rid, rdir = self.ended_run()
        control.prepare(rdir)
        control.write_atomic(os.path.join(control.inbox(rdir), control.CLOSED), {})
        real, until = cd.current_state, time.monotonic() + 1

        def closing(d):  # the turn's summary is not written yet for a second
            st = real(d)
            return dict(st, state="running") if d == rdir and time.monotonic() < until else st

        with mock.patch.object(cd, "current_state", side_effect=closing):
            code, res = self.send(rid)
        self.assertEqual((code, res["turn"]), (0, 2), res)
        self.assertEqual(self.cli("wait", rid, "60")[1]["state"], "done")

    def test_a_turn_that_never_settles_is_reported(self):
        rid, rdir = self.ended_run()
        control.prepare(rdir)
        control.write_atomic(os.path.join(control.inbox(rdir), control.CLOSED), {})
        real = cd.current_state
        with mock.patch.object(cd, "SETTLE_SECONDS", 0.5), mock.patch.object(
                cd, "current_state", side_effect=lambda d: dict(real(d), state="running") if d == rdir else real(d)):
            code, res = self.send(rid)
        self.assertEqual((code, res["kind"]), (1, "internal"), res)
        self.assertIn("still closing", res["error"])

    def test_a_file_in_runs_is_skipped(self):
        rid, _ = self.ended_run()
        open(os.path.join(cd.runs_dir(), ".DS_Store"), "w").close()
        self.assertEqual(self.cli("status", rid)[1]["state"], "done")
        code, res = self.send(rid)
        self.assertEqual((code, res["turn"]), (0, 2), res)
        self.assertEqual(self.cli("wait", rid, "60")[1]["state"], "done")
        self.assertEqual(self.cli("gc")[0], 0)

    def test_a_failed_send_keeps_its_error(self):
        rid, rdir = self.ended_run()
        req = {"type": "send", "mode": "enqueue", "prompt": "Steer."}
        control.prepare(rdir)
        reply = dict(control.refusal(req, "error"), error="TimeoutError: no answer")
        control.write_atomic(control.receipt_path(rdir, "s1"), {"request_hash": control.request_hash(req),
                                                               "reply": reply})
        code, res = self.send(rid, "--request-id", "s1")
        self.assertEqual((code, res["kind"], res["reason"]), (1, "internal", "error"), res)
        self.assertIn("TimeoutError: no answer", res["error"])


if __name__ == "__main__":
    unittest.main()

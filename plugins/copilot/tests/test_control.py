"""The control channel's protocol (lib/control.py) and the `send` / `interrupt` commands' checks, without a live run:
receipts, request ids, the close sequence and the receipt re-check after `closed` (R5-13)."""
from helpers import Env, cd  # noqa: F401 (first: offline guard)
from sdk_helpers import SdkEnv

import os
import shutil
import tempfile
import unittest
from unittest import mock

control = cd.control


def request(rid="r1", prompt="Steer.", type_="send", mode="immediate"):
    return {"request_id": rid, "type": type_, "mode": mode, "prompt": prompt, "at": control.stamp(0)}


class Protocol(unittest.TestCase):
    def setUp(self):
        self.run_dir = tempfile.mkdtemp(prefix="cd-control-")
        self.addCleanup(__import__("shutil").rmtree, self.run_dir, True)

    def receipt(self, req, reply):
        control.prepare(self.run_dir)
        control.write_atomic(control.receipt_path(self.run_dir, req["request_id"]),
                             {"request_hash": control.request_hash(req), "reply": reply})

    def test_the_hash_covers_the_payload_not_the_time(self):
        a, b = request(), dict(request(), at="later")
        self.assertEqual(control.request_hash(a), control.request_hash(b))
        for change in ({"prompt": "Other."}, {"mode": "enqueue"}, {"type": "interrupt"}):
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
            self.receipt(req, {"accepted": True, "mode": "immediate"})
            control.write_atomic(os.path.join(control.inbox(run_dir), control.CLOSED), {})
            return real(run_dir)

        self.assertFalse(os.path.exists(control.receipt_path(self.run_dir, "r1")))
        with mock.patch.object(control, "closed", closing):
            self.assertEqual(control.outcome(self.run_dir, "r1", digest),
                             ("reply", {"accepted": True, "mode": "immediate"}))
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
        control.submit(self.run_dir, request("p2", type_="interrupt", mode=None, prompt=None))
        control.submit(self.run_dir, acted)  # a second copy of a request already answered
        self.receipt(acted, {"accepted": True, "mode": "immediate"})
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
                         {"accepted": True, "mode": "immediate"})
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

    def test_listings_skip_files_and_runs_removed_meanwhile(self):
        rid, rdir = self.ended_run()
        with open(os.path.join(cd.runs_dir(), ".DS_Store"), "w") as f:
            f.write("x")
        self.assertEqual(self.cli("pending"), (0, {"pending": []}))
        code, st = self.cli("status")
        self.assertEqual((code, [r["run_id"] for r in st["runs"]]), (0, [rid]))
        gone = os.path.join(cd.runs_dir(), "20260101-000000-abcdef")
        os.makedirs(gone)
        cd.write_json_atomic(os.path.join(gone, "run.json"), dict(self.meta({"run_dir": rdir}), run_id=os.path.basename(gone)))
        real = cd.current_state

        def vanishing(d, *a, **kw):  # gc removes the run between the listing and the read
            if d == gone:
                shutil.rmtree(gone)
                raise FileNotFoundError(d)
            return real(d, *a, **kw)
        with mock.patch.object(cd, "current_state", vanishing):
            self.assertEqual(self.cli("pending"), (0, {"pending": []}))
        os.makedirs(gone)
        cd.write_json_atomic(os.path.join(gone, "run.json"), dict(self.meta({"run_dir": rdir}), run_id=os.path.basename(gone)))
        with mock.patch.object(cd, "current_state", vanishing):
            code, st = self.cli("status")
        self.assertEqual((code, [r["run_id"] for r in st["runs"]]), (0, [rid]))

        def broken(d, *a, **kw):  # any other error still surfaces
            raise FileNotFoundError(d)
        with mock.patch.object(cd, "current_state", broken):
            self.assertNotEqual(self.cli("status")[0], 0)

    def test_wait_words(self):
        rid, _ = self.ended_run()
        for argv in (("wait", rid, "nan"), ("wait", rid, "inf"), ("wait", rid, "-5"), ("wait", "--any", rid, "-1")):
            with self.subTest(argv=argv):
                code, e = self.cli(*argv)
                self.assertEqual((code, e["kind"]), (3, "usage"), e)
        other, _ = self.ended_run()
        for argv in (("wait", rid, "30", "--any", other), ("wait", "--any", rid, "--any", other, "5"),
                     ("wait", rid, "--any", other, "5")):
            with self.subTest(argv=argv):
                code, w = self.cli(*argv)
                self.assertEqual((code, [r["run_id"] for r in w["runs"]]), (0, [rid, other]), w)

    def test_wait_keeps_the_order_given(self):
        a, _ = self.ended_run()
        b, _ = self.ended_run()
        for argv in (("wait", "--any", a, "--", b), ("wait", a, "--any", b), ("wait", "--any", a, b, "5")):
            with self.subTest(argv=argv), mock.patch.object(cd, "wait_for", return_value=0) as w:
                self.assertEqual(cd.main(list(argv)), 0)
                self.assertEqual([os.path.basename(d) for d in w.call_args[0][0]], [a, b])

    def test_usage_errors_exit_3(self):
        code, out = self.run_and_wait()
        self.assertEqual(code, 0, out)
        rid = out["run_id"]
        for argv in (["send", rid, "--prompt-file", self.brief(), "--request-id", "bad id"],
                     ["send", rid, "--prompt-file", self.brief(), "--request-id", "x" * 65],
                     ["interrupt", rid, "--request-id", "a/b"],
                     ["send", rid],
                     ["send", rid, "--prompt-file", self.brief(" \n")],
                     ["interrupt", rid, "--prompt-file", self.brief("")],
                     ["send", rid, "--prompt-file", self.brief(), "--mode", "later"],
                     ["interrupt", rid, "--prompt-file", os.path.join(self.tmp, "missing.md")],
                     ["send", "20260101-000000-abcdef", "--prompt-file", self.brief()],
                     ["send", "nonsense", "--prompt-file", self.brief()]):
            code, res = self.cli(*argv)
            self.assertEqual((code, res["kind"]), (3, "usage"), (argv, res))
        # An explicit empty --prompt-file is refused for itself.
        for argv in (["send", rid, "--prompt-file", ""], ["interrupt", rid, "--prompt-file", ""]):
            code, res = self.cli(*argv)
            self.assertEqual((code, res["kind"]), (3, "usage"), (argv, res))
            self.assertIn("prompt-file", res["error"], (argv, res))
        code, res = self.cli("interrupt", rid)
        self.assertEqual((code, res["kind"]), (3, "usage"), res)
        code, res = self.send(rid, "--request-id", "A-z_0.9" + "x" * 57)
        self.assertEqual(code, 3)
        self.assertIn("not active", res["error"])  # a 64-character id is valid

    def test_an_ended_run_refuses_new_requests_and_returns_stored_replies(self):
        rid, rdir = self.ended_run()
        before = sorted(os.walk(os.path.join(rdir, "control")))
        code, res = self.send(rid, "--request-id", "s1")
        self.assertEqual((code, res["kind"]), (3, "usage"), res)
        self.assertIn("not active", res["error"])
        self.assertEqual(sorted(os.walk(os.path.join(rdir, "control"))), before)  # nothing written for an ended run
        req = {"type": "send", "mode": "immediate", "prompt": "Steer."}
        control.prepare(rdir)
        control.write_atomic(control.receipt_path(rdir, "s1"), {"request_hash": control.request_hash(req), "reply": {
            "accepted": True, "mode": "immediate", "message_id": "m1", "queued": 0}})
        control.write_atomic(os.path.join(control.inbox(rdir), control.CLOSED), {})
        code, res = self.send(rid, "--request-id", "s1")
        self.assertEqual((code, res), (0, {"run_id": rid, "request_id": "s1", "accepted": True, "mode": "immediate",
                                           "message_id": "m1", "queued": 0, "state": "done"}))
        code, res = self.send(rid, "--request-id", "s1", text="Another.")
        self.assertEqual((code, res["kind"]), (3, "usage"), res)
        self.assertIn("another request", res["error"])
        code, res = self.send(rid, "--request-id", "s1", "--mode", "enqueue")
        self.assertEqual(code, 3, res)

    def test_a_reply_refused_at_close_exits_3(self):
        rid, rdir = self.ended_run()
        req = {"type": "interrupt", "mode": None, "prompt": None}
        control.prepare(rdir)
        control.write_atomic(control.receipt_path(rdir, "i1"), {"request_hash": control.request_hash(req),
                                                               "reply": control.refusal(req, control.RUN_ENDED)})
        code, res = self.cli("interrupt", rid, "--request-id", "i1")
        self.assertEqual((code, res["interrupted"], res["reason"], res["state"]), (3, False, "run ended", "done"))
        self.assertEqual(set(res), {"run_id", "interrupted", "continues", "state", "reason", "error", "kind"})
        self.assertEqual(res["kind"], "usage")

    def test_a_failed_send_keeps_its_error(self):
        rid, rdir = self.ended_run()
        req = {"type": "send", "mode": "immediate", "prompt": "Steer."}
        control.prepare(rdir)
        reply = dict(control.refusal(req, "error"), error="TimeoutError: no answer")
        control.write_atomic(control.receipt_path(rdir, "s1"), {"request_hash": control.request_hash(req),
                                                               "reply": reply})
        code, res = self.send(rid, "--request-id", "s1")
        self.assertEqual((code, res["kind"], res["reason"]), (1, "internal", "error"), res)
        self.assertIn("TimeoutError: no answer", res["error"])


if __name__ == "__main__":
    unittest.main()

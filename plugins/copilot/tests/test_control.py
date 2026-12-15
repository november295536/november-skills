"""The control channel's protocol (lib/control.py) and the `send` / `interrupt` commands' checks, without a live run:
receipts, request ids, the close sequence and the receipt re-check after `closed` (R5-13)."""
from helpers import Env, cd  # noqa: F401 (first: offline guard)

import contextlib
import io
import json
import lzma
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


class Commands(Env):
    def ended_run(self):
        """An ended run, marked as an SDK-engine run (the commands only read run.json and the control dir)."""
        code, out = self.run_and_wait()
        self.assertEqual(code, 0, out)
        meta = self.meta(out)
        meta["engine"] = "sdk"
        cd.write_json_atomic(os.path.join(out["run_dir"], "run.json"), meta)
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
        # An explicit empty --prompt-file is refused for itself, on a run whose engine has a control channel.
        sdk_rid, _ = self.ended_run()
        for argv in (["send", sdk_rid, "--prompt-file", ""], ["interrupt", sdk_rid, "--prompt-file", ""]):
            code, res = self.cli(*argv)
            self.assertEqual((code, res["kind"]), (3, "usage"), (argv, res))
            self.assertIn("prompt-file", res["error"], (argv, res))
        # A CLI-engine run has no control channel.
        code, res = self.send(rid)
        self.assertEqual((code, res["kind"]), (3, "usage"), res)
        self.assertIn("CLI engine", res["error"])
        code, res = self.cli("interrupt", rid)
        self.assertEqual((code, res["kind"]), (3, "usage"), res)
        self.assertFalse(os.path.exists(os.path.join(out["run_dir"], "control")))
        code, res = self.send(rid, "--request-id", "A-z_0.9" + "x" * 57)
        self.assertEqual(code, 3)
        self.assertIn("CLI engine", res["error"])  # a 64-character id is valid

    def test_an_ended_run_refuses_new_requests_and_returns_stored_replies(self):
        rid, rdir = self.ended_run()
        code, res = self.send(rid, "--request-id", "s1")
        self.assertEqual((code, res["kind"]), (3, "usage"), res)
        self.assertIn("not active", res["error"])
        self.assertFalse(os.path.exists(os.path.join(rdir, "control")))  # nothing written for an ended run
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


class Show(Env):
    """`show` and `models --picks` print files a caller could otherwise only read outside its working directory."""

    def raw(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cd.main(list(argv))
        return code, out.getvalue()

    def test_answer_and_diff(self):
        r = self.repo()
        os.environ.update(FAKE_MODE="edit,replay", FAKE_EDIT="a.txt")
        _, s = self.run_and_wait(cwd=r)
        with open(s["answer_file"]) as f:
            answer = f.read()
        self.assertTrue(answer)
        self.assertEqual(self.raw("show", s["run_id"], "answer"), (cd.EXIT_OK, answer))
        code, diff = self.raw("show", s["run_id"], "diff")
        self.assertEqual(code, cd.EXIT_OK)
        self.assertIn("a.txt", diff)

    def test_a_missing_patch_or_run_is_a_usage_error(self):
        os.environ.update(FAKE_MODE="replay")
        _, s = self.run_and_wait(cwd=self.repo())
        code, out = self.raw("show", s["run_id"], "diff")
        self.assertEqual((code, json.loads(out)["kind"]), (cd.EXIT_USAGE, "usage"))
        self.assertIn("no patch", json.loads(out)["error"])
        code, out = self.raw("show", "20990101-000000-abcdef", "answer")
        self.assertEqual(code, cd.EXIT_USAGE)
        self.assertIn("unknown run", json.loads(out)["error"])

    def test_a_compressed_answer(self):
        _, s = self.run_and_wait()
        with open(s["answer_file"], "rb") as f:
            answer = f.read()
        with lzma.open(s["answer_file"] + ".xz", "wb") as f:
            f.write(answer)
        os.unlink(s["answer_file"])
        self.assertEqual(self.raw("show", s["run_id"], "answer"), (cd.EXIT_OK, answer.decode()))

    def test_a_session_turn(self):
        code, out = self.cli("run", "--model", "m1", "--session", "s1", "--cwd", self.tmp, "--prompt-file",
                             self.brief(), "--wait", "30")
        out = self.quiet(out)
        self.assertEqual(out["state"], "done")
        with open(out["answer_file"]) as f:
            self.assertEqual(self.raw("show", out["run_id"], "answer"), (cd.EXIT_OK, f.read()))

    def test_max_bytes(self):
        _, s = self.run_and_wait()
        with open(s["answer_file"]) as f:
            answer = f.read()
        self.assertGreater(len(answer.encode()), 5)
        code, out = self.raw("show", s["run_id"], "answer", "--max-bytes", "3")
        head, size = answer.encode()[:3].decode(), len(answer.encode())
        self.assertNotIn("\n", head)
        self.assertEqual((code, out), (cd.EXIT_OK, f"{head}\n[truncated: showing 3 of {size} bytes]\n"))
        self.assertEqual(self.raw("show", s["run_id"], "answer", "--max-bytes", "-1")[0], cd.EXIT_USAGE)

    def test_model_picks(self):
        home = os.path.join(self.tmp, "home")
        os.environ["HOME"] = home
        bundled = os.path.join(cd.engine_setup.PLUGIN, "skills", "delegate", "models.example.md")
        code, out = self.raw("models", "--picks")
        with open(bundled) as f:
            self.assertEqual((code, out), (cd.EXIT_OK, f"<!-- source: {bundled} -->\n{f.read()}"))
        own = os.path.join(home, ".config", "copilot-delegate", "models.md")
        os.makedirs(os.path.dirname(own))
        with open(own, "w") as f:
            f.write("# mine\n")
        self.assertEqual(self.raw("models", "--picks"), (cd.EXIT_OK, f"<!-- source: {own} -->\n# mine\n"))


if __name__ == "__main__":
    unittest.main()

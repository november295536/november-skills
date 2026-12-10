"""Records of the previous format (fixtures/state-v1, format 1 without format_version) stay usable, and records this
code does not know (a newer format_version, an unknown engine) are read but never settled or modified."""
import json
import os

from helpers import Env, adopt, cd
import state_v1

MANIFEST = json.load(open(os.path.join(state_v1.FIXTURE, "manifest.json")))
RUNS = MANIFEST["runs"]


class V1State(Env):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "v1")
        self.head = state_v1.materialize(self.root)
        self.state = os.path.join(self.root, "state")
        self.repo_dir = os.path.join(self.root, "repo")
        os.environ.update(COPILOT_DELEGATE_STATE=self.state,
                          COPILOT_DELEGATE_USER_HOME=os.path.join(self.root, "user-copilot"))

    def run_json(self, rid):
        return cd.read_json(os.path.join(self.state, "runs", rid, "run.json"))

    def summary(self, rid):
        return cd.read_json(os.path.join(self.state, "runs", rid, "summary.json"))


class Previous(V1State):
    def test_fixture_is_format_1_and_its_repository_is_recreated(self):
        self.assertEqual(self.head, MANIFEST["head"])
        for rid in [RUNS["done"], RUNS["read_shell"], RUNS["lost"], *RUNS["session"]]:
            self.assertNotIn("format_version", self.run_json(rid))
            self.assertNotIn("engine", self.run_json(rid))
        self.assertEqual(self.run_json(RUNS["read_shell"])["options"]["tools"], "edit")
        self.assertIsNone(self.summary(RUNS["lost"]))

    def test_unadopted_state_is_refused_untouched(self):
        before = sorted(os.listdir(self.state))
        code, out = self.cli("status")
        self.assertEqual((code, out["kind"]), (cd.EXIT_INTERNAL, "state"))
        self.assertEqual(sorted(os.listdir(self.state)), before)
        self.assertIsNone(self.summary(RUNS["lost"]))

    def test_read(self):
        adopt(self.state)
        for rid in (RUNS["done"], RUNS["read_shell"], *RUNS["session"]):
            stored = self.summary(rid)
            code, out = self.cli("result", rid)
            self.assertEqual((code, out), (cd.EXIT_OK, stored))
        code, out = self.cli("status")
        self.assertEqual(code, cd.EXIT_OK)
        self.assertEqual({r["run_id"] for r in out["runs"]},
                         {RUNS["done"], RUNS["read_shell"], RUNS["lost"], *RUNS["session"]})
        self.assertEqual(self.cli("status", RUNS["done"])[1]["state"], "done")

    def test_settle_lost_run(self):
        adopt(self.state)
        code, out = self.cli("result", RUNS["lost"])
        self.assertEqual((code, out["state"], out["failure_reason"]),
                         (cd.EXIT_RUN_FAILED, "failed", "supervisor_lost"))
        self.assertEqual(self.summary(RUNS["lost"])["failure_reason"], "supervisor_lost")

    def resume(self, rid):
        adopt(self.state)
        old = self.run_json(rid)
        code, out = self.quiet_cli("resume", rid, "--prompt-file", self.brief("Go on."), "--wait", "30")
        self.assertEqual((code, out["state"], out["resumed_from"]), (cd.EXIT_OK, "done", rid))
        self.assertEqual(out["session_uuid"], old["session_uuid"])
        self.assertEqual(self.run_json(rid), old)  # the previous record is not rewritten
        new = self.run_json(out["run_id"])
        self.assertEqual((new["format_version"], new["engine"]), (2, "cli"))
        return old, new

    def quiet_cli(self, *argv):
        code, out = self.cli(*argv)
        return code, self.quiet(out)

    def test_resume(self):
        self.resume(RUNS["done"])

    def test_resume_tools_edit_record(self):
        # X11: it maps to auto (and --tools read to read-shell), which the CLI fallback refuses; the SDK engine's
        # resume of it is in test_sdk_decisions.LegacyEdit.
        adopt(self.state)
        for extra, text in (([], "--tools auto needs the SDK engine"), (["--tools", "read"], "read-shell needs the SDK")):
            code, out = self.cli("resume", RUNS["read_shell"], "--prompt-file", self.brief("Go on."), *extra)
            self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"), out)
            self.assertIn(text, out["error"])
            self.assertIn(f"resume it on the SDK engine ({cd.TO_SDK})", out["error"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.state, "runs"))), sorted(
            [RUNS["done"], RUNS["read_shell"], RUNS["lost"], *RUNS["session"]]))

    def test_session_turn(self):
        adopt(self.state)
        path = os.path.join(self.state, "sessions", "s1", "session.json")
        before = cd.read_json(path)
        code, out = self.quiet_cli("run", "--model", "m1", "--session", "s1", "--cwd", self.repo_dir,
                                   "--prompt-file", self.brief(), "--wait", "30")
        self.assertEqual((code, out["state"], out["resumed"], out["session_uuid"]),
                         (cd.EXIT_OK, "done", True, before["uuid"]))
        after = cd.read_json(path)
        self.assertEqual(after["format_version"], 2)
        self.assertEqual({k: after[k] for k in before if k != "current_run"},
                         {k: v for k, v in before.items() if k != "current_run"})

    def test_gc(self):
        adopt(self.state)
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "never")
        self.assertEqual(code, cd.EXIT_OK)
        self.assertEqual(set(out["pruned"]),
                         {RUNS["done"], RUNS["read_shell"], RUNS["lost"], *RUNS["session"], "session:s1"})
        self.assertEqual(out["removed"], [])
        self.assertTrue(self.run_json(RUNS["done"])["pruned"])
        code, res = self.cli("result", RUNS["done"])
        self.assertEqual((code, res["state"]), (cd.EXIT_OK, "done"))
        self.assertEqual(self.summary(RUNS["lost"])["failure_reason"], "supervisor_lost")

    def test_gc_purge(self):
        adopt(self.state)
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual(code, cd.EXIT_OK)
        self.assertEqual(set(out["removed"]),
                         {RUNS["done"], RUNS["read_shell"], RUNS["lost"], *RUNS["session"], "session:s1"})
        self.assertEqual(os.listdir(os.path.join(self.state, "runs")), [])
        self.assertEqual(os.listdir(os.path.join(self.state, "sessions")), [])


class Unknown(V1State):
    """m2: a record of a newer format or an unknown engine is read, never settled or modified."""

    def mark(self, rid, **fields):
        path = os.path.join(self.state, "runs", rid, "run.json")
        cd.write_json_atomic(path, dict(cd.read_json(path), **fields))
        return cd.read_json(path)

    def untouched(self, rid, record):
        self.assertEqual(self.run_json(rid), record)
        self.assertIsNone(self.summary(rid))
        self.assertFalse(os.path.exists(os.path.join(self.state, "runs", rid, "stop-requested")))

    def check_refused(self, **fields):
        adopt(self.state)
        record = self.mark(RUNS["lost"], **fields)
        for argv in (("result", RUNS["lost"]), ("wait", RUNS["lost"], "1"), ("stop", RUNS["lost"])):
            code, out = self.cli(*argv)
            self.assertEqual(code, cd.EXIT_USAGE, argv)
            self.assertIn("update the plugin", out["error"])
        code, out = self.cli("status", RUNS["lost"])
        self.assertEqual((code, out["state"]), (cd.EXIT_OK, "unknown"))
        code, out = self.cli("status")
        self.assertEqual({r["run_id"]: r["state"] for r in out["runs"]}[RUNS["lost"]], "unknown")
        code, out = self.cli("resume", RUNS["lost"], "--prompt-file", self.brief())
        self.assertEqual(code, cd.EXIT_USAGE)
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertNotIn(RUNS["lost"], out["pruned"] + out["removed"])
        self.assertTrue(any(RUNS["lost"] in w for w in out["warnings"]))
        self.assertIsNone(cd.settle(os.path.join(self.state, "runs", RUNS["lost"])))
        self.untouched(RUNS["lost"], record)

    def check_finished_read(self, **fields):
        adopt(self.state)
        rid = RUNS["done"]
        stored = self.summary(rid)
        record = self.mark(rid, **fields)
        rdir = os.path.join(self.state, "runs", rid)
        before = sorted(os.listdir(rdir))
        for argv in (("result", rid), ("wait", rid, "1")):
            code, out = self.cli(*argv)
            self.assertEqual((code, out), (cd.EXIT_OK, stored), argv)
        code, out = self.cli("status", rid)
        self.assertEqual((code, out["state"]), (cd.EXIT_OK, "done"))
        code, out = self.cli("stop", rid)
        self.assertEqual((code, out["state"]), (cd.EXIT_OK, "done"))
        code, out = self.cli("resume", rid, "--prompt-file", self.brief())
        self.assertEqual(code, cd.EXIT_USAGE)
        self.assertIn("update the plugin", out["error"])
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertNotIn(rid, out["pruned"] + out["removed"])
        self.assertTrue(any(rid in w for w in out["warnings"]))
        self.assertEqual((self.run_json(rid), self.summary(rid), sorted(os.listdir(rdir))), (record, stored, before))

    def test_finished_record_of_unknown_engine_is_read(self):
        self.check_finished_read(engine="future")

    def test_finished_record_of_newer_format_is_read(self):
        self.check_finished_read(format_version=3)

    def test_unknown_engine(self):
        self.check_refused(engine="future")

    def test_newer_format(self):
        self.check_refused(format_version=3)

    def test_newer_session(self):
        adopt(self.state)
        path = os.path.join(self.state, "sessions", "s1", "session.json")
        cd.write_json_atomic(path, dict(cd.read_json(path), format_version=3))
        before = cd.read_json(path)
        code, out = self.cli("run", "--model", "m1", "--session", "s1", "--cwd", self.repo_dir,
                             "--prompt-file", self.brief())
        self.assertEqual(code, cd.EXIT_USAGE)
        self.assertIn("update the plugin", out["error"])
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertNotIn("session:s1", out["pruned"] + out["removed"])
        self.assertEqual(cd.read_json(path), before)

    def test_session_turn_of_unknown_engine(self):
        adopt(self.state)
        self.mark(RUNS["session"][1], engine="future")
        code, out = self.cli("run", "--model", "m1", "--session", "s1", "--cwd", self.repo_dir,
                             "--prompt-file", self.brief())
        self.assertEqual(code, cd.EXIT_USAGE)
        self.assertIn("update the plugin", out["error"])

    def test_newer_archived_session(self):
        adopt(self.state)
        adir = os.path.join(self.state, "pruned-sessions", "s2-1000")
        os.makedirs(adir)
        cd.write_json_atomic(os.path.join(adir, "session.json"), {"format_version": 3, "engine": "future"})
        before = sorted(os.listdir(adir))
        code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
        self.assertEqual(code, cd.EXIT_OK)
        self.assertNotIn("pruned-sessions/s2-1000", out["removed"])
        self.assertTrue(any("pruned-sessions/s2-1000" in w for w in out["warnings"]))
        self.assertEqual(sorted(os.listdir(adir)), before)
        self.assertEqual(cd.read_json(os.path.join(adir, "session.json")), {"format_version": 3, "engine": "future"})

    def test_finish_session_leaves_a_newer_session_alone(self):
        path = os.path.join(self.state, "sessions", "s1", "session.json")
        cd.write_json_atomic(path, dict(cd.read_json(path), format_version=3))
        with open(path, "rb") as f:
            before = f.read()
        summary = {"warnings": []}
        self.assertEqual(cd.finish_session({"session": "s1"}, summary, {}, 1.0), {})
        self.assertTrue(any("update the plugin" in w for w in summary["warnings"]))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_unknown_format_values(self):
        for record, known in (({}, True), ({"format_version": 1, "engine": "cli"}, True), ({"format_version": 2}, True),
                              ({"format_version": 3}, False), ({"format_version": "1"}, False),
                              ({"format_version": True}, False), ({"engine": "future"}, False)):
            self.assertEqual(cd.unknown_format(record) is None, known, record)


if __name__ == "__main__":
    import unittest
    unittest.main()

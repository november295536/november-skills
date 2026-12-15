"""Records this code does not know (format 1, the CLI engine, a newer format_version, an unknown engine) are read but
never settled or modified."""
from sdk_helpers import cd  # noqa: F401 (first: offline guard)

import os

from test_sdk_runs import SdkRunEnv

FOREIGN = ({"format_version": 1, "engine": "cli"}, {"format_version": 3, "engine": "sdk"},
           {"format_version": 2, "engine": "future"})


class Unknown(SdkRunEnv):
    def mark(self, s, fields):
        path = os.path.join(s["run_dir"], "run.json")
        record = dict(cd.read_json(path), **fields)
        if fields.get("format_version") == 1:
            del record["format_version"]  # format 1 had none
        cd.write_json_atomic(path, record)
        return record

    def lost(self):
        """A run whose supervisor died before its summary."""
        _, s = self.run_sdk("--tools", "auto")
        os.unlink(os.path.join(s["run_dir"], "summary.json"))
        cd.write_json_atomic(os.path.join(s["run_dir"], "supervisor.json"), {"pid": 999999, "start": "x"})
        return s

    def test_unknown_format_values(self):
        for record, known in (({}, True), ({"format_version": 2, "engine": "sdk"}, True),
                              ({"format_version": 1, "engine": "cli"}, False), ({"engine": "sdk"}, False),
                              ({"format_version": 2}, False), ({"format_version": 3, "engine": "sdk"}, False),
                              ({"format_version": "2", "engine": "sdk"}, False),
                              ({"format_version": True, "engine": "sdk"}, False),
                              ({"format_version": 2, "engine": "future"}, False)):
            self.assertEqual(cd.unknown_format(record) is None, known, record)

    def test_a_foreign_run_without_summary_is_never_settled_stopped_resumed_or_removed(self):
        for fields in FOREIGN:
            with self.subTest(fields=fields):
                s = self.lost()
                rid, rdir = s["run_id"], s["run_dir"]
                record = self.mark(s, fields)
                before = sorted(os.listdir(rdir))
                for argv in (("result", rid), ("wait", rid, "1"), ("stop", rid)):
                    code, out = self.cli(*argv)
                    self.assertEqual(code, cd.EXIT_USAGE, (argv, out))
                    self.assertIn("written by another copilot-delegate version", out["error"])
                code, out = self.cli("status", rid)
                self.assertEqual((code, out["state"]), (cd.EXIT_OK, "unknown"), out)
                self.assertEqual({r["run_id"]: r["state"] for r in self.cli("status")[1]["runs"]}[rid], "unknown")
                code, out = self.cli("resume", rid, "--prompt-file", self.brief())
                self.assertEqual(code, cd.EXIT_USAGE, out)
                code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
                self.assertNotIn(rid, out["pruned"] + out["removed"])
                self.assertTrue(any(rid in w for w in out["warnings"]), out)
                self.assertIsNone(cd.settle(rdir))
                self.assertEqual((cd.read_json(os.path.join(rdir, "run.json")), sorted(os.listdir(rdir))),
                                 (record, before))

    def test_a_finished_foreign_run_is_read_but_not_resumed_or_removed(self):
        for fields in FOREIGN:
            with self.subTest(fields=fields):
                _, s = self.run_sdk("--tools", "auto")
                rid, rdir = s["run_id"], s["run_dir"]
                stored = cd.read_json(os.path.join(rdir, "summary.json"))
                record = self.mark(s, fields)
                before = sorted(os.listdir(rdir))
                for argv in (("result", rid), ("wait", rid, "1")):
                    self.assertEqual(self.cli(*argv), (cd.EXIT_OK, stored), argv)
                for argv in (("status", rid), ("stop", rid)):
                    code, out = self.cli(*argv)
                    self.assertEqual((code, out["state"]), (cd.EXIT_OK, "done"), argv)
                code, out = self.cli("resume", rid, "--prompt-file", self.brief())
                self.assertEqual(code, cd.EXIT_USAGE, out)
                self.assertIn("written by another copilot-delegate version", out["error"])
                code, out = self.cli("gc", "--older-than", "0", "--purge-after", "0")
                self.assertNotIn(rid, out["pruned"] + out["removed"])
                self.assertTrue(any(rid in w for w in out["warnings"]), out)
                self.assertEqual((cd.read_json(os.path.join(rdir, "run.json")),
                                  cd.read_json(os.path.join(rdir, "summary.json")), sorted(os.listdir(rdir))),
                                 (record, stored, before))


if __name__ == "__main__":
    import unittest
    unittest.main()

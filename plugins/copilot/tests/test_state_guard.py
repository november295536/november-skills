"""B1: the code refuses a state directory another copilot-delegate already uses, and adopts an absent or unused one."""
import os

from helpers import Env, cd


class StateGuard(Env):
    def setUp(self):
        super().setUp()
        self.fresh = os.path.join(self.tmp, "fresh-state")
        os.environ["COPILOT_DELEGATE_STATE"] = self.fresh

    def marker(self):
        return os.path.join(self.fresh, cd.ADOPTED)

    def test_absent_state_is_adopted_before_anything_is_created(self):
        code, out = self.cli("status")
        self.assertEqual((code, out), (cd.EXIT_OK, {"runs": []}))
        self.assertEqual(sorted(os.listdir(self.fresh)), ["gc.lock", cd.ADOPTED])
        self.assertEqual(cd.read_json(self.marker())["how"], "fresh")

    def test_two_commands_on_a_fresh_state(self):
        code, first = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, "--wait", "30")
        self.quiet(first)
        adopted = cd.read_json(self.marker())
        code2, second = self.cli("result", first["run_id"])
        self.assertEqual((code, first["state"], code2, second["state"]), (cd.EXIT_OK, "done", cd.EXIT_OK, "done"))
        self.assertEqual(cd.read_json(self.marker()), adopted)

    def test_empty_state_is_adopted(self):
        for d in ("runs", "sessions", "pruned-sessions", "trash"):
            os.makedirs(os.path.join(self.fresh, d))
        self.assertEqual(self.cli("gc")[0], cd.EXIT_OK)
        self.assertTrue(os.path.exists(self.marker()))

    def test_state_with_runs_and_no_marker_is_refused(self):
        for d in ("runs/20200101-000000-aaaaaa", "sessions/s", "pruned-sessions/s-1", "trash/x"):
            os.makedirs(os.path.join(self.fresh, d))
            for argv in (("status",), ("gc",), ("models",),
                         ("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)):
                code, out = self.cli(*argv)
                self.assertEqual((code, out["kind"]), (cd.EXIT_INTERNAL, "state"), (d, argv))
                self.assertIn("COPILOT_DELEGATE_STATE", out["error"])
            self.assertFalse(os.path.exists(self.marker()))
            os.rmdir(os.path.join(self.fresh, d))
        self.assertEqual(sorted(os.listdir(os.path.join(self.fresh, "runs"))), [])

    def test_adopted_state_with_runs_is_used(self):
        os.makedirs(os.path.join(self.fresh, "runs"))
        self.assertEqual(self.cli("status")[0], cd.EXIT_OK)
        os.makedirs(os.path.join(self.fresh, "runs", "20200101-000000-aaaaaa"))
        self.assertEqual(self.cli("status")[0], cd.EXIT_OK)

    def test_default_state_is_the_real_one(self):
        del os.environ["COPILOT_DELEGATE_STATE"]
        self.assertEqual(cd.state_dir(), os.path.join(os.environ["HOME"], ".cache", "copilot-delegate"))


if __name__ == "__main__":
    import unittest
    unittest.main()

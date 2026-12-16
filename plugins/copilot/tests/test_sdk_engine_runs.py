"""SDK-side checks of the phase-4b engine against the pinned SDK: the hook and handler wrappers (G3, M2), the lossless
recorder (V7), the fixtures parsing as SDK events, and session_options at each level (R4-03)."""
from sdk_helpers import SdkEnv, cd, sdk_python, require_sdk, LIB  # noqa: F401 (first: offline guard)

import glob
import json
import os
import subprocess
import tempfile
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = os.path.join(HERE, "sdk_probe.py")


def probe(check, arg, cwd=None):
    proc = subprocess.run([sdk_python(), "-I", PROBE, LIB, check], input=json.dumps(arg), capture_output=True,
                          text=True, timeout=120, cwd=cwd or HERE)
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout.splitlines()[-1])


class Wrappers(unittest.TestCase):
    def setUp(self):
        require_sdk(self)

    def test_hook_raises_or_unanswered_denies_in_bounded_time(self):
        out = probe("hooks", {"bound": 0.5})
        self.assertEqual(out["raises"], {"permissionDecision": "deny",
                                         "permissionDecisionReason": "policy error: RuntimeError"})
        self.assertEqual(out["unanswered"], {"permissionDecision": "deny",
                                             "permissionDecisionReason": "policy error: TimeoutError"})
        # Timed in the probe around the hook alone: the 0.5 s bound, 2x plus slack for a loaded runner; the policy
        # itself would take 600 s.
        self.assertLess(out["unanswered_s"], 2 * 0.5 + 10)
        self.assertEqual(out["handler_raises"], "PermissionDecisionReject")
        # A worker thread that cannot start still denies (the SDK would treat a raise as no decision).
        self.assertEqual(out["start_fails"], {"permissionDecision": "deny",
                                              "permissionDecisionReason": "policy error: RuntimeError"})
        self.assertFalse(out["start_fails_called"])


class FollowupHalt(unittest.TestCase):
    def setUp(self):
        require_sdk(self)

    def test_a_stop_or_the_deadline_counts_only_when_a_followup_is_wanted(self):
        cases = [{"verdict": None, "late": True, "stop": False}, {"verdict": None, "late": False, "stop": True},
                 {"verdict": "send", "late": True, "stop": False}, {"verdict": "send", "late": False, "stop": True},
                 {"verdict": "insufficient time", "late": True, "stop": False},
                 {"verdict": "send", "late": False, "stop": False}]
        out = probe("followup_halt", {"cases": cases})
        self.assertEqual([o["halt"] for o in out], [None, None, "timeout", "stop", "timeout", None])
        self.assertEqual([o["calls"] for o in out[:5]], [[]] * 5)
        self.assertEqual(out[5]["calls"], [["sample", "followup"], ["own", cd.sdk_events.FOLLOWUP,
                                                                     {"reason": "no_answer"}], ["turn", "followup"]])


    def test_a_stop_and_the_deadline_together_abort_and_record_no_followup(self):
        # The stop wins over the timeout, whether both are seen after the check or arrive during the sample.
        cases = [{"verdict": "send", "late": True, "stop": True},
                 {"verdict": "insufficient time", "late": True, "stop": True},
                 {"verdict": "send", "late": False, "stop": False, "both_during_sample": True}]
        out = probe("followup_halt", {"cases": cases})
        self.assertEqual([o["halt"] for o in out], ["stop"] * 3)
        self.assertEqual([o["calls"] for o in out], [[], [], [["sample", "followup"]]])

    def test_control_state_is_checked_again_after_each_sample(self):
        out = probe("converse_races", {})
        # A stop seen after the idle sample: the queued message is not sent (the queue is dropped at close).
        self.assertEqual(out["stop_before_queued"], {"halt": "stop", "calls": [["sample", "idle"]], "fifo": 1})
        # A message enqueued during the follow-up's sample runs next; the follow-up is not sent.
        e = out["enqueue_during_followup"]
        self.assertIsNone(e["halt"])
        self.assertIn(["sample", "followup"], e["calls"])
        self.assertEqual([c for c in e["calls"] if c[0] in ("send", "own")], [["send", "enqueue"]])
        # An interrupt during the follow-up's sample: the follow-up is neither sent nor recorded.
        i = out["interrupt_during_followup"]
        self.assertEqual((i["halt"], i["calls"]), (None, [["sample", "idle"], ["sample", "followup"]]))


class Recorder(unittest.TestCase):
    def setUp(self):
        require_sdk(self)

    def test_lossless_and_forwarded_once(self):
        unknown_field = {"type": "assistant.message", "id": "e1", "timestamp": "2026-01-01T00:00:00.000Z",
                         "parentId": None, "data": {"messageId": "m", "content": "x", "futureField": {"a": [1]},
                                                    "reasoningText": None}}
        unknown_enum = {"type": "session.idle", "id": "e2", "timestamp": "2026-01-01T00:00:00.000Z",
                        "parentId": "e1", "ephemeral": True, "data": {"mode": "future-mode"}}
        unknown_type = {"type": "model.future_thing", "id": "e3", "timestamp": "2026-01-01T00:00:00.000Z",
                        "parentId": "e2", "data": {"x": None}}
        delta = {"type": "assistant.message_delta", "id": "e4", "timestamp": "2026-01-01T00:00:00.000Z",
                 "parentId": "e3", "data": {"messageId": "m", "deltaContent": "x"}}
        explode = {"type": "explode", "id": "e5", "timestamp": "2026-01-01T00:00:00.000Z", "data": {}}
        other = dict(unknown_field, id="e6")
        notes = [{"sessionId": "S1", "event": e} for e in (unknown_field, unknown_enum, unknown_type, delta, explode)]
        notes.append({"sessionId": "OTHER", "event": other})
        out = probe("recorder", {"notifications": notes})
        self.assertEqual(out["method"], "session.event")
        self.assertEqual(out["written"], [unknown_field, unknown_enum, unknown_type, explode])
        self.assertEqual(out["forwarded"], [["session.event", n] for n in notes])


class ProgressThrottle(unittest.TestCase):
    def setUp(self):
        require_sdk(self)

    def test_a_held_change_is_written_when_the_interval_ends(self):
        out = probe("progress", {})
        interval = cd.sdk_events.PROGRESS_INTERVAL
        self.assertEqual(out["initial"]["phase"], "starting")
        self.assertEqual(out["held"], "starting")  # within the interval: not written at once
        self.assertEqual((out["flushed"]["phase"], out["flushed"]["turn"]), ("model", 1))
        # Written by the timer one interval after the first write (timer jitter only; no process start-up inside).
        self.assertGreaterEqual(out["second_written"] - out["first_written"], interval - 0.01)
        self.assertLess(out["flushed_s"], interval + 0.5)
        self.assertIsNone(out["held_tool"])
        self.assertTrue(out["pending"])
        self.assertEqual(out["closed"]["current_tool"]["name"], "view")
        self.assertFalse(out["pending_after_close"])
        self.assertEqual(out["after_close"], out["closed"])


class Fixtures(unittest.TestCase):
    def setUp(self):
        require_sdk(self)

    def test_every_sdk_event_of_the_fixtures_parses_as_a_known_type(self):
        files = sorted(glob.glob(os.path.join(HERE, "fixtures", "sdk", "*.jsonl")))
        self.assertTrue(files)
        self.assertEqual(probe("parse", {"files": files})["bad"], [])


class SessionOptions(SdkEnv):
    def request(self, level):
        tmpdir = tempfile.mkdtemp(dir=self.tmp)
        home = os.path.join(self.tmp, f"home-{level}")
        os.makedirs(home, exist_ok=True)
        return {"runtime": self.runtime, "env": cd.build_runtime_env(home, tmpdir), "home": home,
                "cwd": tmpdir, "pid_file": os.path.join(tmpdir, "runtime.pid"),
                "stderr_log": os.path.join(tmpdir, "stderr.log"), "session_id": str(uuid.uuid4()), "level": level,
                "model": "m1", "effort": None, "subagents": True, "add_dirs": [], "disabled_servers": [],
                "sandbox": None}

    def test_mode_and_result_at_each_level(self):
        for level in ("read", "auto"):
            out = probe("options", {"req": self.request(level)})
            self.assertEqual(out, {"mode": "assisted", "success": True}, level)
        modes = [e["params"]["permissions"]["mode"] for e in self.runtime_calls()
                 if e.get("method") == "session.create"]
        self.assertEqual(modes, ["assisted", "assisted"])

    def test_allow_all_fails_the_run_and_another_mode_only_turns_the_judge_off(self):
        self.install_engine()
        self.save_scenario(mode_result={"success": True, "mode": "allow-all"})
        code, s = self.run_and_wait("--tools", "read")
        self.assertEqual((code, s["failure_reason"], s["premium_requests"]), (cd.EXIT_RUN_FAILED, "engine_mismatch",
                                                                            0), s)
        self.assertNotIn("session.send", self.methods())
        self.save_scenario(mode_result={"success": False, "mode": "manual", "reason": "managed_policy"})
        code, s = self.run_and_wait("--tools", "read")
        self.assertEqual((code, s["state"]), (cd.EXIT_OK, "done"), s)
        self.assertTrue(any("the judge is off" in w for w in s["warnings"]), s["warnings"])


if __name__ == "__main__":
    unittest.main()

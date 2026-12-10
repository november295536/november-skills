"""Live progress on the SDK engine (phase 7, AC-B8): progress.json phases through `status RUN_ID`, the `tail`
command with --since and --wait, and no streaming deltas in events.jsonl."""
from test_sdk_runs import SdkRunEnv, cd  # noqa: F401 (first: offline guard)

import json
import os
import threading
import time
import unittest


def delta(text):
    return {"event": {"type": "assistant.message_delta", "data": {"messageId": "m1", "deltaContent": text},
                      "ephemeral": True}}


class SdkProgress(SdkRunEnv):
    def gate(self, name):
        return os.path.join(self.tmp, name)

    def open_gate(self, name):
        open(self.gate(name), "w").close()

    def progress(self, run_dir):
        try:
            with open(os.path.join(run_dir, "progress.json")) as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def raw_types(self, run_dir):
        path = os.path.join(run_dir, "events.jsonl")
        if not os.path.exists(path):
            return []
        return [e.get("type") for e in cd.sdk_events.read_events(path)]

    def poll(self, check, what, seconds=30):
        self.assertTrue(self.wait_for(check, seconds), what)

    def start(self):
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "all", "--subagents", "off")
        self.assertEqual((code, out["state"]), (0, "running"), out)
        return out["run_id"], out["run_dir"]

    def test_status_shows_each_phase_and_the_current_tool(self):
        view = {"toolCallId": "t1", "toolName": "view", "arguments": {"path": "README.md"}}
        self.save_scenario(turn=[delta("Looking "), delta("at the file"), {"until": self.gate("g1")},
                                 {"event": {"type": "tool.execution_start", "data": view}},
                                 {"until": self.gate("g2")},
                                 {"event": {"type": "tool.execution_complete",
                                            "data": {"toolCallId": "t1", "success": True}}},
                                 {"message": "the answer"}])
        rid, rdir = self.start()
        self.poll(lambda: (self.progress(rdir) or {}).get("phase") == "model", "phase model")
        code, st = self.cli("status", rid)
        self.assertEqual((code, st["state"]), (0, "running"))
        p = st["progress"]
        self.assertEqual((p["phase"], p["turn"], p["current_tool"], p["tool_calls"], p["text_tail"]),
                         ("model", 1, None, 0, "Looking at the file"), p)
        self.assertEqual(set(p), {"phase", "turn", "current_tool", "tool_calls", "text_tail", "queued", "question",
                                  "approvals", "updated"})

        self.open_gate("g1")
        self.poll(lambda: "tool.execution_start" in self.raw_types(rdir), "tool start recorded")
        seen = time.monotonic()
        self.poll(lambda: (self.progress(rdir) or {}).get("current_tool"), "current tool published")
        # Read directly (no process start-up in the bound): one throttle interval plus scheduling slack.
        self.assertLess(time.monotonic() - seen, cd.sdk_events.PROGRESS_INTERVAL + 0.5)
        code, st = self.cli("status", rid)
        p = st["progress"]
        self.assertEqual((code, st["state"], p["phase"], p["tool_calls"]), (0, "running", "tool", 1), p)
        self.assertEqual((p["current_tool"]["name"], p["current_tool"]["target"]), ("view", "README.md"))
        self.assertTrue(p["current_tool"]["since"])

        self.open_gate("g2")
        code, s = self.cli("wait", rid, "60")
        self.quiet(s)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        code, st = self.cli("status", rid)
        self.assertEqual(st["state"], "done")
        self.assertNotIn("progress", st)
        final = self.progress(rdir)
        self.assertEqual((final["phase"], final["current_tool"], final["text_tail"]), ("idle", None, "the answer"))

    def test_status_names_patch_files_and_search_paths(self):
        patch = "*** Begin Patch\n*** Update File: src.py\n@@\n-a\n+b\n*** Add File: new.py\n+x\n*** End Patch\n"
        calls = [("t1", "apply_patch", {"input": patch}), ("t2", "rg", {"pattern": "TODO", "paths": ["lib", "tests"]})]
        turn = []
        for i, (tcid, name, args) in enumerate(calls, 1):
            turn += [{"event": {"type": "tool.execution_start",
                                "data": {"toolCallId": tcid, "toolName": name, "arguments": args}}},
                     {"until": self.gate(f"g{i}")},
                     {"event": {"type": "tool.execution_complete", "data": {"toolCallId": tcid, "success": True}}}]
        self.save_scenario(turn=turn + [{"message": "the answer"}])
        rid, rdir = self.start()
        for i, (name, target) in enumerate([("apply_patch", "src.py (+1 more)"), ("rg", "TODO in lib, tests")], 1):
            self.poll(lambda: ((self.progress(rdir) or {}).get("current_tool") or {}).get("name") == name, name)
            code, st = self.cli("status", rid)
            self.assertEqual((st["progress"]["current_tool"]["name"], st["progress"]["current_tool"]["target"]),
                             (name, target))
            self.open_gate(f"g{i}")
        code, s = self.cli("wait", rid, "60")
        self.quiet(s)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        texts = [e["text"] for e in self.cli("tail", rid)[1]["events"] if e["kind"] == "tool"]
        self.assertEqual(texts, ["apply_patch src.py (+1 more)", "rg TODO in lib, tests"])

    def test_tail_since_and_wait(self):
        self.save_scenario(turn=[delta("thinking"),
                                 {"event": {"type": "tool.execution_start", "data": {
                                     "toolCallId": "t1", "toolName": "bash", "arguments": {"command": "ls -la"}}}},
                                 {"until": self.gate("g1")},
                                 {"event": {"type": "tool.execution_complete", "data": {
                                     "toolCallId": "t1", "success": True, "shellExecution": {"exitCode": 0}}}},
                                 {"until": self.gate("g2")},
                                 {"message": "the answer"}])
        rid, rdir = self.start()
        self.poll(lambda: (self.progress(rdir) or {}).get("current_tool"), "current tool published")
        code, t = self.cli("tail", rid)
        self.assertEqual((code, t["run_id"], t["state"]), (0, rid, "running"), t)
        self.assertEqual([(e["kind"], e["text"]) for e in t["events"]][1:], [("tool", "bash ls -la")])
        self.assertEqual(t["events"][0]["kind"], "user")
        self.assertEqual(t["next"], len(self.raw_types(rdir)))
        self.assertEqual(set(t["events"][0]), {"n", "at", "kind", "text"})
        self.assertTrue(all(e["n"] < t["next"] for e in t["events"]))
        self.assertEqual((t["progress"]["phase"], t["progress"]["current_tool"]["name"]), ("tool", "bash"))
        cursor = t["next"]

        code, again = self.cli("tail", rid, "--since", str(cursor))
        self.assertEqual((code, again["events"], again["next"]), (0, [], cursor))

        # --wait blocks until a new event; the gate opens while it waits.
        opener = threading.Timer(0.5, self.open_gate, ["g1"])
        opener.start()
        try:
            code, waited = self.cli("tail", rid, "--since", str(cursor), "--wait", "30")
        finally:
            opener.join()
        self.assertEqual(code, 0)
        self.assertEqual([(e["kind"], e["text"]) for e in waited["events"]], [("tool_done", "bash ok")], waited)
        self.assertGreater(waited["next"], cursor)
        self.assertEqual(waited["state"], "running")

        # --wait ends with the run when no event comes.
        self.open_gate("g2")
        code, s = self.cli("wait", rid, "60")
        self.quiet(s)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        code, whole = self.cli("tail", rid)
        end = whole["next"]
        self.assertEqual(whole["state"], "done")
        self.assertEqual([e["kind"] for e in whole["events"]], ["user", "tool", "tool_done", "message", "idle"])
        t0 = time.monotonic()
        code, done = self.cli("tail", rid, "--since", str(end), "--wait", "30")
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual((code, done["state"], done["events"], done["next"]), (0, "done", [], end))
        self.assertEqual(done["progress"]["phase"], "idle")

    def test_deltas_reach_progress_but_never_the_event_stream(self):
        kinds = ["assistant.message_delta", "assistant.reasoning_delta", "assistant.streaming_delta"]
        self.save_scenario(turn=[*({"event": {"type": k, "data": {"messageId": "m1", "deltaContent": "part "}}}
                                   for k in kinds),
                                 delta("tail text"), {"until": self.gate("g1")}, {"message": "the answer"}])
        rid, rdir = self.start()
        self.poll(lambda: "tail text" in (self.progress(rdir) or {}).get("text_tail", ""), "delta text published")
        self.assertEqual((self.progress(rdir) or {})["text_tail"], "part tail text")
        self.open_gate("g1")
        code, s = self.cli("wait", rid, "60")
        self.quiet(s)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        sent = [e["sent_event"]["type"] for e in self.runtime_calls() if "sent_event" in e]
        self.assertEqual(sent.count("assistant.message_delta"), 2)  # precondition: the runtime sent them
        types = [e.get("type") for e in cd.sdk_events.read_events(os.path.join(rdir, "events.jsonl"))]
        self.assertIn("assistant.message", types)
        self.assertFalse(set(types) & cd.sdk_events.DELTA_TYPES, types)
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), "the answer")

    def test_tail_refusals(self):
        self.assertEqual(self.cli("tail", "20260101-000000-abcdef")[0], cd.EXIT_USAGE)
        rdir = os.path.join(cd.runs_dir(), "20260101-000000-abcdef")
        os.makedirs(rdir)
        cd.write_json_atomic(os.path.join(rdir, "run.json"), {"format_version": cd.FORMAT_VERSION, "engine": "cli",
                                                              "options": {"model": "m1"}})
        code, out = self.cli("tail", "20260101-000000-abcdef")
        self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"), out)
        self.assertIn("CLI engine", out["error"])
        # A CLI-engine run.json without options (a v1 record has no engine field) is refused too.
        cd.write_json_atomic(os.path.join(rdir, "run.json"), {"run_id": "20260101-000000-abcdef"})
        self.assertEqual(self.cli("tail", "20260101-000000-abcdef")[0], cd.EXIT_USAGE)
        # No run.json yet (a run being created): allowed, nothing to show.
        os.unlink(os.path.join(rdir, "run.json"))
        code, out = self.cli("tail", "20260101-000000-abcdef")
        self.assertEqual((code, out["events"], out["next"], out["progress"]), (0, [], 0, None), out)
        cd.write_json_atomic(os.path.join(rdir, "run.json"), {"format_version": cd.FORMAT_VERSION, "engine": "sdk",
                                                              "options": {"model": "m1"}})
        for bad in (["--since", "-1"], ["--wait", "-1"], ["--since", "x"], ["--wait", "nan"], ["--wait", "inf"]):
            self.assertEqual(self.cli("tail", "20260101-000000-abcdef", *bad)[0], cd.EXIT_USAGE, bad)


if __name__ == "__main__":
    unittest.main()

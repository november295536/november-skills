"""Structured output (AC-B6) against tests/fake_runtime.py: the schema on every non-immediate turn, the answer check,
and the schema on resume."""
from sdk_helpers import cd  # noqa: F401 (first: offline guard)

import json
import os

from test_sdk_resume import SdkConversationEnv

SCHEMA = {"type": "object", "properties": {"verdict": {"type": "string"}, "count": {"type": "integer"}},
          "required": ["verdict", "count"], "additionalProperties": False}
GOOD = '{"verdict": "ok", "count": 2}'
FORMAT = {"type": "json_schema", "jsonSchema": {"name": "response", "strict": True, "schema": SCHEMA}}


class Env(SdkConversationEnv):
    def gate(self, name):
        return os.path.join(self.tmp, name)

    def open_gate(self, name):
        open(self.gate(name), "w").close()

    def start(self, *extra):
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "auto", *extra)
        self.assertEqual((code, out["state"]), (0, "running"), out)
        return out["run_id"], out["run_dir"]

    def turn_started(self, run_dir, n=1):
        self.assertTrue(self.wait_for(lambda: len([e for e in self.events(run_dir) if e.get("type") == "user.message"
                                                   and not e.get("agentId")]) >= n, 30), f"user.message {n}")

    def sends(self):
        return [e["params"] for e in self.runtime_calls() if e.get("method") == "session.send"]

    def send(self, rid, text, *extra):
        return self.cli("send", rid, "--prompt-file", self.brief(text), *extra)

    def finish(self, rid):
        code, s = self.cli("wait", rid, "120")
        return code, self.quiet(s)

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def schema(self):
        return self.write("schema.json", json.dumps(SCHEMA))

    def answer_turn(self, text):
        self.save_scenario(turn=[{"message": text}])


class Schema(Env):
    def test_a_conforming_answer_fills_structured(self):
        self.answer_turn(GOOD)
        code, s = self.run_sdk("--tools", "auto", "--schema", self.schema())
        self.assertEqual((code, s["state"], s["failure_reason"]), (0, "done", None), s)
        self.assertEqual(s["structured"], {"verdict": "ok", "count": 2})
        self.assertEqual(s["structured_file"], os.path.join(s["run_dir"], "structured.json"))
        self.assertEqual(cd.read_json(s["structured_file"]), s["structured"])
        self.assertEqual(self.meta(s)["options"]["schema"], SCHEMA)
        [send] = self.params_of(s, "session.send")
        self.assertEqual(send["responseFormat"], FORMAT)
        self.assertEqual(self.cli("result", s["run_id"])[1]["structured"], s["structured"])

    def test_without_a_schema_nothing_is_asked_or_checked(self):
        self.answer_turn("plain text")
        code, s = self.run_sdk("--tools", "auto")
        self.assertEqual((code, s["state"], s["structured"], s["structured_file"]), (0, "done", None, None), s)
        self.assertNotIn("responseFormat", self.params_of(s, "session.send")[0])

    def test_non_json_and_wrong_shapes_end_schema_mismatch_with_the_answer_kept(self):
        for text, why in (("The verdict is ok.", "the answer is not JSON"),
                          ('{"verdict": "ok"}', "missing required property 'count'"),
                          ('{"verdict": "ok", "count": 2, "note": "x"}', "property 'note' is not allowed")):
            with self.subTest(text=text):
                self.answer_turn(text)
                code, s = self.run_sdk("--tools", "auto", "--schema", self.schema())
                self.assertEqual((code, s["state"], s["failure_reason"]), (2, "failed", "schema_mismatch"), s)
                self.assertIn(why, s["error"][0])
                self.assertEqual((s["structured"], s["structured_file"]), (None, None))
                self.assertFalse(os.path.exists(os.path.join(s["run_dir"], "structured.json")))
                with open(s["answer_file"]) as f:
                    self.assertEqual(f.read(), text)

    def test_the_last_answer_message_is_checked(self):
        self.save_scenario(turn=[{"message": "Here it is."}, {"message": GOOD}])
        code, s = self.run_sdk("--tools", "auto", "--schema", self.schema())
        self.assertEqual((code, s["state"], s["structured"]), (0, "done", {"verdict": "ok", "count": 2}), s)
        with open(s["answer_file"]) as f:
            self.assertEqual(f.read(), "Here it is.\n\n" + GOOD)

    def test_another_failure_wins_over_the_schema(self):
        self.save_scenario(turn=[{"event": {"type": "session.error", "data": {"message": "boom"}}},
                                 {"message": "not json"}])
        code, s = self.run_sdk("--tools", "auto", "--schema", self.schema())
        self.assertEqual((s["state"], s["failure_reason"], s["structured"]), ("failed", "copilot_error", None), s)

    def test_enqueue_carries_the_schema_and_immediate_does_not(self):
        self.save_scenario(turns=[[{"until": self.gate("g1")}, {"message": "first"}], [{"message": GOOD}]])
        rid, rdir = self.start("--schema", self.schema())
        self.turn_started(rdir)
        code, r = self.send(rid, "Also this.", "--request-id", "s1")
        self.assertEqual((code, r["accepted"]), (0, True), r)
        code, r = self.send(rid, "Then this.", "--mode", "enqueue", "--request-id", "q1")
        self.assertEqual((code, r["accepted"]), (0, True), r)
        self.open_gate("g1")
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["structured"], s["turns"]), (0, "done", {"verdict": "ok", "count": 2},
                                                                           2), s)
        sends = [(p["prompt"], p.get("mode"), p.get("responseFormat")) for p in self.sends()]
        self.assertEqual(sends, [("Do the task.", None, FORMAT), ("Also this.", "immediate", None),
                                 ("Then this.", None, FORMAT)])

    def test_the_interrupt_continuation_carries_the_schema(self):
        self.save_scenario(turns=[[{"wait": 60}], [{"message": GOOD}]])
        rid, rdir = self.start("--schema", self.schema())
        self.turn_started(rdir)
        code, r = self.cli("interrupt", rid, "--prompt-file", self.brief("Answer now."), "--request-id", "i1")
        self.assertEqual((code, r["continues"]), (0, True), r)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"], s["structured"]), (0, "done", {"verdict": "ok", "count": 2}), s)
        self.assertEqual([(p["prompt"], p.get("responseFormat")) for p in self.sends()],
                         [("Do the task.", FORMAT), ("Answer now.", FORMAT)])

    def test_the_followup_carries_the_schema(self):
        self.save_scenario(turns=[[], [{"message": GOOD}]])
        code, s = self.run_sdk("--tools", "auto", "--schema", self.schema())
        self.assertEqual((code, s["state"], s["followup"]["attempted"]), (0, "done", True), s)
        self.assertEqual([(p["prompt"], p.get("responseFormat")) for p in self.params_of(s, "session.send")],
                         [("Do the task.", FORMAT), (cd.FOLLOWUP_PROMPT, FORMAT)])
        self.assertEqual(s["structured"], {"verdict": "ok", "count": 2})

    def test_changed_files_do_not_skip_the_followup_under_a_schema(self):
        repo = self.repo()
        edit = [{"tool": {"name": "bash", "args": {"command": "touch n.txt"}, "effect": os.path.join(repo, "n.txt")}}]
        self.save_scenario(turns=[edit, [{"message": GOOD}]])
        code, s = self.run_sdk("--tools", "auto", "--schema", self.schema(), cwd=repo)
        self.assertEqual(s["files_changed"], [{"status": "A", "path": "n.txt"}])
        self.assertEqual((code, s["state"], s["followup"]["attempted"]), (0, "done", True), s)
        self.assertEqual([(p["prompt"], p.get("responseFormat")) for p in self.params_of(s, "session.send")],
                         [("Do the task.", FORMAT), (cd.FOLLOWUP_PROMPT, FORMAT)])
        self.assertEqual(s["structured"], {"verdict": "ok", "count": 2})

    def test_resume_re_applies_the_recorded_schema(self):
        self.answer_turn(GOOD)
        path = self.schema()
        code, r1 = self.run_sdk("--tools", "auto", "--schema", path)
        self.assertEqual((code, r1["state"]), (0, "done"), r1)
        os.unlink(path)  # the record keeps the schema itself
        self.answer_turn("no longer JSON")
        code, r2 = self.resume(r1)
        self.assertEqual((code, r2["state"], r2["failure_reason"]), (2, "failed", "schema_mismatch"), r2)
        self.assertEqual([p.get("responseFormat") for p in self.params_of(r2, "session.send")], [FORMAT])



if __name__ == "__main__":
    import unittest
    unittest.main()

import os
import tempfile
import unittest

from helpers import cd, fixture


def analysed(name):
    return cd.analyse(cd.parse_events(fixture(name)))


def state(name, files_changed=None, proc_exit=0, stderr="", **kw):
    a = analysed(name)
    return cd.decide_state(a, files_changed, proc_exit, stderr, kw.get("stopped", False),
                           kw.get("timed_out", False), kw.get("lost", False))


class States(unittest.TestCase):
    def test_normal_run_is_done_with_answer(self):
        self.assertEqual(state("normal.jsonl"), ("done", None))
        self.assertIn("bash", analysed("normal.jsonl")["answer"])

    def test_aborted_with_and_without_result(self):
        self.assertEqual(state("aborted_no_result.jsonl", proc_exit=None), ("aborted", "aborted"))
        self.assertEqual(state("aborted_with_result.jsonl"), ("aborted", "aborted"))

    def test_empty_final_answer_is_no_answer(self):
        self.assertEqual(state("empty_answer.jsonl"), ("failed", "no_answer"))

    def test_empty_answer_with_changes_is_done(self):
        self.assertEqual(state("empty_answer.jsonl", files_changed=[{"status": "M", "path": "a"}]), ("done", None))

    def test_nonzero_result_exit_code_is_copilot_error(self):
        a = analysed("normal.jsonl")
        a["result"] = dict(a["result"], exitCode=1)
        self.assertEqual(cd.decide_state(a, None, 0, "", False, False, False), ("failed", "copilot_error"))

    def test_unfinished_command_listed(self):
        events = [{"type": "tool.execution_start",
                   "data": {"toolCallId": "c1", "toolName": "bash", "arguments": {"command": "sleep 200"}}}]
        self.assertEqual(cd.analyse(events)["commands"], [{"command": "sleep 200", "exit": None, "ran": None}])

    def test_content_filter(self):
        self.assertEqual(state("content_filtered.jsonl"), ("failed", "content_filtered"))

    def test_long_answer_is_whole_final_message(self):
        a = analysed("long_answer.jsonl")
        self.assertGreater(len(a["answer"]), 10000)
        self.assertIn("1.", a["answer"])
        self.assertIn("15.", a["answer"])

    def test_nonzero_exit_and_bad_model(self):
        self.assertEqual(state("normal.jsonl", proc_exit=1), ("failed", "copilot_error"))
        with open(fixture("bad_model.stderr")) as f:
            err = f.read()
        a = cd.analyse([])
        self.assertEqual(cd.decide_state(a, None, 1, err, False, False, False), ("failed", "invalid_request"))
        self.assertEqual(cd.decide_state(a, None, 1, "boom", False, False, False), ("failed", "copilot_error"))

    def test_supervisor_flags_win(self):
        self.assertEqual(state("normal.jsonl", timed_out=True), ("timeout", "timeout"))
        self.assertEqual(state("normal.jsonl", stopped=True), ("aborted", "aborted"))
        self.assertEqual(state("normal.jsonl", lost=True), ("done", None))  # a complete result outranks lost
        a = cd.analyse([])
        self.assertEqual(cd.decide_state(a, None, None, "", False, False, True), ("failed", "supervisor_lost"))

    def test_unsupported_effort_from_session_error_is_invalid_request(self):
        self.assertEqual(state("effort_unsupported.jsonl", proc_exit=1), ("failed", "invalid_request"))

    def test_invalid_request_needs_a_known_message(self):
        a = cd.analyse([])
        self.assertEqual(cd.decide_state(a, None, 1, "tool x is not available", False, False, False),
                         ("failed", "copilot_error"))
        self.assertEqual(cd.decide_state(a, None, 2, "error: invalid value 'bogus' for '--reasoning-effort <level>'",
                                         False, False, False), ("failed", "invalid_request"))

    def test_session_error_with_clean_result_is_copilot_error(self):
        events = cd.parse_events(fixture("normal.jsonl"))
        events.insert(-1, {"type": "session.error", "data": {"message": "upstream failure"}})
        a = cd.analyse(events)
        self.assertEqual(cd.decide_state(a, None, 0, "", False, False, False), ("failed", "copilot_error"))

    def test_quoting_the_filter_notice_is_not_filtered(self):
        a = analysed("normal.jsonl")
        a["answer"] = "The log said: " + cd.CONTENT_FILTER + ". Here is the review."
        self.assertEqual(cd.decide_state(a, None, 0, "", False, False, False), ("done", None))

    def test_progress_text_during_last_tool_is_not_the_answer(self):
        events = [{"type": "tool.execution_start", "data": {"toolCallId": "c", "toolName": "bash",
                                                             "arguments": {"command": "make"}}},
                  {"type": "assistant.message", "data": {"content": "still building..."}},
                  {"type": "tool.execution_complete", "data": {"toolCallId": "c", "success": True,
                                                                "shellExecution": {"exitCode": 0}}},
                  {"type": "assistant.message", "data": {"content": ""}},
                  {"type": "result", "exitCode": 0}]
        a = cd.analyse(events)
        self.assertEqual(a["answer"], "")
        self.assertEqual(a["commands"], [{"command": "make", "exit": 0, "ran": True}])
        self.assertEqual(cd.decide_state(a, None, 0, "", False, False, False), ("failed", "no_answer"))


class Followup(unittest.TestCase):
    MARKER = {"type": cd.FOLLOWUP_EVENT, "data": {"reason": "no_answer"}}

    def merged(self, second="normal.jsonl"):
        return (cd.parse_events(fixture("empty_answer.jsonl")) + [dict(self.MARKER)]
                + (cd.parse_events(fixture(second)) if second else []))

    def test_answer_from_followup_and_counts_from_both(self):
        a = cd.analyse(self.merged())
        self.assertEqual(a["answer"], analysed("normal.jsonl")["answer"])
        self.assertEqual(a["tool_calls"],
                         analysed("empty_answer.jsonl")["tool_calls"] + analysed("normal.jsonl")["tool_calls"])
        self.assertEqual(a["models"], ["claude-opus-5.5", "gpt-5.5"])
        self.assertEqual(a["followup"], {"reason": "no_answer"})
        self.assertEqual(len(a["earlier_results"]), 1)
        self.assertEqual(a["premium_total"], 15)  # the highest cumulative total of either process
        self.assertEqual(cd.decide_state(a, None, 0, "", False, False, False), ("done", None))

    def test_premium_total_is_the_highest_cumulative_total(self):
        first = [{"type": "session.usage_checkpoint", "data": {"totalPremiumRequests": 15}},
                 {"type": "result", "exitCode": 0, "usage": {"premiumRequests": 15}}, dict(self.MARKER)]
        checkpoint_only = first + [{"type": "session.usage_checkpoint", "data": {"totalPremiumRequests": 16}}]
        self.assertEqual(cd.analyse(checkpoint_only)["premium_total"], 16)
        early_failure = first + [{"type": "result", "exitCode": 1, "usage": {"premiumRequests": 0}}]
        self.assertEqual(cd.analyse(early_failure)["premium_total"], 15)

    def test_usage_of_another_conversation_is_left_out(self):
        def process(sid, total):
            return [{"type": "session.usage_checkpoint", "data": {"totalPremiumRequests": total}},
                    {"type": "result", "exitCode": 0, "sessionId": sid, "usage": {"premiumRequests": total}}]
        events = process("A", 15) + [dict(self.MARKER)] + process("B", 30)
        a = cd.analyse(events, "A")
        self.assertEqual((a["premium_total"], a["foreign_sessions"]), (15, ["B"]))
        a = cd.analyse(events, "B")
        self.assertEqual((a["premium_total"], a["foreign_sessions"]), (30, ["A"]))
        self.assertEqual((cd.analyse(events)["premium_total"], cd.analyse(events)["foreign_sessions"]), (30, []))
        a = cd.analyse(process("B", 30), "A")  # nothing of A's conversation: no total at all
        self.assertEqual((a["premium_total"], a["foreign_sessions"]), (None, ["B"]))

    def test_unfinished_commands_of_the_first_process_come_first(self):
        def start(command):
            return {"type": "tool.execution_start",
                    "data": {"toolCallId": "c", "toolName": "bash", "arguments": {"command": command}}}
        events = [start("make"), {"type": "result", "exitCode": 0}, dict(self.MARKER), start("ls"),
                  {"type": "tool.execution_complete", "data": {"toolCallId": "c", "success": True,
                                                                "shellExecution": {"exitCode": 0}}},
                  start("sleep 9"), {"type": "result", "exitCode": 0}]
        a = cd.analyse(events)
        self.assertEqual(a["commands"], [{"command": "make", "exit": None, "ran": None},
                                         {"command": "ls", "exit": 0, "ran": True},
                                         {"command": "sleep 9", "exit": None, "ran": None}])

    def test_empty_followup_is_still_no_answer(self):
        a = cd.analyse(self.merged("empty_answer.jsonl"))
        self.assertEqual(a["answer"], "")
        self.assertEqual(cd.decide_state(a, None, 0, "", False, False, False), ("failed", "no_answer"))

    def test_failure_of_the_first_process_is_not_hidden(self):
        events = self.merged()
        next(e for e in events if e.get("type") == "result")["exitCode"] = 1
        a = cd.analyse(events)
        self.assertEqual(cd.decide_state(a, None, 0, "", False, False, False), ("failed", "copilot_error"))

    def test_followup_without_result(self):
        a = cd.analyse(self.merged(None))
        self.assertIsNone(a["result"])
        self.assertEqual(a["premium_total"], 15)
        self.assertEqual(cd.decide_state(a, None, None, "", False, False, True), ("failed", "supervisor_lost"))
        self.assertEqual(cd.decide_state(a, None, 1, "", False, False, False), ("failed", "copilot_error"))

    def test_text_before_the_followup_is_not_its_answer(self):
        events = [{"type": "assistant.message", "data": {"content": "first process text"}},
                  {"type": "result", "exitCode": 0}, dict(self.MARKER),
                  {"type": "assistant.message", "data": {"content": ""}}, {"type": "result", "exitCode": 0}]
        a = cd.analyse(events)
        self.assertEqual(a["answer"], "")
        self.assertEqual([c for _, c in a["messages"] if c], ["first process text"])

    def test_marker_goes_on_its_own_line(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "stdout.raw")
            with open(path, "w") as f:
                f.write('{"type": "result", "exitCode": 0}')
            cd.append_event(path, self.MARKER)
            events = cd.parse_events(path)
        self.assertEqual([e["type"] for e in events], ["result", cd.FOLLOWUP_EVENT])


class Details(unittest.TestCase):
    def test_denied_calls(self):
        a = analysed("denied.jsonl")
        self.assertEqual({d["tool"] for d in a["denied"]}, {"bash", "edit"})
        self.assertTrue(all(d["reason"] for d in a["denied"]))
        rule = analysed("deny_rule.jsonl")["denied"]
        self.assertIn("shell(gh:*)", rule[0]["reason"])

    def test_subagents_and_main_answer(self):
        a = analysed("subagents.jsonl")
        types = sorted(s["agent_type"] for s in a["subagents"].values())
        self.assertEqual(types, ["explore", "general-purpose"])
        self.assertEqual(a["models"], ["gpt-6.1-sol"])
        events = cd.parse_events(fixture("subagents.jsonl"))
        main_msgs = [e["data"]["content"] for e in events
                     if e.get("type") == "assistant.message" and not e.get("agentId") and e["data"].get("content")]
        sub_msgs = [e["data"]["content"] for e in events
                    if e.get("type") == "assistant.message" and e.get("agentId") and e["data"].get("content")]
        self.assertTrue(sub_msgs)
        self.assertEqual(a["answer"], main_msgs[-1])
        self.assertEqual([c for _, c in a["messages"] if c], main_msgs)

    def test_disabled_tools_and_commands(self):
        a = analysed("disabled_tools.jsonl")
        self.assertIn("bash", a["disabled_tools"])
        n = analysed("normal.jsonl")
        self.assertEqual(n["models"], ["gpt-5.5"])

    def test_non_json_lines_kept_as_raw_output(self):
        events = cd.parse_events(fixture("aborted_no_result.jsonl"))
        self.assertEqual(events[-1]["type"], "raw_output")
        self.assertIn("Error executing prompt", events[-1]["data"])


if __name__ == "__main__":
    unittest.main()

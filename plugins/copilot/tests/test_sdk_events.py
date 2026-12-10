"""lib/sdk_events.py: every summary row of the SDK engine (plan §1 "What replaces JSONL parsing") over synthetic
SDK event fixtures (tests/tools/make_sdk_fixtures.py), the tail digest and the progress.json writer."""
import ast
import glob
import hashlib
import json
import lzma
import os
import re
import sys
import tempfile
import unittest

from helpers import HERE, cd, fixture

sys.path.insert(0, os.path.join(HERE, "tools"))
import make_sdk_fixtures as mk  # noqa: E402
import sdk_events as se  # noqa: E402 (lib/ is on sys.path through helpers)

SDK_DIR = fixture("sdk")
LIB = os.path.join(HERE, "..", "lib", "sdk_events.py")


def events(name):
    return se.read_events(os.path.join(SDK_DIR, name + ".jsonl"))


def analysed(name, **kw):
    return se.analyse_sdk(events(name), **kw)


def state(name, files_changed=None, **kw):
    opts = {k: kw.pop(k) for k in ("tools", "removed_tools") if k in kw}
    return se.decide_state_sdk(analysed(name, **opts), files_changed, **kw)


class Fixtures(unittest.TestCase):
    """AC-I7: the SDK fixtures are built by hand from the SDK's types; nothing comes from a real run."""

    def test_fixtures_are_the_generators_output(self):
        names = sorted(os.path.basename(p)[:-6] for p in glob.glob(os.path.join(SDK_DIR, "*.jsonl")))
        self.assertEqual(names, sorted(mk.SCENARIOS))
        for name in names:
            with open(os.path.join(SDK_DIR, name + ".jsonl"), encoding="utf-8") as f:
                self.assertEqual(f.read(), mk.build(name), name)

    def test_ids_timestamps_and_text_are_synthetic(self):
        uuid = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
        allowed = set(mk.WORDS) | set(mk.CONTENT_FILTER.lower().split()) | {"notice", "reads", "bash"}
        seen = 0
        for path in glob.glob(os.path.join(SDK_DIR, "*.jsonl")):
            tag = hashlib.sha256(os.path.basename(path).encode()).hexdigest()[:8]
            with open(path, encoding="utf-8") as f:
                text = f.read()
            for u in uuid.findall(text):
                self.assertTrue(u.startswith(tag + "-0000-4000-8000-"), (path, u))
            for t in re.findall(r"\d{4}-\d\d-\d\dT[\d:.]+Z", text):
                self.assertTrue(t.startswith("2026-01-01T00:"), (path, t))
            for key in ("toolCallId", "tool_call_id", "messageId"):
                for v in re.findall(rf'"{key}": "([^"]*)"', text):
                    self.assertIn("synth" + tag, v, (path, key))
            for line in text.splitlines():
                e = json.loads(line)
                if e["type"] in mk.OWN:
                    continue  # our own records: their text is ours, not a run's
                d = e["data"]
                for key in ("content", "error", "agentDescription", "rationale", "text"):
                    value = d.get(key) if key != "rationale" else (d.get("judge") or {}).get("rationale")
                    if isinstance(value, str):
                        seen += 1
                        words = set(re.findall(r"[a-z]+", value.lower()))
                        self.assertLessEqual(words, allowed, (path, key, value))
        self.assertGreater(seen, 50)

    def test_sdk_events_carry_the_required_fields_of_their_type(self):
        own = {getattr(se, n) for n in ("DECISION", "USAGE", "SEND", "FOLLOWUP", "CONTROL", "QUESTION", "APPROVAL",
                                       "ENGINE_ERROR", "MODE")}
        self.assertEqual(own, set(mk.OWN))
        for path in glob.glob(os.path.join(SDK_DIR, "*.jsonl")):
            for e in se.read_events(path):
                if e["type"] in own:
                    self.assertEqual(set(e), {"type", "timestamp", "data"})
                    continue
                self.assertIn(e["type"], mk.REQUIRED, path)
                self.assertLessEqual(set(mk.REQUIRED[e["type"]]), set(e["data"]), (path, e["type"]))
                self.assertLessEqual({"type", "data", "id", "timestamp", "parentId"}, set(e))
                self.assertTrue(se.recorded(e["type"]))


class Module(unittest.TestCase):
    def test_stdlib_only_and_no_sdk_import(self):
        with open(LIB) as f:
            tree = ast.parse(f.read())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertNotIn("copilot", names)
        self.assertNotIn("copilot_delegate", names)
        self.assertLessEqual(names, set(sys.stdlib_module_names))

    def test_shared_constants_match_the_cli_engine(self):
        self.assertEqual(se.CONTENT_FILTER, cd.CONTENT_FILTER)
        for args in ({"command": "ls"}, {"path": "a"}, {"url": "u"}, {"pattern": "p"}, {"prompt": "x" * 400}, {},
                     None, "s", {"command": "", "path": "b"}):
            self.assertEqual(se.tool_target(args), cd.tool_target(args))
        self.assertEqual(se.PATCH_FILE.pattern, cd.policy.PATCH_FILE.pattern)

    def test_progress_targets_name_patch_files_and_search_paths(self):
        patch = "*** Begin Patch\n*** Update File: src.py\n@@\n-a\n+b\n*** Add File: new.py\n+x\n*** End Patch\n"
        cases = [({"input": patch}, "src.py (+1 more)"),
                 ({"input": "*** Begin Patch\n*** Delete File: old.py\n*** End Patch"}, "old.py"),
                 ({"pattern": "TODO", "paths": ["lib", "tests"]}, "TODO in lib, tests"),
                 ({"pattern": "TODO", "path": "lib"}, "TODO in lib"),
                 ({"pattern": "TODO"}, "TODO"), ({"command": "ls"}, "ls"), ({"input": "no files"}, None), (None, None),
                 (patch, "src.py (+1 more)")]  # GPT's apply_patch: the raw patch text
        for args, want in cases:
            self.assertEqual(se.progress_target(args), want, args)
        start = {"type": "tool.execution_start", "timestamp": "t",
                 "data": {"toolCallId": "c1", "toolName": "apply_patch", "arguments": {"input": patch}}}
        search = {"type": "tool.execution_start", "timestamp": "t",
                  "data": {"toolCallId": "c2", "toolName": "rg", "arguments": {"pattern": "TODO", "paths": ["lib"]}}}
        self.assertEqual([e["text"] for e in se.tail([start, search])["events"]],
                         ["apply_patch src.py (+1 more)", "rg TODO in lib"])
        p = se.Progress(now=0)
        p.update(start, now=1)
        self.assertEqual(p.snapshot()["current_tool"]["target"], "src.py (+1 more)")

    def test_deltas_are_not_recorded(self):
        for t in ("assistant.message_delta", "assistant.reasoning_delta", "assistant.streaming_delta",
                  "assistant.tool_call_delta"):
            self.assertFalse(se.recorded(t))
        for t in ("assistant.message", "session.idle", se.DECISION):
            self.assertTrue(se.recorded(t))

    def test_own_record(self):
        r = se.own_record(se.SEND, {"kind": "initial"}, now=1767225600.25)
        self.assertEqual(r, {"type": se.SEND, "timestamp": "2026-01-01T00:00:00.250Z", "data": {"kind": "initial"}})

    def test_read_events_plain_xz_torn_and_missing(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            body = '{"type": "session.idle", "data": {}}\n\n["x"]\n{"type": "session.id'
            with open(path, "w") as f:
                f.write(body)
            got = se.read_events(path)
            self.assertEqual([e["type"] for e in got], ["session.idle", se.UNREADABLE, se.UNREADABLE])
            self.assertIn("2 unreadable", " ".join(se.analyse_sdk(got)["warnings"]))
            with lzma.open(path + ".xz", "wt") as f:
                f.write(body)
            os.unlink(path)
            self.assertEqual(se.read_events(path), got)
            os.unlink(path + ".xz")
            self.assertEqual(se.read_events(path), [])


class SummaryRows(unittest.TestCase):
    """One test per row of the plan's summary table, plus the state rules."""

    def test_messages_and_answer(self):
        a = analysed("normal")
        self.assertEqual(len(a["messages"]), 2)
        self.assertEqual(a["answer"], mk.lorem(12, 3) + " bash " + mk.lorem(4, 7))
        self.assertEqual(state("normal"), ("done", None))

    def test_subagent_messages_are_not_in_the_answer(self):
        a = analysed("subagents")
        self.assertEqual(a["messages"], [mk.lorem(4), mk.lorem(10, 11)])
        self.assertEqual(a["answer"], mk.lorem(10, 11))

    def test_answer_is_the_last_turns_text(self):
        a = analysed("two_turns")
        self.assertEqual(a["turns"], 2)
        self.assertEqual(a["answer"], mk.lorem(6, 12))
        self.assertNotIn(mk.lorem(8, 1), a["answer"])
        self.assertEqual(a["control"], [{"request_id": "req-3", "type": "send", "mode": "enqueue",
                                         "at": "2026-01-01T00:00:00.500Z", "dropped": False}])

    def test_models_used_and_fallback(self):
        a = analysed("normal")
        self.assertEqual(a["models"], ["claude-haiku-4.5"])
        a = analysed("model_fallback")
        self.assertEqual(a["models"], ["gpt-5-mini"])
        self.assertIn("the session model changed from claude-haiku-4.5 to gpt-5-mini (rate_limited)", a["warnings"])
        a = analysed("subagents")
        # claude-sonnet-4.5 appears only in a main usage event; the subagent's gpt-5-mini usage does not count.
        self.assertEqual(a["models"], ["claude-haiku-4.5", "claude-sonnet-4.5"])
        self.assertFalse([w for w in a["warnings"] if "model changed" in w])

    def test_model_change_warns_only_for_a_real_main_change(self):
        for d, agent in (({"newModel": "m"}, None), ({"previousModel": "m", "newModel": "m"}, None),
                         ({"previousModel": "a", "newModel": "b"}, "sub")):
            e = {"type": "session.model_change", "data": d}
            if agent:
                e["agentId"] = agent
            self.assertFalse([w for w in se.analyse_sdk([e])["warnings"] if "model changed" in w], d)

    def test_tool_calls_and_commands(self):
        a = analysed("normal")
        self.assertEqual(a["tool_calls"], 1)
        self.assertEqual(a["commands"], [{"command": "git status", "exit": 0, "ran": True}])
        a = analysed("subagents")
        self.assertEqual(a["tool_calls"], 5)  # two task calls plus three subagent calls
        self.assertEqual(a["commands"], [{"command": "ls", "exit": 0, "ran": True}])

    def test_unfinished_bash_has_ran_null(self):
        a = analysed("runtime_crash")
        self.assertEqual(a["commands"], [{"command": "make test", "exit": None, "ran": None}])

    def test_denied_and_auto_decisions(self):
        a = analysed("denied", tools="read")
        self.assertEqual(a["denied"], [
            {"tool": "bash", "target": "git push", "reason": "denied by --deny-shell git push"},
            {"tool": "bash", "target": "rm -rf build", "reason": mk.lorem(4, 3)},
            {"tool": "bash", "target": "cat .env", "reason": "no approval from the caller within 600 s"},
            {"tool": "bash", "target": "ls -R", "reason": "undecided at read"},
            {"tool": "bash", "target": "ls -R", "reason": "undecided at read"},  # its completion: id-less stays
        ])
        self.assertEqual([(d["stage"], d["verdict"], d["target"]) for d in a["auto_decisions"]], [
            ("rule", "deny", "git push"), ("caller", "approve", "/etc/hosts"), ("timeout", "deny", "cat .env"),
            ("rule", "deny", "ls -R"), ("judge", "approve", "curl https://example.com")])
        self.assertEqual(set(a["auto_decisions"][0]),
                         {"tool_call_id", "tool", "target", "stage", "verdict", "reason", "judge"})
        self.assertEqual(a["auto_decisions"][4]["judge"]["recommendation"], "approve")
        self.assertIsNone(a["auto_decisions"][3]["tool_call_id"])
        self.assertEqual(a["commands"][-1], {"command": "curl https://example.com", "exit": 0, "ran": True})
        self.assertEqual(state("denied", tools="read"), ("done", None))

    def test_auto_decisions_only_at_read_and_auto(self):
        self.assertEqual(len(analysed("denied", tools="auto")["auto_decisions"]), 5)
        a = analysed("denied", tools="all")
        self.assertEqual(a["auto_decisions"], [])
        self.assertEqual(len(a["denied"]), 5)

    def test_subagents_keyed_by_tool_call(self):
        a = analysed("subagents")
        self.assertEqual(a["subagents"], [
            {"agent_type": "explore", "model": "claude-haiku-4.5", "source": "session_inheritance", "tool_calls": 2},
            {"agent_type": "general-purpose", "model": "gpt-5-mini", "source": "explicit_override",
             "tool_calls": 1},
        ])
        self.assertIn(f"subagent general-purpose failed: {mk.lorem(3, 6)}", a["warnings"])

    def test_disabled_tools_from_the_runtime_or_the_level(self):
        self.assertEqual(analysed("disabled_tools", removed_tools=["x"])["disabled_tools"], ["bash", "create", "edit"])
        self.assertEqual(analysed("normal", removed_tools=["create", "edit"])["disabled_tools"], ["create", "edit"])
        self.assertEqual(analysed("normal")["disabled_tools"], [])

    def test_premium_high_water_mark_minus_baseline(self):
        self.assertEqual(analysed("normal")["premium_total"], 1)
        a = analysed("usage_high_water")
        self.assertEqual(a["premium_total"], 1.5)
        self.assertFalse([w for w in a["warnings"] if "premium" in w])
        self.assertEqual(analysed("followup")["premium_total"], 2)
        self.assertEqual(analysed("interrupt_continue")["premium_total"], 2)

    def test_premium_null_with_a_warning_when_unmeasured(self):
        a = analysed("usage_no_baseline")
        self.assertIsNone(a["premium_total"])
        self.assertIn("premium_requests unknown: no baseline usage sample", a["warnings"])
        a = analysed("runtime_crash")
        self.assertIsNone(a["premium_total"])
        self.assertIn("premium_requests unknown: no usage sample after the work started", a["warnings"])

    def test_premium_zero_before_any_send_or_model_call(self):
        for name in ("gate_account", "effort_unsupported", "invalid_model"):
            a = analysed(name)
            self.assertEqual(a["premium_total"], 0, name)
            self.assertFalse([w for w in a["warnings"] if "premium" in w], name)

    def test_premium_function(self):
        base = {"stage": "baseline", "value": 1}
        self.assertEqual(se.premium([], False, False), (0, None))
        self.assertEqual(se.premium([base], False, False), (0, None))
        self.assertEqual(se.premium([base, {"stage": "idle", "value": 0.5}], True, False), (0, None))
        self.assertEqual(se.premium([base, {"stage": "idle", "value": True}], True, False)[0], None)
        self.assertEqual(se.premium([base, {"stage": "idle", "value": -1}], True, False)[0], None)
        self.assertEqual(se.premium([{"stage": "idle", "value": 3}], True, False)[0], None)
        self.assertEqual(se.premium([{"stage": "idle", "value": 3}], True, True), (0, None))
        self.assertEqual(se.premium([dict(base, value=0), {"stage": "idle", "value": 2},
                                     {"stage": "end", "value": 1}], True, False), (2, None))

    def test_denied_dedup_by_tool_call_id_in_either_order(self):
        dec = lambda cid, reason: se.own_record(se.DECISION, {  # noqa: E731
            "tool": "bash", "target": "git push", "stage": "rule", "verdict": "deny", "reason": reason,
            "tool_call_id": cid}, now=0)
        done = lambda cid: {"type": "tool.execution_complete", "data": {  # noqa: E731
            "toolCallId": cid, "success": False, "error": {"code": "denied", "message": "runtime words"}}}
        start = {"type": "tool.execution_start", "data": {"toolCallId": "c1", "toolName": "bash",
                                                          "arguments": {"command": "git push"}}}
        one = {"tool": "bash", "target": "git push", "reason": "ours"}
        # The hook request and the typed request for one call: two decisions, one entry.
        self.assertEqual(se.analyse_sdk([dec("c1", "ours"), dec("c1", "ours")])["denied"], [one])
        # The completion recorded before the decision: still one entry, with our wording.
        a = se.analyse_sdk([start, done("c1"), dec("c1", "ours")])
        self.assertEqual(a["denied"], [one])
        self.assertEqual(len(a["auto_decisions"]), 1)
        # Id-less denies stay distinct and are never matched by tool and target.
        a = se.analyse_sdk([dec(None, "ours"), dec(None, "ours"), start, done("c1")])
        self.assertEqual(a["denied"], [one, one, dict(one, reason="runtime words")])
        self.assertEqual(len(a["auto_decisions"]), 2)

    def test_subagent_idle_abort_and_error_do_not_change_the_run(self):
        evs = events("runtime_crash")
        evs += [{"type": "session.idle", "agentId": "sub", "data": {}},
                {"type": "abort", "agentId": "sub", "data": {"reason": "user_initiated"}},
                {"type": "session.error", "agentId": "sub", "data": {"errorType": "x", "message": "sub broke"}}]
        a = se.analyse_sdk(evs)
        self.assertFalse(a["has_result"])
        self.assertFalse(a["aborted"])
        self.assertNotIn("sub broke", a["errors"])
        self.assertIn("subagent error: sub broke", a["warnings"])
        self.assertEqual(se.decide_state_sdk(a, None, lost=True), ("failed", "supervisor_lost"))
        p = se.Progress(now=0)
        for e in evs:
            p.update(e)
        self.assertEqual(p.snapshot()["phase"], "tool")

    def test_an_accepted_queued_message_is_owed_a_turn(self):
        evs = events("two_turns")
        cut = next(i for i, e in enumerate(evs) if e["type"] == se.CONTROL) + 3  # control, idle, its usage sample
        self.assertEqual(evs[cut - 2]["type"], "session.idle")
        self.assertEqual(se.decide_state_sdk(se.analyse_sdk(evs[:cut]), None, lost=True),
                         ("failed", "supervisor_lost"))
        self.assertEqual(se.decide_state_sdk(se.analyse_sdk(evs), None, lost=True), ("done", None))
        dropped = evs[:cut] + [se.own_record(se.CONTROL, {"request_id": "req-3", "dropped": True}, now=0)]
        self.assertEqual(se.decide_state_sdk(se.analyse_sdk(dropped), None, lost=True), ("done", None))

    def test_a_steering_message_is_not_a_turn(self):
        evs = events("normal")
        first = next(i for i, e in enumerate(evs) if e["type"] == "assistant.message")
        steer = {"type": "user.message", "data": {"content": "x", "delivery": "steering"}}
        evs.insert(first + 1, steer)
        a = se.analyse_sdk(evs)
        self.assertEqual(a["turns"], 1)
        self.assertEqual(a["answer"], mk.lorem(12, 3) + " bash " + mk.lorem(4, 7))
        self.assertEqual(se.decide_state_sdk(a, None), ("done", None))
        p = se.Progress(now=0)
        for e in evs:
            p.update(e)
        self.assertEqual(p.snapshot()["turn"], 1)
        # An immediate message that arrives after the last idle is still owed a result.
        self.assertFalse(se.analyse_sdk(events("normal") + [steer])["has_result"])

    def test_steering_between_two_answer_fragments_keeps_both(self):
        evs = events("normal")
        last = max(i for i, e in enumerate(evs) if e["type"] == "assistant.message")
        evs[last + 1:last + 1] = [{"type": "user.message", "data": {"content": "x", "delivery": "steering"}},
                                  {"type": "assistant.message", "data": {"content": "Magna aliqua."}}]
        a = se.analyse_sdk(evs)
        self.assertEqual(a["answer"], mk.lorem(12, 3) + " bash " + mk.lorem(4, 7) + "\n\nMagna aliqua.")

    def test_sends_are_paired_with_their_control_record_by_id(self):
        ctl = lambda **d: se.own_record(se.CONTROL, d, now=0)  # noqa: E731
        send = lambda **d: se.own_record(se.SEND, d, now=0)  # noqa: E731
        msg = lambda text, **d: {"type": "user.message", "data": dict(content=text, **d)}  # noqa: E731
        evs = events("normal") + [
            ctl(request_id="A", type="send", mode="enqueue", accepted=True, dropped=False),
            ctl(request_id="B", type="send", mode="immediate", accepted=True, dropped=False),
            send(kind="immediate", request_id="B"), msg("b", delivery="steering"),
            ctl(request_id="I", type="interrupt", mode=None, accepted=True, dropped=False, continues=True),
            ctl(request_id="A", dropped=True),
            ctl(request_id="A", type="send", mode="enqueue", accepted=True, dropped=False),  # a replayed acceptance
            {"type": "abort", "data": {"reason": "user_initiated"}},
            send(kind="interrupt", request_id="I"), msg("go on"),
            {"type": "session.idle", "data": {"aborted": True}},
            {"type": "assistant.message", "data": {"content": "Dolor sit."}},
            {"type": "session.idle", "data": {}}]
        a = se.analyse_sdk(evs)
        self.assertEqual(se.decide_state_sdk(a, None), ("done", None))
        self.assertEqual(next(c for c in a["control"] if c["request_id"] == "A")["dropped"], True)
        # An immediate SEND without an id pays off nothing; an id-less enqueue SEND pays the oldest enqueue.
        base = events("normal") + [ctl(request_id="C", type="send", mode="enqueue", accepted=True)]
        self.assertFalse(se.analyse_sdk(base + [send(kind="immediate"), msg("c")] + evs[-1:])["has_result"])
        self.assertTrue(se.analyse_sdk(base + [send(kind="enqueue"), msg("c")] + evs[-1:])["has_result"])
        # The id-less fallback picks enqueues only: an immediate queued ahead of C stays owed.
        ahead = events("normal") + [ctl(request_id="D", type="send", mode="immediate", accepted=True),
                                    ctl(request_id="C", type="send", mode="enqueue", accepted=True)]
        self.assertFalse(se.analyse_sdk(ahead + [send(kind="enqueue"), msg("c")] + evs[-1:])["has_result"])
        self.assertTrue(se.analyse_sdk(ahead + [send(kind="enqueue"), msg("c"), send(kind="immediate",
                                                request_id="D")] + evs[-1:])["has_result"])

    def test_an_immediate_message_is_owed_until_its_user_message(self):
        ctl = lambda **d: se.own_record(se.CONTROL, d, now=0)  # noqa: E731
        send = se.own_record(se.SEND, {"kind": "immediate", "request_id": "S"}, now=0)
        accepted = ctl(request_id="S", type="send", mode="immediate", accepted=True, dropped=False, message_id="m9")
        steer = {"type": "user.message", "data": {"content": "s", "delivery": "steering", "messageId": "m9"}}
        own_turn = {"type": "user.message", "data": {"content": "s", "delivery": "idle", "messageId": "m9"}}
        idle = {"type": "session.idle", "data": {}}
        evs = events("normal")
        last_idle = max(i for i, e in enumerate(evs) if e["type"] == "session.idle")
        # Sent during the turn, never confirmed: the turn's idle is not its result (V5: it may land after the idle).
        unconfirmed = evs[:last_idle] + [send, accepted] + evs[last_idle:]
        self.assertFalse(se.analyse_sdk(unconfirmed)["has_result"])
        self.assertEqual(se.decide_state_sdk(se.analyse_sdk(unconfirmed), None, lost=True),
                         ("failed", "supervisor_lost"))
        steered = evs[:last_idle] + [send, steer, accepted] + evs[last_idle:]
        self.assertEqual(se.decide_state_sdk(se.analyse_sdk(steered), None), ("done", None))
        late = unconfirmed + [own_turn, {"type": "assistant.message", "data": {"content": "Late."}}, idle]
        a = se.analyse_sdk(late)
        self.assertEqual((se.decide_state_sdk(a, None), a["turns"], a["answer"]), (("done", None), 2, "Late."))
        dropped = unconfirmed + [ctl(request_id="S", type="send", mode="immediate", dropped=True)]
        self.assertTrue(se.analyse_sdk(dropped)["has_result"])
        self.assertEqual(se.analyse_sdk(dropped)["control"][0]["dropped"], True)

    def test_a_send_that_failed_owes_nothing_and_is_not_listed(self):
        send = se.own_record(se.SEND, {"kind": "immediate", "request_id": "F"}, now=0)
        failed = se.own_record(se.CONTROL, {"request_id": "F", "type": "send", "mode": "immediate",
                                            "accepted": False, "dropped": False}, now=0)
        a = se.analyse_sdk(events("normal") + [send, failed])
        self.assertTrue(a["has_result"])
        self.assertEqual(a["control"], [])
        self.assertEqual(se.decide_state_sdk(a, None), ("done", None))

    def test_a_continuation_that_fails_before_its_idle(self):
        # V5 order: abort, the aborted idle, our records, then the continuation's message.
        ctl = se.own_record(se.CONTROL, {"request_id": "I", "type": "interrupt", "mode": None, "accepted": True,
                                         "dropped": False, "continues": True}, now=0)
        evs = [e for e in events("normal") if e["type"] != "session.idle"] + [
            {"type": "abort", "data": {"reason": "user_initiated"}},
            {"type": "session.idle", "data": {"aborted": True}},
            ctl, se.own_record(se.SEND, {"kind": "interrupt", "request_id": "I"}, now=0),
            {"type": "user.message", "data": {"content": "go on", "delivery": "idle"}},
            {"type": "session.error", "data": {"errorType": "model", "message": "model failed"}}]
        a = se.analyse_sdk(evs)
        self.assertEqual((a["interrupted"], a["aborted"]), (True, False))
        self.assertEqual(se.decide_state_sdk(a, None), ("failed", "copilot_error"))
        self.assertEqual(se.decide_state_sdk(se.analyse_sdk(evs + [{"type": "session.idle", "data": {}}]), None),
                         ("failed", "copilot_error"))

    def test_a_control_record_after_its_send_owes_nothing(self):
        ctl = se.own_record(se.CONTROL, {"request_id": "R", "type": "send", "mode": "enqueue", "accepted": True,
                                         "dropped": False}, now=0)
        send = se.own_record(se.SEND, {"kind": "enqueue", "request_id": "R"}, now=0)
        tail = [{"type": "user.message", "data": {"content": "r"}},
                {"type": "assistant.message", "data": {"content": "Dolor sit."}}, {"type": "session.idle", "data": {}}]
        for order in ([send, ctl], [ctl, send]):
            a = se.analyse_sdk(events("normal") + order + tail)
            self.assertEqual([c["request_id"] for c in a["control"]], ["R"], order)
            self.assertTrue(a["has_result"], order)
            self.assertEqual(se.decide_state_sdk(a, None), ("done", None))

    def test_a_control_record_without_an_id_is_ignored(self):
        ctl = se.own_record(se.CONTROL, {"type": "send", "mode": "enqueue", "accepted": True}, now=0)
        a = se.analyse_sdk(events("normal") + [ctl])
        self.assertTrue(a["has_result"])
        self.assertEqual(a["control"], [])

    def test_a_repeated_accepted_record_after_its_send_is_a_retry(self):
        evs = events("two_turns")
        sent = next(i for i, e in enumerate(evs) if e["type"] == se.SEND and e["data"]["kind"] == "enqueue")
        again = se.own_record(se.CONTROL, {"request_id": "req-3", "type": "send", "mode": "enqueue",
                                           "accepted": True, "dropped": False}, now=0)
        evs.insert(sent + 2, again)
        self.assertEqual(se.decide_state_sdk(se.analyse_sdk(evs), None), ("done", None))

    def test_a_user_message_proves_a_send(self):
        evs = [e for e in events("normal") if e["type"] not in (se.SEND, se.USAGE)]
        a = se.analyse_sdk(evs)
        self.assertTrue(a["sent"])
        self.assertIsNone(a["premium_total"])
        self.assertIn("premium_requests unknown: no baseline usage sample", a["warnings"])

    def test_a_subagent_failure_warns_without_its_start(self):
        e = {"type": "subagent.failed", "agentId": "sub", "data": {"toolCallId": "c9", "agentName": "explore",
                                                                    "agentDisplayName": "E", "error": "boom"}}
        a = se.analyse_sdk([e])
        self.assertEqual(a["warnings"], ["subagent explore failed: boom"])
        self.assertEqual(a["subagents"], [])

    def test_has_a_result_needs_an_idle_after_the_last_accepted_message(self):
        a = analysed("normal")
        self.assertTrue(a["has_result"])
        crash = events("runtime_crash")
        self.assertFalse(se.analyse_sdk(crash)["has_result"])
        # An accepted send with no confirmation after the last idle: no result.
        late = events("normal") + [se.own_record(se.SEND, {"kind": "enqueue"}, now=0)]
        self.assertFalse(se.analyse_sdk(late)["has_result"])
        self.assertEqual(se.decide_state_sdk(se.analyse_sdk(late), None), ("failed", "copilot_error"))
        self.assertFalse(se.analyse_sdk([{"type": "session.idle", "data": {}}])["has_result"])

    def test_aborted(self):
        self.assertTrue(analysed("aborted")["aborted"])
        self.assertEqual(state("aborted"), ("aborted", "aborted"))
        self.assertEqual(analysed("aborted")["commands"], [{"command": "sleep 100", "exit": None, "ran": None}])
        only_abort = [e for e in events("aborted") if e["type"] != "session.idle"]
        self.assertTrue(se.analyse_sdk(only_abort)["aborted"])

    def test_interrupt_without_and_with_a_prompt(self):
        a = analysed("interrupted")
        self.assertTrue(a["interrupted"])
        self.assertEqual(state("interrupted"), ("aborted", "interrupted"))
        a = analysed("interrupt_continue")
        self.assertTrue(a["interrupted"])
        self.assertFalse(a["aborted"])
        self.assertTrue(a["has_result"])
        self.assertEqual(a["answer"], mk.lorem(7, 5))
        self.assertEqual(state("interrupt_continue"), ("done", None))

    def test_invalid_request(self):
        self.assertEqual(state("invalid_model"), ("failed", "invalid_request"))
        self.assertIn('Model "no-such-model" is not available.', analysed("invalid_model")["errors"])
        self.assertEqual(state("effort_unsupported"), ("failed", "invalid_request"))
        real = events("invalid_model")
        real[4] = dict(real[4], data={"errorType": "query",
                                      "message": 'Execution failed: Model "no-such-model" is not available.'})
        self.assertEqual(se.decide_state_sdk(se.analyse_sdk(real), None), ("failed", "invalid_request"))

    def test_other_not_available_errors_are_copilot_errors(self):
        for data in ({"errorType": "mcp", "message": "MCP server foo is not available"},
                     {"errorType": "model", "message": 'Model "x" is not available'}):
            evs = [e for e in events("invalid_model")]
            evs[4] = dict(evs[4], data=data)
            a = se.analyse_sdk(evs)
            self.assertFalse(a["invalid_request"], data)
            self.assertEqual(se.decide_state_sdk(a, None), ("failed", "copilot_error"))
            self.assertIsNone(a["premium_total"])
            self.assertIn("premium_requests unknown: no usage sample after the work started", a["warnings"])

    def test_start_up_gates(self):
        self.assertEqual(state("gate_account"), ("failed", "account_mismatch"))
        for reason in ("engine_mismatch", "sandbox_unsupported"):
            a = se.analyse_sdk([se.own_record(se.ENGINE_ERROR, {"reason": reason, "message": "m"}, now=0)])
            self.assertEqual(se.decide_state_sdk(a, None), ("failed", reason))
            self.assertEqual(a["premium_total"], 0)

    def test_content_filtered(self):
        self.assertEqual(state("content_filtered"), ("failed", "content_filtered"))
        self.assertEqual(state("content_filter_notice"), ("failed", "content_filtered"))
        self.assertEqual(state("content_quoted"), ("done", None))
        self.assertFalse(analysed("content_quoted")["content_filtered"])

    def test_content_filtered_is_decided_by_the_final_usage(self):
        # The last main assistant.usage after the last user message: an intermediate flag the model recovered from
        # does not fail the turn.
        def turn(first, last):
            return [{"type": "user.message", "data": {"content": "q"}},
                    {"type": "assistant.usage", "data": {"model": "m1", "contentFilterTriggered": first}},
                    {"type": "tool.execution_start", "data": {"toolCallId": "t1", "toolName": "view",
                                                              "arguments": {"path": "a"}}},
                    {"type": "tool.execution_complete", "data": {"toolCallId": "t1", "success": True}},
                    {"type": "assistant.message", "data": {"content": "the answer"}},
                    {"type": "assistant.usage", "data": {"model": "m1", "contentFilterTriggered": last}},
                    {"type": "session.idle", "data": {}}]
        self.assertFalse(se.analyse_sdk(turn(True, False))["content_filtered"])
        a = se.analyse_sdk(turn(False, True))
        self.assertTrue(a["content_filtered"])
        self.assertEqual(se.decide_state_sdk(a, None), ("failed", "content_filtered"))

    def test_no_answer(self):
        self.assertEqual(state("empty_answer"), ("failed", "no_answer"))
        self.assertEqual(state("empty_answer", files_changed=[{"status": "M", "path": "a"}]), ("done", None))

    def test_schema_mismatch(self):
        self.assertEqual(state("normal", schema_error="not JSON"), ("failed", "schema_mismatch"))
        # Phase 10: under --schema a blank answer is a mismatch; the follow-up check passes no schema_error.
        self.assertEqual(state("empty_answer", schema_error="not JSON"), ("failed", "schema_mismatch"))
        self.assertEqual(state("runtime_crash", schema_error="not JSON"), ("failed", "copilot_error"))

    def test_copilot_error_and_error_messages(self):
        self.assertEqual(state("runtime_crash"), ("failed", "copilot_error"))
        self.assertEqual(analysed("runtime_crash")["errors"], ["the runtime exited before the session went idle"])
        evs = events("normal")
        evs.insert(-2, {"type": "session.error", "data": {"errorType": "model", "message": "upstream failed"}})
        a = se.analyse_sdk(evs)
        self.assertEqual(a["errors"], ["upstream failed"])
        self.assertEqual(se.decide_state_sdk(a, None), ("failed", "copilot_error"))

    def test_followup(self):
        a = analysed("followup")
        self.assertEqual(a["followup"], {"reason": "no_answer"})
        self.assertEqual(a["answer"], mk.lorem(9, 10))
        self.assertEqual(state("followup"), ("done", None))

    def test_supervisor_lost(self):
        self.assertEqual(state("lost_after_idle", lost=True), ("done", None))
        self.assertIsNone(analysed("lost_after_idle")["premium_total"])
        self.assertEqual(state("runtime_crash", lost=True), ("failed", "supervisor_lost"))

    def test_supervisor_flags_win(self):
        self.assertEqual(state("normal", timed_out=True), ("timeout", "timeout"))
        self.assertEqual(state("normal", stopped=True), ("aborted", "aborted"))
        self.assertEqual(state("gate_account", timed_out=True), ("timeout", "timeout"))

    def test_remote_steerable_warning(self):
        warning = "the session is steerable from outside (remoteSteerable: true)"
        self.assertIn(warning, analysed("steerable")["warnings"])
        self.assertNotIn(warning, analysed("normal")["warnings"])
        for t in ("session.start", "session.resume"):
            self.assertIn(warning, se.analyse_sdk([{"type": t, "data": {"remoteSteerable": True}}])["warnings"])
            self.assertNotIn(warning, se.analyse_sdk([{"type": t, "data": {"remoteSteerable": False}}])["warnings"])

    def test_questions(self):
        a = analysed("questions")
        self.assertEqual(a["questions"], [{"id": "q1", "text": mk.lorem(5), "choices": ["dolor", "sit"],
                                           "answer": "dolor", "answered_by": "caller"}])
        self.assertEqual(state("questions"), ("done", None))


class CliParity(unittest.TestCase):
    """AC-A4: the same recorded events give the same summary facts under both analysers. A CLI fixture becomes an
    SDK stream by dropping the CLI's `result` and raw lines and adding our send record and the closing idle."""

    def as_sdk(self, name):
        out, sent = [], False
        for e in cd.parse_events(fixture(name)):
            if e.get("type") in ("result", "raw_output"):
                continue
            if e.get("type") == "user.message" and not e.get("agentId") and not sent:
                out.append(se.own_record(se.SEND, {"kind": "initial"}, now=0))
                sent = True
            out.append(e)
        aborted = any(e.get("type") == "assistant.idle" and (e.get("data") or {}).get("aborted") for e in out)
        out.append({"type": "session.idle", "data": {"aborted": True} if aborted else {}})
        return out

    def test_same_facts(self):
        names = ("normal.jsonl", "subagents.jsonl", "denied.jsonl", "deny_rule.jsonl", "disabled_tools.jsonl",
                 "empty_answer.jsonl", "long_answer.jsonl", "content_filtered.jsonl", "aborted_with_result.jsonl")
        for name in names:
            old = cd.analyse(cd.parse_events(fixture(name)))
            new = se.analyse_sdk(self.as_sdk(name))
            with self.subTest(name):
                self.assertEqual(new["answer"], old["answer"])
                self.assertEqual(new["messages"], [c for _, c in old["messages"]])
                for key in ("tool_calls", "commands", "denied", "disabled_tools", "aborted", "models"):
                    self.assertEqual(new[key], old[key], key)
                self.assertEqual(new["subagents"], list(old["subagents"].values()))
                self.assertEqual(se.decide_state_sdk(new, None)[0], cd.decide_state(
                    old, None, 0, "", False, False, False)[0])


class Tail(unittest.TestCase):
    def test_a_torn_last_line_is_read_again(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            lines = [json.dumps(e) for e in events("normal")]
            with open(path, "w") as f:
                f.write("\n".join(lines[:-1]) + "\n" + lines[-1][:10])
            first = se.tail(se.read_events(path))
            self.assertEqual(first["next"], len(lines) - 1)
            with open(path, "w") as f:
                f.write("\n".join(lines) + "\n")
            evs = se.read_events(path)
            self.assertEqual(se.tail(evs, first["next"])["next"], len(lines))
            idle = len(lines) - 2
            self.assertEqual(evs[idle]["type"], "session.idle")
            torn = [json.dumps(e) for e in evs[:idle]] + [lines[idle][:10]]
            with open(path, "w") as f:
                f.write("\n".join(torn))
            cursor = se.tail(se.read_events(path))["next"]
            self.assertEqual(cursor, idle)
            with open(path, "w") as f:
                f.write("\n".join(lines) + "\n")
            self.assertIn("idle", [x["kind"] for x in se.tail(se.read_events(path), cursor)["events"]])

    def test_digest_and_since(self):
        evs = events("denied")
        whole = se.tail(evs)
        self.assertEqual(whole["next"], len(evs))
        kinds = [x["kind"] for x in whole["events"]]
        for k in ("user", "decision", "tool", "tool_done", "message", "idle"):
            self.assertIn(k, kinds)
        first = next(x for x in whole["events"] if x["kind"] == "tool_done")
        self.assertEqual(first["text"], "bash denied")
        self.assertTrue(all(x["at"].startswith("2026-01-01T") for x in whole["events"]))
        since = first["n"]
        part = se.tail(evs, since)
        self.assertEqual(part["events"][0], first)  # the tool's name comes from a start before `since`
        self.assertTrue(all(x["n"] >= since for x in part["events"]))
        self.assertEqual(se.tail(evs, len(evs)), {"next": len(evs), "events": []})
        self.assertEqual(se.tail(evs, len(evs) + 5)["next"], len(evs) + 5)

    def test_kinds_for_own_records_and_subagents(self):
        kinds = {x["kind"] for name in ("subagents", "questions", "interrupted", "followup", "runtime_crash",
                                        "invalid_model", "aborted") for x in se.tail(events(name))["events"]}
        self.assertLessEqual({"subagent", "subagent_message", "question", "approval", "control", "followup",
                              "error", "abort"}, kinds)

    def test_partial_records_and_subagent_scope(self):
        rec = lambda kind, d: se.own_record(kind, d, now=0)  # noqa: E731
        evs = [rec(se.CONTROL, {"request_id": "req-3", "dropped": True}),
               rec(se.CONTROL, {"request_id": "req-4", "type": "send"}),
               rec(se.APPROVAL, {"id": "a1", "resolution": "deny"}),
               rec(se.APPROVAL, {"id": "a2", "tool": "bash"}),
               {"type": "session.idle", "agentId": "sub", "data": {}},
               {"type": "abort", "agentId": "sub", "data": {"reason": "user_initiated"}},
               {"type": "session.error", "agentId": "sub", "data": {"message": "broke"}},
               {"type": "session.idle", "data": {"aborted": True}}]
        self.assertEqual([x["text"] for x in se.tail(evs)["events"]],
                         ["req-3 dropped", "send req-4", "a1 deny", "a2 pending bash", "subagent idle",
                          "subagent user_initiated", "subagent broke", "aborted"])

    def test_long_text_is_shortened(self):
        e = {"type": "assistant.message", "data": {"content": "x " * 500}, "timestamp": "t"}
        text = se.tail([e])["events"][0]["text"]
        self.assertLessEqual(len(text), 200)
        self.assertTrue(text.endswith("…"))


class ProgressFile(unittest.TestCase):
    def test_phases_current_tool_and_text_tail(self):
        p = se.Progress(now=0)
        self.assertEqual(p.snapshot()["phase"], "starting")
        seen = []
        for i, e in enumerate(events("normal")):
            p.update(e, now=i)
            snap = p.snapshot()
            seen.append(snap["phase"])
            if e["type"] == "tool.execution_start":
                self.assertEqual(snap["current_tool"], {"name": "bash", "target": "git status",
                                                        "since": e["timestamp"]})
        self.assertEqual(seen[0], "starting")
        self.assertIn("model", seen)
        self.assertIn("tool", seen)
        snap = p.snapshot()
        self.assertEqual((snap["phase"], snap["turn"], snap["tool_calls"], snap["current_tool"]), ("idle", 1, 1, None))
        self.assertEqual(snap["text_tail"], mk.lorem(12, 3) + " bash " + mk.lorem(4, 7))
        self.assertEqual(set(snap), {"phase", "turn", "current_tool", "tool_calls", "text_tail", "queued",
                                     "question", "approvals", "updated"})

    def test_deltas_feed_the_text_tail(self):
        p = se.Progress(now=0)
        p.update({"type": "user.message", "data": {"content": "go"}})
        for chunk in ("ab", "cd" * 300):
            p.update({"type": "assistant.message_delta", "data": {"deltaContent": chunk, "messageId": "m"}})
        self.assertEqual(len(p.snapshot()["text_tail"]), se.TEXT_TAIL)
        p.update({"type": "assistant.message_delta", "data": {"deltaContent": "zz", "messageId": "m"},
                  "agentId": "sub"})
        self.assertTrue(p.snapshot()["text_tail"].endswith("cd"))

    def test_waiting_phases(self):
        p = se.Progress(now=0)
        evs = events("questions")
        phases = []
        for e in evs:
            p.update(e)
            phases.append(p.snapshot()["phase"])
            if e["type"] == se.QUESTION and not e["data"].get("answered_by"):
                self.assertEqual(p.snapshot()["question"]["id"], "q1")
            if e["type"] == se.APPROVAL and not e["data"].get("resolution"):
                self.assertEqual(p.snapshot()["approvals"], [{"id": "a1", "tool": "bash", "target": "make deploy"}])
        self.assertIn("waiting_input", phases)
        self.assertIn("waiting_approval", phases)
        self.assertEqual(phases[-1], "idle")
        self.assertIsNone(p.snapshot()["question"])
        self.assertEqual(p.snapshot()["approvals"], [])

    def test_interrupt_continuation_is_active_again(self):
        p = se.Progress(now=0)
        phases = []
        for e in events("interrupt_continue"):
            p.update(e)
            phases.append((e["type"], p.snapshot()["phase"]))
        late = next(i for i, (t, ph) in enumerate(phases) if t == "session.idle")
        self.assertEqual(phases[late][1], "idle")  # the aborted turn's late idle
        self.assertEqual([ph for _, ph in phases[late + 1:-2]], ["model"] * len(phases[late + 1:-2]))
        self.assertEqual(phases[-2][1], "idle")
        self.assertEqual(p.snapshot()["turn"], 2)

    def test_write_is_atomic_and_throttled(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "progress.json")
            p = se.Progress(now=0)
            p.queued = 2
            self.assertTrue(se.write_progress(path, p, now=10))
            self.assertFalse(se.write_progress(path, p, now=10.5))
            self.assertTrue(se.write_progress(path, p, now=10.6, force=True))
            self.assertTrue(se.write_progress(path, p, now=11.7))
            with open(path) as f:
                self.assertEqual(json.load(f)["queued"], 2)
            self.assertEqual(os.listdir(d), ["progress.json"])


if __name__ == "__main__":
    unittest.main()

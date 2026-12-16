#!/usr/bin/env python3
"""Build the SDK-engine event fixtures (tests/fixtures/sdk/*.jsonl) by hand from the SDK 2.0.9 event types: every
SDK event carries the fields its `<Type>Data` dataclass requires (REQUIRED, read from
copilot/_generated/session_events.py) in their wire (camelCase) names. Nothing comes from a real run: ids,
timestamps and text are synthetic and deterministic, so running this again changes nothing (a test checks).

Usage: make_sdk_fixtures.py [DIR]   (default: tests/fixtures/sdk next to this script)"""
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(HERE, "..", "fixtures", "sdk")

# Required data fields per SDK event type (the dataclass fields without a default).
REQUIRED = {
    "session.start": ("copilotVersion", "producer", "sessionId", "startTime", "version"),
    "session.resume": ("eventCount", "resumeTime"),
    "session.remote_steerable_changed": ("remoteSteerable",),
    "session.info": ("infoType", "message"),
    "session.warning": ("message", "warningType"),
    "session.error": ("errorType", "message"),
    "session.idle": (),
    "session.model_change": ("newModel",),
    "user.message": ("content",),
    "assistant.turn_start": ("turnId",),
    "assistant.turn_end": ("turnId",),
    "assistant.message": ("content", "messageId"),
    "assistant.usage": ("model",),
    "abort": ("reason",),
    "tool.execution_start": ("toolCallId", "toolName"),
    "tool.execution_complete": ("success", "toolCallId"),
    "subagent.started": ("agentDescription", "agentDisplayName", "agentName", "toolCallId"),
    "subagent.completed": ("agentDisplayName", "agentName", "toolCallId"),
    "subagent.failed": ("agentDisplayName", "agentName", "error", "toolCallId"),
}
OWN = ("copilot_delegate.decision", "copilot_delegate.usage", "copilot_delegate.send", "copilot_delegate.followup",
       "copilot_delegate.control", "copilot_delegate.question", "copilot_delegate.approval",
       "copilot_delegate.engine_error", "copilot_delegate.mode")
WORDS = ["lorem", "ipsum", "dolor", "sit", "amet", "consectetur", "adipiscing", "elit", "sed", "do", "eiusmod",
         "tempor", "incididunt", "ut", "labore", "et", "dolore", "magna", "aliqua"]
CONTENT_FILTER = "The model returned no content because the response was blocked by content filtering"
MODEL = "claude-haiku-4.5"
RUNTIME = "1.0.122"


def lorem(n, start=0):
    words = [WORDS[(start + i) % len(WORDS)] for i in range(n)]
    return (" ".join(words) + ".").capitalize()


class Stream:
    def __init__(self, name):
        self.tag = hashlib.sha256(name.encode()).hexdigest()[:8]
        self.events, self.n, self.calls, self.turns, self.msgs, self.ms = [], 0, 0, 0, 0, 0
        self.session = self.uuid()

    def uuid(self):
        self.n += 1
        return f"{self.tag}-0000-4000-8000-{self.n:012x}"

    def call_id(self):
        self.calls += 1
        return f"call_synth{self.tag}{self.calls:08d}"

    def stamp(self, step=10):
        self.ms += step
        s, ms = divmod(self.ms, 1000)
        m, s = divmod(s, 60)
        return f"2026-01-01T00:{m:02d}:{s:02d}.{ms:03d}Z"

    def ev(self, type_, agent=None, ephemeral=None, **data):
        missing = [k for k in REQUIRED[type_] if k not in data]
        if missing:
            raise ValueError(f"{type_} needs {missing}")
        parent = next((x["id"] for x in reversed(self.events) if "id" in x), None)
        e = {"type": type_, "data": data}
        if agent:
            e["agentId"] = agent
        if ephemeral:
            e["ephemeral"] = True
        e.update({"id": self.uuid(), "timestamp": self.stamp(), "parentId": parent})
        self.events.append(e)
        return e

    def own(self, record, **data):
        assert record in OWN, record
        self.events.append({"type": record, "timestamp": self.stamp(), "data": data})

    # Compound steps --------------------------------------------------------------------------------------------

    def start(self, steerable=False, model=MODEL):
        self.ev("session.start", copilotVersion=RUNTIME, producer="copilot-agent", sessionId=self.session,
                startTime=self.stamp(0), version=1, selectedModel=model, remoteSteerable=steerable)

    def send(self, text, kind="initial", request_id=None):
        self.own("copilot_delegate.send", kind=kind, request_id=request_id)
        self.ev("user.message", content=text, source="user")

    def turn_start(self, agent=None, model=MODEL):
        self.turns += 1
        return self.ev("assistant.turn_start", agent=agent, turnId=str(self.turns), model=model)["data"]["turnId"]

    def turn_end(self, turn, agent=None, model=MODEL):
        self.ev("assistant.turn_end", agent=agent, turnId=turn, model=model)

    def message(self, text, agent=None, model=MODEL, tools=()):
        self.msgs += 1
        data = {"content": text, "messageId": f"msg_synth{self.tag}{self.msgs:08d}", "model": model}
        if tools:
            data["toolRequests"] = [{"toolCallId": c, "name": name, "arguments": args} for c, name, args in tools]
        self.ev("assistant.message", agent=agent, **data)

    def usage(self, agent=None, model=MODEL, filtered=None):
        data = {"model": model, "inputTokens": 1000, "outputTokens": 100}
        if filtered is not None:
            data["contentFilterTriggered"] = filtered
        self.ev("assistant.usage", agent=agent, ephemeral=True, **data)

    def tool(self, name, args, agent=None, success=True, exit_code=0, denied=None, finish=True, call=None):
        call = call or self.call_id()
        self.ev("tool.execution_start", agent=agent, toolCallId=call, toolName=name, arguments=args)
        if finish:
            self.complete(call, name, agent, success, exit_code, denied)
        return call

    def complete(self, call, name, agent=None, success=True, exit_code=0, denied=None):
        data = {"toolCallId": call, "success": success and not denied}
        if denied:
            data["error"] = {"code": "denied", "message": denied}
        elif not success:
            data["error"] = {"code": "failure", "message": lorem(3, 5)}
        else:
            data["result"] = {"content": lorem(4, 2)}
        if name == "bash" and not denied:
            data["shellExecution"] = {"exitCode": exit_code}
        self.ev("tool.execution_complete", agent=agent, **data)

    def decision(self, call, tool, target, stage, verdict, reason=None, judge=None, agent=None, lst=None):
        fields = {"list": lst} if stage == "list" else {}
        self.own("copilot_delegate.decision", tool=tool, target=target, stage=stage, **fields, verdict=verdict,
                 reason=reason, judge=judge, agent_id=agent, tool_call_id=call)

    def sample(self, stage, value, error=None):
        data = {"stage": stage, "value": value}
        if error:
            data["error"] = error
        self.own("copilot_delegate.usage", **data)

    def idle(self, aborted=False):
        if aborted:
            self.ev("session.idle", ephemeral=True, aborted=True)
        else:
            self.ev("session.idle", ephemeral=True)

    def answer(self, text, model=MODEL):
        turn = self.turn_start(model=model)
        self.message(text, model=model)
        self.usage(model=model)
        self.turn_end(turn, model=model)

    def lines(self):
        return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in self.events)


# Scenarios ---------------------------------------------------------------------------------------------------------

def normal(s):
    s.start()
    s.sample("baseline", 4)
    s.send(lorem(6))
    turn = s.turn_start()
    call = s.call_id()
    s.message(lorem(5, 1), tools=[(call, "bash", {"command": "git status"})])
    s.usage()
    s.decision(call, "bash", "git status", "list", "approve", "matches the allow entry 'git status'", lst="allow")
    s.tool("bash", {"command": "git status"}, call=call)
    s.turn_end(turn)
    s.answer(lorem(12, 3) + " bash " + lorem(4, 7))
    s.idle()
    s.sample("idle", 5)


def subagents(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    turn = s.turn_start()
    first, second = s.call_id(), s.call_id()
    s.message(lorem(4), tools=[(first, "task", {"prompt": lorem(5)}), (second, "task", {"prompt": lorem(5, 2)})])
    s.usage(model="claude-sonnet-4.5")  # a main model seen only in usage
    s.ev("tool.execution_start", toolCallId=first, toolName="task", arguments={"prompt": lorem(5)})
    s.ev("tool.execution_start", toolCallId=second, toolName="task", arguments={"prompt": lorem(5, 2)})
    one, two = s.uuid(), s.uuid()
    s.ev("subagent.started", agent=one, toolCallId=first, agentName="explore", agentDisplayName="Explore",
         agentDescription=lorem(4), model=MODEL, modelSelectionSource="session_inheritance")
    s.ev("subagent.started", agent=two, toolCallId=second, agentName="general-purpose",
         agentDisplayName="General", agentDescription=lorem(4, 1), model="gpt-5-mini",
         modelSelectionSource="explicit_override")
    # The runtime reports each subagent's model as an agent-scoped change without previousModel.
    s.ev("session.model_change", agent=one, newModel=MODEL, source="agent")
    sub = s.turn_start(agent=one)
    s.message(lorem(3, 4), agent=one)
    s.tool("view", {"path": "src/app.py"}, agent=one)
    s.tool("grep", {"pattern": "lorem"}, agent=one)
    s.message(lorem(6, 9), agent=one)
    s.usage(agent=one)
    s.turn_end(sub, agent=one)
    s.ev("subagent.completed", agent=one, toolCallId=first, agentName="explore", agentDisplayName="Explore",
         model=MODEL, totalToolCalls=2)
    s.tool("bash", {"command": "ls"}, agent=two, exit_code=0)
    s.usage(agent=two, model="gpt-5-mini")
    s.ev("subagent.failed", agent=two, toolCallId=second, agentName="general-purpose",
         agentDisplayName="General", error=lorem(3, 6), totalToolCalls=1)
    s.complete(first, "task")
    s.complete(second, "task", success=False)
    s.turn_end(turn)
    s.answer(lorem(10, 11))
    s.idle()
    s.sample("idle", 1)


def denied(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    turn = s.turn_start()
    push, rm, view, cat, lsx, curl = (s.call_id() for _ in range(6))
    s.message(lorem(4), tools=[(push, "bash", {"command": "git push"})])
    s.decision(push, "bash", "git push", "list", "deny", "matches the deny entry 'git push'", lst="deny")
    s.tool("bash", {"command": "git push"}, call=push, denied="matches the deny entry 'git push'")
    # The runtime denied this one itself: no decision of ours.
    s.tool("bash", {"command": "rm -rf build"}, call=rm, denied=lorem(4, 3))
    s.decision(view, "view", "/etc/hosts", "caller", "approve", "approved by the caller")
    s.tool("view", {"path": "/etc/hosts"}, call=view)
    s.decision(cat, "bash", "cat .env", "timeout", "deny", "no approval from the caller within 600 s")
    s.tool("bash", {"command": "cat .env"}, call=cat, denied="no approval from the caller within 600 s")
    # An id-less request: decided on its own; its entry is never merged with the completion's.
    s.decision(None, "bash", "ls -R", "list", "deny", "matches the deny entry 'ls -R'", lst="deny")
    s.tool("bash", {"command": "ls -R"}, call=lsx, denied="matches the deny entry 'ls -R'")
    s.decision(curl, "bash", "curl https://example.com", "judge", "approve", "judge approved",
               judge={"status": "completed", "recommendation": "approve", "rationale": lorem(5)})
    s.tool("bash", {"command": "curl https://example.com"}, call=curl, exit_code=0)
    s.usage()
    s.turn_end(turn)
    s.answer(lorem(8, 2))
    s.idle()
    s.sample("idle", 1)


def model_fallback(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    s.ev("session.model_change", previousModel=MODEL, newModel="gpt-5-mini", cause="rate_limited")
    s.answer(lorem(9), model="gpt-5-mini")
    s.idle()
    s.sample("idle", 1)


def aborted(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    turn = s.turn_start()
    call = s.call_id()
    s.message(lorem(4), tools=[(call, "bash", {"command": "sleep 100"})])
    s.tool("bash", {"command": "sleep 100"}, finish=False, call=call)
    s.ev("abort", reason="user_initiated")
    s.ev("session.info", infoType="cancellation", message=lorem(3, 8))
    s.turn_end(turn)
    s.idle(aborted=True)
    s.sample("abort", 1)


def interrupted(s):
    """1.2.1 recorded an interrupt without a message as continues=False and ended the run."""
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    turn = s.turn_start()
    s.message(lorem(4, 1))
    s.own("copilot_delegate.control", request_id="req-1", type="interrupt", mode=None,
          at="2026-01-01T00:00:01.000Z", dropped=False, accepted=True, continues=False)
    s.sample("abort", 1)
    s.ev("abort", reason="user_initiated")
    s.turn_end(turn)
    s.idle(aborted=True)


def interrupt_continue(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    turn = s.turn_start()
    s.message(lorem(4, 1))
    s.own("copilot_delegate.control", request_id="req-2", type="interrupt", mode=None,
          at="2026-01-01T00:00:01.000Z", dropped=False, accepted=True, continues=True)
    s.sample("abort", 1)
    s.ev("abort", reason="user_initiated")
    s.turn_end(turn)
    s.send(lorem(5, 4), kind="interrupt", request_id="req-2")
    s.idle(aborted=True)  # the aborted turn's idle may arrive after our send record
    s.answer(lorem(7, 5))
    s.idle()
    s.sample("idle", 2)


def content_filtered(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    turn = s.turn_start()
    s.message("")
    s.usage(filtered=True)
    s.turn_end(turn)
    s.idle()
    s.sample("idle", 1)


def content_filter_notice(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    s.answer(CONTENT_FILTER + ".")
    s.idle()
    s.sample("idle", 1)


def content_quoted(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    s.answer(lorem(6) + ' The notice reads: "' + CONTENT_FILTER + '".')
    s.idle()
    s.sample("idle", 1)


def invalid_model(s):
    s.start(model="no-such-model")
    s.sample("baseline", 0)
    s.send(lorem(6))
    s.ev("session.error", errorType="query", message='Model "no-such-model" is not available.')
    s.idle()
    s.sample("idle", None, error="metrics unavailable")


def gate_account(s):
    s.own("copilot_delegate.engine_error", reason="account_mismatch",
          message="logged in as another account on github.com, expected the recorded one")


def effort_unsupported(s):
    s.own("copilot_delegate.engine_error", reason="invalid_request",
          message="Reasoning effort xhigh is not supported for model " + MODEL)


def runtime_crash(s):
    s.start()
    s.sample("baseline", 3)
    s.send(lorem(6))
    turn = s.turn_start()
    call = s.call_id()
    s.message(lorem(4), tools=[(call, "bash", {"command": "make test"})])
    s.usage()
    s.tool("bash", {"command": "make test"}, call=call, finish=False)
    s.own("copilot_delegate.engine_error", reason=None, message="the runtime exited before the session went idle")
    del turn


def followup(s):
    s.start()
    s.sample("baseline", 1)
    s.send(lorem(6))
    turn = s.turn_start()
    call = s.call_id()
    s.message(lorem(3), tools=[(call, "view", {"path": "README.md"})])
    s.usage()
    s.tool("view", {"path": "README.md"}, call=call)
    s.message("")
    s.turn_end(turn)
    s.idle()
    s.sample("idle", 2)
    s.sample("followup", 2)
    s.own("copilot_delegate.followup", reason="no_answer")
    s.send(lorem(5, 8), kind="followup")
    s.answer(lorem(9, 10))
    s.idle()
    s.sample("idle", 3)


def disabled_tools(s):
    s.start()
    s.ev("session.info", ephemeral=True, infoType="configuration", message="Disabled tools: bash, create, edit")
    s.sample("baseline", 0)
    s.send(lorem(6))
    s.answer(lorem(7))
    s.idle()
    s.sample("idle", 1)


def empty_answer(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    turn = s.turn_start()
    call = s.call_id()
    s.message(lorem(3), tools=[(call, "view", {"path": "README.md"})])
    s.tool("view", {"path": "README.md"}, call=call)
    s.message("")
    s.usage()
    s.turn_end(turn)
    s.idle()
    s.sample("idle", 1)


def usage_high_water(s):
    s.start()
    s.sample("baseline", 2)
    s.send(lorem(6))
    s.answer(lorem(5))
    s.idle()
    s.sample("idle", 3.5)
    s.sample("followup", 3)  # a later sample may report less; the high-water mark counts
    s.sample("end", None, error="metrics unavailable")


def usage_no_baseline(s):
    s.start()
    s.sample("baseline", None, error="metrics unavailable")
    s.send(lorem(6))
    s.answer(lorem(5))
    s.idle()
    s.sample("idle", 2)


def steerable(s):
    s.start(steerable=False)
    s.ev("session.remote_steerable_changed", remoteSteerable=True)
    s.sample("baseline", 0)
    s.send(lorem(6))
    s.answer(lorem(6))
    s.idle()
    s.sample("idle", 1)


def two_turns(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    turn = s.turn_start()
    call = s.call_id()
    s.message(lorem(3), tools=[(call, "grep", {"pattern": "ipsum"})])
    s.tool("grep", {"pattern": "ipsum"}, call=call)
    s.message(lorem(8, 1))
    s.usage()
    s.turn_end(turn)
    s.own("copilot_delegate.control", request_id="req-3", type="send", mode="enqueue",
          at="2026-01-01T00:00:00.500Z", dropped=False, accepted=True)
    s.idle()
    s.sample("idle", 1)
    s.send(lorem(4, 6), kind="enqueue", request_id="req-3")
    s.answer(lorem(6, 12))
    s.idle()
    s.sample("idle", 2)


def questions(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    turn = s.turn_start()
    s.own("copilot_delegate.question", id="q1", text=lorem(5), choices=["dolor", "sit"], allow_freeform=True,
          deadline="2026-01-01T00:05:00.000Z", answer=None, answered_by=None)
    s.own("copilot_delegate.question", id="q1", answer="dolor", answered_by="caller")
    s.own("copilot_delegate.approval", id="a1", tool_call_id=s.call_id(), tool="bash", target="make deploy",
          stage="caller")
    s.own("copilot_delegate.approval", id="a1", resolution="deny")
    s.message(lorem(7, 3))
    s.usage()
    s.turn_end(turn)
    s.idle()
    s.sample("idle", 1)


def lost_after_idle(s):
    s.start()
    s.sample("baseline", 0)
    s.send(lorem(6))
    s.answer(lorem(6, 2))
    s.idle()


SCENARIOS = {f.__name__: f for f in (
    normal, subagents, denied, model_fallback, aborted, interrupted, interrupt_continue, content_filtered,
    content_filter_notice, content_quoted, invalid_model, gate_account, effort_unsupported, runtime_crash, followup,
    disabled_tools, empty_answer, usage_high_water, usage_no_baseline, steerable, two_turns, questions,
    lost_after_idle)}


def build(name):
    s = Stream(name + ".jsonl")
    SCENARIOS[name](s)
    return s.lines()


def main(directory):
    os.makedirs(directory, exist_ok=True)
    for name in SCENARIOS:
        path = os.path.join(directory, name + ".jsonl")
        text = build(name)
        old = None
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                old = f.read()
        if old != text:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            print(f"wrote {path}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_DIR)

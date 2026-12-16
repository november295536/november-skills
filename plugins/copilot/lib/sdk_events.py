"""SDK engine events: summary facts from `events.jsonl` (`analyse_sdk`, `decide_state_sdk`), the `tail` digest and
the `progress.json` writer. Stdlib only; nothing here imports the SDK. The supervisor records events, this module
reads them, so `settle` can summarise a run whose supervisor is gone.

`events.jsonl` holds one SDK session event per line (never a streaming delta) plus our own records, which share the
envelope `{"type": "copilot_delegate.<kind>", "timestamp": ..., "data": {...}}`. Main agent = no top-level
`agentId`."""
import json
import lzma
import os
import re
import tempfile
import time

# Kept equal to copilot_delegate's (a test checks): this module must not import the CLI module.
CONTENT_FILTER = "The model returned no content because the response was blocked by content filtering"

# {tool, target, stage, list, verdict, reason, judge, agent_id, tool_call_id}
DECISION = "copilot_delegate.decision"
USAGE = "copilot_delegate.usage"            # {stage: baseline|idle|followup|abort|end, value: number|null, error}
SEND = "copilot_delegate.send"              # written before every session.send: {kind, request_id}
FOLLOWUP = "copilot_delegate.followup"      # {reason[, skipped]}: before the follow-up is sent, or why it was not
CONTROL = "copilot_delegate.control"        # {request_id (required), type, mode, at, dropped, accepted, continues,
#                                              message_id (an accepted immediate send)}
QUESTION = "copilot_delegate.question"      # {id, text, choices, allow_freeform, deadline, answer, answered_by}
APPROVAL = "copilot_delegate.approval"      # {id, tool_call_id, tool, target, ..., resolution}
ENGINE_ERROR = "copilot_delegate.engine_error"  # {reason: a failure_reason or null, message}
MODE = "copilot_delegate.mode"              # {on: create|resume, mode, success[, cleared, reported]}: as applied
WARNING = "copilot_delegate.warning"        # {message}: a summary warning from the engine
UNREADABLE = "copilot_delegate.unreadable"  # a line of events.jsonl that is not a JSON object (a torn write)

# Start-up gates the engine records as ENGINE_ERROR; each ends the run with that failure_reason.
GATE_REASONS = ("account_mismatch", "engine_mismatch", "sandbox_unsupported", "invalid_request")
# An unknown model is accepted by create_session and reported later this way (spike R7, G7).
MODEL_UNAVAILABLE = re.compile(r'Model "[^"]*" is not available')
DELTA_TYPES = frozenset({"assistant.message_delta", "assistant.reasoning_delta", "assistant.streaming_delta",
                         "assistant.tool_call_delta"})
TEXT_TAIL = 400
PROGRESS_INTERVAL = 1.0


def recorded(event_type):
    """Whether an event of this type goes into events.jsonl: deltas only reach progress.json."""
    return event_type not in DELTA_TYPES


def own_record(kind, data, now=None):
    t = time.time() if now is None else now
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"
    return {"type": kind, "timestamp": stamp, "data": data}


def read_events(path):
    """The events in `path` (events.jsonl), or in its `.xz` archive once compressed. A line that is not a JSON
    object becomes an UNREADABLE record."""
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        try:
            f = lzma.open(path + ".xz", "rt", encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return []
    events = []
    with f:
        for line in f:
            line = line.rstrip("\n")
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                obj = None
            events.append(obj if isinstance(obj, dict) else {"type": UNREADABLE, "data": line[:300]})
    return events


def tool_target(args):
    if not isinstance(args, dict):
        return None
    for key in ("command", "path", "url", "pattern", "prompt"):
        if args.get(key):
            return str(args[key])[:300]
    return None


# Equal to policy.PATCH_FILE (a test checks): the files an apply_patch call names.
PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.M)


def progress_target(args):
    """What `status` and `tail` show for a tool call: tool_target, plus the files of a patch and the paths of a
    search, which tool_target leaves out."""
    if isinstance(args, str):  # GPT's apply_patch: the raw patch text
        args = {"input": args}
    if not isinstance(args, dict):
        return None
    patch = args.get("input") or args.get("patch")
    files = [m.group(1) or m.group(2) for m in PATCH_FILE.finditer(patch)] if isinstance(patch, str) else []
    if files:
        return (files[0] + (f" (+{len(files) - 1} more)" if len(files) > 1 else ""))[:300]
    where = [p for k in ("path", "paths") for p in (args[k] if isinstance(args.get(k), list) else [args.get(k)])
             if isinstance(p, str) and p]
    if args.get("pattern") and where:
        return f"{args['pattern']} in {', '.join(where)}"[:300]
    return tool_target(args)


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0


def _merge(items, key, data, fields):
    """Insert or update the entry whose `key` equals data[key]; later records update earlier ones."""
    k = data.get(key)
    for item in items:
        if k is not None and item[key] == k:
            item.update({f: data[f] for f in fields if f in data})
            return item
    item = {f: data.get(f) for f in fields}
    items.append(item)
    return item


def premium(samples, sent, free):
    """(value, warning). `samples`: USAGE data in order. 0 when no session.send happened, or when `free` (the run
    provably made no model call) and nothing was measured; else the high-water mark minus the baseline, or None
    with a warning when the work was not measured."""
    if not sent:
        return 0, None
    base = next((s for s in samples if s.get("stage") == "baseline"), None)
    later = [s["value"] for s in samples if s.get("stage") != "baseline" and _number(s.get("value"))]
    if base is None or not _number(base.get("value")):
        value, why = None, "no baseline usage sample"
    elif not later:
        value, why = None, "no usage sample after the work started"
    else:
        # Rounded: the runtime's totals are floats (0.99 - 0.66 is not 0.33).
        return round(max(0, max(later + [base["value"]]) - base["value"]), 6), None
    if free:
        return 0, None
    return value, f"premium_requests unknown: {why}"


# assistant.usage fields summed over every model call, subagents included; input counts the cached part too
USAGE_KEYS = {"inputTokens": "input_tokens", "cacheReadTokens": "cached_tokens",
              "cacheWriteTokens": "cache_write_tokens", "outputTokens": "output_tokens"}


def _call(calls, loose, call_id, tool, target, denied):
    """One entry per tool call id, denied once any record of it is a denial; id-less records go to `loose`."""
    if not call_id:
        loose.append({"tool": tool, "target": target, "denied": denied})
        return
    c = calls.setdefault(call_id, {"tool": tool, "target": target, "denied": False})
    c["tool"], c["target"] = c["tool"] or tool, c["target"] or target
    c["denied"] = c["denied"] or denied


def _count_calls(calls, loose):
    """{allowed, denied}: each call once, by its final verdict. An id-less record is a call of its own only when no
    call with an id has its tool and target."""
    own = []
    for rec in loose:
        same = [c for c in calls.values() if (c["tool"], c["target"]) == (rec["tool"], rec["target"])]
        if not same:
            own.append(rec["denied"])
        elif rec["denied"] and not any(c["denied"] for c in same):
            same[0]["denied"] = True
    verdicts = [c["denied"] for c in calls.values()] + own
    return {"allowed": verdicts.count(False), "denied": verdicts.count(True)}


def _deny(denied, by_id, call_id, tool, target, reason, ours):
    """One `denied` entry per non-empty tool call id, whichever of decision and completion comes first; our
    decision's wording wins. Id-less entries are never merged."""
    entry = {"tool": tool, "target": target, "reason": reason}
    if not call_id:
        denied.append(entry)
    elif call_id not in by_id:
        by_id[call_id] = entry
        denied.append(entry)
    elif ours:
        by_id[call_id].update(entry)


def analyse_sdk(events, removed_tools=()):
    """Facts from an SDK-engine event stream. `removed_tools`: what the run's level removed, reported as
    `disabled_tools` when the runtime does not list them itself."""
    a = {"has_result": False, "aborted": False, "interrupted": False, "interrupt_ends": False, "messages": [],
         "answer": "", "models": [], "tool_calls": 0, "commands": [], "denied": [], "auto_decisions": [],
         "subagents": {}, "disabled_tools": None, "errors": [], "invalid_request": False, "gate_failure": None,
         "content_filtered": False, "premium_total": None, "followup": None, "followup_skipped": None,
         "questions": [], "control": [], "usage": dict.fromkeys(USAGE_KEYS.values(), 0), "calls": {},
         "turns": 0, "sent": False, "warnings": []}
    starts, denied_ids = {}, {}  # denied_ids: tool_call_id -> entry
    loose_calls = []
    queued, settled = {}, set()  # queued: request_id -> mode, owed a result; settled: ids sent or dropped
    steered, confirmed = {}, set()  # request_id -> message id of an immediate send; ids seen as user.message
    samples, interrupts = [], []
    last_msg = last_accepted = last_tool = -1
    usage_flags, ends, unreadable = [], [], 0  # ends: (index, aborted) for session.idle and abort
    # A message whose session.send failed (its control record says not accepted) was never delivered.
    refused = {(e.get("data") or {}).get("request_id") for e in events
               if e.get("type") == CONTROL and isinstance(e.get("data"), dict) and e["data"].get("accepted") is False}
    refused.discard(None)

    for i, e in enumerate(events):
        t, d, main = e.get("type"), e.get("data"), not e.get("agentId")
        if not isinstance(d, dict):
            d = {}
        if t == "user.message" and main:
            a["sent"] = True
            last_accepted = i
            confirmed.add(d.get("messageId"))
            # A steering message lands in the running turn: not a new turn and not an answer boundary.
            if d.get("delivery") != "steering":
                last_msg = i
                a["turns"] += 1
        elif t == SEND and d.get("request_id") in refused:
            pass
        elif t == SEND:
            a["sent"] = True
            last_accepted = i
            rid = d.get("request_id")
            if rid is None and d.get("kind") == "enqueue":
                # No id: the FIFO sends the oldest queued enqueue.
                rid = next((r for r, mode in queued.items() if mode == "enqueue"), None)
            if rid is not None:
                queued.pop(rid, None)
                settled.add(rid)
        elif t == FOLLOWUP and d.get("skipped"):
            a["followup_skipped"] = d["skipped"]
        elif t == FOLLOWUP:
            a["followup"], last_tool = d, i
        elif t == "assistant.message" and main:
            a["messages"].append((i, d.get("content") or ""))
            if d.get("model") and d["model"] not in a["models"]:
                a["models"].append(d["model"])
        elif t == "assistant.usage":
            for key, name in USAGE_KEYS.items():
                n = d.get(key)
                if isinstance(n, int) and not isinstance(n, bool):
                    a["usage"][name] += n
            if not main:
                continue
            if d.get("model") and d["model"] not in a["models"]:
                a["models"].append(d["model"])
            usage_flags.append((i, bool(d.get("contentFilterTriggered"))))
        elif t == "session.model_change" and main and d.get("previousModel") and (
                d["previousModel"] != d.get("newModel")):
            a["warnings"].append(f"the session model changed from {d.get('previousModel')} to {d.get('newModel')}"
                                 + (f" ({d['cause']})" if d.get("cause") else ""))
        elif t in ("session.start", "session.resume") and d.get("remoteSteerable") is True or (
                t == "session.remote_steerable_changed" and d.get("remoteSteerable") is True):
            a["warnings"].append("the session is steerable from outside (remoteSteerable: true)")
        elif t == "tool.execution_start":
            starts[d.get("toolCallId")] = d
            a["tool_calls"] += 1
            _call(a["calls"], loose_calls, d.get("toolCallId"), d.get("toolName"), tool_target(d.get("arguments")),
                  False)
            if main:
                last_tool = i
        elif t == "tool.execution_complete":
            if main:
                last_tool = i
            s = starts.pop(d.get("toolCallId"), {})
            name, target = s.get("toolName"), tool_target(s.get("arguments"))
            err = d.get("error") if isinstance(d.get("error"), dict) else {}
            if not d.get("success") and err.get("code") == "denied":
                _call(a["calls"], loose_calls, d.get("toolCallId"), name, target, True)
                _deny(a["denied"], denied_ids, d.get("toolCallId"), name, target, err.get("message"), False)
            if name == "bash":
                code = (d.get("shellExecution") or {}).get("exitCode")
                a["commands"].append({"command": target, "exit": code, "ran": bool(d.get("success"))})
        elif t == DECISION:
            _call(a["calls"], loose_calls, d.get("tool_call_id"), d.get("tool"), d.get("target"),
                  d.get("verdict") == "deny")
            entry = {k: d.get(k) for k in ("tool_call_id", "tool", "target", "stage", "list", "verdict", "reason",
                                           "judge")}
            # one entry per call: a later record of the same call is its final verdict, but a refusal is final
            same = [x for x in a["auto_decisions"] if entry["tool_call_id"] and x["tool_call_id"] ==
                    entry["tool_call_id"]]
            if not any(x["verdict"] == "deny" for x in same):
                for x in same:
                    a["auto_decisions"].remove(x)
                a["auto_decisions"].append(entry)
            if d.get("verdict") == "deny":
                _deny(a["denied"], denied_ids, d.get("tool_call_id"), d.get("tool"), d.get("target"), d.get("reason"),
                      True)
        elif t == "subagent.started":
            a["subagents"][d.get("toolCallId")] = {"agent_type": d.get("agentName"), "model": d.get("model"),
                                                   "source": d.get("modelSelectionSource"), "tool_calls": None}
        elif t in ("subagent.completed", "subagent.failed"):
            if d.get("toolCallId") in a["subagents"]:
                a["subagents"][d["toolCallId"]]["tool_calls"] = d.get("totalToolCalls")
            if t == "subagent.failed":
                a["warnings"].append(f"subagent {d.get('agentName')} failed: {str(d.get('error'))[:300]}")
        elif t == "session.info" and str(d.get("message", "")).startswith("Disabled tools:"):
            a["disabled_tools"] = [x.strip() for x in d["message"].split(":", 1)[1].split(",") if x.strip()]
        elif t in ("session.warning", WARNING):
            a["warnings"].append(str(d.get("message") or d)[:300])
        elif t == "session.error" and not main:
            a["warnings"].append(f"subagent error: {str(d.get('message') or d)[:300]}")
        elif t == "session.error":
            a["errors"].append(str(d.get("message") or d)[:300])
            if d.get("errorType") == "query" and MODEL_UNAVAILABLE.search(str(d.get("message") or "")):
                a["invalid_request"] = True
        elif t == ENGINE_ERROR:
            a["errors"].append(str(d.get("message") or d.get("reason"))[:300])
            if d.get("reason") in GATE_REASONS and a["gate_failure"] is None:
                a["gate_failure"] = d["reason"]
        elif t == "session.idle" and main:
            ends.append((i, bool(d.get("aborted"))))
        elif t == "abort" and main:
            ends.append((i, True))
        elif t == USAGE:
            samples.append(d)
        elif t == CONTROL and d.get("request_id") is not None and d["request_id"] not in refused:
            rid = d["request_id"]
            if rid in settled and not d.get("dropped") and any(c.get("request_id") == rid for c in a["control"]):
                continue  # a replayed acceptance of a sent or dropped request: a retry, not news
            _merge(a["control"], "request_id", d, ("request_id", "type", "mode", "at", "dropped"))
            if d.get("type") == "interrupt" and d.get("accepted", True):
                interrupts.append((i, bool(d.get("continues"))))
            # An accepted message is owed a result until it is sent (a later SEND) or dropped.
            if d.get("dropped"):
                queued.pop(rid, None)
                steered.pop(rid, None)
                settled.add(rid)
            elif d.get("mode") == "immediate" and d.get("message_id"):
                steered[rid] = d["message_id"]  # owed until its user.message (V5)
            elif d.get("type") == "send" and d.get("accepted", True) and rid not in settled:
                queued[rid] = d.get("mode")  # a record written after its SEND is listed but owes nothing
        elif t == QUESTION:
            _merge(a["questions"], "id", d, ("id", "text", "choices", "answer", "answered_by"))
        elif t == UNREADABLE:
            unreadable += 1

    for s in starts.values():
        if s.get("toolName") == "bash":
            a["commands"].append({"command": tool_target(s.get("arguments")), "exit": None, "ran": None})
    owed = queued or set(steered.values()) - confirmed
    a["has_result"] = not owed and last_accepted >= 0 and any(i > last_accepted and not ab for i, ab in ends)
    # The aborted turn's idle can arrive after the interrupt's continuation message: the last end decides.
    after = [ab for i, ab in ends if i > last_msg]
    a["aborted"] = bool(after) and after[-1]
    a["interrupted"] = bool(interrupts)
    a["interrupt_ends"] = bool(interrupts) and not interrupts[-1][1] and interrupts[-1][0] > last_msg
    # The final answer's own model call decides (phase 4b): a flagged intermediate call the model recovered from
    # does not fail the turn.
    final = [flag for i, flag in usage_flags if i > last_msg]
    a["content_filtered"] = bool(final) and final[-1]
    boundary = max(last_tool, last_msg)
    answer = [c for i, c in a["messages"] if i > boundary and c.strip()]
    a["answer"] = "\n\n".join(answer)
    a["final_message"] = answer[-1] if answer else ""  # what --schema checks: the turn's last answer message
    a["messages"] = [c for _, c in a["messages"]]
    a["subagents"] = list(a["subagents"].values())
    a["calls"] = _count_calls(a["calls"], loose_calls)
    if a["disabled_tools"] is None:
        a["disabled_tools"] = list(removed_tools)
    # An unknown model fails before any model call (G7), so an unmeasured run cost nothing.
    free = a["invalid_request"] and not usage_flags
    a["premium_total"], why = premium(samples, a["sent"], free)
    if why:
        a["warnings"].append(why)
    if unreadable:
        a["warnings"].append(f"{unreadable} unreadable line(s) in the event stream")
    return a


def decide_state_sdk(a, files_changed, stopped=False, timed_out=False, lost=False, schema_error=None):
    """(state, failure_reason) for an SDK-engine run. `schema_error`: why the answer failed `--schema`, if it did."""
    if timed_out:
        return "timeout", "timeout"
    if stopped:
        return "aborted", "aborted"
    if a["gate_failure"]:
        return "failed", a["gate_failure"]
    if a["invalid_request"]:
        return "failed", "invalid_request"
    if a["interrupt_ends"]:
        return "aborted", "interrupted"
    if lost and not a["has_result"]:
        return "failed", "supervisor_lost"
    if a["aborted"]:
        return "aborted", "aborted"
    if not a["has_result"] or a["errors"]:
        return "failed", "copilot_error"
    answer = a["answer"].strip()
    if a["content_filtered"] or answer.startswith(CONTENT_FILTER):
        return "failed", "content_filtered"
    # Before no_answer: with --schema a blank answer is a mismatch too (the follow-up check passes no schema_error).
    if schema_error:
        return "failed", "schema_mismatch"
    if not answer and not files_changed:
        return "failed", "no_answer"
    return "done", None


# --- tail ----------------------------------------------------------------------------------------------------------

def _short(text, n=200):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def tail(events, since=0):
    """The `tail` digest: `{next, events: [{n, at, kind, text}]}` for the events numbered `since` and later (n is
    the event's position in events.jsonl). Events with nothing to show are skipped."""
    starts, out = {}, []
    for n, e in enumerate(events):
        t, d, agent = e.get("type"), e.get("data"), e.get("agentId")
        if not isinstance(d, dict):
            d = {}
        who = "subagent " if agent else ""
        kind = text = None
        if t == "user.message" and not agent:
            kind, text = "user", _short(d.get("content", ""))
        elif t == "assistant.message" and str(d.get("content") or "").strip():
            kind, text = ("message" if not agent else "subagent_message"), _short(d["content"])
        elif t == "tool.execution_start":
            starts[d.get("toolCallId")] = d
            target = progress_target(d.get("arguments"))
            kind, text = "tool", who + f"{d.get('toolName')}" + (f" {_short(target)}" if target else "")
        elif t == "tool.execution_complete":
            s = starts.pop(d.get("toolCallId"), {})
            err = d.get("error") if isinstance(d.get("error"), dict) else {}
            status = "ok" if d.get("success") else ("denied" if err.get("code") == "denied" else "failed")
            kind, text = "tool_done", who + f"{s.get('toolName')} {status}"
        elif t in ("subagent.started", "subagent.completed", "subagent.failed"):
            kind, text = "subagent", f"{d.get('agentName')} {t.split('.')[1]}" + (
                f": {_short(d['error'])}" if t == "subagent.failed" and d.get("error") else "")
        elif t == "session.error":
            kind, text = "error", who + _short(d.get("message", ""))
        elif t == "session.warning":
            kind, text = "warning", _short(d.get("message", ""))
        elif t == "session.idle":
            kind, text = "idle", who + ("aborted" if d.get("aborted") else "idle")
        elif t == "abort":
            kind, text = "abort", who + str(d.get("reason"))
        elif t == DECISION:
            kind, text = "decision", " ".join(str(d.get(k)) for k in ("stage", "verdict", "tool")) + (
                f" {_short(d['target'])}" if d.get("target") else "")
        elif t == QUESTION:
            kind, text = "question", (f"answered by {d['answered_by']}" if d.get("answered_by")
                                      else _short(d.get("text", "")))
        elif t == APPROVAL:
            parts = (d.get("id"), d.get("resolution") or "pending", d.get("tool"))
            kind, text = "approval", " ".join(str(x) for x in parts if x is not None)
        elif t == CONTROL:
            parts = (d.get("request_id"), "dropped") if d.get("dropped") else (d.get("type"), d.get("request_id"))
            kind, text = "control", " ".join(str(x) for x in parts if x is not None)
        elif t == FOLLOWUP:
            kind, text = "followup", str(d.get("reason")) + (f" (skipped: {d['skipped']})" if d.get("skipped") else "")
        elif t == ENGINE_ERROR:
            kind, text = "error", _short(d.get("message") or d.get("reason") or "")
        if kind and n >= since:
            out.append({"n": n, "at": e.get("timestamp"), "kind": kind, "text": text})
    # A torn last line may still be being written: the next call reads it again.
    end = len(events) - (1 if events and events[-1].get("type") == UNREADABLE else 0)
    return {"next": max(since, end), "events": out}


# --- progress.json -------------------------------------------------------------------------------------------------

class Progress:
    """Live state for `status`, fed every event including deltas. `queued` is set by the supervisor (it owns the
    FIFO); the waiting state itself is published through waiting.json, not here."""

    def __init__(self, now=None):
        self.state, self.turn, self.tool_calls, self.text_tail, self.queued = "starting", 0, 0, "", 0
        self.running = {}  # main-agent tools in flight: toolCallId -> {name, target, since}
        self.question, self.approvals = None, {}
        self.updated = time.time() if now is None else now
        self.written = None

    def update(self, e, now=None):
        self.updated = time.time() if now is None else now
        t, d, main = e.get("type"), e.get("data"), not e.get("agentId")
        if not isinstance(d, dict):
            d = {}
        if t == "user.message" and main:
            self.state = "active"
            if d.get("delivery") != "steering":
                self.turn += 1
                self.text_tail = ""
        elif t in ("assistant.turn_start", "assistant.message") and main:
            self.state = "active"  # after a late idle of an aborted turn
        if t == "tool.execution_start":
            self.tool_calls += 1
            if main:
                self.state = "active"
                self.running[d.get("toolCallId")] = {"name": d.get("toolName"),
                                                     "target": progress_target(d.get("arguments")),
                                                     "since": e.get("timestamp")}
        elif t == "tool.execution_complete" and main:
            self.running.pop(d.get("toolCallId"), None)
        elif t == "assistant.message_delta" and main:
            self.text_tail = (self.text_tail + str(d.get("deltaContent") or ""))[-TEXT_TAIL:]
        elif t == "assistant.message" and main and str(d.get("content") or "").strip():
            self.text_tail = str(d["content"])[-TEXT_TAIL:]
        elif t == "session.idle" and main:
            self.running.clear()
            self.state = "idle"
        elif t == QUESTION:
            pending = not d.get("answered_by")
            self.question = {k: d.get(k) for k in ("id", "text", "choices")} if pending else None
        elif t == APPROVAL:
            if d.get("resolution"):
                self.approvals.pop(d.get("id"), None)
            else:
                self.approvals[d.get("id")] = {k: d.get(k) for k in ("id", "tool", "target")}

    def phase(self):
        if self.approvals:
            return "waiting_approval"
        if self.question:
            return "waiting_input"
        if self.state != "active":
            return self.state
        return "tool" if self.running else "model"

    def snapshot(self):
        current = list(self.running.values())[-1] if self.running else None
        return {"phase": self.phase(), "turn": self.turn, "current_tool": current, "tool_calls": self.tool_calls,
                "text_tail": self.text_tail, "queued": self.queued, "question": self.question,
                "approvals": list(self.approvals.values()), "updated": round(self.updated, 3)}


def write_progress(path, progress, now=None, force=False):
    """Write progress.json atomically, at most once per PROGRESS_INTERVAL unless `force`. True if written."""
    now = time.time() if now is None else now
    if not force and progress.written is not None and now - progress.written < PROGRESS_INTERVAL:
        return False
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".progress-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(progress.snapshot(), f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    progress.written = now
    return True

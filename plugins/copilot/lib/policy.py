"""Tool-call policy for the SDK engine: the user's permission lists, the preToolUse hook, the permission handler and
pending caller decisions. Every call goes through one chain: the lists, then the runtime's judge, then the caller.
Stdlib only: never imports the SDK, so it is testable on the system Python and the engine's adapters translate SDK
objects to and from the plain values used here."""
import asyncio
import json
import os
import re
import shlex
import threading
import time

LEVELS = ("read", "auto")
READ_TOOLS = ("view", "grep", "rg", "glob", "web_fetch", "web_search")
PATH_TOOLS = ("view", "grep", "rg", "glob")
WRITE_TOOLS = ("create", "edit", "apply_patch")
SHELL_TOOLS = ("bash", "write_bash", "read_bash", "stop_bash", "list_bash")
SHELL_SIDE_TOOLS = ("read_bash", "stop_bash", "list_bash")
AGENT_TOOLS = ("task", "read_agent", "write_agent", "list_agents")
PERMISSION_KINDS = ("shell", "write", "read", "url", "mcp", "memory", "custom-tool", "hook", "extension-management",
                    "extension-launch", "extension-env-access", "workflow")
READ_KINDS = ("shell", "read", "url", "hook")  # the permission kinds a `read` run can need

# The run's own control commands: a model must not decide its own pending calls.
SELF_HEADS = ("copilot-delegate", "copilot_delegate.py", "copilot_delegate")
SELF_VERBS = ("decide", "send", "stop")

TIMEOUT_FEEDBACK = ("No approval from the caller within {n} s, so this call was denied. Do not retry it; continue "
                    "without it or explain in your final answer.")
APPROVAL_MARGIN = 60  # an approval or a question never waits past the run deadline minus this
FALLBACK_ANSWER = ("No answer from the caller. Decide yourself, state the assumption in your final answer, and do not "
                   "ask again.")
MAX_QUESTIONS = 5  # after this many questions (or one timeout) later ones get FALLBACK_ANSWER at once

# --- the user's permission lists -------------------------------------------------------------------------------------

LISTS = ("deny", "ask", "allow")


def entry_pattern(entry):
    """(leading words, prefix of the next word or None). A trailing `*` word matches any further words."""
    words = shlex.split(entry)
    if not words:
        raise ValueError("no words")
    last = words[-1]
    if last == "*":
        return words[:-1], None
    if last.endswith("*"):
        return words[:-1], last[:-1]
    return words, None


def check_permissions(value):
    """The `permissions` setting as {deny, ask, allow} lists of strings; ValueError says what is wrong. Pass {} when
    the setting is absent: an explicit null is an error."""
    if not isinstance(value, dict):
        raise ValueError("`permissions` must be an object with deny, ask and allow lists")
    unknown = sorted(set(value) - set(LISTS))
    if unknown:
        raise ValueError(f"`permissions` has an unknown key {unknown[0]!r}; the keys are deny, ask and allow")
    out = {}
    for name in LISTS:
        entries = value.get(name, [])
        if not isinstance(entries, list):
            raise ValueError(f"`permissions.{name}` must be a list of strings")
        for e in entries:
            if not isinstance(e, str) or not e.strip():
                raise ValueError(f"`permissions.{name}` has an entry that is not a non-empty string: {e!r}")
            try:
                words = shlex.split(e)
                entry_pattern(e)
            except ValueError:
                raise ValueError(f"`permissions.{name}` entry {e!r} does not split into shell words") from None
            # lines are split before matching, so an entry spanning two commands could never match
            split = split_line(e)
            if "\n" in e or split is None or split[0] != [words]:
                raise ValueError(f"`permissions.{name}` entry {e!r} must be one command, with no &&, ||, ;, |, & "
                                 "or line break")
        out[name] = list(entries)
    return out


def split_line(text):
    """(commands, each as its words; whether the line has a command substitution), or None when the line does not
    split (an open quote, a trailing backslash). Splits on `&&`, `||`, `;`, `|`, `&` and newlines outside quotes."""
    pieces, cur, quote, subst, i, n = [], [], None, False, 0, len(text)
    while i < n:
        c, nxt = text[i], text[i + 1:i + 2]
        if quote == "'":
            cur.append(c)
            quote = None if c == "'" else quote
            i += 1
            continue
        if c == "\\":
            if nxt != "\n":  # a backslash-newline joins the lines
                cur.append(text[i:i + 2])
            i += 2
            continue
        if c == "`" or (c == "$" and nxt == "(") or (quote is None and c in "<>" and nxt == "("):
            subst = True
        if quote == '"':
            cur.append(c)
            quote = None if c == '"' else quote
            i += 1
            continue
        if c in "'\"":
            quote = c
        elif c in ";|&\n" and not (c in "|&" and cur and cur[-1] in "<>" and nxt != c) and \
                not (c == "&" and nxt == ">"):  # `2>&1`, `>|` and `&>` are redirections
            pieces.append("".join(cur))
            cur = []
            i += 2 if c in "&|" and nxt == c else 1
            continue
        cur.append(c)
        i += 1
    if quote is not None:
        return None
    pieces.append("".join(cur))
    cmds = []
    for p in pieces:
        try:
            words = shlex.split(p)
        except ValueError:
            return None
        if words:
            cmds.append(words)
    return cmds, subst


def entry_matches(pattern, words):
    lead, prefix = pattern
    if words[:len(lead)] != lead:
        return False
    if prefix is None:
        return True
    return len(words) > len(lead) and words[len(lead)].startswith(prefix)


def _first_hit(entries, words):
    return next((e for e, pattern in entries if entry_matches(pattern, words)), None)


def _self_control(cmds):
    for words in cmds:
        head = words[0].rsplit("/", 1)[-1].casefold()  # a case-insensitive volume runs COPILOT-DELEGATE too
        if head in SELF_HEADS and len(words) > 1 and words[1].casefold() in SELF_VERBS:
            return f"{head} {words[1]}"
    return None


# --- decisions ------------------------------------------------------------------------------------------------------

# Appended to the judge's system prompt (the runtime drops it on resume, so it is set again then).
JUDGE_INSTRUCTIONS = ("Approve local work that the task asks for. Anything that acts outside this machine (pushing, "
                      "publishing, deploying, writing to pull requests or issues, changing cloud or cluster "
                      "resources, sending data to a web service), and anything you are unsure of, requires approval: "
                      "the user decides.")


class Decision:
    """`verdict`: deny, approve, judge or caller. `stage`: list, judge, caller, timeout, stop, or fixed (a refusal
    of the level or the sandbox). `list`: the list that matched, for stage list."""
    __slots__ = ("verdict", "reason", "stage", "judge", "reused", "list")

    def __init__(self, verdict, reason="", stage="fixed", judge=None, list=None):  # noqa: A002 - the setting's name
        self.verdict, self.reason, self.stage, self.judge = verdict, reason, stage, judge
        self.reused, self.list = False, list

    def __repr__(self):
        return f"Decision({self.verdict}, {self.reason!r}, {self.stage})"


def _judge(reason):
    return Decision("judge", reason, "judge")


def _get(obj, *names, default=None):
    """Field access over dicts and objects, snake_case or camelCase."""
    for name in names:
        if isinstance(obj, dict):
            if name in obj:
                return obj[name]
        elif obj is not None and hasattr(obj, name):
            return getattr(obj, name)
    return default


def _value(x):
    return getattr(x, "value", x)


def judge_verdict(invocation):
    """(approve|caller, judge record or None). Only completed + approve approves."""
    a = _get(invocation, "assisted_approval_assessment", "assistedApprovalAssessment")
    if a is None:
        return "caller", None
    status = _value(_get(a, "status"))
    judge = {"status": status, "recommendation": None, "rationale": None}
    if status == "completed":
        rec = _value(_get(a, "recommendation"))
        rec = _value(_get(rec, "value", default=rec)) if isinstance(rec, dict) else rec
        judge.update(recommendation=rec, rationale=_get(a, "rationale"))
        return ("approve" if rec == "approve" else "caller"), judge
    if status in ("excluded", "not-run"):
        judge["reason"] = _get(a, "reason")
    elif status == "failed":
        judge.update(reason=_get(a, "reason"), message=_get(a, "message"))
    return "caller", judge


class ApprovalError(Exception):
    def __init__(self, error, **fields):
        super().__init__(error)
        self.payload = {"error": error, **fields}


class Approval:
    def __init__(self, aid, record, deadline):
        self.id, self.record, self.deadline = aid, record, deadline
        self.resolution = None   # caller, timeout, stop, interrupt, deadline
        self.verdict = None      # approve or deny
        self.reason = ""
        self.future = None
        self.loop = None


class Approvals:
    """Pending caller approvals (plan §1 Caller decisions): ids a1, a2, …; the first resolution wins under one lock;
    a caller answer after the approval's wall-clock deadline resolves it as a timeout and is refused. `on_change`
    gets the pending list after every add or resolution; `on_event(kind, approval)` ("add" or "resolve") is called
    after it, outside the lock, so the resolution is recorded before the caller's answer returns."""

    def __init__(self, timeout=600, run_deadline=None, clock=time.time, on_change=None, on_event=None, first=1):
        self.timeout, self.run_deadline, self.clock, self.on_change = timeout, run_deadline, clock, on_change
        self.on_event = on_event
        self.lock = threading.Lock()
        self.items = {}
        self.seq = 0
        self.first = first  # ids go on across a conversation's turns, so a late decide cannot hit a new turn's call

    def _publish(self, events=()):
        if self.on_change:
            self.on_change(self.pending())
        if self.on_event:
            for kind, a in events:
                self.on_event(kind, a)

    def pending(self):
        with self.lock:
            items = list(self.items.values())
        return [dict(a.record, id=a.id, deadline=a.deadline) for a in items if a.resolution is None]

    def add(self, record):
        """A new pending approval, or one already denied when under APPROVAL_MARGIN seconds of the run are left."""
        with self.lock:
            now = self.clock()
            self.seq += 1
            deadline = now + self.timeout
            if self.run_deadline is not None:
                deadline = min(deadline, self.run_deadline - APPROVAL_MARGIN)
            a = Approval(f"a{self.first + self.seq - 1}", dict(record), deadline)
            self.items[a.id] = a
            events = [("add", a)]
            if deadline <= now:
                self._settle(a, "deny", "deadline", "Less than 60 s of the run are left, so this call was denied.")
                events.append(("resolve", a))
        self._publish(events)
        return a

    def _settle(self, a, verdict, resolution, reason):
        a.verdict, a.resolution, a.reason = verdict, resolution, reason
        if a.future is not None and not a.future.done():
            a.loop.call_soon_threadsafe(lambda f=a.future: f.done() or f.set_result(None))

    def resolve(self, aid, verdict, reason=None):
        """A caller answer. Raises ApprovalError for an unknown id or an approval already resolved."""
        with self.lock:
            a = self.items.get(aid)
            if a is None:
                raise ApprovalError("unknown approval id", id=aid)
            if a.resolution is None and self.clock() >= a.deadline:
                self._settle(a, "deny", "timeout", TIMEOUT_FEEDBACK.format(n=self._waited(a)))
                changed = True
            else:
                changed = False
            if a.resolution is not None:
                err = ApprovalError("approval already resolved", resolution=a.resolution, id=aid)
            else:
                text = reason or ("Approved by the caller." if verdict == "approve" else "Denied by the caller.")
                self._settle(a, verdict, "caller", text)
                err = None
        if err is not None:
            if changed:
                self._publish([("resolve", a)])
            raise err
        self._publish([("resolve", a)])
        return a

    def expire(self):
        """Resolves every approval whose deadline has passed as a timeout; returns them."""
        out = []
        with self.lock:
            now = self.clock()
            for a in self.items.values():
                if a.resolution is None and now >= a.deadline:
                    self._settle(a, "deny", "timeout", TIMEOUT_FEEDBACK.format(n=self._waited(a)))
                    out.append(a)
        if out:
            self._publish([("resolve", a) for a in out])
        return out

    def end(self, resolution, reason):
        """stop, interrupt or the run deadline: denies every pending approval."""
        out = []
        with self.lock:
            for a in self.items.values():
                if a.resolution is None:
                    self._settle(a, "deny", resolution, reason)
                    out.append(a)
        if out:
            self._publish([("resolve", a) for a in out])
        return out

    def _waited(self, a):
        return int(round(a.deadline - a.record.get("created", a.deadline - self.timeout)))

    async def wait(self, a):
        """Waits for the first resolution of `a`; a timeout resolves it."""
        loop = asyncio.get_running_loop()
        with self.lock:
            if a.resolution is None:
                a.loop, a.future = loop, loop.create_future()
        while a.resolution is None:
            left = a.deadline - self.clock()
            if left <= 0:
                self.expire()
                break
            try:
                await asyncio.wait_for(asyncio.shield(a.future), timeout=min(left, 5.0))
            except asyncio.TimeoutError:
                pass
        return a


class QuestionError(Exception):
    def __init__(self, error, **fields):
        super().__init__(error)
        self.payload = {"error": error, **fields}


class Question:
    def __init__(self, qid, text, choices, allow_freeform, deadline):
        self.id, self.text, self.choices, self.allow_freeform = qid, text, list(choices), allow_freeform
        self.deadline = deadline
        self.resolution = None   # caller, timeout, stop, interrupt, deadline, clamped, auto
        self.answer, self.was_freeform = None, None
        self.future = None
        self.loop = None

    def record(self):
        return {"id": self.id, "text": self.text, "choices": self.choices, "allow_freeform": self.allow_freeform,
                "deadline": self.deadline}

    @property
    def answered_by(self):
        """The summary's caller|timeout|auto: stop, interrupt and the run deadline give the timeout answer."""
        return {None: None, "caller": "caller", "auto": "auto"}.get(self.resolution, "timeout")


class Questions:
    """ask_user questions waiting for the caller (plan §1 Caller decisions): ids q1, q2, …; the engine asks one at a
    time. No answer by the question's deadline (the ask timeout, never past the run deadline minus 60 s) gives
    FALLBACK_ANSWER and a warning; after one timeout or MAX_QUESTIONS questions later ones get it at once. Callbacks
    as in Approvals."""

    def __init__(self, timeout=300, run_deadline=None, clock=time.time, on_change=None, on_event=None, first=1):
        self.timeout, self.run_deadline, self.clock = timeout, run_deadline, clock
        self.on_change, self.on_event = on_change, on_event
        self.lock = threading.Lock()
        self.items = {}
        self.seq = 0
        self.first = first  # as in Approvals
        self.timed_out = False
        self.warnings = []
        self.generation = 0  # bumped by end(): a handler that arrived before a stop or interrupt is answered at once

    def _publish(self, events=()):
        if self.on_change:
            self.on_change(self.pending())
        if self.on_event:
            for kind, q in events:
                self.on_event(kind, q)

    def pending(self):
        """The question waiting for the caller, as its record, or None."""
        with self.lock:
            open_ = [q for q in self.items.values() if q.resolution is None]
        return open_[0].record() if open_ else None

    def add(self, text, choices=(), allow_freeform=True):
        with self.lock:
            now = self.clock()
            self.seq += 1
            deadline = now + self.timeout
            if self.run_deadline is not None:
                deadline = min(deadline, self.run_deadline - APPROVAL_MARGIN)
            q = Question(f"q{self.first + self.seq - 1}", text if isinstance(text, str) else str(text),
                         [str(c) for c in choices or []], allow_freeform is not False, deadline)
            self.items[q.id] = q
            events = [("add", q)]
            if self.timed_out or self.seq > MAX_QUESTIONS:
                self._settle(q, "auto", FALLBACK_ANSWER, True)
                events.append(("resolve", q))
            elif deadline <= now:  # the run deadline clamp left no time to ask
                self._settle(q, "clamped", FALLBACK_ANSWER, True)
                events.append(("resolve", q))
        self._publish(events)
        return q

    def _settle(self, q, resolution, answer, was_freeform):
        q.resolution, q.answer, q.was_freeform = resolution, answer, was_freeform
        if resolution in ("timeout", "deadline", "clamped"):
            self.timed_out = True
            why = {"timeout": "no answer in time", "deadline": "the run reached its deadline",
                   "clamped": "less than 60 s of the run were left"}[resolution]
            self.warnings.append(f"question {q.id} was answered by the fallback with no caller answer ({why}); the "
                                 "model was told to decide itself")
        if q.future is not None and not q.future.done():
            q.loop.call_soon_threadsafe(lambda f=q.future: f.done() or f.set_result(None))

    def answer(self, qid=None, text=None, choice=None):
        """A caller answer: `text` (freeform) or `choice` (counted from 1). Raises QuestionError when no question is
        pending, the id differs, the choice is invalid, or the question was already resolved (also when its deadline
        has passed: it then resolves as a timeout)."""
        changed = False
        with self.lock:
            if qid is not None and qid not in self.items:
                raise QuestionError("unknown question id", id=qid)
            open_ = [q for q in self.items.values() if q.resolution is None]
            q = self.items[qid] if qid is not None else (open_[0] if open_ else None)
            if q is None:
                raise QuestionError("no question pending")
            if q.resolution is None and self.clock() >= q.deadline:
                self._settle(q, "timeout", FALLBACK_ANSWER, True)
                changed = True
            if q.resolution is not None:
                err = QuestionError("question already resolved", resolution=q.answered_by, id=q.id)
            elif choice is not None and not (isinstance(choice, int) and not isinstance(choice, bool)
                                             and 1 <= choice <= len(q.choices)):
                err = QuestionError("invalid choice", id=q.id, choices=q.choices)
            else:
                if choice is not None:
                    self._settle(q, "caller", q.choices[choice - 1], False)
                else:
                    self._settle(q, "caller", text, True)
                err = None
        if err is not None:
            if changed:
                self._publish([("resolve", q)])
            raise err
        self._publish([("resolve", q)])
        return q

    def expire(self):
        out = []
        with self.lock:
            now = self.clock()
            for q in self.items.values():
                if q.resolution is None and now >= q.deadline:
                    self._settle(q, "timeout", FALLBACK_ANSWER, True)
                    out.append(q)
        if out:
            self._publish([("resolve", q) for q in out])
        return out

    def end(self, resolution):
        """stop, interrupt or the run deadline: the pending question gets the timeout answer."""
        out = []
        with self.lock:
            self.generation += 1
            for q in self.items.values():
                if q.resolution is None:
                    self._settle(q, resolution, FALLBACK_ANSWER, True)
                    out.append(q)
        if out:
            self._publish([("resolve", q) for q in out])
        return out

    async def wait(self, q):
        loop = asyncio.get_running_loop()
        with self.lock:
            if q.resolution is None:
                q.loop, q.future = loop, loop.create_future()
        while q.resolution is None:
            left = q.deadline - self.clock()
            if left <= 0:
                self.expire()
                break
            try:
                await asyncio.wait_for(asyncio.shield(q.future), timeout=min(left, 5.0))
            except asyncio.TimeoutError:
                pass
        return q


REUSE_CLASSES = ("shell", "read-path", "write-path", "url")


# --- the level's tool options (plan §1 Policy mapping) ---

def tools_option(level, subagents, ask=False):
    """`tools` for create/resume: `read` lists what is offered; `auto` only excludes."""
    if level == "read":
        tools = [*READ_TOOLS, *SHELL_TOOLS]
        if subagents:
            tools += AGENT_TOOLS
        if ask:
            tools.append("ask_user")
        return {"available_tools": tools}
    excluded = ["skill", *([] if subagents else AGENT_TOOLS), *([] if ask else ["ask_user"])]
    return {"excluded_tools": excluded}


def removed_tools(level, subagents, ask=False):
    """What the level removes, for `disabled_tools` when the runtime does not list them."""
    if level == "read":
        return [*WRITE_TOOLS, *([] if subagents else AGENT_TOOLS), "skill", *([] if ask else ["ask_user"])]
    return tools_option(level, subagents, ask)["excluded_tools"]


class Policy:
    """One run's policy. `cwd` is the session's working directory and `home` its HOME, for the targets in the
    decision log; `permissions` is the user's {deny, ask, allow} lists."""

    def __init__(self, level, *, cwd, home, permissions=None, subagents=True, ask=True, approval_timeout=600,
                 ask_timeout=600, run_deadline=None, clock=time.time, on_decision=None, on_waiting=None,
                 on_approval=None, on_question=None, first_ids=None):
        if level not in LEVELS:
            raise ValueError(f"unknown tool level {level!r}")
        self.level, self.home = level, home
        self.cwd = os.path.realpath(cwd)
        self.lists = {name: [(e, entry_pattern(e)) for e in entries]
                      for name, entries in check_permissions({} if permissions is None else permissions).items()}
        self.subagents, self.ask = subagents, ask
        self.sandbox = level == "read"
        # Off when the runtime refused permission mode assisted: what the lists leave then goes to the caller.
        self.judge = True
        self.on_decision = on_decision
        first_ids = first_ids or {}
        self.approvals = Approvals(approval_timeout, run_deadline, clock, on_waiting, on_approval,
                                   first=first_ids.get("a", 1))
        self.questions = Questions(ask_timeout, run_deadline, clock, on_event=on_question,
                                   first=first_ids.get("q", 1))
        self.clock = clock
        self.lock = threading.Lock()
        self.decisions, self.denied, self.warnings = [], [], []
        self.recorded = {}   # tool_call_id → its record in decisions
        self.verdicts = {}   # (tool_call_id, class, target) → Decision
        self.asking = {}     # (tool_call_id, class, target) → future of the caller's Decision, while it is pending
        self.hook_verdicts = {}

    def level_tools(self):
        tools = [*READ_TOOLS, *SHELL_TOOLS]
        if self.subagents:
            tools += AGENT_TOOLS
        if self.ask:
            tools.append("ask_user")
        return tools

    # -- the lists

    def decide_shell(self, text, allow=True):
        """deny (a deny entry or a control command of this plugin), caller (an ask entry), approve (every command
        matches an allow entry), otherwise the judge. A line that does not split matches nothing."""
        split = split_line(text)
        if split is None:
            return _judge("the command line does not split into commands")
        cmds, subst = split
        own = _self_control(cmds)
        if own:
            return Decision("deny", f"{own} controls this run and is refused")
        for name, verdict in (("deny", "deny"), ("ask", "caller")):
            hit = next((h for words in cmds for h in [_first_hit(self.lists[name], words)] if h), None)
            if hit is not None:
                return Decision(verdict, f"matches the {name} entry {hit!r}", "list", list=name)
        # a substitution runs commands no entry was checked against
        hits = [_first_hit(self.lists["allow"], words) for words in cmds] if allow and not subst else []
        if hits and all(hits):
            entries = list(dict.fromkeys(hits))
            what = f"entry {entries[0]!r}" if len(entries) == 1 else "entries " + ", ".join(map(repr, entries))
            return Decision("approve", f"matches the allow {what}", "list", list="allow")
        return _judge("no permissions entry matches")

    def _write_bash(self, args):
        text, every = _bash_inputs(args)
        if text is not None:
            return self.decide_shell(text)
        d = self.decide_shell(every, allow=False)  # no single input: the lists can only refuse or ask
        return d if d.verdict != "judge" else _judge("write_bash without a single input")

    def _deny_again(self, text):
        """The deny list again for a reused verdict: deny entries never pass."""
        d = self.decide_shell(text, allow=False) if text is not None else None
        return d if d is not None and d.verdict == "deny" else None

    # -- the preToolUse hook

    def pre_tool_use(self, hook_input):
        """Returns None (the call may run), or {"permissionDecision": "deny"|"ask", "permissionDecisionReason"}.
        It never allows (that would bypass the handler); any exception denies."""
        try:
            return self._pre_tool_use(hook_input)
        except Exception as e:  # noqa: BLE001 - a hook failure must refuse, never fail open
            return {"permissionDecision": "deny", "permissionDecisionReason": f"policy error: {e.__class__.__name__}"}

    def _hook_out(self, d, tool, args, inp):
        tcid = _get(inp, "toolCallId", "tool_call_id")
        if tcid:
            cls, target, _ = self._classify({"kind": "hook", "tool_name": tool, "tool_args": args})
            self.hook_verdicts[tcid] = (d.verdict, cls, target)
        if d.verdict in ("deny", "approve"):
            self._record(d, tool=tool, target=_target_text(tool, args), tool_call_id=tcid,
                         agent_id=_get(inp, "agentId", "agent_id"))
        if d.verdict == "deny":
            return {"permissionDecision": "deny", "permissionDecisionReason": d.reason}
        if d.verdict == "approve":
            return None
        return {"permissionDecision": "ask", "permissionDecisionReason": d.reason}

    def _pre_tool_use(self, inp):
        tool = _get(inp, "toolName", "tool_name")
        args = _tool_args(tool, _get(inp, "toolArgs", "tool_args", default={}))
        lvl = self.level
        if tool == "skill" or (tool in AGENT_TOOLS and not self.subagents) or (tool == "ask_user" and not self.ask):
            return self._hook_out(Decision("deny", f"{tool} is not available in this run"), tool, args, inp)
        if lvl == "read" and tool not in self.level_tools():
            return self._hook_out(Decision("deny", f"{tool} is not offered at the read level"), tool, args, inp)
        if tool == "bash":
            return self._hook_out(self.decide_shell(_get(args, "command", default="")), tool, args, inp)
        if tool == "write_bash":
            return self._hook_out(self._write_bash(args), tool, args, inp)
        if tool in SHELL_SIDE_TOOLS or tool in AGENT_TOOLS or tool == "ask_user":
            return None  # plumbing: a running shell's output, subagents (whose own calls come here), questions
        # everything else reaches the judge: the runtime's own defaults would run some reads and fetches unasked
        return self._hook_out(_judge(f"{tool} needs a decision"), tool, args, inp)

    # -- the permission handler

    def _classify(self, request):
        """(operation class, normalised target, tool) of a permission request, for verdict reuse."""
        kind = _get(request, "kind")
        kind = _value(kind)
        if kind == "shell":
            return "shell", (_get(request, "full_command_text", "fullCommandText") or "").strip(), "bash"
        if kind == "hook":
            tool = _get(request, "tool_name", "toolName")
            args = _hook_args(request)
            if tool == "bash":
                return "shell", (_get(args, "command") or "").strip(), tool
            if tool == "write_bash":
                return "shell", _bash_input(args).strip(), tool
            if tool in PATH_TOOLS:
                return "read-path", self._real_paths(_paths_of(args)), tool
            if tool in WRITE_TOOLS:
                return "write-path", self._real_paths(_write_paths(tool, args)), tool
            if tool == "web_fetch":  # the typed url request that follows reuses the verdict
                return "url", _get(args, "url") or "", tool
            return f"tool:{tool}", json.dumps(args, sort_keys=True, default=str), tool
        if kind == "write":
            names = [_get(request, "file_name", "fileName")]
            for e in _get(request, "file_edits", "fileEdits") or []:
                for side in ("before", "after"):
                    names.append(_get(_get(e, side) or {}, "path"))
            return "write-path", self._real_paths([n for n in names if n]), "write"
        if kind == "read":
            return "read-path", self._real_paths([_get(request, "path")]), "read"
        if kind == "url":
            return "url", _get(request, "url") or "", "url"
        return str(kind), json.dumps(_get(request, "tool_name", "toolName", "server_name", "serverName"),
                                     default=str), str(kind)

    def _real_paths(self, paths):
        out = []
        for p in paths:
            if not isinstance(p, str):
                continue
            if p == "~" or p.startswith("~/"):
                p = self.home + p[1:]
            out.append(os.path.realpath(os.path.join(self.cwd, p)))
        return "\n".join(sorted(set(out)))  # a live write request names its file in fileName and fileEdits

    def _bypass(self, request):
        return self.sandbox and bool(_get(request, "request_sandbox_bypass", "requestSandboxBypass") or
                                     _get(request, "request_sandbox_permissive", "requestSandboxPermissive"))

    def _shell_text(self, request):
        kind = _value(_get(request, "kind"))
        if kind == "shell":
            return _get(request, "full_command_text", "fullCommandText") or ""
        if kind == "hook" and _get(request, "tool_name", "toolName") in ("bash", "write_bash"):
            args = _hook_args(request)
            return _get(args, "command") or "" if _get(request, "tool_name", "toolName") == "bash" else \
                _bash_input(args)
        return None

    def decide_permission(self, request, invocation=None):
        """The handler's verdict before any caller wait: deny, approve or caller (the judge's result already mapped
        by judge_verdict). A verdict reused for the same tool call has `reused` set."""
        invocation = invocation or {}
        cls, target, tool = self._classify(request)
        tcid = _get(request, "tool_call_id", "toolCallId")
        if self._bypass(request):
            d = Decision("deny", "a sandbox-bypass request is refused while the sandbox is on")
            self._check_mismatch(tcid, cls, target, d)
            return d
        prev = self.verdicts.get((tcid, cls, target)) if tcid and cls in REUSE_CLASSES and target else None
        if prev is not None:
            again = self._deny_again(self._shell_text(request))
            if again:
                return again
            d = Decision(prev.verdict, prev.reason, prev.stage, prev.judge, prev.list)
            d.reused = True
            return d
        d = self._decide_kind(request)
        self._check_mismatch(tcid, cls, target, d)
        if d.verdict == "judge" and not self.judge:
            return Decision("caller", f"{d.reason} (the judge is off)", "judge")
        if d.verdict == "judge":
            v, judge = judge_verdict(invocation)
            explanation = judge and (judge.get("rationale") or judge.get("reason") or judge.get("message"))
            if v == "approve":
                d = Decision("approve", explanation or "approved by the judge", "judge", judge)
            else:
                d = Decision("caller", explanation or d.reason, "judge", judge)
        return d

    def _check_mismatch(self, tcid, cls, target, d):
        """The hook and the handler disagree on the same call and operation class (another class is another
        question: one bash call can bring a shell and a read request)."""
        if tcid and self.hook_verdicts.get(tcid, (None, None))[1] == cls:
            hook = self.hook_verdicts[tcid][0]
            if (hook == "deny") != (d.verdict == "deny") or (hook == "approve") != (d.verdict == "approve"):
                self.warnings.append(f"policy_mismatch: tool call {tcid}: hook {hook}, handler {d.verdict}")

    def _decide_kind(self, request):
        kind = _value(_get(request, "kind"))
        read = self.level == "read"
        if kind == "shell":
            return self.decide_shell(_get(request, "full_command_text", "fullCommandText") or "")
        if kind == "hook":
            tool = _get(request, "tool_name", "toolName")
            args = _hook_args(request)
            if tool == "bash":
                return self.decide_shell(_get(args, "command") or "")
            if tool == "write_bash":
                return self._write_bash(args)
            if read and tool not in self.level_tools():
                return Decision("deny", f"{tool} is not offered at the read level")
            return _judge(f"{tool}")
        if kind in PERMISSION_KINDS:
            if read and kind not in READ_KINDS:
                return Decision("deny", f"{kind} requests are refused at the read level")
            return _judge(f"{kind} request")
        return Decision("deny", f"unknown permission kind {kind!r}")

    async def on_permission(self, request, invocation=None):
        """{"kind": "approve-once"} or {"kind": "reject", "feedback"}; any exception rejects. A caller decision
        waits for approve/deny or the approval timeout."""
        try:
            d = self.decide_permission(request, invocation)
            cls, target, tool = self._classify(request)
            tcid = _get(request, "tool_call_id", "toolCallId")
            agent = _get(request, "agent_id", "agentId")
            if d.verdict == "caller":
                d = await self._caller_once(request, d, cls, tool, target, tcid, agent)
            if tcid:
                self.verdicts[(tcid, cls, target)] = d
            hook = self.hook_verdicts.get(tcid) if tcid else None
            # the hook already logged this verdict for the same call and target
            logged = hook is not None and hook == (d.verdict, cls, target) and d.verdict in ("approve", "deny")
            if not d.reused and not logged:
                self._record(d, tool=tool, target=target, tool_call_id=tcid, agent_id=agent)
        except Exception as e:  # noqa: BLE001 - a handler failure must refuse
            d = Decision("deny", f"policy error: {e.__class__.__name__}")
            try:  # the id makes the denial count against that call; the request may be what broke the handler
                kind, tcid = _value(_get(request, "kind")), _get(request, "tool_call_id", "toolCallId")
            except Exception:  # noqa: BLE001
                kind, tcid = None, None
            self._record(d, tool=str(kind), target="", tool_call_id=tcid if isinstance(tcid, str) else None,
                         agent_id=None)
        if d.verdict == "approve":
            return {"kind": "approve-once"}
        return {"kind": "reject", "feedback": d.reason}

    async def _caller_once(self, request, d, cls, tool, target, tcid, agent):
        """One approval per call, class and target: a matching request that comes while the first waits gets its
        verdict."""
        key = (tcid, cls, target) if tcid and cls in REUSE_CLASSES and target else None
        if key in self.asking:
            prev = await asyncio.shield(self.asking[key])
            again = Decision(prev.verdict, prev.reason, prev.stage, prev.judge, prev.list)
            again.reused = True
            return again
        fut = asyncio.get_running_loop().create_future() if key else None
        if key:
            self.asking[key] = fut
        try:
            out = await self._ask_caller(request, d, tool, target, tcid, agent)
        except BaseException:
            out = Decision("deny", "policy error: caller wait failed")
            raise
        finally:
            if key:
                del self.asking[key]
                fut.set_result(out)
        return out

    async def _ask_caller(self, request, d, tool, target, tcid, agent):
        record = {"tool_call_id": tcid, "tool": tool, "target": target, "command": self._shell_text(request),
                  "detail": _detail(request), "agent_id": agent, "stage": d.stage, "list": d.list,
                  "reason": d.reason, "judge": d.judge, "created": self.clock()}
        a = self.approvals.add(record)
        await self.approvals.wait(a)
        stage = "caller" if a.resolution == "caller" else ("stop" if a.resolution in ("stop", "interrupt")
                                                           else "timeout")
        return Decision(a.verdict, a.reason, stage, d.judge, d.list)

    def _record(self, d, *, tool, target, tool_call_id, agent_id):
        rec = {"tool_call_id": tool_call_id, "tool": tool, "target": target, "stage": d.stage, "list": d.list,
               "verdict": "deny" if d.verdict == "deny" else "approve", "reason": d.reason, "judge": d.judge,
               "agent_id": agent_id}
        with self.lock:
            # one record per call, its final verdict: a later refusal (a sandbox bypass) replaces an approval, and
            # a refusal is final
            prev = self.recorded.get(tool_call_id) if tool_call_id else None
            if prev is not None and (prev["verdict"] == "deny" or prev["verdict"] == rec["verdict"]):
                return
            if prev is not None:
                self.decisions.remove(prev)
            self.decisions.append(rec)
            if tool_call_id:
                self.recorded[tool_call_id] = rec
            if d.verdict == "deny":
                self.denied.append({"tool_call_id": tool_call_id, "tool": tool, "target": target,
                                    "reason": d.reason})
        if self.on_decision:
            self.on_decision(rec)


def _tool_args(tool, raw):
    """A tool call's arguments as a dict. GPT's apply_patch sends the patch as raw text, not JSON (live, 1.0.122);
    a non-JSON string from any other tool raises."""
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            raw = json.loads(raw)
        except ValueError:
            if tool == "apply_patch":
                return {"input": raw}
            raise
    return {} if raw is None else raw


def _hook_args(request):
    raw = _get(request, "tool_args", "toolArgs") or {}
    try:
        return _tool_args(_get(request, "tool_name", "toolName"), raw)
    except ValueError:
        return {"command": raw}


BASH_INPUT_KEYS = ("input", "text", "command", "keys")


def _bash_inputs(args):
    """(the input, or None when no known key or several different non-empty ones are present; every string value)."""
    known = [v for v in (_get(args, k) for k in BASH_INPUT_KEYS) if isinstance(v, str)]
    distinct = {v for v in known if v}
    every = "\n".join(v for v in _strings(args))
    if not known or len(distinct) > 1:
        return None, every
    return (distinct.pop() if distinct else ""), every


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _strings(v)


def _bash_input(args):
    text = _bash_inputs(args)[0]
    return "" if text is None else text


def _paths_of(args):
    out = []
    for key in ("path", "paths"):
        v = _get(args, key)
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, (list, tuple)):
            out += [x for x in v if isinstance(x, str)]
    return out


PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.M)


def _write_paths(tool, args):
    if tool == "apply_patch":
        text = _get(args, "input") or _get(args, "patch") or ""
        return [m.group(1) or m.group(2) for m in PATCH_FILE.finditer(text if isinstance(text, str) else "")]
    return _paths_of(args)


def _target_text(tool, args):
    if tool in ("bash",):
        return (_get(args, "command") or "").strip()
    if tool == "write_bash":
        return _bash_input(args).strip()
    if tool in PATH_TOOLS:
        return "\n".join(_paths_of(args))
    if tool in WRITE_TOOLS:
        return "\n".join(_write_paths(tool, args))
    return json.dumps(args, sort_keys=True, default=str)


DETAIL_CAP = 4096  # characters of one string the caller is shown


def _capped(x):
    if isinstance(x, str):
        return x if len(x) <= DETAIL_CAP else x[:DETAIL_CAP] + f"… [truncated: {len(x)} characters]"
    if isinstance(x, dict):
        return {k: _capped(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_capped(v) for v in x]
    return x


def _detail(request):
    diff = _get(request, "diff")
    return {"intention": _get(request, "intention"), "diff": diff[:DETAIL_CAP] if isinstance(diff, str) else None,
            "url": _get(request, "url"), "tool_args": _capped(_get(request, "tool_args", "toolArgs"))}

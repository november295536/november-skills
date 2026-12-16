"""Fake Copilot runtime for the offline suite: a JSON-RPC server on stdio with Content-Length framing, started through
lib/runtime_shim.py exactly like the pinned runtime (the tests point COPILOT_DELEGATE_RUNTIME at a launcher that
calls main() with a scenario file). It records how it was started (argv, the environment it was exec'd with, cwd,
pid, session) and every request to scenario["record"], and answers from the scenario:

  version, protocol         what `connect` and `status.get` report (status_version / status_protocol override the
                            latter); defaults are the pins
  auth                      the `auth.getStatus` result (wire names), or "error" for a JSON-RPC error
  models                    the `models.list` models (wire names)
  hang                      a method that is never answered
  exit_on                   a method on which the runtime exits at once (a crash)
  stderr                    text written to stderr at start (lands in the shim's stderr.log)
  host_support              the `sandbox.getHostSupport` result (default: the macOS 1.0.122 answer), or "error"
  create_error              session.create fails with this JSON-RPC error message
  mode_result               session.create's permissionModeResult (default: the requested mode, success)
  resume_error              session.resume fails with this JSON-RPC error message (also, as with the real runtime,
                            when the conversation has no saved events.jsonl)
  restored_mode             the permission mode a resumed history restores (default manual)
  resume_history            session events emitted on resume before the resume event (a runtime that replays)
  clear_result, set_mode_result, get_mode
                            the answers of session.permissions.clearResumeEscalation / setMode / getMode (default:
                            success; setMode applies the requested mode; getMode reports the current one)
  configure_result          session.permissions.configure's answer ({"success": true}), or "error"
  judge                     the assistedApprovalAssessment of tool calls that give none of their own
  turns                     one turn per session.send, in order (the last repeats); `turn` is the single default
  usage                     successive `session.usage.getMetrics` totals (the last repeats; default [0, 1]; an
                            "error" entry fails that call), or "error" for every call
  turn                      what session.send does, step by step (default: one answer):
      {"event": {"type", "data", ...}}  a session event for the session (id, timestamp, parentId added); the event
                                        as sent is recorded as {"sent_event": ...}
      {"child": PID_FILE}               start a process in a new session that ignores SIGTERM and inherits the
                                        runtime's environment; it writes its pid to PID_FILE and sleeps
      {"daemon": PID_FILE}              a process reparented at once (its launcher exits), in a new session, with
                                        the runtime's environment: found only by the run marker
      {"orphan": PID_FILE}              a process reparented at once in the runtime's process group, without the run
                                        marker in its environment: found only by the group
      {"message": TEXT}                 an assistant.message from the main agent
      {"tool": {"name", "args", "id", "auto": bool, "effect": PATH, "typed": {...} or [{...}, ...],
                "assessment": {...}, "assessment_on": "hook"|"typed"|"both", "agent": ID}}
                                        a tool call: the preToolUse hook, then (unless the hook denied, or "auto",
                                        a call the runtime approves itself) permission requests, each needing
                                        approval: kind "hook" when the hook said ask, then the typed request(s)
                                        ("typed": their fields, default a shell request for bash; a list raises
                                        several for one call, all with its toolCallId); `assessment` is sent as the
                                        requests' assistedApprovalAssessment (on both kinds unless assessment_on);
                                        approved, it runs (`effect`: a file it creates); `agent`: the requests
                                        come as a subagent's (agentId on permission.requested)
      {"ask": {"question", "choices", "allowFreeform"}}
                                        an ask_user call: the hook, then a userInput.request; its answer (or
                                        error) is recorded and replaces "{answer}" in later messages
      {"parallel": [{"tool": ...} | {"ask": ...}, ...]}
                                        the items at once, in that arrival order: each tool's hook, then every
                                        first permission request and question raised before any is answered; each
                                        item goes on as its answers come, in whatever order
      {"wait": SECONDS}                 keep serving requests (an abort ends the turn aborted)
      {"until": PATH}                   the same until PATH exists (a test's gate; at most 60 s)
      {"append": {"path", "text"}}      append text to a file (a run changing the repository's git config)
    (a relative `effect` or `append` path is taken from the session's working directory: an isolated run's clone)
      {"run_file": NAME}                create NAME beside COPILOT_HOME (an unnamed run's run dir: stop-requested)
      {"exit": CODE}                    the runtime crashes
      {"no_idle": true}                 the turn never ends
    and the turn then emits session.idle. Every hook and permission answer is recorded as {"answer": ...}.
  abort                     "ignored": session.abort is answered but the turn goes on; "error": it fails
  steer_after_idle          seconds: an immediate message still pending when the turn's steps are done is not
                            steered into it but runs as a turn of its own after its idle, this much later (a
                            message landing at turn end); without it, it is steered in before the idle

Like the pinned runtime (phase 8, V5), a message sent while a turn runs is answered at once: an immediate one is
steered into the turn at its next step (a user.message with delivery "steering"), any other runs as its own turn
afterwards (delivery "queued"); one sent while idle starts a turn (delivery "idle"). Each user.message carries the
messageId session.send returned. An abort drops the steering messages still pending.

Like the pinned runtime, the session's state directory COPILOT_HOME/session-state/<id>/ appears on create, and its
events.jsonl (here one {"prompt"} line per message) on the first send."""

import json
import os
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "sitecustomize"))
import netguard  # noqa: E402

sys.path.pop(0)
netguard.install()

DEFAULT_AUTH = {"isAuthenticated": True, "authType": "user", "host": "https://github.com", "login": "someone"}


def exec_environment():
    """The environment this process was exec'd with (macOS: KERN_PROCARGS2), before a framework Python's own start-up
    added anything to os.environ."""
    if sys.platform != "darwin":
        return dict(os.environ)
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, os.getpid())  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
        raise OSError(ctypes.get_errno(), "sysctl KERN_PROCARGS2")
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        raise OSError(ctypes.get_errno(), "sysctl KERN_PROCARGS2")
    raw = buf.raw[:size.value]
    argc = int.from_bytes(raw[:4], sys.byteorder)
    parts = raw[4:].split(b"\0")
    i = 1  # after the executable path and its padding come argv, then the environment, then an empty string
    while i < len(parts) and parts[i] == b"":
        i += 1
    i += argc
    env = {}
    while i < len(parts) and parts[i]:
        name, _, value = parts[i].decode().partition("=")
        env[name] = value
        i += 1
    return env


HOST_SUPPORT = {"supported": True, "capabilities": [{"name": n, "supported": True} for n in (
    "network", "network_filtering", "denied_paths", "shell", "filesystem_enumeration")]}
DEFAULT_TURN = [{"message": "the answer"}]


def stamp():
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


class Aborted(Exception):
    pass


class Fake:
    def __init__(self, scenario_path):
        with open(scenario_path) as f:
            self.sc = json.load(f)
        self.inp = os.fdopen(0, "rb", buffering=0, closefd=False)  # unbuffered, so select() sees what is pending
        self.out = sys.stdout.buffer
        self.session = None
        self.cwd = None
        self.usage_calls = 0
        self.next_id = 1
        self.last_event = None
        self.abort = False
        self.mode = None
        self.sends = 0
        self.sent = None  # (messageId, prompt, mode) of the last session.send
        self.steers = []  # immediate messages sent during a turn, not yet steered in
        self.queued = []  # other messages sent during a turn
        self.last_answer = ""

    def record(self, entry):
        with open(self.sc["record"], "a") as f:
            f.write(json.dumps(entry) + "\n")

    def read(self):
        length = None
        while True:
            line = self.inp.readline()
            if not line:
                return None
            line = line.strip()
            if not line:
                break
            name, _, value = line.decode().partition(":")
            if name.strip().lower() == "content-length":
                length = int(value.strip())
        body = b""
        while len(body) < length:
            chunk = self.inp.read(length - len(body))
            if not chunk:
                return None
            body += chunk
        return json.loads(body)

    def send(self, msg):
        body = json.dumps(msg).encode()
        self.out.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        self.out.flush()

    def answer(self, method, params):
        sc = self.sc
        version, protocol = sc.get("version", "1.0.122"), sc.get("protocol", 4)
        if method == "connect":
            return {"ok": True, "protocolVersion": protocol, "version": version}
        if method == "ping":
            return {"message": "pong", "timestamp": int(time.time() * 1000), "protocolVersion": protocol}
        if method == "status.get":
            return {"version": sc.get("status_version", version),
                    "protocolVersion": sc.get("status_protocol", protocol)}
        if method == "auth.getStatus":
            auth = sc.get("auth", DEFAULT_AUTH)
            if auth == "error":
                raise LookupError("auth status unavailable")
            return auth
        if method == "models.list":
            return {"models": sc.get("models", [])}
        if method == "runtime.shutdown":
            return {}
        if method == "sandbox.getHostSupport":
            answer = sc.get("host_support", HOST_SUPPORT)
            if answer == "error":
                raise LookupError("host support unavailable")
            return answer
        if method == "session.create":
            if sc.get("create_error"):
                raise LookupError(sc["create_error"])
            self.session, self.cwd = params.get("sessionId") or str(uuid.uuid4()), params.get("workingDirectory")
            os.makedirs(self.state_dir(self.session), exist_ok=True)
            mode = self.mode = (params.get("permissions") or {}).get("mode")
            self.event("session.start", {"sessionId": self.session, "version": 1, "producer": "copilot-agent",
                                         "copilotVersion": version, "startTime": stamp(),
                                         "selectedModel": params.get("model"), "remoteSteerable": False})
            return {"sessionId": self.session, "workspacePath": None, "capabilities": {},
                    "permissionModeResult": sc.get("mode_result", {"success": True, "mode": mode})}
        if method == "session.resume":
            sid = params.get("sessionId")
            if sc.get("resume_error"):
                raise LookupError(sc["resume_error"])
            if not os.path.exists(os.path.join(self.state_dir(sid), "events.jsonl")):
                raise LookupError(f"Failed to load session events: Session not found: {sid}")
            self.session, self.cwd = sid, params.get("workingDirectory")
            self.mode = sc.get("restored_mode", "manual")
            for e in sc.get("resume_history", []):
                e = dict(e)
                self.event(e.pop("type"), e.pop("data", {}), **e)
            self.event("session.resume", {"resumeTime": stamp(), "eventCount": 1, "selectedModel": params.get("model"),
                                          "remoteSteerable": False})
            return {"sessionId": sid, "workspacePath": None, "capabilities": {}}
        if method == "session.permissions.clearResumeEscalation":
            result = sc.get("clear_result", {"success": True})
            if result.get("success") and self.mode in ("allow-all", "assisted"):
                self.mode = "manual"
            return result
        if method == "session.permissions.setMode":
            result = sc.get("set_mode_result", {"success": True, "mode": params.get("mode")})
            self.mode = result["mode"]
            return result
        if method == "session.permissions.getMode":
            return sc.get("get_mode", {"mode": self.mode})
        if method == "session.permissions.configure":
            result = sc.get("configure_result", {"success": True})
            if result == "error":
                raise LookupError("configure failed")
            return result
        if method == "session.options.update":
            return {"success": True}
        if method == "session.usage.getMetrics":
            usage = sc.get("usage", [0, 1])
            if usage == "error":
                raise LookupError("metrics unavailable")
            value = usage[min(self.usage_calls, len(usage) - 1)]
            self.usage_calls += 1
            if value == "error":
                raise LookupError("metrics unavailable")
            return {"totalPremiumRequestCost": value, "totalUserRequests": 1, "totalApiDurationMs": 0,
                    "lastCallInputTokens": 0, "lastCallOutputTokens": 0, "modelMetrics": {},
                    "sessionStartTime": stamp(),
                    "codeChanges": {"linesAdded": 0, "linesRemoved": 0, "filesModifiedCount": 0, "filesModified": []}}
        if method == "session.send":
            self.sent = (str(uuid.uuid4()), params.get("prompt", ""), params.get("mode"))
            return {"messageId": self.sent[0]}
        if method == "session.abort":
            if sc.get("abort") == "error":
                raise LookupError("abort failed")
            self.abort = sc.get("abort") != "ignored"
            return {"success": True}
        if method == "session.detach":
            return {"success": True}
        if method == "session.permissions.handlePendingPermissionRequest":
            return {"success": True}
        raise NotImplementedError(method)

    @staticmethod
    def state_dir(sid):
        return os.path.join(os.environ["COPILOT_HOME"], "session-state", sid)

    # -- the session's side

    def event(self, type_, data, _record=False, **extra):
        e = {"type": type_, "data": data, "id": str(uuid.uuid4()), "timestamp": stamp(), "parentId": self.last_event,
             **extra}
        self.last_event = e["id"]
        if _record:
            self.record({"sent_event": e})
        self.send({"jsonrpc": "2.0", "method": "session.event", "params": {"sessionId": self.session, "event": e}})

    def request(self, method, params):
        """A request to the client; serves the client's own requests until its answer comes."""
        rid = self.next_id
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return self.serve_until(lambda m: m.get("id") == rid and "method" not in m)

    def raise_permission(self, request, assessment=None, agent=None):
        rid = str(uuid.uuid4())
        data = {"requestId": rid, "permissionRequest": request}
        if assessment is not None:
            data["assistedApprovalAssessment"] = assessment
        self.event("permission.requested", data, **({"agentId": agent} if agent else {}))
        return rid

    def permission_answered(self, rid, request, msg):
        result = msg["params"]["result"]
        self.record({"answer": {"permission": request, "result": result}})
        self.event("permission.completed", {"requestId": rid, "toolCallId": request.get("toolCallId"),
                                            "result": {"kind": "approved" if result.get("kind") == "approve-once"
                                                       else "denied-interactively-by-user"}})
        return result.get("kind") == "approve-once"

    def ask_permission(self, request, assessment=None, agent=None):
        rid = self.raise_permission(request, assessment, agent)
        msg = self.serve_until(lambda m: m.get("method") == "session.permissions.handlePendingPermissionRequest"
                               and (m.get("params") or {}).get("requestId") == rid, answer_match=True)
        return self.permission_answered(rid, request, msg)

    def tool_start(self, t):
        """The call's start and its hook: (toolCallId, [(request, assessment), ...] still to approve), or the
        requests None when the hook denied."""
        name, args, tcid = t["name"], t.get("args", {}), t.get("id") or str(uuid.uuid4())
        self.event("tool.execution_start", {"toolCallId": tcid, "toolName": name, "arguments": args})
        reply = self.request("hooks.invoke", {"sessionId": self.session, "hookType": "preToolUse",
                                              "input": {"sessionId": self.session,
                                                        "timestamp": int(time.time() * 1000), "cwd": self.cwd,
                                                        "toolCallId": tcid, "toolName": name, "toolArgs": args}})
        out = (reply.get("result") or {}).get("output")
        self.record({"answer": {"hook": tcid, "result": out}})
        decision = (out or {}).get("permissionDecision")
        if decision == "deny":
            return tcid, None
        on = t.get("assessment_on", "both")
        given = t.get("assessment", self.sc.get("judge"))
        hook_a = given if on in ("hook", "both") else None
        typed_a = given if on in ("typed", "both") else None
        steps = []
        if decision == "ask":
            steps.append(({"kind": "hook", "toolCallId": tcid, "toolName": name, "toolArgs": args,
                           "hookMessage": (out or {}).get("permissionDecisionReason")}, hook_a))
        if not t.get("auto"):
            typed = t.get("typed") or ({"kind": "shell", "fullCommandText": args.get("command", ""),
                                        "intention": "", "commands": [], "possiblePaths": [], "possibleUrls": [],
                                        "hasWriteFileRedirection": False, "canOfferSessionApproval": False}
                                       if name == "bash" else {"kind": "read", "path": args.get("path", ""),
                                                               "intention": ""})
            for one in typed if isinstance(typed, list) else [typed]:
                steps.append((dict(one, toolCallId=tcid), typed_a))
        return tcid, steps

    def tool_end(self, t, tcid, ok):
        if not ok:
            self.record({"outcome": {tcid: "denied"}})
            self.event("tool.execution_complete", {"toolCallId": tcid, "success": False,
                                                   "error": {"code": "denied", "message": "denied"}})
            return
        if t.get("effect"):
            with open(os.path.join(self.cwd or "", t["effect"]), "w") as f:
                f.write("ran\n")
        self.record({"outcome": {tcid: "ran"}})
        done = {"toolCallId": tcid, "success": True, "result": {"content": "ok"}}
        if t["name"] == "bash":
            done["shellExecution"] = {"exitCode": 0}
        self.event("tool.execution_complete", done)

    @staticmethod
    def reparented(pid_file, daemon):
        """Start a launcher that starts the process and exits; return once the process has written its pid."""
        sleeper = ("import os, sys, time; f = open(sys.argv[1] + '.tmp', 'w'); f.write(str(os.getpid())); f.close(); "
                   "os.replace(sys.argv[1] + '.tmp', sys.argv[1]); time.sleep(600)")
        env = dict(os.environ)
        if not daemon:
            env.pop("COPILOT_DELEGATE_RUN", None)
        launcher = ("import subprocess, sys; subprocess.Popen([sys.executable, '-I', '-c', sys.argv[1], sys.argv[2]], "
                    f"start_new_session={daemon}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                    "stderr=subprocess.DEVNULL)")
        subprocess.run([sys.executable, "-I", "-c", launcher, sleeper, pid_file], env=env, timeout=10)
        deadline = time.time() + 10
        while not os.path.exists(pid_file) and time.time() < deadline:
            time.sleep(0.05)

    def tool(self, t):
        tcid, steps = self.tool_start(t)
        ok = steps is not None
        for request, assessment in steps or []:
            ok = self.ask_permission(request, assessment, t.get("agent"))
            if not ok:
                break
        self.tool_end(t, tcid, ok)

    def ask_start(self, q):
        """An ask_user call: its start and hook, then the userInput.request; (toolCallId, request id)."""
        tcid = q.get("id") or str(uuid.uuid4())
        args = {k: q[k] for k in ("question", "choices") if k in q}
        self.event("tool.execution_start", {"toolCallId": tcid, "toolName": "ask_user", "arguments": args})
        self.request("hooks.invoke", {"sessionId": self.session, "hookType": "preToolUse",
                                      "input": {"sessionId": self.session, "timestamp": int(time.time() * 1000),
                                                "cwd": self.cwd, "toolCallId": tcid, "toolName": "ask_user",
                                                "toolArgs": args}})
        rid = self.next_id
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": rid, "method": "userInput.request",
                   "params": {"sessionId": self.session, "question": q.get("question", ""),
                              "choices": q.get("choices", []), "allowFreeform": q.get("allowFreeform", True),
                              "requestId": str(uuid.uuid4())}})
        return tcid, rid

    def ask_end(self, q, tcid, msg):
        if "error" in msg:
            self.record({"answer": {"user_input": q, "error": msg["error"]}})
            self.last_answer = "The user was unable to respond due to an error"
        else:
            self.record({"answer": {"user_input": q, "result": msg.get("result")}})
            self.last_answer = (msg.get("result") or {}).get("answer", "")
        self.event("tool.execution_complete", {"toolCallId": tcid, "success": True,
                                               "result": {"content": f"User responded: {self.last_answer}"}})

    def ask(self, q):
        tcid, rid = self.ask_start(q)
        self.ask_end(q, tcid, self.serve_until(lambda m: m.get("id") == rid and "method" not in m))

    def parallel(self, items):
        """Every item's first request raised before any is answered; each goes on as its answers come."""
        perms, asks, live = {}, {}, []  # perms: permission request id -> (item index); asks: rpc id -> index
        state = {}
        for i, item in enumerate(items):
            if "ask" in item:
                tcid, rid = self.ask_start(item["ask"])
                asks[rid] = i
                state[i] = {"tcid": tcid}
            else:
                tcid, steps = self.tool_start(item["tool"])
                state[i] = {"tcid": tcid, "steps": steps or []}
                if steps is None:
                    self.tool_end(item["tool"], tcid, False)
                    continue
            live.append(i)
        for i in list(live):
            if "tool" in items[i]:
                if not self.advance(items, state, perms, i, None):
                    live.remove(i)
        while live:
            msg = self.read()
            if msg is None:
                self.record({"eof": True})
                os._exit(0)
            params = msg.get("params") or {}
            if msg.get("method") == "session.permissions.handlePendingPermissionRequest" and \
                    params.get("requestId") in perms:
                self.handle(msg, turn=False)
                i, request = perms.pop(params["requestId"])
                ok = self.permission_answered(params["requestId"], request, msg)
                if not self.advance(items, state, perms, i, ok):
                    live.remove(i)
            elif "method" not in msg and msg.get("id") in asks:
                i = asks.pop(msg["id"])
                self.ask_end(items[i]["ask"], state[i]["tcid"], msg)
                live.remove(i)
            else:
                self.handle(msg, turn=False)

    def advance(self, items, state, perms, i, ok):
        """Raise the item's next request: False once the tool has ended."""
        t, st = items[i]["tool"], state[i]
        if ok is not False and st["steps"]:
            request, assessment = st["steps"].pop(0)
            perms[self.raise_permission(request, assessment, t.get("agent"))] = (i, request)
            return True
        self.tool_end(t, st["tcid"], ok is not False)
        return False

    def steer(self):
        """Steer the pending immediate messages into the running turn."""
        while self.steers:
            mid, prompt = self.steers.pop(0)
            self.event("pending_messages.modified", {})
            self.event("user.message", {"content": prompt, "source": "user", "delivery": "steering",
                                        "messageId": mid})

    def turn(self, prompt, mid, delivery="idle"):
        self.run_turn(prompt, mid, delivery)
        while self.steers or self.queued:
            if self.steers:
                if "steer_after_idle" in self.sc:
                    self.serve_until(lambda m: False, until=time.time() + self.sc["steer_after_idle"])
                mid, prompt = self.steers.pop(0)
                self.run_turn(prompt, mid, "idle")
            else:
                mid, prompt = self.queued.pop(0)
                self.run_turn(prompt, mid, "queued")

    def run_turn(self, prompt, mid, delivery):
        self.abort = False
        with open(os.path.join(self.state_dir(self.session), "events.jsonl"), "a") as f:
            f.write(json.dumps({"prompt": prompt}) + "\n")
        turns = self.sc.get("turns") or [self.sc.get("turn", DEFAULT_TURN)]
        steps = turns[min(self.sends, len(turns) - 1)]
        self.sends += 1
        self.event("user.message", {"content": prompt, "source": "user", "delivery": delivery, "messageId": mid})
        try:
            for step in steps:
                if self.abort:
                    raise Aborted
                self.steer()
                if "event" in step:
                    e = dict(step["event"])
                    self.event(e.pop("type"), e.pop("data", {}), _record=True, **e)
                elif "child" in step:
                    # The pid file appears (atomically) only once SIGTERM is ignored; the turn goes on after that.
                    code = ("import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            "f = open(sys.argv[1] + '.tmp', 'w'); f.write(str(os.getpid())); f.close(); "
                            "os.replace(sys.argv[1] + '.tmp', sys.argv[1]); time.sleep(600)")
                    subprocess.Popen([sys.executable, "-I", "-c", code, step["child"]], start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    deadline = time.time() + 10
                    while not os.path.exists(step["child"]) and time.time() < deadline:
                        time.sleep(0.05)
                elif "daemon" in step or "orphan" in step:
                    self.reparented(step.get("daemon") or step["orphan"], daemon="daemon" in step)
                elif "message" in step:
                    text = step["message"].replace("{answer}", self.last_answer)
                    self.event("assistant.message", {"messageId": str(uuid.uuid4()), "content": text,
                                                     "model": self.sc.get("answer_model", "m1")})
                    self.event("assistant.usage", {"model": self.sc.get("answer_model", "m1"), "inputTokens": 1500,
                                                   "cacheReadTokens": 1000, "outputTokens": 200})
                elif "tool" in step:
                    self.tool(step["tool"])
                elif "ask" in step:
                    self.ask(step["ask"])
                elif "parallel" in step:
                    self.parallel(step["parallel"])
                elif "append" in step:
                    with open(os.path.join(self.cwd or "", step["append"]["path"]), "a") as f:
                        f.write(step["append"]["text"])
                elif "run_file" in step:
                    open(os.path.join(os.path.dirname(os.environ["COPILOT_HOME"]), step["run_file"]), "w").close()
                elif "wait" in step:
                    end = time.time() + step["wait"]
                    self.serve_until(lambda m: False, until=end)
                elif "until" in step:
                    end = time.time() + 60
                    while not os.path.exists(step["until"]) and time.time() < end:
                        self.serve_until(lambda m: False, until=min(end, time.time() + 0.05))
                elif "exit" in step:
                    self.record({"exit": step["exit"]})
                    os._exit(step["exit"])
                elif step.get("no_idle"):
                    return
            if "steer_after_idle" not in self.sc:
                self.steer()
        except Aborted:
            self.steers.clear()
            self.event("abort", {"reason": "user initiated"})
            self.event("pending_messages.modified", {})
            self.event("session.idle", {"aborted": True}, ephemeral=True)
            return
        self.event("session.idle", {}, ephemeral=True)

    def serve_until(self, match, until=None, answer_match=False):
        """Serve the client's messages until one matches (returned) or the time `until` passes (None returned).
        EOF ends the runtime."""
        import select
        while True:
            if self.abort and until is not None:
                raise Aborted
            if until is not None:
                left = until - time.time()
                if left <= 0:
                    return None
                if not select.select([self.inp], [], [], min(left, 0.1))[0]:
                    continue
            msg = self.read()
            if msg is None:
                self.record({"eof": True})
                os._exit(0)
            if match(msg):
                if answer_match:
                    self.handle(msg, turn=False)
                return msg
            self.handle(msg, turn=False)

    def serve(self):
        self.record({"start": {"argv": sys.argv, "env": exec_environment(), "cwd": os.getcwd(), "pid": os.getpid(),
                               "ppid": os.getppid(), "sid": os.getsid(0), "pgid": os.getpgid(0)}})
        if self.sc.get("stderr"):
            sys.stderr.write(self.sc["stderr"])
            sys.stderr.flush()
        while True:
            msg = self.read()
            if msg is None:
                self.record({"eof": True})
                return
            self.handle(msg)

    def handle(self, msg, turn=True):
        method = msg.get("method")
        if method is None:
            return  # a late answer to a request of ours
        self.record({"method": method, "params": msg.get("params")})
        if method == self.sc.get("exit_on"):
            os._exit(3)
        if "id" not in msg or method == self.sc.get("hang"):
            return
        try:
            self.send({"jsonrpc": "2.0", "id": msg["id"], "result": self.answer(method, msg.get("params"))})
        except NotImplementedError:
            self.send({"jsonrpc": "2.0", "id": msg["id"],
                       "error": {"code": -32601, "message": f"Unhandled method {method}"}})
            return
        except LookupError as e:
            self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}})
            return
        if method == "session.send":
            mid, prompt, mode = self.sent
            if turn:
                self.turn(prompt, mid)
            elif mode == "immediate":
                self.steers.append((mid, prompt))
                self.event("pending_messages.modified", {})
            else:
                self.queued.append((mid, prompt))


def main(scenario_path):
    Fake(scenario_path).serve()

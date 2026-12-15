"""The SDK engine: the only module that imports the Copilot SDK. It runs in the engine venv's Python.

`<venv python> -I sdk_engine.py check|models` takes one JSON request on stdin and prints one JSON reply. `check`
starts the pinned runtime, passes the start-up gates (SDK, runtime and protocol versions against the pin, then the
account) and stops it; `models` also lists the models. A failed gate ends the call before any session exists.

`supervise(req, host)` runs one run's session (plan §3 Run lifecycle); the supervisor in copilot_delegate.py calls it
and writes the summary afterwards.

Request: {runtime, env, home, cwd, pid_file, stderr_log, expected: {host, login}, pin: {sdk, cli, protocol}, timeout}.
`timeout` bounds the whole call, stopping the runtime included.
Reply: {ok: true, status, auth[, models]} or {ok: false, failure_reason, error, stage}."""

import asyncio
import collections
import json
import os
import re
import signal
import sys
import threading
import time

sys.dont_write_bytecode = True  # nothing may be written under the plugin directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import copilot  # noqa: E402
from copilot import CopilotClient, RuntimeConnection  # noqa: E402

import control  # noqa: E402
import policy as policy_mod  # noqa: E402
import sandbox_config  # noqa: E402
import sdk_events  # noqa: E402

SHIM = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime_shim.py")
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_SDK_AUTH_TOKEN")
# What the SDK adds to the environment it is given (client.py, _start_cli_server) for this client's options.
SDK_ADDED = ("COPILOT_HOME", "COPILOT_RUNTIME_PROCESS_FILE_LOGGING")
# Of the timeout, the part kept for stopping the runtime (at most this much, at most a third).
STOP_RESERVE = 6
KILL_GRACE = 1
ENV_FILE = "runtime-env.json"


class GateFailed(Exception):
    def __init__(self, reason, message, auth=None):
        super().__init__(message)
        self.reason, self.auth = reason, auth


def check_env(env):
    """With `account` set no token variable may reach the runtime: each replaces Copilot's stored login."""
    final = set(env) | set(SDK_ADDED)
    leaked = [name for name in TOKEN_VARS if name in final]
    if leaked:
        raise GateFailed("account_mismatch", f"the runtime environment holds {', '.join(leaked)}; refusing to start "
                                             "the runtime (a token would replace the Copilot login)")


def make_client(req, env_file=None):
    runtime = req["runtime"]
    if not (os.path.isfile(runtime) and os.access(runtime, os.X_OK)):
        raise GateFailed("engine_mismatch", f"the pinned Copilot runtime {runtime} is missing or not executable; "
                                            "run copilot-delegate-setup --wait")
    env = dict(req["env"])
    if req.get("expected"):
        check_env(env)
    env_file = env_file or write_env_file(req, env)
    conn = RuntimeConnection.for_spawned_stdio(
        path=sys.executable, args=["-I", SHIM, req["pid_file"], req["stderr_log"], env_file, runtime], env=env,
        working_directory=req["cwd"], base_directory=req["home"])
    return CopilotClient(mode="coding-agent", runtime=conn, github={"use_logged_in_user": True},
                         observability={"telemetry": None})


def env_file_path(req):
    return os.path.join(os.path.dirname(req["pid_file"]), ENV_FILE)


def write_env_file(req, env):
    """The shim execs the runtime with exactly this environment: its own Python's start-up may add names (a
    framework Python's __CF_USER_TEXT_ENCODING, PEP 538's LC_CTYPE)."""
    path = env_file_path(req)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(env, f)
    return path


def same_host(a, b):
    return isinstance(a, str) and isinstance(b, str) and a.rstrip("/").lower() == b.rstrip("/").lower()


def check_account(auth, expected):
    """Copilot must be logged in; when the config sets an account, as that user."""
    got = {"is_authenticated": auth.is_authenticated, "auth_type": auth.auth_type, "host": auth.host,
           "login": auth.login}
    if auth.is_authenticated is not True:
        problem = "Copilot is not logged in"
    elif expected is None:
        return got
    elif auth.auth_type != "user":
        problem = f"Copilot authenticates as {auth.auth_type!r}, not as a user login"
    elif not auth.login:
        problem = "Copilot reports no login"
    elif not same_host(auth.host, expected["host"]) or auth.login.lower() != expected["login"].lower():
        problem = (f"Copilot is logged in as {auth.login} on {auth.host}, not as the expected account "
                   f"{expected['login']} on {expected['host']}")
    else:
        return got
    if expected is None:
        raise GateFailed("account_mismatch", f"{problem}; run `copilot login`", got)
    raise GateFailed("account_mismatch", f"{problem}; run `copilot login` as the expected account or change "
                                         "`account` in the copilot-delegate config", got)


def model_entry(m):
    """{id, name, multiplier, category}; a model without billing data is `unpriced`, never 0 (a real price)."""
    entry = {"id": m.id, "name": m.name}
    multiplier = m.billing.multiplier if m.billing is not None else None
    if multiplier is None:
        entry["unpriced"] = True
    else:
        entry["multiplier"] = multiplier
    category = m.model_picker_price_category
    entry["category"] = category.value if category is not None else None
    return entry


async def gates(client, req, stage, on_started=None):
    """`on_started`: called once the runtime has started, before the status and account gates."""
    pin = req["pin"]
    stage[0] = "start"
    try:
        await client.start()
    except Exception as e:
        if "protocol version mismatch" in str(e).lower():
            raise GateFailed("engine_mismatch", f"the runtime's protocol does not match the pin ({e})") from None
        raise
    if on_started is not None:
        on_started()
    stage[0] = "status"
    status = await client.get_status()
    if status.version != pin["cli"] or status.protocol_version != pin["protocol"]:
        raise GateFailed("engine_mismatch", f"the runtime reports version {status.version} protocol "
                                            f"{status.protocol_version}; the pin is {pin['cli']} protocol "
                                            f"{pin['protocol']}")
    stage[0] = "auth"
    try:
        auth = await client.get_auth_status()
    except Exception as e:
        raise GateFailed("account_mismatch", f"Copilot's login could not be checked ({e})") from None
    return {"version": status.version, "protocol": status.protocol_version}, check_account(auth, req["expected"])


def runtime_pid(req):
    try:
        with open(req["pid_file"]) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def kill_group(pid):
    """The runtime leads its own process group (the shim's setsid): stop whatever of it is left."""
    if not pid:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        deadline = time.time() + KILL_GRACE
        while time.time() < deadline:
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.05)


def left(deadline, keep=0.0):
    return max(deadline - time.monotonic() - keep, 0.05)


async def shutdown(client, req, deadline):
    """Within the call's deadline, keeping time for kill_group's two signals."""
    keep = 2 * KILL_GRACE
    try:
        await asyncio.wait_for(client.stop(), left(deadline, keep) / 2)
    except BaseException:
        try:
            await asyncio.wait_for(client.force_stop(), left(deadline, keep))
        except BaseException:
            pass
    kill_group(runtime_pid(req))


async def operate(command, req):
    deadline = time.monotonic() + req["timeout"]
    work_budget = req["timeout"] - min(STOP_RESERVE, req["timeout"] / 3)
    stage = ["init"]
    client = None
    try:
        if copilot.__version__ != req["pin"]["sdk"]:
            raise GateFailed("engine_mismatch", f"the engine's SDK is {copilot.__version__}; the pin is "
                                                f"{req['pin']['sdk']}")
        client = make_client(req)

        async def work():
            status, auth = await gates(client, req, stage)
            reply = {"ok": True, "status": status, "auth": auth}
            if req.get("host_support"):
                stage[0] = "sandbox"
                reply["host_support"] = (await client.rpc.sandbox.get_host_support()).to_dict()
            if command == "models":
                stage[0] = "models"
                reply["models"] = [model_entry(m) for m in await client.list_models()]
            return reply

        return await asyncio.wait_for(work(), work_budget)
    except GateFailed as e:
        return {"ok": False, "failure_reason": e.reason, "error": str(e), "stage": stage[0],
                **({"auth": e.auth} if e.auth else {})}
    except asyncio.TimeoutError:
        return {"ok": False, "failure_reason": "timeout", "stage": stage[0],
                "error": f"the Copilot runtime did not answer within {work_budget:g} s (at {stage[0]})"}
    except Exception as e:
        return {"ok": False, "failure_reason": "copilot_error", "stage": stage[0],
                "error": f"{type(e).__name__}: {e}"}
    finally:
        if client is not None:
            await shutdown(client, req, deadline)
        try:
            os.unlink(env_file_path(req))
        except OSError:
            pass


# --- runs (plan §3 Run lifecycle) -------------------------------------------------------------------------------

# Both levels: the judge (assisted) decides what the rules leave; `read` adds the sandbox.
MODE = "assisted"
GATE_TIMEOUT = 60
SAMPLE_TIMEOUT = control.scaled(10)
ABORT_TIMEOUT = control.scaled(5)
STOP_TIMEOUT = control.scaled(control.STOP_SECONDS)
# Our preToolUse answer is bounded whatever the policy does: the SDK turns a raising hook into "no decision".
HOOK_BOUND = 30
MONITOR_INTERVAL = 0.5
# Both wordings seen from 1.0.122: an effort the model lacks, and a model without effort levels.
UNSUPPORTED_EFFORT = re.compile(r"Reasoning effort \S+ is not supported|does not support reasoning effort", re.I)
# How long a stop, interrupt or timeout waits for the handlers it resolved to send their answers to the runtime.
DRAIN_TIMEOUT = control.scaled(2)
WAITING = "waiting.json"


def session_options(req, on_request, on_pre_tool_use, resume=False, on_user_input=None):
    """The options of create_session and resume_session (plan §3 `session_options`), from one function."""
    from copilot.rpc import SandboxConfig
    level = req["level"]
    permissions = {"on_request": on_request}
    if not resume:
        permissions["mode"] = MODE
    if req.get("sandbox"):
        permissions["sandbox"] = SandboxConfig.from_dict(req["sandbox"])
    inference = {}
    if req.get("effort"):
        inference["reasoning_effort"] = req["effort"]
    opts = {"model": req["model"], "working_directory": req["cwd"], "permissions": permissions,
            "hooks": {"handlers": {"on_pre_tool_use": on_pre_tool_use}, "enable_repository_hooks": False,
                      "enable_host_hooks": False},
            "tools": policy_mod.tools_option(level, req["subagents"], req.get("ask", False)),
            "filesystem": {"additional_directories": list(req["add_dirs"])},
            "git": {"coauthor_enabled": False}, "mcp": {"disabled_servers": list(req["disabled_servers"])},
            "skills": {"enabled": False}, "extensions": {"enabled": False}, "enable_config_discovery": False,
            "events": {"streaming": True}}
    if inference:
        opts["inference"] = inference
    if req.get("ask"):
        opts["interaction"] = {"on_user_input_request": on_user_input}
    return opts


def wire(obj):
    """An SDK object as its wire dict (camelCase), for the stdlib policy."""
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        try:
            return to_dict()
        except Exception:  # noqa: BLE001 - fall back to attribute access in the policy
            return obj
    return obj


# Set in a hook's worker thread; once set, that call was answered with deny and its late decision is not recorded.
HOOK_CALL = threading.local()


def make_hook(pol, bound=None):
    """The preToolUse adapter: the policy's answer, or deny when it raises or does not answer within `bound`; never
    raises (the SDK would turn that into "no decision"). The policy runs on a daemon thread, not the loop's executor,
    so an abandoned call holds neither asyncio.run's shutdown nor the process's exit."""
    async def on_pre_tool_use(hook_input, invocation=None):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        abandoned = threading.Event()

        def deliver(result, error):
            if not fut.done():
                if error is not None:
                    fut.set_exception(error)
                else:
                    fut.set_result(result)

        def work():
            HOOK_CALL.abandoned = abandoned
            try:
                result, error = pol.pre_tool_use(hook_input), None
            except BaseException as e:  # noqa: BLE001
                result, error = None, e
            try:
                loop.call_soon_threadsafe(deliver, result, error)
            except RuntimeError:  # the loop is closed: nobody waits any more
                pass

        try:
            # Inside the guard: the SDK would turn a raise here into "no decision".
            threading.Thread(target=work, daemon=True, name="pre-tool-use").start()
            return await asyncio.wait_for(fut, HOOK_BOUND if bound is None else bound)
        except BaseException as e:  # noqa: BLE001
            abandoned.set()
            if isinstance(e, asyncio.CancelledError) and not isinstance(e, asyncio.TimeoutError):
                raise
            return {"permissionDecision": "deny",
                    "permissionDecisionReason": f"policy error: {type(e).__name__}"}
    return on_pre_tool_use


def record_decision(rec):
    """The policy's on_decision: records unless it comes from a hook call that was already answered with deny."""
    def on_decision(record):
        ev = getattr(HOOK_CALL, "abandoned", None)
        if ev is not None and ev.is_set():
            return
        rec.own(sdk_events.DECISION, record)
    return on_decision


class Inflight:
    """Handlers that may wait for the caller: a stop, interrupt or timeout resolves them, then waits (bounded) for
    their answers to reach the runtime."""

    def __init__(self):
        self.count = 0
        self.idle = asyncio.Event()
        self.idle.set()

    def __enter__(self):
        self.count += 1
        self.idle.clear()

    def __exit__(self, *exc):
        self.count -= 1
        if not self.count:
            self.idle.set()

    async def drain(self, timeout=DRAIN_TIMEOUT):
        try:
            await asyncio.wait_for(self.idle.wait(), timeout)
        except asyncio.TimeoutError:
            pass


def make_handler(pol, inflight=None, agents=None):
    """The permission handler: the policy's verdict as an SDK decision, possibly after the caller's; any failure
    rejects. `agents` maps a request id to the subagent that raised it (the event's agentId, which the decoded
    request lacks)."""
    from copilot.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject
    inflight = inflight or Inflight()
    agents = {} if agents is None else agents

    async def on_request(request, invocation):
        with inflight:
            try:
                inv = {k: wire(v) for k, v in (invocation or {}).items()}
                req = wire(request)
                agent = agents.pop(inv.get("request_id"), None)
                if agent and isinstance(req, dict) and not req.get("agentId"):
                    req = dict(req, agentId=agent)
                out = await pol.on_permission(req, inv)
            except Exception as e:  # noqa: BLE001
                out = {"kind": "reject", "feedback": f"policy error: {type(e).__name__}"}
        if out.get("kind") == "approve-once":
            return PermissionDecisionApproveOnce()
        return PermissionDecisionReject(feedback=out.get("feedback") or "denied")
    return on_request


def make_user_input(pol, inflight=None):
    """The ask_user handler: one question at a time waits for `answer`, its timeout, or the run's end, which all
    give an answer; it never raises (the runtime would tell the model the user hit an error)."""
    lock = asyncio.Lock()
    inflight = inflight or Inflight()

    async def on_user_input_request(request, invocation=None):
        with inflight:
            generation = pol.questions.generation
            try:
                async with lock:
                    if pol.questions.generation != generation:  # a stop or interrupt came while it queued
                        return {"answer": policy_mod.FALLBACK_ANSWER, "wasFreeform": True}
                    q = pol.questions.add(request.get("question", ""), request.get("choices") or [],
                                          request.get("allowFreeform", True))
                    await pol.questions.wait(q)
                    return {"answer": q.answer, "wasFreeform": bool(q.was_freeform)}
            except Exception:  # noqa: BLE001
                return {"answer": policy_mod.FALLBACK_ANSWER, "wasFreeform": True}
    return on_user_input_request


def stamp_time(t):
    return None if t is None else control.stamp(t)


class Waiting:
    """Publishes the caller's pending decisions (plan §1 Caller decisions, R2-17, R7-12): waiting.json is rewritten
    atomically at every add and resolution, before a handler blocks and before a caller's answer gets its receipt;
    each is also one copilot_delegate.question / .approval record."""

    def __init__(self, run_dir, rec):
        self.path = os.path.join(run_dir, WAITING) if run_dir else None
        self.rec = rec
        self.pol = None
        self.lock = threading.Lock()

    def snapshot(self):
        question = self.pol.questions.pending() if self.pol else None
        approvals = self.pol.approvals.pending() if self.pol else []
        if question:
            question = dict(question, deadline=stamp_time(question["deadline"]))
        approvals = [{k: v for k, v in dict(a, deadline=stamp_time(a["deadline"])).items() if k != "created"}
                     for a in approvals]
        kinds = (["approval"] if approvals else []) + (["question"] if question else [])
        state = "waiting_approval" if approvals else "waiting_input" if question else "running"
        return {"state": state, "question": question, "approvals": approvals, "pending_kinds": kinds}

    def publish(self, *_):
        if not self.path:
            return
        with self.lock:
            control.write_atomic(self.path, dict(self.snapshot(), updated=control.stamp()))

    def on_approval(self, kind, a):
        data = {"id": a.id, "tool_call_id": a.record.get("tool_call_id"), "tool": a.record.get("tool"),
                "target": a.record.get("target")}
        if kind == "add":
            data.update({k: a.record.get(k) for k in ("command", "agent_id", "stage", "rule_reason", "judge")},
                        deadline=stamp_time(a.deadline))
        else:
            data.update(resolution=a.resolution, verdict=a.verdict, reason=a.reason)
        self.rec.own(sdk_events.APPROVAL, data)

    def on_question(self, kind, q):
        self.publish()
        if kind == "add":
            data = dict(q.record(), deadline=stamp_time(q.deadline))
        else:
            data = {"id": q.id, "answer": q.answer, "answered_by": q.answered_by, "resolution": q.resolution,
                    "was_freeform": q.was_freeform}
        self.rec.own(sdk_events.QUESTION, data)


class Recorder:
    """The raw `session.event` tap (plan §1 What replaces JSONL parsing, phase-4a V7): every non-delta event of this
    run's session is written to events.jsonl exactly as it came off the wire, before the SDK parses it, then the
    notification goes on to the SDK's own handler once. Our own records share the file."""

    def __init__(self, path, session_id, progress_path=None):
        self.path, self.session_id = path, session_id
        self.lock = threading.Lock()
        self.f = open(path, "a", encoding="utf-8")
        self.idles = 0
        self.agents = {}  # permission request id → the subagent's agentId (make_handler)
        # The run-end rule (Control.quiet): a main-agent turn in flight, and the message ids its user.message
        # events confirmed (V5: also a steering message's).
        self.busy = False
        self.confirmed = set()
        self.changed = asyncio.Event()
        self.progress = sdk_events.Progress()
        self.progress_path = progress_path
        self.flush = None  # the timer that writes a change the throttle held back
        self.publish(force=True)

    def write(self, obj):
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self.lock:
            if self.f.closed:  # a late write from an abandoned hook thread
                return
            self.f.write(line)
            self.f.flush()

    def own(self, kind, data):
        record = sdk_events.own_record(kind, data)
        self.write(record)
        if kind in (sdk_events.QUESTION, sdk_events.APPROVAL) and not self.f.closed:
            self.progress.update(record)
            self.publish(force=True)

    def install(self, client):
        conn = client._client
        forward = client._handle_notification

        def on_event(params):
            try:
                self.raw(params)
            except Exception as e:  # noqa: BLE001 - the recorder never stops the SDK's own handling
                self.own(sdk_events.ENGINE_ERROR, {"reason": None, "message": f"recorder: {type(e).__name__}: {e}"})
            try:
                forward("session.event", params)
            except Exception:  # noqa: BLE001 - e.g. an event the pinned SDK cannot parse; it is recorded already
                pass

        conn.set_notification_method_handler("session.event", on_event)

    def raw(self, params):
        if not isinstance(params, dict) or params.get("sessionId") != self.session_id:
            return
        event = params.get("event")
        if not isinstance(event, dict):
            return
        t = event.get("type")
        if sdk_events.recorded(t):
            self.write(event)
        self.progress.update(event)
        self.publish()
        if event.get("agentId"):
            if t == "permission.requested":
                rid = (event.get("data") or {}).get("requestId")
                if rid:
                    self.agents[rid] = event["agentId"]
            return
        if t == "user.message":
            self.busy = True
            mid = (event.get("data") or {}).get("messageId")
            if mid:
                self.confirmed.add(mid)
            self.changed.set()
        elif t == "session.idle":
            self.busy = False
            self.idles += 1
            self.changed.set()

    def publish(self, force=False):
        """Write progress.json, at most once per PROGRESS_INTERVAL: a change the throttle holds back is written when
        the interval ends, so `status` is never more than one interval behind. Runs on the event loop."""
        if not self.progress_path or self.f.closed:
            return
        if self.flush is not None and not force:
            return
        if self.flush is not None:
            self.flush.cancel()
        self.flush = None
        try:
            if sdk_events.write_progress(self.progress_path, self.progress, force=force):
                return
        except OSError:
            return
        delay = self.progress.written + sdk_events.PROGRESS_INTERVAL - time.time()
        self.flush = asyncio.get_running_loop().call_later(max(0.0, delay), self.publish, True)

    def close(self):
        self.publish(force=True)
        with self.lock:
            self.f.close()


class Halt(Exception):
    def __init__(self, why):
        super().__init__(why)
        self.why = why


async def sample(session, rec, stage, timeout=SAMPLE_TIMEOUT):
    try:
        m = await asyncio.wait_for(session.rpc.usage.get_metrics(), timeout)
        value = m.total_premium_request_cost
        rec.own(sdk_events.USAGE, {"stage": stage, "value": value})
    except BaseException as e:  # noqa: BLE001 - a missing sample is reported as unknown cost
        if isinstance(e, asyncio.CancelledError) and not isinstance(e, asyncio.TimeoutError):
            raise
        rec.own(sdk_events.USAGE, {"stage": stage, "value": None, "error": f"{type(e).__name__}: {e}"[:300]})


def gate_error(rec, reason, message):
    rec.own(sdk_events.ENGINE_ERROR, {"reason": reason, "message": message})


async def run_session(client, req, started, rec, state, host):
    """Gates, the session (created, or resumed with its mode reset) and its turn, then the follow-up when the host
    asks for one; raises GateFailed for a start-up gate."""
    stage = state["stage"]
    gt = req.get("gate_timeout") or GATE_TIMEOUT
    def on_started():
        started(runtime_pid(req))
        try:
            os.unlink(req["env_file"])  # the shim has read it before exec
        except OSError:
            pass

    await asyncio.wait_for(gates(client, req, stage, on_started), gt)
    stage[0] = "models"
    try:
        models = await asyncio.wait_for(client.list_models(), gt)
    except asyncio.TimeoutError:
        raise
    except Exception as e:
        state["warnings"].append(f"the model list could not be read ({type(e).__name__}); the model was not checked")
        models = None
    if models is not None and req["model"] not in {m.id for m in models}:
        raise GateFailed("invalid_request", f'Model "{req["model"]}" is not available (not in the model list)')
    if req.get("sandbox"):
        stage[0] = "sandbox"
        answer = await asyncio.wait_for(client.rpc.sandbox.get_host_support(), gt)
        state["host_support"] = answer.to_dict()
        try:
            sandbox_config.check_host_support(state["host_support"])
        except sandbox_config.Unsupported as e:
            raise GateFailed("sandbox_unsupported", str(e)) from None
    waiting = state["waiting"] = Waiting(req.get("run_dir"), rec)
    pol = policy_mod.Policy(req["level"], cwd=req["cwd"], home=req["env"]["HOME"], path=req["env"]["PATH"],
                            roots=req["roots"], subagents=req["subagents"], ask=bool(req.get("ask")),
                            approval_timeout=req.get("approval_timeout", 600), ask_timeout=req.get("ask_timeout", 600),
                            run_deadline=req["deadline"], on_decision=record_decision(rec),
                            on_waiting=waiting.publish, on_approval=waiting.on_approval,
                            on_question=waiting.on_question)
    waiting.pol = pol
    state["policy"] = pol
    inflight = state["inflight"] = Inflight()
    rec.install(client)
    options = session_options(req, make_handler(pol, inflight, rec.agents), make_hook(pol),
                              resume=bool(req.get("resume")), on_user_input=make_user_input(pol, inflight))
    try:
        if req.get("resume"):
            stage[0] = "resume"
            # The keyword exists only on resume: pending work of the last run is treated as interrupted.
            session = await asyncio.wait_for(client.resume_session(req["session_id"], continue_pending_work=False,
                                                                   **options), gt)
        else:
            stage[0] = "create"
            session = await asyncio.wait_for(client.create_session(session_id=req["session_id"], **options), gt)
    except asyncio.TimeoutError:
        raise
    except Exception as e:
        if UNSUPPORTED_EFFORT.search(str(e)):
            raise GateFailed("invalid_request", str(e)) from None
        raise
    state["session"] = session
    if session.session_id != req["session_id"]:
        raise GateFailed("engine_mismatch", f"the runtime {'resumed' if req.get('resume') else 'created'} session "
                                            f"{session.session_id}, not {req['session_id']}")
    if req.get("resume"):
        stage[0] = "mode"
        pol.judge = await asyncio.wait_for(resume_mode(session, state["warnings"], rec), gt)
    else:
        result = session.permission_mode_result
        rec.own(sdk_events.MODE, {"on": "create", "mode": mode_value(getattr(result, "mode", None)),
                                  "success": getattr(result, "success", None)})
        pol.judge = check_mode(mode_value(getattr(result, "mode", None)), getattr(result, "success", None),
                               state["warnings"])
    if pol.judge:
        stage[0] = "judge"
        await instruct_judge(session, state["warnings"], gt)
    await sample(session, rec, "baseline", gt)
    ctl = state["control"] = Control(req.get("run_dir"), rec, session, state, gt, req.get("schema"))
    stage[0] = "send"
    await ctl.send(req["prompt"], "initial")
    poller = asyncio.ensure_future(ctl.poll())
    try:
        await converse(ctl, session, rec, stage, req, host)
    finally:
        poller.cancel()
        try:
            await poller
        except BaseException:  # noqa: BLE001 - its cancellation; a request it held is answered at close
            pass
    stage[0] = "done"


async def converse(ctl, session, rec, stage, req, host):
    """The run's turns after the first send, until the run-end rule holds: the session is idle, every message sent
    is confirmed and the FIFO is empty; then the next enqueued message, else the follow-up when one is wanted, else
    the end. An interrupt without a message ends it at once."""
    followed = False
    while True:
        stage[0] = "turn"
        await ctl.settled()
        if ctl.ending:
            return
        await sample(session, rec, "idle")
        if ctl.ending:
            return
        if not ctl.quiet():
            continue
        if ctl.fifo:
            # A stop the monitor has not seen yet must not start the next turn; the queue is dropped at close.
            halt_check(req, host)
            rid, prompt = ctl.pop()
            stage[0] = "enqueue"
            await ctl.send(prompt, "enqueue", rid)
            continue
        if not followed:
            done = await followup(ctl, session, rec, stage, req, host)
            if done is not None:
                followed = True
                if done:
                    continue
        if ctl.finish():
            return


async def followup(ctl, session, rec, stage, req, host):
    """The follow-up after an empty last turn: True when sent, False when not needed or skipped, None when a message
    arrived during the check (checked again later). A stop or the deadline counts only when one is wanted: a run
    whose check found no need (an answer, or changed files) ends as its turn left it."""
    stage[0] = "followup check"
    verdict = await asyncio.to_thread(host.followup_check)
    if ctl.ending or ctl.fifo or not ctl.quiet():
        return None
    if verdict is None:
        return False
    halt_check(req, host)
    if verdict == "send":
        await sample(session, rec, "followup")
        # The check and the sample take time: decide again right before the (billable) send.
        halt_check(req, host)
        if ctl.ending or ctl.fifo or not ctl.quiet():
            return None  # an interrupt or a message came during the sample: it goes first
        if req["deadline"] - time.time() < req["followup_min"]:
            verdict = "insufficient time"
    if verdict == "send":
        rec.own(sdk_events.FOLLOWUP, {"reason": "no_answer"})
        stage[0] = "followup"
        await ctl.send(req["followup_prompt"], "followup")
        return True
    rec.own(sdk_events.FOLLOWUP, {"reason": "no_answer", "skipped": verdict})
    return False


def halt_check(req, host):
    """A stop or the deadline seen between turns ends the run as the monitor would, not as an ended turn."""
    if host.stop_wanted():
        raise Halt("stop")
    if time.time() > req["deadline"]:
        raise Halt("timeout")


class Control:
    """The supervisor's side of the control channel (plan §1): the inbox poll, the FIFO of enqueued messages,
    interrupts, and the run-end rule. V5 (phase 8, live): every message sent, steering included, is confirmed by a
    main-agent user.message carrying the messageId session.send returned; an immediate message sent while the
    session is idle runs as a turn of its own (delivery "idle"), and pending_messages.modified names no message."""

    def __init__(self, run_dir, rec, session, state, gt, schema=None):
        self.run_dir, self.rec, self.session, self.state, self.gt = run_dir, rec, session, state, gt
        self.schema = schema  # --schema: sent with every message but an immediate one (the SDK forbids it there)
        self.fifo = collections.deque()  # (request_id, prompt) of accepted enqueue messages
        self.unconfirmed = {}  # message id -> request id: sent, not yet seen as a user.message
        self.sending = 0  # session.send calls in flight
        self.acting = False  # a request is being handled
        self.admitting = True
        self.ending = False  # an interrupt without a message ends the run
        if run_dir:
            control.prepare(run_dir)

    def quiet(self):
        """The run-end rule, FIFO aside: no turn in flight and every message sent confirmed."""
        for mid in [m for m in self.unconfirmed if m in self.rec.confirmed]:
            del self.unconfirmed[mid]
        return not (self.rec.busy or self.sending or self.acting or self.unconfirmed)

    async def settled(self):
        """Until the run-end rule holds, or an interrupt ends the run (its turn may never go idle)."""
        while True:
            self.rec.changed.clear()
            if self.ending or self.quiet():
                return
            await self.rec.changed.wait()

    def finish(self):
        """Stop admitting requests if the run may end now. Synchronous, so no request is acted on between the check
        and the close."""
        if self.fifo or self.ending or not self.quiet():
            return False
        self.admitting = False
        return True

    async def send(self, prompt, kind, rid=None, mode=None):
        """Our record first (a lost supervisor's run then owes this message a result), then session.send."""
        self.rec.own(sdk_events.SEND, {"kind": kind, "request_id": rid})
        self.state["sent"] = True
        self.sending += 1
        kw = {"mode": mode} if mode else {}
        if self.schema is not None and mode != "immediate":
            kw["response_schema"] = self.schema
        try:
            mid = await asyncio.wait_for(self.session.send(prompt, **kw), self.gt)
        finally:
            self.sending -= 1
            self.rec.changed.set()
        self.unconfirmed[mid] = rid
        return mid

    def pop(self):
        item = self.fifo.popleft()
        self.publish_queue()
        return item

    def publish_queue(self):
        self.rec.progress.queued = len(self.fifo)
        self.rec.publish(force=True)

    def record(self, request, **data):
        self.rec.own(sdk_events.CONTROL, dict({"request_id": request["request_id"], "type": request["type"],
                                               "mode": request.get("mode"), "at": request.get("at"),
                                               "dropped": False}, **data))

    def drop_queue(self):
        """On stop, interrupt or any other end: queued messages are never sent; each is listed as dropped."""
        while self.fifo:
            rid, _ = self.fifo.popleft()
            self.rec.own(sdk_events.CONTROL, {"request_id": rid, "type": "send", "mode": "enqueue", "dropped": True})
        self.publish_queue()

    async def poll(self):
        while True:
            for path, request in await asyncio.to_thread(control.take, self.run_dir):
                await self.handle(path, request)
            await asyncio.sleep(control.POLL)

    @staticmethod
    def valid(request):
        if not isinstance(request, dict) or request.get("v") != control.VERSION:
            return False
        rid, prompt = request.get("request_id"), request.get("prompt")
        if not (isinstance(rid, str) and control.REQUEST_ID.fullmatch(rid)):
            return False
        t, qid = request.get("type"), request.get("id")
        if t in ("answer", "approve", "deny"):
            if not (qid is None or isinstance(qid, str)) or (t == "approve" and qid is None):
                return False
            if t == "answer":
                text, choice = request.get("text"), request.get("choice")
                return (text is None) != (choice is None) and (
                    isinstance(text, str) or isinstance(choice, int) and not isinstance(choice, bool))
            return request.get("reason") is None or isinstance(request.get("reason"), str)
        if t == "send":
            return request.get("mode") in ("immediate", "enqueue") and isinstance(prompt, str) and prompt.strip()
        return t == "interrupt" and (prompt is None or isinstance(prompt, str) and prompt.strip())

    async def handle(self, path, request):
        if not self.valid(request):
            control.answer(self.run_dir, path, request, control.refusal(request, "protocol"))
            return
        if control.answered(self.run_dir, request):  # a second copy of a request already acted on
            control.answer(self.run_dir, path, request, None)
            return
        if not self.admitting:
            return  # answered at close
        if request["type"] in ("answer", "approve", "deny"):
            # Synchronous: the resolution is recorded and published before the receipt is written (R4-07).
            control.answer(self.run_dir, path, request, self.on_decision(request))
            return
        self.acting = True
        try:
            if request["type"] == "send":
                reply = await self.on_send(request)
            else:
                reply = await self.on_interrupt(request)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the caller gets the error; the run goes on
            reply = dict(control.refusal(request, "error"), error=f"{type(e).__name__}: {e}"[:300])
        finally:
            self.acting = False
            self.rec.changed.set()
        control.answer(self.run_dir, path, request, reply)

    def on_decision(self, request):
        """answer, approve or deny: the caller's resolution of a pending question or approval."""
        pol = self.state.get("policy")
        t = request["type"]
        try:
            if t == "answer":
                q = pol.questions.answer(request.get("id"), request.get("text"), request.get("choice"))
                return {"accepted": True, "question_id": q.id}
            if t == "approve":
                a = pol.approvals.resolve(request["id"], "approve", request.get("reason"))
            elif request.get("id") is None:
                a = pol.approvals.deny_only(request.get("reason"))
            else:
                a = pol.approvals.resolve(request["id"], "deny", request.get("reason"))
            return {"accepted": True, "approval_id": a.id, "verdict": a.verdict}
        except (policy_mod.ApprovalError, policy_mod.QuestionError) as e:
            return dict(e.payload, accepted=False, reason="refused")

    async def resolve_pending(self, why):
        """Before an interrupt or the run's end: the pending question gets the timeout answer and every pending
        approval is denied, then their handlers answer the runtime (bounded)."""
        pol = self.state.get("policy")
        if pol is None:
            return
        pol.questions.end(why)
        pol.approvals.end(why, {"stop": "run stopped", "interrupt": "run interrupted"}.get(
            why, "the run reached its deadline"))
        inflight = self.state.get("inflight")
        if inflight is not None:
            await inflight.drain()

    async def on_send(self, request):
        if request["mode"] == "enqueue":
            self.fifo.append((request["request_id"], request["prompt"]))
            self.record(request, accepted=True)
            self.publish_queue()
            return {"accepted": True, "mode": "enqueue", "message_id": None, "queued": len(self.fifo)}
        try:
            mid = await self.send(request["prompt"], "immediate", request["request_id"], mode="immediate")
        except Exception:
            self.record(request, accepted=False)  # its SEND record then owes nothing (analyse_sdk)
            raise
        self.record(request, accepted=True, message_id=mid)
        return {"accepted": True, "mode": "immediate", "message_id": mid, "queued": len(self.fifo)}

    async def on_interrupt(self, request):
        """session.abort(); with a message the run continues with it, else it ends aborted / interrupted (X4). The
        interrupt is recorded once the aborted turn has ended, so its record follows every message of that turn."""
        prompt = request.get("prompt")
        if not prompt:
            self.admitting = False
        self.drop_queue()
        await self.resolve_pending("interrupt")
        busy, idles = self.rec.busy or self.sending or bool(self.unconfirmed), self.rec.idles
        await sample(self.session, self.rec, "abort")
        try:
            await asyncio.wait_for(self.session.abort(), ABORT_TIMEOUT)
        except asyncio.TimeoutError:
            self.state["warnings"].append(f"session.abort did not answer within {ABORT_TIMEOUT:g} s")
        except Exception:
            self.admitting = True  # the run goes on: later requests are still acted on
            raise
        if busy:
            # The aborted turn's idle, before the continuation's message: so the run-end rule never takes that
            # idle for the end of the continuation.
            end = time.monotonic() + ABORT_TIMEOUT
            while self.rec.idles == idles and time.monotonic() < end:
                await asyncio.sleep(0.05)
        for mid, rid in list(self.unconfirmed.items()):
            if mid not in self.rec.confirmed and rid is not None:
                self.rec.own(sdk_events.CONTROL, {"request_id": rid, "type": "send", "mode": "immediate",
                                                  "dropped": True})
        self.unconfirmed.clear()
        self.record(request, accepted=True, continues=bool(prompt))
        if prompt:
            await self.send(prompt, "interrupt", request["request_id"])
        else:
            self.ending = True
        return {"interrupted": True, "continues": bool(prompt)}

    def close(self):
        """Run end (plan §1, R5-13): (1) stop admitting, (2) answer every request left and write all receipts, (3)
        write control/closed. Queued messages are listed as dropped first."""
        self.admitting = False
        self.drop_queue()
        if self.run_dir:
            control.close(self.run_dir)


def mode_value(mode):
    return getattr(mode, "value", mode)


def check_mode(got, success, warnings):
    """Whether the judge is on: allow-all fails the run; any other mode than assisted warns, and what the rules
    leave then goes straight to the caller."""
    if got == "allow-all":
        raise GateFailed("engine_mismatch", "the runtime left the session in permission mode allow-all")
    if got != MODE or success is False:
        warnings.append(f"the runtime did not apply permission mode {MODE} (it reports {got}): the judge is off, so "
                        "every call the rules do not decide goes to the caller")
        return False
    return True


async def instruct_judge(session, warnings, timeout):
    """Tell the judge to pass outward actions to the caller (best effort: the rules still catch the known ones)."""
    from copilot.rpc import PermissionsConfigureParams
    try:
        ok = (await asyncio.wait_for(session.rpc.permissions.configure(
            PermissionsConfigureParams(assisted_approval_instructions=policy_mod.JUDGE_INSTRUCTIONS)), timeout)).success
    except Exception as e:  # noqa: BLE001 - the run goes on without the instructions
        ok, why = False, type(e).__name__
    else:
        why = "it reports no success"
    if not ok:
        warnings.append(f"the judge's instructions could not be set ({why}): outward actions inside scripts may be "
                        "approved by the judge")
    return ok


async def resume_mode(session, warnings, rec):
    """A resumed history may restore allow-all or assisted: clear that, set the level's mode, and check both results
    and the mode the runtime then reports."""
    from copilot.rpc import PermissionsSetModeRequest
    from copilot.session_events import PermissionMode
    perms = session.rpc.permissions
    record = {"on": "resume", "restored": mode_value((await perms.get_mode()).mode)}
    try:
        record["cleared"] = (await perms.clear_resume_escalation()).success
        if not record["cleared"]:
            raise GateFailed("engine_mismatch", "the runtime did not clear the permissions the resumed history "
                                                "restored")
        result = await perms.set_mode(PermissionsSetModeRequest(mode=PermissionMode(MODE)))
        record.update(mode=mode_value(result.mode), success=result.success)
        judge = check_mode(record["mode"], result.success, warnings)
        record["reported"] = mode_value((await perms.get_mode()).mode)
        before = len(warnings)
        judge = check_mode(record["reported"], True, warnings) and judge
        if len(warnings) > before and warnings[-1] in warnings[:before]:  # the same fallback, already warned
            warnings.pop()
        return judge
    finally:
        rec.own(sdk_events.MODE, record)


async def monitor(req, host, state):
    """Wall clock (sleep counts), stop requests and the runtime process, every MONITOR_INTERVAL (M9)."""
    while True:
        if host.stop_wanted():
            raise Halt("stop")
        if time.time() > req["deadline"]:
            raise Halt("timeout")
        pid = state.get("runtime_pid")
        if pid and not host.alive(pid):
            raise Halt("runtime_exited")
        try:
            await asyncio.to_thread(host.poll)
        except Exception:  # noqa: BLE001 - the process table is best effort; the run marker covers the rest
            pass
        await asyncio.sleep(MONITOR_INTERVAL)


async def end(client, session, req, rec, state, halted):
    """Every stage bounded: last sample, abort on stop/timeout, client.stop() then force_stop(), the runtime's group."""
    if session is not None and state.get("sent"):
        await sample(session, rec, "abort" if halted else "end")
        if halted in ("stop", "timeout"):
            try:
                await asyncio.wait_for(session.abort(), ABORT_TIMEOUT)
            except BaseException as e:  # noqa: BLE001
                if isinstance(e, asyncio.CancelledError) and not isinstance(e, asyncio.TimeoutError):
                    raise
    if client is not None:
        try:
            await asyncio.wait_for(client.stop(), STOP_TIMEOUT)
        except BaseException:  # noqa: BLE001
            try:
                await asyncio.wait_for(client.force_stop(), STOP_TIMEOUT)
            except BaseException:  # noqa: BLE001
                pass
    kill_group(runtime_pid(req))


async def resolve_pending(state, halted):
    """A stop, timeout or any other end: nothing may stay pending (stop denies, then aborts; plan §1)."""
    why = {"stop": "stop", "timeout": "deadline"}.get(halted, "stop")
    ctl = state.get("control")
    if ctl is not None:
        await ctl.resolve_pending(why)
    elif state.get("policy") is not None:
        state["policy"].questions.end(why)
        state["policy"].approvals.end(why, "run stopped")


async def stop_settles(host):
    """Whether a stop is wanted, given 0.5 s: a TERM sent to the runtime and to us may reach us second."""
    for _ in range(10):
        if host.stop_wanted():
            return True
        await asyncio.sleep(0.05)
    return host.stop_wanted()


async def supervise(req, host):
    """One run's session. `req`: everything the run needs (built by copilot_delegate.supervise_sdk). `host`: the
    supervisor's callbacks (runtime_started(pid), stop_wanted(), alive(pid), poll(), and followup_check(): "send",
    a reason to skip, or None). Returns {stopped, timed_out} and records everything else in events.jsonl."""
    rec = Recorder(req["events"], req["session_id"], req.get("progress"))
    state = {"stage": ["init"], "warnings": [], "sent": False}
    client = None
    halted = None

    def started(pid):
        state["runtime_pid"] = pid
        host.runtime_started(pid)

    try:
        if copilot.__version__ != req["pin"]["sdk"]:
            raise GateFailed("engine_mismatch", f"the engine's SDK is {copilot.__version__}; the pin is "
                                                f"{req['pin']['sdk']}")
        client = make_client(req, env_file=req["env_file"])
        body = asyncio.ensure_future(run_session(client, req, started, rec, state, host))
        watch = asyncio.ensure_future(monitor(req, host, state))
        await asyncio.wait({body, watch}, return_when=asyncio.FIRST_COMPLETED)
        if not body.done():
            try:
                watch.result()
            except Halt as h:
                halted = h.why
            except Exception as e:  # noqa: BLE001
                halted = "monitor"
                gate_error(rec, None, f"the run monitor failed: {type(e).__name__}: {e}")
            await resolve_pending(state, halted)
            body.cancel()
            try:
                await asyncio.wait_for(body, STOP_TIMEOUT)
            except BaseException:  # noqa: BLE001
                pass
            if halted == "runtime_exited":
                await stop_settles(host)
            if halted == "runtime_exited" and host.stop_wanted():
                halted = "stop"  # a stop that took the runtime down first is still a stop
            elif halted == "runtime_exited":
                gate_error(rec, None, f"the Copilot runtime exited (at {state['stage'][0]})")
        else:
            watch.cancel()
            try:
                body.result()
            except Halt as h:
                halted = h.why
                await resolve_pending(state, halted)
            except Exception:  # noqa: BLE001 - re-raised unless a stop explains it
                if not await stop_settles(host):
                    raise
                halted = "stop"
                await resolve_pending(state, halted)
    except GateFailed as e:
        gate_error(rec, e.reason, str(e))
    except asyncio.TimeoutError:
        gate_error(rec, None, f"the Copilot runtime did not answer (at {state['stage'][0]})")
    except Exception as e:  # noqa: BLE001
        gate_error(rec, None, f"{type(e).__name__}: {e}"[:500])
    finally:
        try:
            ctl = state.get("control")
            if ctl is not None:
                ctl.close()
            elif req.get("run_dir"):
                control.close(req["run_dir"])  # requests that came before the session existed
            await end(client, state.get("session"), req, rec, state, halted)
        finally:
            pol = state.get("policy")
            for w in state["warnings"] + (pol.warnings + pol.questions.warnings if pol is not None else []):
                rec.own(sdk_events.WARNING, {"message": w})
            rec.close()
            try:
                os.unlink(req["env_file"])
            except OSError:
                pass
    return {"stopped": halted == "stop", "timed_out": halted == "timeout", "host_support": state.get("host_support")}


def main(argv):
    if argv not in (["check"], ["models"]):
        sys.stdout.write(json.dumps({"ok": False, "failure_reason": "usage", "error": "usage: sdk_engine.py "
                                     "check|models < request.json"}) + "\n")
        return 3
    req = json.load(sys.stdin)
    reply = asyncio.run(operate(argv[0], req))
    sys.stdout.write(json.dumps(reply) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

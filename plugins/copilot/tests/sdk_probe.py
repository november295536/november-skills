"""Checks that need the SDK, run in the SDK venv by test_sdk_engine_runs.py: `python -I sdk_probe.py LIB CHECK`
with a JSON argument on stdin; prints one JSON result."""
import asyncio
import json
import os
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import sdk_engine  # noqa: E402
import sdk_events  # noqa: E402


class RaisingPolicy:
    def pre_tool_use(self, _):
        raise RuntimeError("boom")

    async def on_permission(self, request, invocation):
        raise RuntimeError("boom")


class SlowPolicy:
    def pre_tool_use(self, _):
        time.sleep(600)  # never answers within the test; the daemon thread dies with the process
        return None


async def hooks(arg):
    out = {}
    hook = sdk_engine.make_hook(RaisingPolicy())
    out["raises"] = await hook({"toolName": "bash", "toolArgs": {"command": "ls"}}, None)
    hook = sdk_engine.make_hook(SlowPolicy(), bound=arg["bound"])
    t = time.monotonic()
    out["unanswered"] = await hook({"toolName": "bash", "toolArgs": {"command": "ls"}}, None)
    out["unanswered_s"] = time.monotonic() - t
    called = []

    class CountingPolicy:
        def pre_tool_use(self, _):
            called.append(True)

    from unittest import mock
    with mock.patch.object(sdk_engine.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
        out["start_fails"] = await sdk_engine.make_hook(CountingPolicy())({"toolName": "bash",
                                                                           "toolArgs": {"command": "ls"}}, None)
    out["start_fails_called"] = bool(called)
    handler = sdk_engine.make_handler(RaisingPolicy())
    decision = await handler({"kind": "shell", "fullCommandText": "ls"}, {})
    out["handler_raises"] = type(decision).__name__
    return out


def recorder(arg):
    """V7: what the recorder writes equals the raw wire event; the SDK's handler gets it exactly once."""
    path = os.path.join(tempfile.mkdtemp(), "events.jsonl")
    forwarded = []

    class Conn:
        def set_notification_method_handler(self, method, handler):
            self.method, self.handler = method, handler

    class Client:
        _client = Conn()

        def _handle_notification(self, method, params):
            forwarded.append((method, params))
            if params["event"]["type"] == "explode":
                raise ValueError("the SDK cannot parse this")

    async def run():
        rec = sdk_engine.Recorder(path, "S1")
        client = Client()
        rec.install(client)
        for params in arg["notifications"]:
            client._client.handler(params)
        rec.close()
        return client._client.method

    method = asyncio.run(run())
    with open(path) as f:
        written = [json.loads(line) for line in f]
    return {"method": method, "written": written, "forwarded": forwarded}


def parse(arg):
    """Every SDK event of the fixtures parses as a known SessionEvent type."""
    from copilot._generated.session_events import SessionEvent, SessionEventType
    bad = []
    for name in arg["files"]:
        for event in sdk_events.read_events(name):
            if str(event.get("type", "")).startswith("copilot_delegate."):
                continue
            try:
                e = SessionEvent.from_dict(event)
                if e.type == SessionEventType.UNKNOWN or e.type.value != event["type"]:
                    bad.append([os.path.basename(name), event["type"], "unknown type"])
            except Exception as ex:  # noqa: BLE001
                bad.append([os.path.basename(name), event.get("type"), f"{type(ex).__name__}: {ex}"])
    return {"bad": bad}


async def options(arg):
    """session_options at a level, through a real client against the fake runtime: the permission mode result."""
    req = arg["req"]
    client = sdk_engine.make_client(req)
    await client.start()
    try:
        async def nothing(*_):
            return None
        session = await client.create_session(session_id=req["session_id"],
                                              **sdk_engine.session_options(req, nothing, nothing))
        r = session.permission_mode_result
        return {"mode": getattr(r.mode, "value", r.mode), "success": r.success}
    finally:
        await client.stop()


def supervise_hook(arg):
    """A whole run through sdk_engine.supervise with the policy's preToolUse raising or never returning (G3, M2)."""
    def raises(self, hook_input):
        raise RuntimeError("boom")

    def blocks(self, hook_input):
        time.sleep(600)  # longer than asyncio.run's 300 s executor wait on 3.12+

    sdk_engine.HOOK_BOUND = arg["bound"]
    sdk_engine.InterimPolicy.pre_tool_use = {"raise": raises, "block": blocks}[arg["mode"]]
    req = arg["req"]
    req["env_file"] = sdk_engine.write_env_file(req, req["env"])

    class Host:
        runtime_started = staticmethod(lambda pid: None)
        stop_wanted = staticmethod(lambda: False)
        poll = staticmethod(lambda: None)

        @staticmethod
        def alive(pid):
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False

    start = time.monotonic()
    result = asyncio.run(sdk_engine.supervise(req, Host()))
    return {"result": result, "elapsed": time.monotonic() - start}


def followup_halt(arg):
    """sdk_engine.followup with a check that returns after the deadline passed (or with a stop wanted): which calls
    and records follow, and whether it halts."""
    calls = []

    async def sample(session, rec, stage, gt=None):
        calls.append(["sample", stage])

    async def turn(session, rec, state, stage, prompt, kind, gt):
        calls.append(["turn", kind])

    sdk_engine.sample, sdk_engine.turn = sample, turn
    out = []
    for case in arg["cases"]:
        calls.clear()
        req = {"deadline": time.time() + 3600, "followup_min": 0, "followup_prompt": "p"}

        class Rec:
            @staticmethod
            def own(kind, data):
                calls.append(["own", kind, data])

        class Host:
            @staticmethod
            def followup_check():
                req["deadline"] = time.time() - 1 if case["late"] else req["deadline"]
                return case["verdict"]

            stop_wanted = staticmethod(lambda: case["stop"])

        try:
            asyncio.run(sdk_engine.followup(None, Rec(), {}, ["x"], req, Host(), 1))
            halt = None
        except sdk_engine.Halt as e:
            halt = str(e)
        out.append({"halt": halt, "calls": list(calls)})
    return out


def progress(arg):
    """Recorder's progress.json: a change the throttle holds back is written when the interval ends, not before;
    close writes the last state at once and nothing is written after it."""
    d = tempfile.mkdtemp()
    ppath = os.path.join(d, "progress.json")

    def read():
        with open(ppath) as f:
            return json.load(f)

    def note(type_, data):
        return {"sessionId": "S1", "event": {"type": type_, "id": type_, "timestamp": "2026-01-01T00:00:00.000Z",
                                             "data": data}}

    async def run():
        rec = sdk_engine.Recorder(os.path.join(d, "events.jsonl"), "S1", ppath)
        out = {"initial": read(), "first_written": rec.progress.written}
        rec.raw(note("user.message", {"content": "go"}))
        out["held"] = read()["phase"]
        t = time.monotonic()
        while read()["phase"] == "starting" and time.monotonic() - t < 10:
            await asyncio.sleep(0.01)
        out["flushed_s"] = time.monotonic() - t
        out["flushed"] = read()
        out["second_written"] = rec.progress.written
        rec.raw(note("tool.execution_start", {"toolCallId": "t1", "toolName": "view", "arguments": {"path": "a"}}))
        out["held_tool"] = read()["current_tool"]
        out["pending"] = rec.flush is not None
        rec.close()
        out["closed"] = read()
        out["pending_after_close"] = rec.flush is not None
        rec.raw(note("session.idle", {}))
        await asyncio.sleep(sdk_events.PROGRESS_INTERVAL + 0.2)
        out["after_close"] = read()
        return out

    return asyncio.run(run())


CHECKS = {"hooks": lambda a: asyncio.run(hooks(a)), "recorder": recorder, "parse": parse,
          "options": lambda a: asyncio.run(options(a)), "supervise_hook": supervise_hook,
          "followup_halt": followup_halt, "progress": progress}

if __name__ == "__main__":
    print(json.dumps(CHECKS[sys.argv[2]](json.load(sys.stdin)), default=str))

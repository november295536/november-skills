"""The SDK engine: the only module that imports the Copilot SDK. It runs in the engine venv's Python, started by
copilot_delegate.py as `<venv python> -I sdk_engine.py check|models` with one JSON request on stdin, and prints one
JSON reply. `check` starts the pinned runtime, passes the start-up gates (SDK, runtime and protocol versions against
the pin, then the account) and stops it; `models` also lists the models. A failed gate ends the call before any
session exists.

Request: {runtime, env, home, cwd, pid_file, stderr_log, expected: {host, login}, pin: {sdk, cli, protocol}, timeout}.
`timeout` bounds the whole call, stopping the runtime included.
Reply: {ok: true, status, auth[, models]} or {ok: false, failure_reason, error, stage}."""

import asyncio
import json
import os
import signal
import sys
import time

import copilot
from copilot import CopilotClient, RuntimeConnection

SHIM = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime_shim.py")
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_SDK_AUTH_TOKEN")
# What the SDK adds to the environment it is given (client.py, _start_cli_server) for this client's options.
SDK_ADDED = ("COPILOT_HOME", "COPILOT_RUNTIME_PROCESS_FILE_LOGGING")
# Of the timeout, the part kept for stopping the runtime (at most this much, at most a third).
STOP_RESERVE = 6
KILL_GRACE = 1
ENV_FILE = "runtime-env.json"


class GateFailed(Exception):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def check_env(env):
    """No token variable may reach the runtime: each replaces Copilot's stored login."""
    final = set(env) | set(SDK_ADDED)
    leaked = [name for name in TOKEN_VARS if name in final]
    if leaked:
        raise GateFailed("account_mismatch", f"the runtime environment holds {', '.join(leaked)}; refusing to start "
                                             "the runtime (a token would replace the Copilot login)")


def make_client(req):
    runtime = req["runtime"]
    if not (os.path.isfile(runtime) and os.access(runtime, os.X_OK)):
        raise GateFailed("engine_mismatch", f"the pinned Copilot runtime {runtime} is missing or not executable; "
                                            "run copilot-delegate-setup --wait")
    env = dict(req["env"])
    check_env(env)
    env_file = write_env_file(req, env)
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
    got = {"is_authenticated": auth.is_authenticated, "auth_type": auth.auth_type, "host": auth.host,
           "login": auth.login}
    if auth.is_authenticated is not True:
        problem = "Copilot is not logged in"
    elif auth.auth_type != "user":
        problem = f"Copilot authenticates as {auth.auth_type!r}, not as a user login"
    elif not auth.login:
        problem = "Copilot reports no login"
    elif not same_host(auth.host, expected["host"]) or auth.login.lower() != expected["login"].lower():
        problem = (f"Copilot is logged in as {auth.login} on {auth.host}, not as the expected account "
                   f"{expected['login']} on {expected['host']}")
    else:
        return got
    raise GateFailed("account_mismatch", f"{problem}; run `copilot login` as the expected account or change it with "
                                         "`copilot-delegate doctor --set-account LOGIN`")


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


async def gates(client, req, stage):
    pin = req["pin"]
    stage[0] = "start"
    try:
        await client.start()
    except Exception as e:
        if "protocol version mismatch" in str(e).lower():
            raise GateFailed("engine_mismatch", f"the runtime's protocol does not match the pin ({e})") from None
        raise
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
            if command == "models":
                stage[0] = "models"
                reply["models"] = [model_entry(m) for m in await client.list_models()]
            return reply

        return await asyncio.wait_for(work(), work_budget)
    except GateFailed as e:
        return {"ok": False, "failure_reason": e.reason, "error": str(e), "stage": stage[0]}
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

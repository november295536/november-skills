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
  stderr                    text written to stderr at start (lands in the shim's stderr.log)"""

import json
import os
import sys
import time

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


class Fake:
    def __init__(self, scenario_path):
        with open(scenario_path) as f:
            self.sc = json.load(f)
        self.inp = sys.stdin.buffer
        self.out = sys.stdout.buffer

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
        return json.loads(self.inp.read(length))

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
        raise NotImplementedError(method)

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
            method = msg.get("method")
            if method is None:
                continue  # a response to a request of ours (none are sent)
            self.record({"method": method, "params": msg.get("params")})
            if method == self.sc.get("exit_on"):
                os._exit(3)
            if "id" not in msg or method == self.sc.get("hang"):
                continue
            try:
                self.send({"jsonrpc": "2.0", "id": msg["id"], "result": self.answer(method, msg.get("params"))})
            except NotImplementedError:
                self.send({"jsonrpc": "2.0", "id": msg["id"],
                           "error": {"code": -32601, "message": f"Unhandled method {method}"}})
            except LookupError as e:
                self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}})


def main(scenario_path):
    Fake(scenario_path).serve()

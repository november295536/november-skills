"""Tests that run the real Copilot SDK in an engine venv against tests/fake_runtime.py.

COPILOT_DELEGATE_TEST_SDK_PYTHON names a Python with the pinned SDK installed (CI builds one from requirements.lock).
Without it these tests are skipped, except in CI, where they fail. That venv is never written to: each test process
layers its own venv on it, whose site-packages adds the SDK's and carries the network guard as a .pth file, because
the engine starts its Pythons with -I, which ignores PYTHONPATH."""
from helpers import ACCOUNT, Env, cd  # noqa: F401 (helpers first: offline guard)

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.realpath(os.path.join(HERE, "..", "lib"))
SDK_ENGINE = os.path.join(LIB, "sdk_engine.py")
SHIM = os.path.join(LIB, "runtime_shim.py")
# sdk_engine's main() timed in its own process; the time goes to stderr as main_s=. No .pyc in the plugin's lib/.
TIMED_MAIN = """import sys, time
sys.path.insert(0, sys.argv[1])
sys.dont_write_bytecode = True
import sdk_engine
t0 = time.monotonic()
code = sdk_engine.main(sys.argv[2:])
sys.stdout.flush()
sys.stderr.write(f"\\nmain_s={time.monotonic() - t0}\\n")
sys.exit(code)
"""
NETGUARD = os.path.join(HERE, "sitecustomize", "netguard.py")
SOURCE_PYTHON = os.environ.get("COPILOT_DELEGATE_TEST_SDK_PYTHON")
PIN = cd.engine_setup.load_pin()
AUTH = {"isAuthenticated": True, "authType": "user", "host": "https://github.com", "login": "someone"}
# The judge's verdict for a call it lets through.
JUDGE_APPROVES = {"status": "completed", "recommendation": "approve", "rationale": "fine"}
_LAYERED = []


def model(id_, multiplier=None, category="medium", billing=True):
    m = {"id": id_, "name": id_.upper(), "capabilities": {}}
    if billing:
        m["billing"] = {} if multiplier is None else {"multiplier": multiplier}
    if category:
        m["modelPickerPriceCategory"] = category
    return m


def sdk_python():
    """The layered venv's Python (made once per process); None when no SDK venv is configured."""
    if not SOURCE_PYTHON:
        return None
    if _LAYERED:
        return _LAYERED[0]
    probe = subprocess.run([SOURCE_PYTHON, "-I", "-c", "import copilot, os, sys, json; print(json.dumps("
                            "[sys._base_executable, os.path.dirname(os.path.dirname(copilot.__file__)), "
                            "'%d.%d' % sys.version_info[:2]]))"], capture_output=True, text=True, check=True)
    base, site, version = json.loads(probe.stdout)
    root = os.path.realpath(tempfile.mkdtemp(prefix="cd-sdk-venv-"))
    atexit.register(shutil.rmtree, root, True)
    venv = os.path.join(root, "venv")
    subprocess.run([base, "-I", "-m", "venv", "--without-pip", venv], check=True)
    own_site = os.path.join(venv, "lib", f"python{version}", "site-packages")
    shutil.copy(NETGUARD, own_site)
    with open(os.path.join(own_site, "netguard.pth"), "w") as f:
        f.write("import netguard; netguard.install()\n")
    with open(os.path.join(own_site, "sdk.pth"), "w") as f:
        f.write(site + "\n")
    _LAYERED.append(os.path.join(venv, "bin", "python"))
    return _LAYERED[0]


def interpreter():
    """The fake runtime's Python: a framework build's bin/ Python is a stub that re-execs the real binary with
    variables of its own, which would hide the environment the fake was started with."""
    app = os.path.join(sys.base_prefix, "Resources", "Python.app", "Contents", "MacOS", "Python")
    return app if os.access(app, os.X_OK) else sys.executable


def require_sdk(_=None):
    if sdk_python():
        return
    if os.environ.get("CI"):
        raise AssertionError("COPILOT_DELEGATE_TEST_SDK_PYTHON is not set: CI builds the SDK venv from the lock")
    raise unittest.SkipTest("COPILOT_DELEGATE_TEST_SDK_PYTHON is not set (a Python with the pinned SDK)")


class SdkEnv(Env):
    """Env plus a fake runtime launcher, a scenario, and an engine whose venv is the layered SDK venv."""

    def setUp(self):
        require_sdk(self)  # before Env.setUp: a skip runs no tearDown
        super().setUp()
        self.python = sdk_python()
        self.scenario_path = os.path.join(self.tmp, "scenario.json")
        self.runtime_record = os.path.join(self.tmp, "runtime-record.jsonl")
        self.scenario = {"record": self.runtime_record, "auth": dict(AUTH),
                         "models": [model("m1", 1), model("m0", 0, "low"), model("unpriced", billing=False),
                                    model("no-multiplier", category=None)]}
        self.save_scenario()
        self.runtime = os.path.join(self.tmp, "fake-runtime")
        with open(self.runtime, "w") as f:
            f.write(f"#!{interpreter()} -I\nimport sys\nsys.dont_write_bytecode = True\n"
                    f"sys.path.insert(0, {HERE!r})\nimport fake_runtime\nfake_runtime.main({self.scenario_path!r})\n")
        os.chmod(self.runtime, 0o755)
        os.environ["COPILOT_DELEGATE_RUNTIME"] = self.runtime
        os.environ["COPILOT_DELEGATE_SDK_TIMEOUT"] = "10"
        # A fifth of each shutdown and sampling bound: the fake answers at once, so only a hang reaches one.
        os.environ["COPILOT_DELEGATE_TEST_SCALE"] = "0.2"

    def save_scenario(self, **changes):
        self.scenario.update(changes)
        with open(self.scenario_path, "w") as f:
            json.dump(self.scenario, f)

    def install_engine(self):
        """engine.json for this plugin's current engine, with the layered venv and the fake runtime."""
        eng = cd.engine_setup.current()
        os.makedirs(eng["dir"], exist_ok=True)
        cd.write_json_atomic(os.path.join(eng["dir"], "engine.json"), {
            "format": cd.engine_setup.ENGINE_FORMAT, "hash": eng["hash"], "python": eng["python_realpath"],
            "python_version": eng["python_version"], "platform": eng["platform"], "sdk": PIN["sdk"],
            "cli": PIN["cli"], "protocol": PIN["protocol"], "venv_python": self.python, "runtime": self.runtime,
            "runtime_manifest_sha256": None, "installer": "test", "created": 0})
        return eng

    def runtime_calls(self):
        try:
            with open(self.runtime_record) as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def methods(self):
        return [e["method"] for e in self.runtime_calls() if "method" in e]

    def starts(self):
        return [e["start"] for e in self.runtime_calls() if "start" in e]

    def engine_request(self, command="check", timed=False, **changes):
        """Run lib/sdk_engine.py directly, as copilot_delegate.sdk_call does; (reply, call dir). With timed, the
        engine's main() runs under a wrapper in the same process, and (reply, call dir, seconds main() took) is
        returned: what the call's timeout bounds, without the interpreter's start-up and the SDK import."""
        call = tempfile.mkdtemp(prefix="call-", dir=self.tmp)
        home = os.path.join(self.tmp, "models-home")
        os.makedirs(home, exist_ok=True)
        tmpdir = os.path.join(call, "tmp")
        os.makedirs(tmpdir)
        req = {"runtime": self.runtime, "env": cd.build_runtime_env(home, tmpdir), "home": home, "cwd": tmpdir,
               "pid_file": os.path.join(call, "runtime.pid"), "stderr_log": os.path.join(call, "stderr.log"),
               "expected": dict(ACCOUNT), "pin": {k: PIN[k] for k in ("sdk", "cli", "protocol")}, "timeout": 10}
        req.update(changes)
        script = ["-c", TIMED_MAIN, LIB] if timed else [SDK_ENGINE]
        argv = [self.python, "-I", *script, command]
        proc = subprocess.run(argv, input=json.dumps(req), capture_output=True,
                              text=True, timeout=60, cwd=req["cwd"],
                              env={"HOME": os.environ["HOME"], "PATH": "/usr/bin:/bin"})
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout + proc.stderr)
        if timed:
            marks = [l for l in proc.stderr.splitlines() if l.startswith("main_s=")]
            self.assertTrue(marks, f"no main_s line on stderr:\n{proc.stderr}")
            return json.loads(lines[0]), req, float(marks[-1].removeprefix("main_s="))
        return json.loads(lines[0]), req

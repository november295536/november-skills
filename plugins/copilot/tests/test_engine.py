"""Phase 1: the engine cache and setup (lib/engine_setup.py, bin/copilot-delegate-setup), `doctor`, engine gc and the
user config. Installs run against a copy of the plugin whose pins name a fake SDK wheel built here; pip and uv
install it from a local directory, so nothing touches the network."""
import base64
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

from helpers import Env, cd

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.realpath(os.path.join(HERE, ".."))
HOOKS = os.path.join(PLUGIN, "hooks", "hooks.json")
es = cd.engine_setup
PLATFORM = es.runtime_platform()
REAL_UV = shutil.which("uv")

# What the fake SDK's download-runtime writes under prebuilds/<platform>/: one file first, then (after
# FAKE_SDK_SLEEP seconds) the rest, so an interrupted download leaves a partial runtime.
RUNTIME_FILES = {"runtime.node": "fake runtime\n", "copilot-runtime": "#!/bin/sh\nexit 0\n",
                 ".hostless-runtime-assets-v2": "1\n"}
# Never passed to setup steps or the doctor probe, whatever STEP_DROPPED says.
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_SDK_AUTH_TOKEN")
LEAK_CHECKED = (*TOKEN_VARS, "COPILOT_SKIP_CLI_DOWNLOAD")
REQUIRED_DROPPED = (*LEAK_CHECKED, "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PIP_TARGET", "PIP_PREFIX", "PIP_ROOT",
                    "PIP_USER", "COPILOT_CLI_DOWNLOAD_BASE_URL", "COPILOT_CLI_EXTRACT_DIR")
# A sitecustomize on PYTHONPATH runs at the start of any Python that honours PYTHONPATH.
DECOY_SITE = "import os\nopen(os.environ['DECOY_SITE_SENTINEL'], 'a').write('ran')\n"
NETGUARD = os.path.join(HERE, "sitecustomize", "netguard.py")
with open(NETGUARD) as _f:
    _NETGUARD_SOURCE = _f.read()
FAKE_SDK = {
    # The network guard rides in the fake wheel: `python -I` ignores PYTHONPATH but still reads site-packages .pth.
    "netguard.py": _NETGUARD_SOURCE,
    "netguard.pth": "import netguard; netguard.install()\n",
    # Imported by the probe and by download-runtime: refuses to load when a variable setup must drop reached it.
    "copilot/__init__.py": ('import os, time\n'
                            f'leaked = [n for n in {LEAK_CHECKED!r} if n in os.environ]\n'
                            'if leaked:\n    raise SystemExit("leaked into the engine: " + " ".join(leaked))\n'
                            'if os.environ.get("FAKE_SDK_IMPORT_LOG"):\n'
                            '    open(os.environ["FAKE_SDK_IMPORT_LOG"], "a").write("import\\n")\n'
                            'time.sleep(float(os.environ.get("FAKE_SDK_IMPORT_SLEEP") or 0))\n'
                            '__version__ = "2.0.9"\n'),
    "copilot/_sdk_protocol_version.py": "def get_sdk_protocol_version():\n    return 4\n",
    "copilot/_cli_version.py": 'CLI_VERSION = "1.0.122"\n',
    "copilot/__main__.py": f'''import os, sys, time
FILES = {RUNTIME_FILES!r}
log = os.environ.get("FAKE_SDK_LOG")
def note(text):
    if log:
        with open(log, "a") as f:
            f.write(text + "\\n")
if sys.argv[1:] != ["download-runtime"]:
    sys.exit(2)
if os.environ.get("FAKE_SDK_CWD_LOG"):
    with open(os.environ["FAKE_SDK_CWD_LOG"], "w") as f:
        f.write(os.getcwd())
if os.environ.get("FAKE_SDK_FAIL"):
    sys.exit("download failed")
if os.environ.get("FAKE_SDK_NET_LOG"):
    import socket
    try:
        socket.create_connection(("192.0.2.1", 9), timeout=1).close()
        verdict = "open"
    except AssertionError:
        verdict = "blocked"
    except OSError:
        verdict = "open"
    with open(os.environ["FAKE_SDK_NET_LOG"], "w") as f:
        f.write(verdict)
d = os.path.join(os.environ["COPILOT_CLI_EXTRACT_DIR"], "prebuilds", os.environ["FAKE_SDK_PLATFORM"])
os.makedirs(d, exist_ok=True)
names = sorted(FILES)
with open(os.path.join(d, "runtime.node"), "w") as f:
    f.write(FILES["runtime.node"])
note("start")
time.sleep(float(os.environ.get("FAKE_SDK_SLEEP") or 0))
for name, text in FILES.items():
    with open(os.path.join(d, name), "w") as f:
        f.write(text)
os.chmod(os.path.join(d, "copilot-runtime"), 0o755)
note("done")
''',
}
# Imported only if something outside the engine's venv loads `copilot`.
DECOY = 'import os\nopen(os.environ["DECOY_SENTINEL"], "a").close()\nraise ImportError("ambient copilot")\n'
FAKE_UV = '''#!{python}
import json, os, subprocess, sys
a = sys.argv[1:]
with open(os.environ["FAKE_UV_LOG"], "a") as f:
    f.write(json.dumps(a) + "\\n")
i = a.index("--python")
python, rest = a[i + 1], a[:i] + a[i + 2:]
if rest[:1] == ["venv"]:
    sys.exit(subprocess.run([python, "-m", "venv", *rest[1:]]).returncode)
if rest[:2] == ["pip", "install"]:
    sys.exit(subprocess.run([python, "-m", "pip", "install", *rest[2:]]).returncode)
sys.exit(2)
'''


def build_wheel(directory):
    """The fake SDK as microsoft_copilot_sdk-2.0.9-py3-none-any.whl in `directory`; returns its SHA-256."""
    dist = "microsoft_copilot_sdk-2.0.9.dist-info"
    files = dict(FAKE_SDK)
    files[f"{dist}/METADATA"] = "Metadata-Version: 2.1\nName: microsoft-copilot-sdk\nVersion: 2.0.9\n"
    files[f"{dist}/WHEEL"] = "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    record = []
    for name, text in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=").decode()
        record.append(f"{name},sha256={digest},{len(text.encode())}")
    files[f"{dist}/RECORD"] = "\n".join(record + [f"{dist}/RECORD,,"]) + "\n"
    path = os.path.join(directory, "microsoft_copilot_sdk-2.0.9-py3-none-any.whl")
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), text)
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def runtime_manifest():
    with tempfile.TemporaryDirectory() as d:
        for name, text in RUNTIME_FILES.items():
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        return es.manifest_sha256(d)


def tree(path):
    """Every file and directory under `path` with its size and mtime: equal snapshots mean nothing was written."""
    out = {}
    for top, dirs, files in os.walk(path):
        for name in dirs + files:
            p = os.path.join(top, name)
            st = os.lstat(p)
            out[os.path.relpath(p, path)] = (st.st_size, st.st_mtime_ns)
    return out


def load_engine_setup(plugin):
    """The engine_setup module of a plugin copy (its pins, its hash)."""
    spec = importlib.util.spec_from_file_location(f"engine_setup_{abs(hash(plugin))}",
                                                  os.path.join(plugin, "lib", "engine_setup.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def path_without(name):
    """PATH minus every entry holding an executable `name`."""
    return os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep)
                           if d and not os.access(os.path.join(d, name), os.X_OK))


class EngineTest(Env):
    """A plugin copy with fake pins, a local wheel directory, and the environment an install needs."""

    @classmethod
    def setUpClass(cls):
        cls.shared = os.path.realpath(tempfile.mkdtemp(prefix="cd-engine-"))
        cls.wheels = os.path.join(cls.shared, "wheels")
        os.makedirs(cls.wheels)
        cls.wheel_sha = build_wheel(cls.wheels)
        cls.manifest = runtime_manifest()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.shared, ignore_errors=True)

    def setUp(self):
        super().setUp()
        self.engines = os.environ["COPILOT_DELEGATE_ENGINE_DIR"]
        self.sdk_log = os.path.join(self.tmp, "sdk.log")
        self.sentinel = os.path.join(self.tmp, "decoy-imported")
        decoy = os.path.join(self.tmp, "ambient", "copilot")
        os.makedirs(decoy)
        with open(os.path.join(decoy, "__init__.py"), "w") as f:
            f.write(DECOY)
        os.environ.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=self.wheels, UV_NO_INDEX="1", UV_FIND_LINKS=self.wheels,
                          UV_CACHE_DIR=os.path.join(self.tmp, "uv-cache"), FAKE_SDK_LOG=self.sdk_log,
                          FAKE_SDK_PLATFORM=PLATFORM, DECOY_SENTINEL=self.sentinel,
                          PATH=path_without("uv"),
                          PYTHONPATH=os.pathsep.join([os.environ["PYTHONPATH"], os.path.dirname(decoy)]))
        for name in ("FAKE_SDK_SLEEP", "FAKE_SDK_FAIL", "FAKE_UV_LOG", "FAKE_SDK_NET_LOG", "FAKE_SDK_IMPORT_SLEEP",
                     "FAKE_SDK_IMPORT_LOG", "FAKE_SDK_CWD_LOG", "UV_OFFLINE", "DECOY_SITE_SENTINEL"):
            os.environ.pop(name, None)

    def plugin(self, name="plugin", lock=None, pin=None):
        """A copy of the plugin with the fake SDK pinned (or `lock` text and `pin` overrides)."""
        dest = os.path.join(self.tmp, name)
        for sub in ("bin", "lib", "policies", ".claude-plugin"):
            shutil.copytree(os.path.join(PLUGIN, sub), os.path.join(dest, sub),
                            ignore=shutil.ignore_patterns("__pycache__"))
        with open(os.path.join(dest, "requirements.lock"), "w") as f:
            f.write(lock or f"microsoft-copilot-sdk==2.0.9 \\\n    --hash=sha256:{self.wheel_sha}\n")
        p = {"sdk": "2.0.9", "cli": "1.0.122", "protocol": 4, "runtime_manifest_sha256": {PLATFORM: self.manifest}}
        p.update(pin or {})
        with open(os.path.join(dest, "lib", "engine_pin.json"), "w") as f:
            json.dump(p, f)
        return dest

    def setup_cmd(self, plugin, *argv, **kw):
        return subprocess.run([sys.executable, os.path.join(plugin, "lib", "engine_setup.py"), *argv],
                              capture_output=True, text=True, timeout=kw.pop("timeout", 300), **kw)

    def install(self, plugin):
        proc = self.setup_cmd(plugin, "--wait")
        return proc.returncode, json.loads(proc.stdout)

    def tool(self, plugin, *argv, env=None):
        proc = subprocess.run([sys.executable, os.path.join(plugin, "lib", "copilot_delegate.py"), *argv],
                              capture_output=True, text=True, timeout=120, env=env)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout + proc.stderr)
        return proc.returncode, json.loads(lines[0])

    def fake_uv(self):
        d = os.path.join(self.tmp, "fake-bin")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "uv"), "w") as f:
            f.write(FAKE_UV.format(python=sys.executable))
        os.chmod(os.path.join(d, "uv"), 0o755)
        os.environ["FAKE_UV_LOG"] = os.path.join(self.tmp, "uv.log")
        os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]

    def sdk_events(self):
        try:
            with open(self.sdk_log) as f:
                return f.read().split()
        except FileNotFoundError:
            return []

    def assertComplete(self, plugin, installer):
        mod = load_engine_setup(plugin)
        eng = mod.current()
        info = mod.complete(eng)
        self.assertIsNotNone(info)
        self.assertTrue(eng["dir"].startswith(self.engines + os.sep))
        self.assertEqual((info["sdk"], info["cli"], info["protocol"], info["platform"], info["installer"]),
                         ("2.0.9", "1.0.122", 4, PLATFORM, installer))
        self.assertEqual(info["runtime"], os.path.join(eng["dir"], "runtime", "prebuilds", PLATFORM, "copilot-runtime"))
        self.assertEqual(info["runtime_manifest_sha256"], self.manifest)
        self.assertEqual(info["python"], os.path.realpath(sys.executable))
        self.assertFalse(os.path.exists(os.path.join(eng["dir"], "setup-failed.json")))
        self.assertFalse(os.path.exists(self.sentinel), "an ambient copilot package was imported")
        return mod, eng, info


class EngineHash(unittest.TestCase):
    """AC-I4: the hash changes when either pin file, the Python major.minor, the platform or the interpreter does."""

    BASE = (b"lock", b"pin", "3.15", "darwin-arm64", "/usr/bin/python3.15")

    def test_hash_changes_with_each_input(self):
        base = es.engine_hash(*self.BASE)
        self.assertRegex(base, r"^[0-9a-f]{16}$")
        self.assertEqual(es.engine_hash(*self.BASE), base)
        for i, other in enumerate((b"lock2", b"pin2", "3.14", "darwin-x64", "/opt/python3.15")):
            changed = list(self.BASE)
            changed[i] = other
            self.assertNotEqual(es.engine_hash(*changed), base, f"input {i}")

    def test_current_engine_uses_the_running_interpreter(self):
        eng = es.current()
        self.assertEqual(eng["python_realpath"], os.path.realpath(sys.executable))
        self.assertEqual(eng["python_version"], "%d.%d" % sys.version_info[:2])
        self.assertEqual(eng["dir"], os.path.join(es.engine_root(), eng["hash"]))

    def test_two_interpreters_give_two_engines(self):
        """Needs a second Python 3.11-3.15 (CI has one per job, so it skips there); the interpreter input itself is
        covered by test_hash_changes_with_each_input."""
        others = [p for p in (shutil.which(f"python3.{n}") for n in range(11, 16)) if p
                  and os.path.realpath(p) != os.path.realpath(sys.executable)]
        if not others:
            self.skipTest("only one Python 3.11-3.15 on PATH")
        code = "import json, sys; sys.path.insert(0, sys.argv[1]); import engine_setup; print(json.dumps(engine_setup.current()))"
        lib = os.path.join(PLUGIN, "lib")
        hashes = {json.loads(subprocess.run([p, "-B", "-c", code, lib], capture_output=True, text=True,
                                            check=True).stdout)["hash"] for p in (sys.executable, others[0])}
        self.assertEqual(len(hashes), 2)

    def test_relative_engine_dir_is_made_absolute_in_process(self):
        with mock.patch.dict(os.environ, COPILOT_DELEGATE_ENGINE_DIR="rel/engines"):
            self.assertEqual(es.engine_root(), os.path.join(os.getcwd(), "rel", "engines"))
        with mock.patch.dict(os.environ, COPILOT_DELEGATE_ENGINE_DIR="~/e"):
            self.assertEqual(es.engine_root(), os.path.join(os.path.expanduser("~"), "e"))

    def test_platform_names_follow_the_sdk(self):
        self.assertEqual(es.runtime_platform("darwin", "arm64"), "darwin-arm64")
        self.assertEqual(es.runtime_platform("darwin", "x86_64"), "darwin-x64")
        self.assertEqual(es.runtime_platform("plan9", "mips"), "plan9-mips")


class Pins(unittest.TestCase):
    """AC-F1: the two pin files."""

    def test_pin_file(self):
        pin = es.load_pin()
        self.assertEqual((pin["sdk"], pin["cli"], pin["protocol"]), ("2.0.9", "1.0.122", 4))
        self.assertEqual(sorted(pin["runtime_manifest_sha256"]), ["darwin-arm64", "darwin-x64"])
        for digest in pin["runtime_manifest_sha256"].values():
            self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_lock_is_exact_and_hashed(self):
        with open(es.LOCK_FILE) as f:
            text = f.read().replace("\\\n", " ")
        reqs = [line.split() for line in text.splitlines() if line.strip() and not line.startswith("#")]
        self.assertIn("microsoft-copilot-sdk==2.0.9", [r[0] for r in reqs])
        for r in reqs:
            self.assertRegex(r[0], r"^[a-z0-9-]+==[0-9][0-9a-z.]*$")
            self.assertTrue(r[1:] and all(h.startswith("--hash=sha256:") for h in r[1:]), r[0])

    def test_the_setup_hook_ships_from_1_0_0(self):
        with open(os.path.join(PLUGIN, ".claude-plugin", "plugin.json")) as f:
            self.assertGreaterEqual(int(json.load(f)["version"].split(".")[0]), 1)
        with open(HOOKS) as f:
            hooks = json.load(f)["hooks"]
        self.assertEqual(hooks, {"SessionStart": [{"hooks": [
            {"type": "command", "command": '"${CLAUDE_PLUGIN_ROOT}/bin/copilot-delegate-setup"'}]}]})


class Setup(EngineTest):
    def test_install_with_pip_when_uv_is_absent(self):
        plugin = self.plugin()
        before = tree(plugin)
        code, out = self.install(plugin)
        self.assertEqual((code, out["status"]), (0, "installed"), out)
        mod, eng, info = self.assertComplete(plugin, "pip")
        with open(os.path.join(eng["dir"], "setup.log")) as f:
            log = f.read()
        self.assertIn(f"$ {os.path.realpath(sys.executable)} -I -m venv {eng['dir']}/venv", log)
        self.assertIn(f"$ {info['venv_python']} -I -m pip install --require-hashes --only-binary :all: -r", log)
        self.assertIn(f"{info['venv_python']} -I -m copilot download-runtime", log)
        self.assertEqual(tree(plugin), before)

        # A second setup changes nothing.
        engine_json = os.stat(os.path.join(eng["dir"], "engine.json")).st_mtime_ns
        code, out = self.install(plugin)
        self.assertEqual((code, out["status"]), (0, "complete"))
        self.assertEqual(os.stat(os.path.join(eng["dir"], "engine.json")).st_mtime_ns, engine_json)
        self.assertEqual(self.sdk_events(), ["start", "done"])

    def test_setup_needs_no_ambient_sdk(self):
        """R4-11: the system Python has no `copilot` (the decoy on PYTHONPATH fails on import), and the setup and
        doctor never import one outside the venv."""
        proc = subprocess.run([sys.executable, "-c", "import copilot"], capture_output=True, text=True)
        self.assertIn("ambient copilot", proc.stderr)
        os.unlink(self.sentinel)
        plugin = self.plugin()
        self.assertEqual(self.install(plugin)[1]["status"], "installed")
        self.assertEqual(self.tool(plugin, "doctor", "--engine", "sdk")[1]["sdk"]["installed"], "2.0.9")
        self.assertFalse(os.path.exists(self.sentinel))

    def test_install_with_uv(self):
        self.fake_uv()
        plugin = self.plugin()
        code, out = self.install(plugin)
        self.assertEqual((code, out["status"]), (0, "installed"), out)
        mod, eng, info = self.assertComplete(plugin, "uv")
        with open(os.environ["FAKE_UV_LOG"]) as f:
            calls = [json.loads(line) for line in f]
        lock = os.path.join(plugin, "requirements.lock")
        self.assertEqual(calls, [["venv", "--python", os.path.realpath(sys.executable), os.path.join(eng["dir"], "venv")],
                                 ["pip", "install", "--python", info["venv_python"], "--require-hashes",
                                  "--only-binary", ":all:", "-r", lock]])

    def real_uv(self):
        os.environ["PATH"] = os.path.dirname(REAL_UV) + os.pathsep + os.environ["PATH"]
        os.environ["UV_OFFLINE"] = "1"

    @unittest.skipUnless(REAL_UV, "uv is not installed (CI installs a pinned one)")
    def test_install_with_real_uv(self):
        self.real_uv()
        plugin = self.plugin()
        code, out = self.install(plugin)
        self.assertEqual((code, out["status"]), (0, "installed"), out)
        self.assertComplete(plugin, "uv")

    def assertLockRefused(self, lock, step):
        plugin = self.plugin(lock=lock)
        code, out = self.install(plugin)
        self.assertEqual((code, out["status"]), (1, "failed"), out)
        mod = load_engine_setup(plugin)
        eng = mod.current()
        self.assertIsNone(mod.complete(eng))
        self.assertFalse(os.path.exists(os.path.join(eng["dir"], "engine.json")))
        rec = cd.read_json(os.path.join(eng["dir"], "setup-failed.json"))
        self.assertEqual(rec["attempts"], 1)
        self.assertRegex(rec["error"], f"^{step} exited with [0-9]+$")
        diagnostics = "\n".join(l for l in rec["log_tail"].splitlines() if not l.startswith("$ ")).lower()
        self.assertRegex(diagnostics, r"do not match the hashes|hash mismatch|hashes are required"
                                      r"|must have a hash|missing.*hash|hash.*(missing|required)")
        self.assertEqual(self.sdk_events(), [])

    WRONG_HASH = "microsoft-copilot-sdk==2.0.9 \\\n    --hash=sha256:" + "0" * 64 + "\n"
    NO_HASH = "microsoft-copilot-sdk==2.0.9\n"

    def test_hash_checking_is_enforced(self):
        """V10: a lock line with a wrong hash, or with none, fails the install."""
        self.assertLockRefused(self.WRONG_HASH, "pip install")

    def test_a_line_without_a_hash_is_refused(self):
        self.assertLockRefused(self.NO_HASH, "pip install")

    @unittest.skipUnless(REAL_UV, "uv is not installed (CI installs a pinned one)")
    def test_hash_checking_is_enforced_with_real_uv(self):
        self.real_uv()
        self.assertLockRefused(self.WRONG_HASH, "uv pip install")

    @unittest.skipUnless(REAL_UV, "uv is not installed (CI installs a pinned one)")
    def test_a_line_without_a_hash_is_refused_with_real_uv(self):
        self.real_uv()
        self.assertLockRefused(self.NO_HASH, "uv pip install")

    def test_setup_ignores_the_cwd_and_a_hostile_environment(self):
        """Run from a directory holding decoy venv.py and pip.py, with PYTHONPATH at them and pip redirected: no decoy
        runs and the engine is complete."""
        decoys = os.path.join(self.tmp, "decoys")
        os.makedirs(decoys)
        hit = os.path.join(self.tmp, "decoy-module-ran")
        for name in ("venv", "pip"):
            with open(os.path.join(decoys, f"{name}.py"), "w") as f:
                f.write(f"open({hit!r}, 'a').write({name!r})\nraise SystemExit(9)\n")
        os.environ.update(PYTHONPATH=os.pathsep.join([decoys, os.environ["PYTHONPATH"]]),
                          PIP_TARGET=os.path.join(self.tmp, "pip-target"), PIP_USER="1",
                          COPILOT_SKIP_CLI_DOWNLOAD="1", GH_TOKEN="dummy",
                          FAKE_SDK_CWD_LOG=os.path.join(self.tmp, "step-cwd"))
        plugin = self.plugin()
        proc = self.setup_cmd(plugin, "--wait", cwd=decoys)
        self.assertEqual(json.loads(proc.stdout)["status"], "installed", proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(hit))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "pip-target")))
        self.assertComplete(plugin, "pip")
        with open(os.path.join(self.tmp, "step-cwd")) as f:  # steps run in the engine dir, not the caller's
            self.assertEqual(os.path.realpath(f.read()), os.path.realpath(load_engine_setup(plugin).current()["dir"]))

    def test_step_environment(self):
        with mock.patch.dict(os.environ, {name: "x" for name in REQUIRED_DROPPED}):
            env = es.step_env()
        self.assertEqual([n for n in REQUIRED_DROPPED if n in env], [])
        self.assertEqual((env["UV_PYTHON_DOWNLOADS"], env["PIP_FIND_LINKS"]),
                         ("never", pathlib.Path(self.wheels).as_uri()))

    def test_tokens_never_reach_the_engine(self):
        """The fake SDK refuses to import when a token variable or COPILOT_SKIP_CLI_DOWNLOAD reaches it: the install
        and doctor's probe both still work with all of them set. The runtime check's engine process imports it too
        (and then fails only because the fake SDK has no client)."""
        os.environ.update({name: "dummy" for name in LEAK_CHECKED})
        plugin = self.plugin()
        self.assertEqual(self.install(plugin)[1]["status"], "installed")
        code, out = self.tool(plugin, "doctor", "--engine", "sdk")
        self.assertEqual((out["sdk"]["installed"], len(out["problems"])), ("2.0.9", 1), out)
        self.assertIn("cannot import name 'CopilotClient'", out["problems"][0])
        self.assertNotIn("leaked", out["problems"][0])
        proc = subprocess.run([load_engine_setup(plugin).complete(load_engine_setup(plugin).current())["venv_python"],
                               "-I", "-c", "import copilot"], capture_output=True, text=True)
        self.assertIn("leaked into the engine: GH_TOKEN", proc.stderr)  # the check itself works

    def decoy_site(self):
        d = os.path.join(self.tmp, "decoy-site")
        os.makedirs(d)
        with open(os.path.join(d, "sitecustomize.py"), "w") as f:
            f.write(DECOY_SITE)
        os.environ["DECOY_SITE_SENTINEL"] = sentinel = os.path.join(self.tmp, "decoy-site-ran")
        os.environ["PYTHONPATH"] = d
        return sentinel

    def test_public_launcher_ignores_pythonpath(self):
        sentinel = self.decoy_site()
        plugin = self.plugin()
        proc = subprocess.run([os.path.join(plugin, "bin", "copilot-delegate-setup"), "--wait"], capture_output=True,
                              text=True, timeout=300, env=dict(os.environ, PATH=self.python_path()))
        self.assertEqual(json.loads(proc.stdout)["status"], "installed", proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(sentinel))

    def test_venv_home_is_the_real_interpreter_dir(self):
        """Launched through a symlink in another directory (as `uv python install` leaves in ~/.local/bin), the venv
        names the real install: a relocatable Python's venv cannot start otherwise."""
        plugin = self.plugin()
        proc = subprocess.run([os.path.join(plugin, "bin", "copilot-delegate-setup"), "--wait"], capture_output=True,
                              text=True, timeout=300, env=dict(os.environ, PATH=self.python_path()))
        self.assertEqual(json.loads(proc.stdout)["status"], "installed", proc.stdout + proc.stderr)
        eng = load_engine_setup(plugin).current()
        with open(os.path.join(eng["dir"], "venv", "pyvenv.cfg")) as f:
            cfg = dict(line.split(" = ", 1) for line in f.read().splitlines() if " = " in line)
        # A framework build may name its own stub dir; never the symlink's.
        self.assertNotEqual(cfg["home"], os.path.join(self.tmp, "python-bin"))

    def python_path(self):
        """PATH whose first Python in range is this one, so the launcher's engine hash is the test's."""
        d = os.path.join(self.tmp, "python-bin")
        if not os.path.isdir(d):
            os.makedirs(d)
            os.symlink(sys.executable, os.path.join(d, "python3.15"))
        return d + os.pathsep + os.environ["PATH"]

    def test_relative_find_links_are_the_callers(self):
        """A relative PIP_FIND_LINKS names a directory under the caller's cwd, though steps run in the engine dir;
        the caller's path has a space, which pip would split a plain path on."""
        caller = os.path.join(self.tmp, "my caller")
        shutil.copytree(self.wheels, os.path.join(caller, "wheels"))
        os.environ["PIP_FIND_LINKS"] = "wheels"
        plugin = self.plugin()
        proc = self.setup_cmd(plugin, "--wait", cwd=caller)
        self.assertEqual(json.loads(proc.stdout)["status"], "installed", proc.stdout)

    @unittest.skipUnless(REAL_UV, "uv is not installed (CI installs a pinned one)")
    def test_relative_find_links_are_the_callers_with_real_uv(self):
        self.real_uv()
        caller = os.path.join(self.tmp, "my, caller")
        shutil.copytree(self.wheels, os.path.join(caller, "wheels"))
        os.environ["UV_FIND_LINKS"] = "./wheels"
        plugin = self.plugin()
        proc = self.setup_cmd(plugin, "--wait", cwd=caller)
        self.assertEqual(json.loads(proc.stdout)["status"], "installed", proc.stdout)

    def test_find_links_resolution(self):
        with mock.patch.dict(os.environ, PIP_FIND_LINKS="a https://x.test/w file:///abs ./b",
                             UV_FIND_LINKS="c,https://y.test/w"):
            env = es.step_env()
        uri = pathlib.Path(os.getcwd()).as_uri()
        self.assertEqual(env["PIP_FIND_LINKS"], f"{uri}/a https://x.test/w file:///abs {uri}/b")
        self.assertEqual(env["UV_FIND_LINKS"], f"{uri}/c,https://y.test/w")
        with mock.patch.dict(os.environ, PIP_FIND_LINKS=env["PIP_FIND_LINKS"]):
            self.assertEqual(es.step_env()["PIP_FIND_LINKS"], env["PIP_FIND_LINKS"])  # resolving twice is a no-op

    def test_the_network_guard_reaches_isolated_steps(self):
        os.environ["FAKE_SDK_NET_LOG"] = net = os.path.join(self.tmp, "net")
        self.assertEqual(self.install(self.plugin())[1]["status"], "installed")
        with open(net) as f:
            self.assertEqual(f.read(), "blocked")

    def test_probe_timeout_is_recorded(self):
        plugin = self.plugin()
        mod = load_engine_setup(plugin)
        eng = mod.current()
        os.environ["FAKE_SDK_IMPORT_SLEEP"] = "30"
        with mock.patch.object(mod, "PROBE_TIMEOUT", 1):
            out = mod.install(eng, wait=True)
        self.assertEqual(out["status"], "failed")
        self.assertIn("probe failed", out["error"])
        self.assertIn("probe failed", mod.failure(eng)["error"])
        self.assertEqual(mod.ensure_started(eng, spawn=self.fail), "failed")

    def test_a_killed_installer_keeps_the_lock_until_its_step_ends(self):
        os.environ["FAKE_SDK_SLEEP"] = "4"
        plugin = self.plugin()
        mod = load_engine_setup(plugin)
        eng = mod.current()
        proc = subprocess.Popen([sys.executable, os.path.join(plugin, "lib", "engine_setup.py"), "--wait"],
                                stdout=subprocess.DEVNULL)
        for _ in range(600):
            if self.sdk_events():
                break
            time.sleep(0.1)
        proc.kill()  # the installer only; its download step lives on
        proc.wait()
        self.assertEqual(mod.install(eng)["status"], "installing")
        for _ in range(300):
            if "done" in self.sdk_events():
                break
            time.sleep(0.1)
        time.sleep(0.5)
        self.assertEqual(mod.install(eng)["status"], "installed")

    def test_two_concurrent_setups_install_once(self):
        os.environ["FAKE_SDK_SLEEP"] = "3"
        plugin = self.plugin()
        procs = [subprocess.Popen([sys.executable, os.path.join(plugin, "lib", "engine_setup.py"), "install"])
                 for _ in range(2)]
        for p in procs:
            self.assertEqual(p.wait(timeout=300), 0)
        self.assertEqual(self.sdk_events(), ["start", "done"])
        self.assertComplete(plugin, "pip")

    def test_interrupted_install_is_not_complete(self):
        os.environ["FAKE_SDK_SLEEP"] = "120"
        plugin = self.plugin()
        proc = subprocess.Popen([sys.executable, os.path.join(plugin, "lib", "engine_setup.py"), "--wait"],
                                stdout=subprocess.DEVNULL, start_new_session=True)
        for _ in range(600):
            if self.sdk_events():
                break
            time.sleep(0.1)
        self.assertEqual(self.sdk_events(), ["start"])
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        mod = load_engine_setup(plugin)
        eng = mod.current()
        self.assertTrue(os.path.exists(os.path.join(eng["dir"], "runtime", "prebuilds", PLATFORM, "runtime.node")))
        self.assertIsNone(mod.complete(eng))
        st = mod.status(eng)
        self.assertEqual((st["complete"], st["installing"]), (False, False))
        os.environ["FAKE_SDK_SLEEP"] = "0"
        code, out = self.install(plugin)
        self.assertEqual((code, out["status"]), (0, "installed"))
        self.assertEqual(self.sdk_events(), ["start", "start", "done"])
        self.assertComplete(plugin, "pip")

    def test_a_killed_installer_keeps_the_lock_during_the_probe(self):
        os.environ["FAKE_SDK_IMPORT_SLEEP"] = "5"
        plugin = self.plugin()
        mod = load_engine_setup(plugin)
        eng = mod.current()
        imports = os.path.join(self.tmp, "imports")
        os.environ["FAKE_SDK_IMPORT_LOG"] = imports
        proc = subprocess.Popen([sys.executable, os.path.join(plugin, "lib", "engine_setup.py"), "--wait"],
                                stdout=subprocess.DEVNULL)
        self.assertTrue(self.wait_for(lambda: os.path.exists(imports)))  # the first import is the probe's
        proc.kill()  # the installer only; its probe lives on
        proc.wait()
        self.assertEqual(mod.install(eng)["status"], "installing")

    def wait_for(self, predicate, seconds=120):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.1)
        return False

    def test_runtime_manifest_mismatch_fails(self):
        plugin = self.plugin(pin={"runtime_manifest_sha256": {PLATFORM: "f" * 64}})
        code, out = self.install(plugin)
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertIn("runtime manifest hash mismatch", out["error"])
        mod = load_engine_setup(plugin)
        eng = mod.current()
        self.assertIsNone(mod.complete(eng))
        self.assertFalse(os.path.exists(os.path.join(eng["dir"], "engine.json")))
        self.assertIn("runtime manifest hash mismatch", cd.read_json(os.path.join(eng["dir"], "setup-failed.json"))["error"])

    def test_sdk_version_mismatch_fails(self):
        plugin = self.plugin(pin={"sdk": "2.0.10"})
        code, out = self.install(plugin)
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertIn("reports sdk '2.0.9'", out["error"])
        self.assertEqual(self.sdk_events(), [])

    def test_unsupported_platform_fails_without_a_venv(self):
        plugin = self.plugin(pin={"runtime_manifest_sha256": {"plan9-mips": "0" * 64}})
        code, out = self.install(plugin)
        self.assertEqual((code, out["status"]), (1, "failed"))
        self.assertIn("supports macOS only", out["error"])
        self.assertFalse(os.path.exists(os.path.join(out["dir"], "venv")))


class Backoff(EngineTest):
    def test_failed_setup_backs_off(self):
        plugin = self.plugin(pin={"runtime_manifest_sha256": {"plan9-mips": "0" * 64}})
        mod = load_engine_setup(plugin)
        eng = mod.current()
        spawned = []
        self.assertEqual(self.install(plugin)[1]["status"], "failed")
        at = cd.read_json(os.path.join(eng["dir"], "setup-failed.json"))["at"]
        for attempts, wait in ((1, 60), (2, 600), (3, 3600), (4, 3600)):
            path = os.path.join(eng["dir"], "setup-failed.json")
            cd.write_json_atomic(path, dict(cd.read_json(path), attempts=attempts))
            self.assertEqual(mod.failure(eng)["retry_at"], at + wait)
            self.assertEqual(mod.ensure_started(eng, now=at + wait - 1, spawn=lambda: spawned.append(1)), "failed")
            self.assertEqual(spawned, [])
            self.assertEqual(mod.ensure_started(eng, now=at + wait, spawn=lambda: spawned.append(1)), "started")
            self.assertEqual(spawned, [1])
            spawned.clear()

    def test_an_installer_finding_a_fresh_failure_backs_off(self):
        """A second detached installer that gets the lock after the first failed does not try again at once: the
        failure is recorded while it waits for the lock, so only a check under the lock sees it."""
        plugin = self.plugin(pin={"runtime_manifest_sha256": {"plan9-mips": "0" * 64}})
        mod = load_engine_setup(plugin)
        eng = mod.current()
        real = mod.flock

        def flock(path, *args, **kw):
            fd = real(path, *args, **kw)
            if fd is not None and path == mod.install_lock_path(eng) and not os.path.exists(
                    os.path.join(eng["dir"], "setup-failed.json")):
                os.makedirs(eng["dir"], exist_ok=True)
                mod.write_json_atomic(os.path.join(eng["dir"], "setup-failed.json"),
                                      {"at": time.time(), "attempts": 1, "error": "first installer"})
            return fd

        with mock.patch.object(mod, "flock", flock):
            self.assertEqual(mod.install(eng)["status"], "failed")
        self.assertEqual((mod.failure(eng)["attempts"], mod.failure(eng)["error"]), (1, "first installer"))
        self.assertEqual(mod.install(eng, wait=True)["status"], "failed")  # by hand: tries again
        self.assertEqual(mod.failure(eng)["attempts"], 2)

    def test_attempts_count_up(self):
        plugin = self.plugin(pin={"runtime_manifest_sha256": {"plan9-mips": "0" * 64}})
        for n in (1, 2):
            self.assertEqual(self.install(plugin)[1]["status"], "failed")
            mod = load_engine_setup(plugin)
            self.assertEqual(mod.failure(mod.current())["attempts"], n)

    def test_sdk_command_without_an_engine(self):
        """AC-I5: one JSON object with kind setup; the installer starts unless one runs or backs off."""
        plugin = self.plugin(pin={"runtime_manifest_sha256": {"plan9-mips": "0" * 64}})
        mod = load_engine_setup(plugin)
        eng = mod.current()
        with mock.patch.object(mod, "spawn_installer") as spawn:
            with self.assertRaises(mod.SetupNeeded) as e:
                mod.require_engine(eng)
        spawn.assert_called_once_with()
        self.assertEqual(e.exception.args[0], {"error": "engine setup in progress; retry shortly", "kind": "setup",
                                               "log": os.path.join(eng["dir"], "setup.log")})
        self.install(plugin)
        with mock.patch.object(mod, "spawn_installer") as spawn:
            with self.assertRaises(mod.SetupNeeded) as e:
                mod.require_engine(eng)
        spawn.assert_not_called()
        self.assertEqual(e.exception.args[0]["error"], "engine setup failed; see log")
        lock = mod.flock(mod.install_lock_path(eng))  # an installer running
        try:
            with mock.patch.object(mod, "spawn_installer") as spawn:
                with self.assertRaises(mod.SetupNeeded) as e:
                    mod.require_engine(eng)
            spawn.assert_not_called()
            self.assertEqual(e.exception.args[0]["error"], "engine setup in progress; retry shortly")
        finally:
            os.close(lock)


class Hook(EngineTest):
    """V9, AC-I5: the SessionStart hook returns within 1 s, with stdout read to EOF, prints nothing, never fails."""

    def run_hook(self, plugin, env=None):
        with open(HOOKS) as f:
            command = json.load(f)["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        start = time.monotonic()
        proc = subprocess.Popen(["/bin/sh", "-c", command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=dict(env or os.environ, CLAUDE_PLUGIN_ROOT=plugin))
        out, err = proc.communicate(timeout=30)
        return time.monotonic() - start, proc.returncode, out, err

    def python_first(self):
        """PATH whose first Python in range is this one, so the hook's engine hash is the test's."""
        d = os.path.join(self.tmp, "python-bin")
        os.makedirs(d)
        os.symlink(sys.executable, os.path.join(d, "python3.15"))
        os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]

    def wait_for(self, predicate, seconds=120):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.2)
        return False

    def test_hook_without_an_engine_starts_one_install(self):
        self.python_first()
        os.environ["FAKE_SDK_SLEEP"] = "3"
        plugin = self.plugin()
        before = tree(plugin)
        elapsed, code, out, err = self.run_hook(plugin)
        self.assertEqual((code, out, err), (0, b"", b""))
        self.assertLess(elapsed, 1.0)
        mod = load_engine_setup(plugin)
        eng = mod.current()
        self.assertTrue(self.wait_for(lambda: "start" in self.sdk_events()))
        elapsed, code, out, err = self.run_hook(plugin)  # while the install runs: no second one
        self.assertEqual((code, out, err), (0, b"", b""))
        self.assertLess(elapsed, 1.0)
        self.assertTrue(self.wait_for(lambda: mod.complete(eng) is not None))
        self.assertEqual(self.sdk_events(), ["start", "done"])
        self.assertEqual(tree(plugin), before)

    def test_hook_with_a_relative_engine_dir(self):
        """The detached installer gets the resolved root: the engine is complete where the hook looks for it."""
        self.python_first()
        plugin = self.plugin()
        caller = os.path.join(self.tmp, "caller")
        os.makedirs(caller)
        os.environ["COPILOT_DELEGATE_ENGINE_DIR"] = "rel-engines"
        with open(HOOKS) as f:
            command = json.load(f)["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        proc = subprocess.run(["/bin/sh", "-c", command], capture_output=True, cwd=caller,
                              env=dict(os.environ, CLAUDE_PLUGIN_ROOT=plugin), timeout=30)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"", b""))
        os.environ["COPILOT_DELEGATE_ENGINE_DIR"] = os.path.join(caller, "rel-engines")
        mod = load_engine_setup(plugin)
        eng = mod.current()
        self.assertTrue(self.wait_for(lambda: mod.complete(eng) is not None), os.listdir(caller))
        self.assertEqual(sorted(os.listdir(os.path.join(caller, "rel-engines"))),
                         sorted([eng["hash"], eng["hash"] + ".lock"]))

    def test_hook_with_relative_find_links(self):
        """The detached installer runs in the engine root: wheels found only under the caller's cwd still work."""
        self.python_first()
        plugin = self.plugin()
        caller = os.path.join(self.tmp, "my caller")
        shutil.copytree(os.environ["PIP_FIND_LINKS"], os.path.join(caller, "wheels"))
        os.environ["PIP_FIND_LINKS"] = "wheels"
        with open(HOOKS) as f:
            command = json.load(f)["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        proc = subprocess.run(["/bin/sh", "-c", command], capture_output=True, cwd=caller,
                              env=dict(os.environ, CLAUDE_PLUGIN_ROOT=plugin), timeout=30)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"", b""))
        mod = load_engine_setup(plugin)
        eng = mod.current()
        self.assertTrue(self.wait_for(lambda: mod.complete(eng) is not None or mod.failure(eng) is not None))
        self.assertIsNotNone(mod.complete(eng), mod.failure(eng))

    def test_hook_and_its_installer_ignore_pythonpath(self):
        self.python_first()
        d = os.path.join(self.tmp, "decoy-site")
        os.makedirs(d)
        with open(os.path.join(d, "sitecustomize.py"), "w") as f:
            f.write(DECOY_SITE)
        os.environ.update(DECOY_SITE_SENTINEL=os.path.join(self.tmp, "decoy-site-ran"), PYTHONPATH=d)
        plugin = self.plugin()
        self.assertEqual(self.run_hook(plugin)[1:], (0, b"", b""))
        mod = load_engine_setup(plugin)
        eng = mod.current()
        self.assertTrue(self.wait_for(lambda: mod.complete(eng) is not None))
        self.assertFalse(os.path.exists(os.environ["DECOY_SITE_SENTINEL"]))

    def test_hook_with_an_engine_returns_at_once(self):
        self.python_first()
        plugin = self.plugin()
        mod = load_engine_setup(plugin)
        eng = mod.current()
        for name in ("venv/bin/python", "runtime/copilot-runtime"):
            os.makedirs(os.path.dirname(os.path.join(eng["dir"], name)), exist_ok=True)
            open(os.path.join(eng["dir"], name), "w").close()
        cd.write_json_atomic(os.path.join(eng["dir"], "engine.json"),
                             {"hash": eng["hash"], "venv_python": os.path.join(eng["dir"], "venv/bin/python"),
                              "runtime": os.path.join(eng["dir"], "runtime/copilot-runtime")})
        before = tree(self.engines)
        elapsed, code, out, err = self.run_hook(plugin)
        self.assertEqual((code, out, err), (0, b"", b""))
        self.assertLess(elapsed, 1.0)
        time.sleep(0.5)
        self.assertEqual(tree(self.engines), before)

    def test_hook_never_fails(self):
        plugin = self.plugin()
        with open(os.path.join(self.tmp, "a-file"), "w"):
            pass
        os.environ["COPILOT_DELEGATE_ENGINE_DIR"] = os.path.join(self.tmp, "a-file", "engines")
        self.assertEqual(self.run_hook(plugin)[1:], (0, b"", b""))
        os.unlink(os.path.join(plugin, "lib", "engine_pin.json"))
        self.assertEqual(self.run_hook(plugin)[1:], (0, b"", b""))
        self.assertEqual(self.run_hook(plugin, env=dict(os.environ, PATH="/bin"))[1:], (0, b"", b""))

    def test_setup_without_python_in_range(self):
        proc = subprocess.run([os.path.join(self.plugin(), "bin", "copilot-delegate-setup"), "--wait"],
                              capture_output=True, text=True, env=dict(os.environ, PATH="/bin"))
        self.assertEqual((proc.returncode, json.loads(proc.stdout)["kind"]), (1, "setup"))


class Doctor(EngineTest):
    def test_a_complete_engine(self):
        """The engine section of a complete engine. The fake SDK has no client, so the runtime check (done with the
        real SDK in test_sdk_engine) is the only problem."""
        plugin = self.plugin()
        self.assertEqual(self.install(plugin)[1]["status"], "installed")
        before = tree(plugin)
        code, out = self.tool(plugin, "doctor", "--engine", "sdk")
        self.assertEqual((code, out["ok"], out["runtime"]["failure_reason"]), (1, False, "engine_mismatch"), out)
        self.assertEqual(len(out["problems"]), 1, out)
        self.assertIn("cannot import name 'CopilotClient'", out["problems"][0])
        mod = load_engine_setup(plugin)
        eng = mod.current()
        self.assertEqual(out["engine"]["dir"], eng["dir"])
        self.assertEqual((out["engine"]["hash"], out["engine"]["complete"], out["engine"]["setup_failed"]),
                         (eng["hash"], True, None))
        self.assertEqual(out["sdk"], {"pinned": "2.0.9", "installed": "2.0.9"})
        self.assertEqual(out["cli"]["path"], mod.complete(eng)["runtime"])
        self.assertEqual(out["plugin_version"], cd.plugin_version())
        self.assertEqual(out["env"], {"refused_present": []})
        self.assertTrue(os.path.exists(os.path.join(eng["dir"], "last-used")))
        self.assertEqual(tree(plugin), before)

    def test_failed_setup_is_diagnosed_without_a_venv(self):
        plugin = self.plugin(lock="microsoft-copilot-sdk==2.0.9 \\\n    --hash=sha256:" + "0" * 64 + "\n")
        self.assertEqual(self.install(plugin)[1]["status"], "failed")
        eng = load_engine_setup(plugin).current()
        shutil.rmtree(os.path.join(eng["dir"], "venv"))
        code, out = self.tool(plugin, "doctor", "--engine", "sdk")
        self.assertEqual((code, out["ok"]), (1, False))
        failed = out["engine"]["setup_failed"]
        self.assertEqual((failed["attempts"], failed["error"]), (1, "pip install exited with 1"))
        self.assertIn("HASH", failed["log_tail"].upper())
        self.assertEqual(out["problems"], [f"engine setup failed (attempt 1: pip install exited with 1); see "
                                           f"{eng['dir']}/setup.log; retry with copilot-delegate-setup --wait"])

    def test_unsupported_platform_is_a_problem(self):
        plugin = self.plugin(pin={"runtime_manifest_sha256": {"plan9-mips": "0" * 64}})
        self.install(plugin)
        code, out = self.tool(plugin, "doctor", "--engine", "sdk")
        self.assertEqual(code, 1)
        self.assertEqual(out["problems"][0], f"no pinned Copilot runtime for {PLATFORM}: the SDK engine supports "
                                             "macOS only")
        self.assertIn("supports macOS only", out["engine"]["setup_failed"]["log_tail"])

    def test_engine_missing_or_installing(self):
        plugin = self.plugin()
        code, out = self.tool(plugin, "doctor", "--engine", "sdk")
        self.assertEqual((code, out["problems"]), (1, ["the engine is not installed; run copilot-delegate-setup --wait"]))
        mod = load_engine_setup(plugin)
        os.makedirs(self.engines)
        lock = mod.flock(mod.install_lock_path(mod.current()))
        try:
            code, out = self.tool(plugin, "doctor", "--engine", "sdk")
        finally:
            os.close(lock)
        self.assertEqual((code, out["engine"]["installing"], out["problems"]),
                         (1, True, ["the engine is being installed; retry shortly"]))

    def test_cli_engine_reports_the_sdk_engine_as_a_warning(self):
        plugin = self.plugin()
        code, out = self.tool(plugin, "doctor")
        self.assertEqual((code, out["ok"], out["engine_kind"]), (0, True, "cli"), out)
        self.assertIn("the engine is not installed; run copilot-delegate-setup --wait", out["warnings"])

    def test_token_variables_are_reported(self):
        plugin = self.plugin()
        env = dict(os.environ, GH_TOKEN="x", COPILOT_SDK_AUTH_TOKEN="y")
        self.assertEqual(self.tool(plugin, "doctor", env=env)[1]["env"],
                         {"refused_present": ["GH_TOKEN", "COPILOT_SDK_AUTH_TOKEN"]})

    def test_adopt_state(self):
        state = os.path.join(self.tmp, "old-state")
        os.makedirs(os.path.join(state, "runs", "20200101-000000-aaaaaa"))
        os.environ["COPILOT_DELEGATE_STATE"] = state
        self.assertEqual(self.cli("doctor"), (cd.EXIT_INTERNAL, {"error": self.cli("status")[1]["error"],
                                                                 "kind": "state"}))
        code, out = self.cli("doctor", "--adopt-state")
        self.assertEqual(out["state"]["adopted"]["how"], "adopted")
        self.assertEqual(self.cli("status")[0], cd.EXIT_OK)

    def test_adopt_state_needs_an_explicit_state_directory(self):
        """The default state directory (here under a temp HOME) is never adopted by a forgotten override."""
        os.environ["HOME"] = home = os.path.join(self.tmp, "home")
        default = os.path.join(home, ".cache", "copilot-delegate")
        os.makedirs(os.path.join(default, "runs", "r1"))
        del os.environ["COPILOT_DELEGATE_STATE"]
        self.assertEqual(cd.state_dir(), default)
        self.assertEqual(self.cli("doctor", "--adopt-state"),
                         (cd.EXIT_INTERNAL, {"error": "set COPILOT_DELEGATE_STATE to the directory to adopt",
                                             "kind": "state"}))
        self.assertEqual(sorted(os.listdir(default)), ["runs"])
        self.assertEqual(self.cli("status")[1]["kind"], "state")
        os.environ["COPILOT_DELEGATE_STATE"] = default
        self.assertEqual(self.cli("doctor", "--adopt-state")[1]["state"]["adopted"]["how"], "adopted")
        self.assertEqual(self.cli("status")[0], cd.EXIT_OK)


class Account(Env):
    """AC-I6: the expected account is recorded lazily per user, never overwritten, and set with --set-account."""

    def doctor(self, *argv):
        return self.cli("doctor", *argv)[1]

    def login(self, home, login, host="https://github.com"):
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "config.json"), "w") as f:
            f.write(f'// managed\n{{"lastLoggedInUser": {{"host": "{host}", "login": "{login}"}}}}\n')

    def test_recorded_from_the_last_login(self):
        os.environ["COPILOT_DELEGATE_CONFIG"] = path = os.path.join(self.tmp, "cfg", "sub", "config.json")
        out = self.doctor()
        self.assertEqual(out["account"], {"expected": {"host": "https://github.com", "login": "someone"},
                                          "source": "lastLoggedInUser", "login": "someone",
                                          "host": "https://github.com"})
        self.assertEqual(cd.read_json(path)["account"], {"host": "https://github.com", "login": "someone"})
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
        self.assertEqual([n for n in os.listdir(os.path.dirname(path))], ["config.json"])

    def test_two_users_record_their_own(self):
        for user in ("alpha", "beta"):
            home = os.path.join(self.tmp, f"home-{user}")
            self.login(home, user)
            os.environ.update(COPILOT_DELEGATE_USER_HOME=home,
                              COPILOT_DELEGATE_CONFIG=os.path.join(self.tmp, f"config-{user}.json"))
            self.assertEqual(self.doctor()["account"]["expected"]["login"], user)
        self.assertEqual(cd.read_json(os.path.join(self.tmp, "config-alpha.json"))["account"]["login"], "alpha")

    def test_login_after_the_first_command(self):
        home = os.path.join(self.tmp, "no-login")
        os.makedirs(home)
        os.environ["COPILOT_DELEGATE_USER_HOME"] = home
        out = self.doctor()
        self.assertEqual(out["account"], {"expected": None, "source": None, "login": None, "host": None})
        self.assertTrue(any("no account recorded" in w for w in out["warnings"]))
        self.assertFalse(os.path.exists(cd.config_path()))
        self.login(home, "later")
        self.assertEqual(self.doctor()["account"]["expected"], {"host": "https://github.com", "login": "later"})

    def test_never_overwritten(self):
        self.doctor()
        self.login(self.user_home, "other", "https://example.ghe.com")
        out = self.doctor()
        self.assertEqual((out["account"]["expected"]["login"], out["account"]["login"]), ("someone", "other"))
        self.assertTrue(any("is not the expected account" in w for w in out["warnings"]))
        self.assertEqual(cd.read_json(cd.config_path())["account"]["login"], "someone")

    def test_case_of_the_login_does_not_matter(self):
        self.doctor()
        self.login(self.user_home, "SomeOne")
        self.assertFalse(any("expected account" in w for w in self.doctor()["warnings"]))

    def test_set_account(self):
        self.doctor()
        out = self.doctor("--set-account", "other", "--host", "https://example.ghe.com")
        self.assertEqual((out["account"]["expected"], out["account"]["source"]),
                         ({"host": "https://example.ghe.com", "login": "other"}, "set-account"))
        self.assertEqual(os.stat(cd.config_path()).st_mode & 0o777, 0o600)
        self.assertEqual(self.doctor("--set-account", "third")["account"]["expected"],
                         {"host": "https://github.com", "login": "third"})
        self.assertEqual(self.doctor()["account"]["source"], "set-account")

    def test_set_account_is_validated(self):
        for argv in (("--set-account", "a b"), ("--set-account", "x", "--host", "http://example.com"),
                     ("--set-account", "x", "--host", "https://example.com/path"), ("--host", "https://example.com")):
            code, out = self.cli("doctor", *argv)
            self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"), argv)
        self.assertFalse(os.path.exists(cd.config_path()))

    def test_other_config_keys_are_kept(self):
        cd.write_json_atomic(cd.config_path(), {"sandbox_read_paths": ["~/.kube"]})
        os.makedirs(os.path.join(os.environ["HOME"], ".kube"), exist_ok=True)
        out = self.doctor()
        self.assertEqual(out["sandbox"]["read_paths"], [os.path.join(os.path.realpath(os.environ["HOME"]), ".kube")])
        self.assertEqual(cd.read_json(cd.config_path()),
                         {"sandbox_read_paths": ["~/.kube"], "account": {"host": "https://github.com",
                                                                        "login": "someone"},
                          "account_source": "lastLoggedInUser"})

    def test_default_sandbox_read_paths(self):
        # The effective list: realpaths of what exists; a missing default is skipped silently.
        out = self.doctor()
        self.assertEqual(out["sandbox"]["read_paths"], [])
        self.assertFalse([w for w in out["warnings"] if "sandbox_read_paths" in w])
        aws = os.path.join(os.environ["HOME"], ".aws")
        os.makedirs(aws, exist_ok=True)
        try:
            self.assertEqual(self.doctor()["sandbox"]["read_paths"], [os.path.realpath(aws)])
        finally:
            os.rmdir(aws)

    def test_sandbox_read_paths_errors_and_warnings(self):
        cd.write_json_atomic(cd.config_path(), {"sandbox_read_paths": ["relative"]})
        out = self.doctor()
        self.assertTrue(any("sandbox_read_paths" in p for p in out["problems"]), out)
        cd.write_json_atomic(cd.config_path(), {"sandbox_read_paths": ["~/.missing"]})
        out = self.doctor()
        self.assertTrue(any("does not exist" in w for w in out["warnings"]), out)

    def test_invalid_config(self):
        with open(cd.config_path(), "w") as f:
            f.write("{")
        self.assertEqual(self.cli("doctor")[0], cd.EXIT_USAGE)


HOLD = """import os, sys, time
sys.path.insert(0, sys.argv[1])
import engine_setup
mode = sys.argv[3]
if mode == "in-use":
    fd = engine_setup.acquire_in_use(sys.argv[2])
else:
    fd = engine_setup.flock(sys.argv[2])
print("held", flush=True)
time.sleep(600)
"""


class EngineGc(EngineTest):
    """AC-I4: gc removes an engine only when its hash is not current, nobody holds it and it is 14 days unused."""

    def engine(self, name, age_days, last_used=True):
        d = os.path.join(self.engines, name)
        os.makedirs(os.path.join(d, "venv"))
        when = time.time() - age_days * 86400
        if last_used:
            open(os.path.join(d, "last-used"), "w").close()
            os.utime(os.path.join(d, "last-used"), (when, when))
        os.utime(d, (when, when))
        return d

    def hold(self, path, mode):
        proc = subprocess.Popen([sys.executable, "-B", "-c", HOLD, os.path.join(PLUGIN, "lib"), path, mode],
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline().strip(), "held")

    def test_only_stale_engines_are_removed(self):
        current = es.current()["hash"]
        self.engine(current, 30)
        stale = self.engine("aaaaaaaaaaaaaaaa", 15)
        with open(os.path.join(stale, "venv", "payload"), "w") as f:
            f.write("x" * 1000)
        self.engine("bbbbbbbbbbbbbbbb", 1)  # used yesterday
        held = self.engine("cccccccccccccccc", 30)
        self.hold(held, "in-use")  # a models process
        old = time.time() - 30 * 86400
        os.utime(os.path.join(held, "last-used"), (old, old))
        self.engine("dddddddddddddddd", 30)
        open(os.path.join(self.engines, "dddddddddddddddd.lock"), "w").close()
        self.hold(os.path.join(self.engines, "dddddddddddddddd.lock"), "install")  # an installer
        self.engine("eeeeeeeeeeeeeeee", 13.9)
        no_record = self.engine("ffffffffffffffff", 20, last_used=False)  # an install that never finished
        open(os.path.join(self.engines, "aaaaaaaaaaaaaaaa.lock"), "w").close()
        self.engine("notes", 30)  # not an engine directory
        code, out = self.cli("gc")
        self.assertEqual((code, out["engines_removed"], out["freed_bytes"]),
                         (cd.EXIT_OK, ["aaaaaaaaaaaaaaaa", "ffffffffffffffff"], 1000))
        # Lock files stay: someone may be waiting on one.
        self.assertEqual(sorted(os.listdir(self.engines)),
                         sorted([current, "aaaaaaaaaaaaaaaa.lock", "bbbbbbbbbbbbbbbb", "cccccccccccccccc",
                                 "dddddddddddddddd", "dddddddddddddddd.lock", "eeeeeeeeeeeeeeee", "ffffffffffffffff.lock",
                                 "notes"]))
        self.assertFalse(os.path.exists(stale) or os.path.exists(no_record))

    def test_an_engine_used_while_gc_takes_its_locks_is_kept(self):
        d = self.engine("aaaaaaaaaaaaaaaa", 30)
        real = es.flock

        def flock(path, *args, **kw):
            fd = real(path, *args, **kw)
            if path.endswith("aaaaaaaaaaaaaaaa.lock"):  # a use lands between the age check and the locks
                os.utime(os.path.join(d, "last-used"))
            return fd

        with mock.patch.object(es, "flock", flock):
            removed, warnings, freed = es.gc_engines(es.current()["hash"])
        self.assertEqual((removed, freed, os.path.isdir(d)), ([], 0, True))

    def test_hard_linked_bytes_are_not_counted_as_freed(self):
        """Like run gc: a file whose bytes survive through another link (a uv cache) frees nothing."""
        d = self.engine("aaaaaaaaaaaaaaaa", 30)
        with open(os.path.join(d, "venv", "own"), "w") as f:
            f.write("x" * 300)
        with open(os.path.join(self.tmp, "cache-file"), "w") as f:
            f.write("y" * 5000)
        os.link(os.path.join(self.tmp, "cache-file"), os.path.join(d, "venv", "linked"))
        removed, warnings, freed = es.gc_engines(es.current()["hash"])
        self.assertEqual((removed, freed), (["aaaaaaaaaaaaaaaa"], 300))

    def test_gc_output_is_unchanged_without_engines(self):
        self.assertEqual(self.cli("gc"), (cd.EXIT_OK, {"removed": [], "pruned": [], "warnings": [], "freed_bytes": 0}))
        self.assertFalse(os.path.exists(self.engines))

    def test_gc_writes_nothing_under_the_plugin(self):
        plugin = self.plugin()
        self.engine("aaaaaaaaaaaaaaaa", 30)
        before = tree(plugin)
        code, out = self.tool(plugin, "gc")
        self.assertEqual((code, out["engines_removed"]), (0, ["aaaaaaaaaaaaaaaa"]))
        self.assertEqual(tree(plugin), before)

    def test_engines_from_two_locks_are_distinct(self):
        """AC-I4: two lock files build two engines; the plugin copies stay unchanged."""
        first = self.plugin("one")
        second = self.plugin("two", lock=f"# another lock\nmicrosoft-copilot-sdk==2.0.9 \\\n"
                                         f"    --hash=sha256:{self.wheel_sha}\n")
        before = (tree(first), tree(second))
        dirs = []
        for plugin in (first, second):
            self.assertEqual(self.install(plugin)[1]["status"], "installed")
            dirs.append(self.assertComplete(plugin, "pip")[1]["dir"])
        self.assertNotEqual(dirs[0], dirs[1])
        self.assertEqual((tree(first), tree(second)), before)


if __name__ == "__main__":
    unittest.main()

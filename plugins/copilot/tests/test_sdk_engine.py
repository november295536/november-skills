"""Phase 2: the runtime bootstrap (lib/runtime_shim.py, lib/sdk_engine.py) and `models` / `doctor` on the SDK engine,
with the real SDK against tests/fake_runtime.py."""
from sdk_helpers import ACCOUNT, AUTH, SDK_ENGINE, SHIM, SdkEnv, cd, model, require_sdk, sdk_python

import ast

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers import Env

TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_SDK_AUTH_TOKEN")
FORWARDED = ["--headless", "--no-auto-update", "--stdio"]
# Over a call's timeout, measured inside the engine: the reply's write and the event loop's own latency.
HANG_MARGIN = 1.0


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Gates(SdkEnv):
    """Every gate fails closed before any session exists (AC-D2, AC-F3, AC-I6)."""

    def assertGate(self, reason, command="models", started=True, **changes):
        reply, _ = self.engine_request(command, **changes)
        self.assertEqual((reply["ok"], reply["failure_reason"]), (False, reason), reply)
        methods = self.methods()
        self.assertNotIn("session.create", methods)
        self.assertNotIn("session.resume", methods)
        self.assertNotIn("models.list", methods)
        self.assertEqual(bool(self.starts()), started)
        for start in self.starts():
            self.assertFalse(alive(start["pid"]), "the runtime outlived a failed gate")
        return reply

    def test_passes_with_the_expected_account(self):
        reply, _ = self.engine_request()
        self.assertEqual(reply, {"ok": True, "status": {"version": "1.0.122", "protocol": 4},
                                 "auth": {"is_authenticated": True, "auth_type": "user",
                                          "host": "https://github.com", "login": "someone"}})
        self.assertEqual(self.methods()[:3], ["connect", "status.get", "auth.getStatus"])
        self.assertNotIn("models.list", self.methods())

    def test_login_case_and_host_slash_do_not_matter(self):
        self.save_scenario(auth=dict(AUTH, login="SomeOne", host="https://github.com/"))
        self.assertTrue(self.engine_request()[0]["ok"])

    def test_wrong_login(self):
        self.save_scenario(auth=dict(AUTH, login="other"))
        self.assertIn("logged in as other", self.assertGate("account_mismatch")["error"])

    def test_wrong_host(self):
        self.save_scenario(auth=dict(AUTH, host="https://example.ghe.com"))
        self.assertGate("account_mismatch", command="models")

    def test_unauthenticated(self):
        self.save_scenario(auth={"isAuthenticated": False})
        self.assertIn("not logged in", self.assertGate("account_mismatch")["error"])

    def test_missing_login(self):
        self.save_scenario(auth={"isAuthenticated": True, "authType": "user", "host": "https://github.com"})
        self.assertIn("no login", self.assertGate("account_mismatch")["error"])

    def test_not_a_user_login(self):
        self.save_scenario(auth=dict(AUTH, authType="env"))
        self.assertGate("account_mismatch")

    def test_auth_status_error(self):
        self.save_scenario(auth="error")
        self.assertGate("account_mismatch")

    def test_wrong_runtime_version(self):
        self.save_scenario(status_version="1.0.999")
        self.assertIn("1.0.999", self.assertGate("engine_mismatch")["error"])
        self.assertNotIn("auth.getStatus", self.methods())

    def test_wrong_protocol_at_handshake(self):
        self.save_scenario(protocol=99)
        self.assertIn("protocol", self.assertGate("engine_mismatch")["error"])

    def test_wrong_protocol_in_status(self):
        self.save_scenario(status_protocol=3)
        self.assertGate("engine_mismatch")
        self.assertNotIn("auth.getStatus", self.methods())

    def test_wrong_sdk_version(self):
        reply = self.assertGate("engine_mismatch", started=False,
                                pin={"sdk": "9.9.9", "cli": "1.0.122", "protocol": 4})
        self.assertIn("9.9.9", reply["error"])

    def test_missing_runtime(self):
        self.assertGate("engine_mismatch", started=False, runtime=os.path.join(self.tmp, "no-runtime"))

    def test_each_token_variable_in_the_final_environment(self):
        """The engine re-checks the dict it hands the SDK: a token never reaches a spawned runtime."""
        for name in TOKEN_VARS:
            with self.subTest(name=name):
                home = os.path.join(self.tmp, "models-home")
                env = dict(cd.build_runtime_env([], home, self.tmp), **{name: "dummy"})
                reply = self.assertGate("account_mismatch", started=False, env=env)
                self.assertIn(name, reply["error"])

    def test_runtime_crash(self):
        self.save_scenario(exit_on="status.get")
        self.assertEqual(self.assertGate("copilot_error")["stage"], "status")

    def test_hangs_are_bounded(self):
        """M9: a runtime that stops answering at any stage, or at shutdown, ends the call within its timeout,
        stopping included, and the runtime is gone."""
        for method, stage in (("connect", "start"), ("auth.getStatus", "auth"), ("models.list", "models"),
                              ("runtime.shutdown", None)):
            with self.subTest(method=method):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                self.save_scenario(hang=method)
                # Timed inside the engine's process: the timeout bounds main(), not the interpreter's start-up or
                # the SDK import. The margin covers writing the reply. A real hang meets the subprocess timeout.
                reply, req, seconds = self.engine_request("models", timed=True, timeout=4)
                self.assertLess(seconds, 4 + HANG_MARGIN)
                if stage:
                    self.assertEqual((reply["failure_reason"], reply["stage"]), ("timeout", stage), reply)
                else:
                    self.assertTrue(reply["ok"], reply)
                for start in self.starts():
                    self.assertFalse(alive(start["pid"]))
                self.assertFalse(os.path.exists(os.path.join(os.path.dirname(req["pid_file"]), "runtime-env.json")))


class Shim(SdkEnv):
    """M1, G1: the runtime is started through lib/runtime_shim.py."""

    def test_own_session_pid_file_flags_and_stderr(self):
        self.save_scenario(stderr="runtime diagnostics\n")
        reply, req = self.engine_request()
        self.assertTrue(reply["ok"], reply)
        start, = self.starts()
        self.assertEqual((start["sid"], start["pgid"]), (start["pid"], start["pid"]))
        self.assertNotEqual(start["sid"], os.getsid(0))
        with open(req["pid_file"]) as f:
            self.assertEqual(int(f.read()), start["pid"])
        self.assertEqual(start["argv"], [self.runtime, *FORWARDED])
        self.assertEqual(start["cwd"], os.path.realpath(req["cwd"]))
        with open(req["stderr_log"]) as f:
            self.assertEqual(f.read(), "runtime diagnostics\n")  # the SDK's own stderr pipe sees EOF at once

    def test_shim_is_started_by_absolute_path_with_isolation(self):
        script = ("import json, sys; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[1]); "
                  "import sdk_engine; c = sdk_engine.make_client(json.load(sys.stdin)); conn = c._connection; "
                  "print(json.dumps([conn.path, list(conn.args), conn.working_directory, conn.base_directory]))")
        _, req = self.engine_request()
        proc = subprocess.run([self.python, "-I", "-c", script, os.path.dirname(SDK_ENGINE)], input=json.dumps(req),
                              capture_output=True, text=True, check=True)
        path, args, cwd, home = json.loads(proc.stdout)
        self.assertEqual(path, self.python)
        env_file = os.path.join(os.path.dirname(req["pid_file"]), "runtime-env.json")
        self.assertEqual(args, ["-I", SHIM, req["pid_file"], req["stderr_log"], env_file, self.runtime])
        self.assertEqual(stat.S_IMODE(os.stat(env_file).st_mode), 0o600)
        self.assertTrue(os.path.isabs(args[1]))
        self.assertEqual((cwd, home), (req["cwd"], req["home"]))

    def test_decoys_in_the_cwd_never_run(self):
        cwd = os.path.join(self.tmp, "decoys")
        sentinel = os.path.join(self.tmp, "decoy-ran")
        body = f"open({sentinel!r}, 'a').write(__file__ + '\\n')\n"
        for rel in ("runtime_shim.py", "lib/runtime_shim.py", "sdk_engine.py", "copilot/__init__.py",
                    "asyncio/__init__.py", "json/__init__.py"):
            path = os.path.join(cwd, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(body)
        reply, _ = self.engine_request(cwd=cwd)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(self.starts()[0]["cwd"], os.path.realpath(cwd))
        self.assertFalse(os.path.exists(sentinel))

    def test_the_network_guard_reaches_the_engine_python(self):
        """The engine's Python runs with -I (no PYTHONPATH), so the guard rides in the layered venv's .pth."""
        code = ("import socket\ntry:\n    socket.create_connection(('192.0.2.1', 9), timeout=1)\n    print('open')\n"
                "except AssertionError:\n    print('blocked')\nexcept OSError:\n    print('open')\n")
        out = subprocess.run([self.python, "-I", "-c", code], capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "blocked")


class RuntimeEnv(SdkEnv):
    """AC-C9, G1, R5-03, R6-11, R6-16: the runtime's exact environment."""

    EXPECTED = ("HOME", "USER", "PATH", "LANG", "TERM", "TMPDIR", "COPILOT_HOME", "NODE_DISABLE_COMPILE_CACHE",
                "AWS_PAGER", "GH_PAGER", "PAGER", "GH_PROMPT_DISABLED", "GH_NO_UPDATE_NOTIFIER", "COPILOT_BASH_PATH",
                "COPILOT_DISABLE_LOGIN_SHELL_ENV", "COPILOT_RUNTIME_PROCESS_FILE_LOGGING")

    def test_exact_environment_through_models(self):
        """Also with a C or empty locale, which makes a Python coerce LC_CTYPE (PEP 538) in the shim."""
        self.install_engine()
        os.environ.update({name: "dummy" for name in TOKEN_VARS})
        os.environ.update(AWS_SECRET_ACCESS_KEY="dummy", AWS_PROFILE="p", CDPATH="/", BASH_ENV="/x", ENV="/y",
                          PYTHONPATH="/z", COPILOT_ALLOW_ALL="1", GITHUB_COPILOT_API_TOKEN="dummy",
                          USER="someone-local", PATH=os.pathsep.join(["/usr/bin", "/bin", "relative/bin", ""]))
        os.environ.pop("LC_ALL", None)
        os.environ.pop("LC_CTYPE", None)
        for lang in ("C.UTF-8", "C", "", "POSIX"):
            with self.subTest(lang=lang):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                os.environ["LANG"] = lang
                self.assertExactEnv(lang)

    def assertExactEnv(self, lang):
        code, out = self.cli("models", "--refresh", "--engine", "sdk")
        self.assertEqual(code, cd.EXIT_OK, out)
        env = self.starts()[0]["env"]
        self.assertEqual(sorted(env), sorted(self.EXPECTED))
        home = os.path.join(self.state, "models-home")
        self.assertEqual({k: env[k] for k in self.EXPECTED if k not in ("TMPDIR",)}, {
            "HOME": os.environ["HOME"], "USER": "someone-local",
            "PATH": os.pathsep.join([os.path.join(cd.engine_setup.PLUGIN, "bin"), "/usr/bin", "/bin"]),
            "LANG": lang, "TERM": "xterm", "COPILOT_HOME": home, "NODE_DISABLE_COMPILE_CACHE": "1",
            "AWS_PAGER": "", "GH_PAGER": "cat", "PAGER": "cat", "GH_PROMPT_DISABLED": "1",
            "GH_NO_UPDATE_NOTIFIER": "1", "COPILOT_BASH_PATH": "/bin/bash", "COPILOT_DISABLE_LOGIN_SHELL_ENV": "1",
            "COPILOT_RUNTIME_PROCESS_FILE_LOGGING": "1"})
        self.assertTrue(env["TMPDIR"].startswith(os.path.join(self.state, "sdk-calls") + os.sep))
        self.assertFalse(os.path.exists(env["TMPDIR"]), "the call's directory is removed afterwards")


class BuildRuntimeEnv(Env):
    def test_path_drops_relative_and_in_root_entries(self):
        root = os.path.join(self.tmp, "repo")
        tmp = os.path.join(self.tmp, "run-tmp")
        link = os.path.join(self.tmp, "link-to-repo")
        for d in (root, tmp, os.path.join(root, "bin"), os.path.join(tmp, "bin")):
            os.makedirs(d, exist_ok=True)
        os.symlink(root, link)
        os.environ["PATH"] = os.pathsep.join(["/usr/bin", "", ".", "rel/bin", os.path.join(root, "bin"), root,
                                              os.path.join(tmp, "bin"), os.path.join(link, "bin"), "/bin",
                                              os.path.join(self.tmp, "repo-other")])
        env = cd.build_runtime_env([], os.path.join(self.tmp, "home"), tmp, roots=[root])
        self.assertEqual(env["PATH"].split(os.pathsep), [os.path.join(cd.engine_setup.PLUGIN, "bin"), "/usr/bin",
                                                         "/bin", os.path.join(self.tmp, "repo-other")])

    def test_passed_names_never_replace_the_wrappers_values(self):
        os.environ.update(COPILOT_HOME="/elsewhere", PAGER="less", COPILOT_BASH_PATH="/bin/zsh", AWS_PROFILE="p",
                          NODE_DISABLE_COMPILE_CACHE="0", COPILOT_DELEGATE_RUN="forged")
        env = cd.build_runtime_env(["COPILOT_HOME", "PAGER", "COPILOT_BASH_PATH", "AWS_PROFILE",
                                    "NODE_DISABLE_COMPILE_CACHE", "COPILOT_DELEGATE_RUN"], "/home-dir", "/tmp-dir")
        self.assertEqual((env["COPILOT_HOME"], env["PAGER"], env["COPILOT_BASH_PATH"], env["AWS_PROFILE"],
                          env["NODE_DISABLE_COMPILE_CACHE"]), ("/home-dir", "cat", "/bin/bash", "p", "0"))
        self.assertNotIn("COPILOT_DELEGATE_RUN", env)
        self.assertEqual(cd.build_runtime_env(["COPILOT_DELEGATE_RUN"], "/h", "/t", run_id="r1")["COPILOT_DELEGATE_RUN"],
                         "r1")

    def test_a_token_in_the_built_environment_is_refused(self):
        for name in TOKEN_VARS:
            os.environ[name] = "dummy"
            with self.subTest(name=name), self.assertRaises(cd.TokenInEnv):
                cd.build_runtime_env([name], "/h", "/t")


class EnvOptions(Env):
    """AC-C9, AC-D3, R6-17, R8-14: names refused in --env and policy `env` (exit 3), on every engine."""

    def run_with(self, *argv):
        return self.cli("run", "--model", "m", "--prompt-file", self.brief(), *argv)

    def policy(self, env):
        path = os.path.join(self.tmp, f"policy-{time.time_ns()}.json")
        with open(path, "w") as f:
            json.dump({"env": env}, f)
        return path

    def test_refused_names(self):
        for name in (*TOKEN_VARS, "COPILOT_ALLOW_ALL", "COPILOT_RUNTIME_PROCESS_FILE_LOGGING", "COPILOT_CLI_PATH",
                     "GITHUB_COPILOT_API_TOKEN", "GITHUB_COPILOT_INTEGRATION_ID", "CDPATH", "BASH_ENV", "ENV"):
            with self.subTest(name=name):
                code, out = self.run_with("--env", name)
                self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"), out)
                self.assertIn(name, out["error"])
                code, out = self.run_with("--policy", self.policy([name]))
                self.assertEqual(code, cd.EXIT_USAGE, out)
                self.assertIn(name, out["error"])

    def test_name_value_entries_are_refused_and_never_echoed(self):
        """A-2: `--env NAME=value` may carry a secret: refused (exit 3) before anything is written, never echoed."""
        sentinel = "SENTINEL-a2-value"
        for entry in (f"GH_TOKEN={sentinel}", f"COPILOT_SDK_AUTH_TOKEN={sentinel}", f"MY_VAR={sentinel}",
                      f"{sentinel} X", f"1{sentinel}", ""):
            for argv in (("--env", entry), ("--policy", self.policy([entry]))):
                with self.subTest(entry=entry, via=argv[0]):
                    code, out = self.run_with(*argv)
                    self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"), out)
                    self.assertIn("take variable names", out["error"])
                    self.assertNotIn(sentinel, json.dumps(out))
        for top, _, files in os.walk(self.state):
            for name in files:
                with open(os.path.join(top, name), "rb") as f:
                    self.assertNotIn(sentinel.encode(), f.read(), os.path.join(top, name))
        self.assertFalse(os.path.isdir(cd.runs_dir()) and os.listdir(cd.runs_dir()))

    def test_cli_engine_child_gets_no_token_and_no_caller_shell_settings(self):
        """A-1, item 3: the CLI engine's env drops the token variables and the runtime-shell names, even passed."""
        passed = [*TOKEN_VARS, "COPILOT_BASH_PATH", "COPILOT_DISABLE_LOGIN_SHELL_ENV", "KEEP_ME"]
        os.environ.update({name: "SENTINEL-env" for name in passed})
        env = cd.build_env(dict(cd.DEFAULTS, env=passed), "/home", "/tmpdir", run_id="r1")
        self.assertEqual({k: v for k, v in env.items() if v == "SENTINEL-env"}, {"KEEP_ME": "SENTINEL-env"})
        self.assertEqual(env["COPILOT_DELEGATE_RUN"], "r1")
        os.environ.pop("KEEP_ME")
        for name in TOKEN_VARS:
            os.environ.pop(name)
        code, out = self.run_and_wait("--env", "COPILOT_BASH_PATH", "--env", "COPILOT_DISABLE_LOGIN_SHELL_ENV")
        self.assertEqual((code, out["state"]), (cd.EXIT_OK, "done"), out)
        child = self.recorded()[-1]["env"]
        self.assertNotIn("COPILOT_BASH_PATH", child)
        self.assertNotIn("COPILOT_DISABLE_LOGIN_SHELL_ENV", child)

    def test_own_copilot_names_are_accepted(self):
        for name in ("COPILOT_HOME", "COPILOT_BASH_PATH", "COPILOT_DISABLE_LOGIN_SHELL_ENV", "COPILOT_DELEGATE_RUN",
                     "AWS_PROFILE", "ENVIRONMENT", "MY_CDPATH"):
            with self.subTest(name=name):
                cd.check_env_names([name])


class ResumeSavedEnv(Env):
    """A-1: a run recorded by an older version may hold --env names the current rules refuse."""

    def test_resume_refuses_refused_saved_names_and_the_child_never_gets_a_token(self):
        sentinel = "SENTINEL-a1-token"
        _, first = self.run_and_wait()
        path = os.path.join(first["run_dir"], "run.json")
        meta = cd.read_json(path)
        meta["options"]["env"] += ["COPILOT_SDK_AUTH_TOKEN", "COPILOT_ALLOW_ALL"]
        cd.write_json_atomic(path, meta)
        os.environ["COPILOT_SDK_AUTH_TOKEN"] = sentinel
        calls = len(self.recorded())
        code, out = self.cli("resume", first["run_id"], "--wait", "30")
        self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"), out)
        self.assertIn("COPILOT_SDK_AUTH_TOKEN", out["error"])
        self.assertIn("start a new run", out["error"])
        self.assertEqual(len(self.recorded()), calls, "the child never started")
        # Even past the name check, the CLI engine's env never carries a token.
        with mock.patch.object(cd, "check_env_names"):
            code, out = self.cli("resume", first["run_id"], "--wait", "30")
        self.assertEqual((code, self.quiet(out)["state"]), (cd.EXIT_OK, "done"), out)
        self.assertGreater(len(self.recorded()), calls)
        for call in self.recorded():
            self.assertNotIn(sentinel, call["env"].values())
            self.assertNotIn("COPILOT_SDK_AUTH_TOKEN", call["env"])

    def test_resume_refuses_a_saved_env_that_is_not_a_list(self):
        """A2-4: "" and null are refused (exit 3); [] resumes."""
        _, first = self.run_and_wait()
        path = os.path.join(first["run_dir"], "run.json")
        meta = cd.read_json(path)
        names = meta["options"]["env"]
        for bad in ("", None):
            with self.subTest(env=bad):
                meta["options"]["env"] = bad
                cd.write_json_atomic(path, meta)
                code, out = self.cli("resume", first["run_id"], "--wait", "30")
                self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"), out)
        # [] resumes the conversation (the fake Copilot then lacks its FAKE_* settings, so it records no call and
        # replays no fixture, but it still appends the prompt to the conversation's events).
        events = os.path.join(cd.conversation_state(meta), "events.jsonl")
        with open(events) as f:
            before = f.readlines()
        meta["options"]["env"] = []
        cd.write_json_atomic(path, meta)
        code, out = self.cli("resume", first["run_id"], "--wait", "30")
        self.assertNotEqual(code, cd.EXIT_USAGE, out)
        resumed = self.quiet(out)
        self.assertEqual(resumed["resumed_from"], first["run_id"])
        with open(events) as f:
            after = f.readlines()
        self.assertEqual((len(after), after[:len(before)]), (len(before) + 1, before))
        argv = cd.read_json(os.path.join(resumed["run_dir"], "run.json"))["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], first["session_uuid"])
        meta["options"]["env"] = names
        cd.write_json_atomic(path, meta)
        code, out = self.cli("resume", first["run_id"], "--wait", "30")
        self.assertEqual((code, self.quiet(out)["state"]), (cd.EXIT_OK, "done"), out)


class Models(SdkEnv):
    """AC-A11: `models --engine sdk`."""

    def setUp(self):
        super().setUp()
        self.eng = self.install_engine()

    def models(self, *argv):
        return self.cli("models", "--engine", "sdk", *argv)

    def test_lists_models_with_numbers_and_unpriced(self):
        code, out = self.models("--refresh")
        self.assertEqual(code, cd.EXIT_OK, out)
        self.assertEqual((out["source"], out["cached"]), ("sdk", False))
        self.assertEqual(out["models"], [
            {"id": "m1", "name": "M1", "multiplier": 1.0, "category": "medium"},
            {"id": "m0", "name": "M0", "multiplier": 0.0, "category": "low"},
            {"id": "unpriced", "name": "UNPRICED", "unpriced": True, "category": "medium"},
            {"id": "no-multiplier", "name": "NO-MULTIPLIER", "unpriced": True, "category": None}])
        self.assertIs(type(out["models"][1]["multiplier"]), float)
        self.assertNotIn("unpriced", out["models"][1])
        self.assertEqual(self.methods(), ["connect", "status.get", "auth.getStatus", "models.list",
                                          "runtime.shutdown"])

    def test_engine_from_the_environment(self):
        os.environ["COPILOT_DELEGATE_ENGINE"] = "sdk"
        self.assertEqual(self.cli("models", "--refresh")[1]["source"], "sdk")

    def test_cache_is_served_only_after_the_account_gate(self):
        self.assertEqual(self.models()[1]["cached"], False)
        code, out = self.models()
        self.assertEqual((code, out["cached"], len(out["models"])), (cd.EXIT_OK, True, 4))
        self.assertEqual(self.methods().count("models.list"), 1)
        self.assertEqual(self.methods().count("auth.getStatus"), 2)
        self.save_scenario(auth={"isAuthenticated": False})
        code, out = self.models()
        self.assertEqual((code, out["failure_reason"], out["kind"]), (cd.EXIT_RUN_FAILED, "account_mismatch",
                                                                       "engine"))
        self.assertNotIn("models", out)

    def test_cache_is_keyed_by_account_and_engine(self):
        self.models()
        self.cli("doctor", "--set-account", "other")
        self.save_scenario(auth=dict(AUTH, login="other"))
        out = self.models()[1]
        self.assertEqual(out["cached"], False)
        self.assertEqual(self.models()[1]["cached"], True)
        cache = os.path.join(self.state, "models-sdk.json")
        rec = cd.read_json(cache)
        self.assertEqual(rec["key"], {"host": "https://github.com", "login": "other", "engine": self.eng["hash"]})
        rec["key"]["engine"] = "0" * 16
        cd.write_json_atomic(cache, rec)
        self.assertEqual(self.models()[1]["cached"], False)
        rec = cd.read_json(cache)
        rec["fetched"] -= cd.MODELS_TTL + 1
        cd.write_json_atomic(cache, rec)
        self.assertEqual(self.models()[1]["cached"], False)

    def test_malformed_cache_is_a_miss(self):
        """N-3: a cache file that is not JSON or not a list of models is refetched; --refresh never reads it."""
        cache = os.path.join(self.state, "models-sdk.json")
        os.makedirs(self.state, exist_ok=True)
        with open(cache, "w") as f:
            f.write("{truncated")
        code, out = self.models("--refresh")
        self.assertEqual((code, out["cached"], len(out["models"])), (cd.EXIT_OK, False, 4), out)
        rec = cd.read_json(cache)
        for bad in (5, [1, 2], None):
            with self.subTest(models=bad):
                cd.write_json_atomic(cache, dict(rec, models=bad))
                code, out = self.models()
                self.assertEqual((code, out["cached"], len(out["models"])), (cd.EXIT_OK, False, 4), out)
        with open(cache, "w") as f:
            f.write("{truncated")
        code, out = self.models()
        self.assertEqual((code, out["cached"]), (cd.EXIT_OK, False), out)

    def test_gate_failure_exit_and_shape(self):
        self.save_scenario(auth=dict(AUTH, login="other"))
        code, out = self.models("--refresh")
        self.assertEqual(code, cd.EXIT_RUN_FAILED)
        self.assertEqual(set(out), {"error", "failure_reason", "kind"})
        self.assertNotIn("session.create", self.methods())
        self.assertFalse(os.path.exists(os.path.join(self.state, "models-sdk.json")))

    def test_hang_is_bounded(self):
        """AC-A11: the timeout is end to end, stopping a runtime that hangs at shutdown too."""
        os.environ["COPILOT_DELEGATE_SDK_TIMEOUT"] = "8"
        for method in ("models.list", "runtime.shutdown"):
            with self.subTest(method=method):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                self.save_scenario(hang=method)
                t0 = time.monotonic()
                code, out = self.models("--refresh")
                self.assertLess(time.monotonic() - t0, 8 + 1)
                if method == "models.list":
                    self.assertEqual((code, out["failure_reason"]), (cd.EXIT_RUN_FAILED, "timeout"), out)
                else:
                    self.assertEqual(code, cd.EXIT_OK, out)
                self.assertFalse(alive(self.starts()[0]["pid"]))
                self.assertEqual(os.listdir(os.path.join(self.state, "sdk-calls")), [])

    def stuck_engine(self):
        """An engine that starts a "runtime" in its own session, records its pid (also outside the call dir, which
        is removed), and never answers."""
        self.stuck_pids = os.path.join(self.tmp, "stuck-pids")
        path = os.path.join(self.tmp, "stuck_engine.py")
        with open(path, "w") as f:
            f.write("import json, os, subprocess, sys, time\nreq = json.load(sys.stdin)\n"
                    "p = subprocess.Popen(['/bin/sleep', '300'], start_new_session=True)\n"
                    "open(req['pid_file'], 'w').write(str(p.pid))\n"
                    f"open({self.stuck_pids!r}, 'w').write(f'{{os.getpid()}} {{p.pid}}')\ntime.sleep(300)\n")
        return path

    def stuck_pids_written(self):
        for _ in range(200):
            try:
                with open(self.stuck_pids) as f:
                    pids = f.read().split()
                if len(pids) == 2:
                    return [int(p) for p in pids]
            except FileNotFoundError:
                pass
            time.sleep(0.05)
        self.fail("the stuck engine never started its runtime")

    def assertCleanedUp(self, pids):
        for _ in range(100):
            if not any(alive(p) for p in pids):
                break
            time.sleep(0.02)
        self.assertEqual([p for p in pids if alive(p)], [])
        self.assertEqual(os.listdir(os.path.join(self.state, "sdk-calls")), [])
        held = cd.engine_setup.flock(os.path.join(self.eng["dir"], "in-use.lock"), blocking=False)
        self.assertIsNotNone(held, "the engine's in-use lock was released")
        os.close(held)

    def test_a_stuck_engine_is_killed_at_the_deadline_with_its_runtime(self):
        os.environ["COPILOT_DELEGATE_SDK_TIMEOUT"] = "3"
        with mock.patch.object(cd, "SDK_ENGINE", self.stuck_engine()):
            t0 = time.monotonic()
            code, out = self.models("--refresh")
        self.assertLess(time.monotonic() - t0, 3 + 1)
        self.assertEqual((code, out["failure_reason"]), (cd.EXIT_RUN_FAILED, "timeout"), out)
        self.assertCleanedUp(self.stuck_pids_written())

    def test_an_interrupt_kills_the_engine_and_the_runtime_before_releasing(self):
        """N-4: a KeyboardInterrupt mid-call: both groups go, then the lock and the call dir."""
        def interrupted(proc, text, timeout):
            proc.stdin.write(text)
            proc.stdin.close()
            self.stuck_pids_written()
            raise KeyboardInterrupt

        with mock.patch.object(cd, "SDK_ENGINE", self.stuck_engine()), \
                mock.patch.object(subprocess.Popen, "communicate", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                cd.sdk_call("models", self.eng, cd.engine_setup.complete(self.eng), dict(ACCOUNT))
        self.assertCleanedUp(self.stuck_pids_written())

    def test_sigterm_mid_call_runs_the_same_cleanup(self):
        """A2-1: a real SIGTERM to the process making the call: exit 143, both groups gone, lock and dir released."""
        stuck = self.stuck_engine()
        script = ("import json, sys\nsys.dont_write_bytecode = True\nsys.path.insert(0, sys.argv[1])\n"
                  "import copilot_delegate as cd\ncd.SDK_ENGINE = sys.argv[2]\n"
                  "eng = cd.engine_setup.current()\n"
                  "cd.sdk_call('models', eng, cd.engine_setup.complete(eng), json.loads(sys.argv[3]))\n")
        child = subprocess.Popen([sys.executable, "-I", "-c", script, os.path.dirname(cd.__file__), stuck,
                                  json.dumps(ACCOUNT)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            pids = self.stuck_pids_written()
            child.send_signal(signal.SIGTERM)
            child.communicate(timeout=20)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        self.assertEqual(child.returncode, 143)
        self.assertCleanedUp(pids)

    def test_the_previous_sigterm_handler_is_restored(self):
        """The caller's own handler is back, by identity, after a normal return and after an exception."""
        def sentinel(signum, frame):
            pass

        original = signal.signal(signal.SIGTERM, sentinel)
        try:
            with mock.patch.object(cd, "run_sdk_call", side_effect=lambda *a: signal.getsignal(signal.SIGTERM)):
                during = cd.sdk_call("models", self.eng, {}, dict(ACCOUNT))
            self.assertNotIn(during, (sentinel, signal.SIG_DFL, signal.SIG_IGN))
            self.assertIs(signal.getsignal(signal.SIGTERM), sentinel)
            with mock.patch.object(cd, "run_sdk_call", side_effect=cd.EngineFailed("timeout", "x")):
                with self.assertRaises(cd.EngineFailed):
                    cd.sdk_call("models", self.eng, {}, dict(ACCOUNT))
            self.assertIs(signal.getsignal(signal.SIGTERM), sentinel)
        finally:
            signal.signal(signal.SIGTERM, original)

    def test_sigterm_during_teardown_waits_for_the_cleanup(self):
        """A3-1: a SIGTERM that lands while the timeout path's teardown is waiting for the engine is held until both
        process groups are gone, the lock is released and the call dir removed; then the call exits 143."""
        os.environ["COPILOT_DELEGATE_SDK_TIMEOUT"] = "2"
        stuck = self.stuck_engine()
        marker = os.path.join(self.tmp, "in-teardown")
        # The child slows the teardown's wait() (the only wait without a timeout) so the signal lands inside it.
        script = ("import json, os, subprocess, sys, time\nsys.dont_write_bytecode = True\n"
                  "sys.path.insert(0, sys.argv[1])\nimport copilot_delegate as cd\ncd.SDK_ENGINE = sys.argv[2]\n"
                  "real_wait = subprocess.Popen.wait\n"
                  "def wait(self, timeout=None):\n"
                  "    if timeout is None and not os.path.exists(sys.argv[4]):\n"
                  "        open(sys.argv[4], 'w').write('in-wait')\n"
                  "        time.sleep(1.0)\n"
                  "    return real_wait(self, timeout)\n"
                  "subprocess.Popen.wait = wait\neng = cd.engine_setup.current()\n"
                  "cd.sdk_call('models', eng, cd.engine_setup.complete(eng), json.loads(sys.argv[3]))\n")
        child = subprocess.Popen([sys.executable, "-I", "-c", script, os.path.dirname(cd.__file__), stuck,
                                  json.dumps(ACCOUNT), marker], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            pids = self.stuck_pids_written()
            for _ in range(400):
                if os.path.exists(marker):
                    break
                time.sleep(0.02)
            self.assertTrue(os.path.exists(marker), "the teardown never started")
            child.send_signal(signal.SIGTERM)
            child.communicate(timeout=20)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        try:
            self.assertEqual(child.returncode, 143)
            self.assertCleanedUp(pids)
        finally:
            for pid in pids:
                if alive(pid):
                    os.killpg(pid, signal.SIGKILL)

    def test_an_unopenable_engine_lock_leaves_no_call_dir(self):
        """A2-3: acquire_in_use failing (here: in-use.lock is a directory) removes the call dir too."""
        lock = os.path.join(self.eng["dir"], "in-use.lock")
        if os.path.exists(lock):
            os.unlink(lock)
        os.makedirs(lock)
        try:
            with self.assertRaises(OSError):
                cd.sdk_call("models", self.eng, cd.engine_setup.complete(self.eng), dict(ACCOUNT))
            self.assertEqual(os.listdir(os.path.join(self.state, "sdk-calls")), [])
            self.assertEqual(self.starts(), [])
        finally:
            os.rmdir(lock)

    def test_refresh_bypasses_a_fresh_cache(self):
        """F2-2: --refresh lists again even when the cache is valid and fresh."""
        self.assertEqual(self.models()[1]["cached"], False)
        self.assertEqual(self.models()[1]["cached"], True)
        self.save_scenario(models=[model("new", 2)])
        code, out = self.models("--refresh")
        self.assertEqual((code, out["cached"], [m["id"] for m in out["models"]]), (cd.EXIT_OK, False, ["new"]))
        self.assertEqual(self.methods().count("models.list"), 2)

    def test_the_gate_judges_by_the_release_pin_not_engine_json(self):
        """A2-5: engine.json may disagree with the pin (a hand-edited cache); the pin decides."""
        path = os.path.join(self.eng["dir"], "engine.json")
        info = cd.read_json(path)
        cd.write_json_atomic(path, dict(info, cli="9.9.9"))
        code, out = self.models("--refresh")
        self.assertEqual(code, cd.EXIT_OK, out)
        cd.write_json_atomic(path, info)
        pin = cd.engine_setup.load_pin()
        with mock.patch.object(cd.engine_setup, "load_pin", return_value=dict(pin, cli="9.9.9")):
            code, out = self.models("--refresh")
        self.assertEqual((code, out.get("failure_reason")), (cd.EXIT_RUN_FAILED, "engine_mismatch"), out)
        self.assertIn("9.9.9", out["error"])

    def test_never_writes_the_users_copilot_home(self):
        """AC-A11, AC-C10: models and doctor read the login from ~/.copilot and never write there."""
        real_home = os.path.join(os.environ["HOME"], ".copilot")
        os.makedirs(real_home)
        homes = (self.user_home, real_home)
        for h in homes:
            os.chmod(h, 0o555)
        try:
            before = {h: snapshot(h) for h in homes}
            self.assertEqual(self.models("--refresh")[0], cd.EXIT_OK)
            self.assertEqual(self.models()[0], cd.EXIT_OK)
            self.assertEqual(self.cli("doctor", "--engine", "sdk")[1]["ok"], True)
            self.assertEqual({h: snapshot(h) for h in homes}, before)
        finally:
            for h in homes:
                os.chmod(h, 0o755)
            shutil.rmtree(real_home)
        for start in self.starts():
            self.assertEqual(start["env"]["COPILOT_HOME"], os.path.join(self.state, "models-home"))

    def test_no_account_to_record(self):
        os.unlink(os.path.join(self.user_home, "config.json"))
        code, out = self.models()
        self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"))
        self.assertIn("doctor --set-account", out["error"])
        self.assertEqual(self.starts(), [])

    def test_account_recorded_lazily(self):
        self.assertFalse(os.path.exists(cd.config_path()))
        self.assertEqual(self.models()[0], cd.EXIT_OK)
        self.assertEqual(cd.read_json(cd.config_path())["account"], ACCOUNT)

    def test_without_an_engine_setup_starts(self):
        """Lazy setup: an SDK-engine command without a complete engine starts the installer and says so."""
        os.unlink(os.path.join(self.eng["dir"], "engine.json"))
        with mock.patch.object(cd.engine_setup, "spawn_installer") as spawn:
            code, out = self.models()
        spawn.assert_called_once_with()
        self.assertEqual((code, out), (cd.EXIT_INTERNAL, {"error": "engine setup in progress; retry shortly",
                                                         "kind": "setup",
                                                         "log": os.path.join(self.eng["dir"], "setup.log")}))
        self.assertEqual(self.starts(), [])

    def test_a_token_in_the_final_environment_stops_before_spawn(self):
        real = cd.build_runtime_env

        def injected(*a, **kw):
            env = real(*a, **kw)
            env["GH_TOKEN"] = "dummy"
            cd.assert_runtime_env(env)
            return env

        with mock.patch.object(cd, "build_runtime_env", injected):
            code, out = self.models("--refresh")
        self.assertEqual((code, out["failure_reason"]), (cd.EXIT_RUN_FAILED, "account_mismatch"))
        self.assertEqual(self.starts(), [])

    def test_the_engine_lock_is_held_and_released(self):
        self.models("--refresh")
        self.assertTrue(os.path.exists(os.path.join(self.eng["dir"], "last-used")))
        held = cd.engine_setup.flock(os.path.join(self.eng["dir"], "in-use.lock"), blocking=False)
        self.assertIsNotNone(held)
        os.close(held)


class Doctor(SdkEnv):
    """AC-I6: doctor --engine sdk checks the runtime and the account; a missing or wrong account is a problem."""

    def setUp(self):
        super().setUp()
        self.install_engine()

    def doctor(self, *argv):
        return self.cli("doctor", "--engine", "sdk", *argv)

    def test_ok(self):
        code, out = self.doctor()
        self.assertEqual((code, out["ok"], out["problems"]), (cd.EXIT_OK, True, []), out)
        self.assertEqual(out["runtime"], {"version": "1.0.122", "protocol": 4, "auth": {
            "is_authenticated": True, "auth_type": "user", "host": "https://github.com", "login": "someone"}})
        self.assertEqual(out["sdk"]["installed"], "2.0.9")

    def test_wrong_account_at_the_runtime(self):
        self.save_scenario(auth=dict(AUTH, login="other"))
        code, out = self.doctor()
        self.assertEqual((code, out["ok"], out["runtime"]["failure_reason"]), (cd.EXIT_INTERNAL, False,
                                                                                "account_mismatch"))
        self.assertTrue(out["problems"][0].startswith("the runtime check failed (account_mismatch)"))

    def test_missing_account_is_a_problem(self):
        os.unlink(os.path.join(self.user_home, "config.json"))
        code, out = self.doctor()
        self.assertEqual((code, out["ok"]), (cd.EXIT_INTERNAL, False))
        self.assertTrue(any("no account recorded" in p for p in out["problems"]))
        self.assertIsNone(out["runtime"])
        self.assertEqual(self.starts(), [])

    def test_last_login_differs_from_the_expected_account(self):
        self.doctor()
        self.cli("doctor", "--set-account", "other")
        code, out = self.doctor()
        self.assertEqual(code, cd.EXIT_INTERNAL)
        self.assertTrue(any("is not the expected account" in p for p in out["problems"]))
        code, out = self.cli("doctor")  # the CLI engine: only a warning
        self.assertTrue(any("is not the expected account" in w for w in out["warnings"]))
        self.assertFalse(any("expected account" in p for p in out["problems"]))

    def test_host_case_and_trailing_slash_do_not_matter(self):
        """N-1: doctor compares hosts as the gate and the cache key do."""
        with open(os.path.join(self.user_home, "config.json"), "w") as f:
            f.write('// managed\n{"lastLoggedInUser": {"host": "https://GitHub.com/", "login": "Someone"}}\n')
        self.cli("doctor", "--set-account", "someone")
        code, out = self.doctor()
        self.assertEqual((code, out["ok"], out["problems"]), (cd.EXIT_OK, True, []), out)

    def test_cli_engine_does_not_start_the_runtime(self):
        self.cli("doctor")
        self.assertEqual(self.starts(), [])

    def test_token_variables_in_the_shell_are_information(self):
        os.environ.update(GH_TOKEN="dummy", COPILOT_SDK_AUTH_TOKEN="dummy")
        code, out = self.doctor()
        self.assertEqual((code, out["env"]), (cd.EXIT_OK, {"refused_present": ["GH_TOKEN", "COPILOT_SDK_AUTH_TOKEN"]}))
        self.assertFalse(set(self.starts()[0]["env"]) & set(TOKEN_VARS))


class TokenVars(unittest.TestCase):
    def test_one_list_everywhere(self):
        """F-6: the wrapper, the engine (which cannot import the wrapper) and these tests name the same variables."""
        with open(SDK_ENGINE) as f:
            tree = ast.parse(f.read())
        engine = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                      and getattr(n.targets[0], "id", None) == "TOKEN_VARS")
        self.assertEqual(tuple(cd.TOKEN_VARS), tuple(engine))
        self.assertEqual(tuple(cd.TOKEN_VARS), TOKEN_VARS)
        with open(SHIM) as f:
            shim = f.read()
        with open(SDK_ENGINE) as f:
            self.assertIn('SDK_ADDED = ("COPILOT_HOME", "COPILOT_RUNTIME_PROCESS_FILE_LOGGING")', f.read())
        self.assertIn('SDK_ADDED = ("COPILOT_HOME", "COPILOT_RUNTIME_PROCESS_FILE_LOGGING")', shim)


def snapshot(path):
    out = {}
    for top, dirs, files in os.walk(path):
        for name in dirs + files:
            p = os.path.join(top, name)
            st = os.lstat(p)
            out[os.path.relpath(p, path)] = (st.st_size, st.st_mtime_ns, stat.S_IMODE(st.st_mode))
    st = os.lstat(path)
    out["."] = (st.st_mtime_ns,)
    return out


if __name__ == "__main__":
    unittest.main()

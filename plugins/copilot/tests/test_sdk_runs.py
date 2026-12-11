"""Runs on the SDK engine (phase 4b): run, wait, result, status and stop with --engine sdk against
tests/fake_runtime.py, the read sandbox and git variables, the policy adapters and the hang scenarios."""
from sdk_helpers import SdkEnv, cd  # noqa: F401 (first: offline guard)

import json
import lzma
import os
import shutil
import subprocess
import sys
import time
import unittest
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))


class SdkRunEnv(SdkEnv):
    def setUp(self):
        super().setUp()
        self.install_engine()
        os.environ["COPILOT_DELEGATE_ENGINE"] = "sdk"

    def run_sdk(self, *extra, cwd=None, wait=180, brief="Do the task."):
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(brief), "--cwd", cwd or self.tmp,
                             "--wait", str(wait), *extra)
        return code, self.quiet(out)

    def until_ended(self, out, limit=180):
        """`wait` returns at once while the run waits for the caller: poll until it has ended."""
        deadline = time.monotonic() + limit
        while out.get("state") in cd.ACTIVE and time.monotonic() < deadline:
            time.sleep(0.2)
            code, out = self.cli("wait", out["run_id"], "5")
        self.assertNotIn(out.get("state"), cd.ACTIVE, out)
        return code, self.quiet(out)

    def events(self, run_dir):
        return cd.sdk_events.read_events(os.path.join(run_dir, "events.jsonl"))

    def create_params(self):
        return [e["params"] for e in self.runtime_calls() if e.get("method") == "session.create"]

    def answers(self):
        return [e["answer"] for e in self.runtime_calls() if "answer" in e]

    def outcomes(self):
        out = {}
        for e in self.runtime_calls():
            out.update(e.get("outcome", {}))
        return out

    def assert_nowhere(self, run_dir, value):
        """`value` is in no file of the run, compressed streams included, and runtime-env.json is gone."""
        self.assertFalse(os.path.exists(os.path.join(run_dir, cd.RUNTIME_ENV)))
        for root, _, files in os.walk(run_dir):
            for name in files:
                path = os.path.join(root, name)
                opener = lzma.open if name.endswith(".xz") else open
                with opener(path, "rb") as f:
                    self.assertNotIn(value.encode(), f.read(), path)

    def wait_for(self, check, seconds=60):
        deadline = time.time() + seconds
        while not check() and time.time() < deadline:
            time.sleep(0.1)
        return check()

    def started(self, method="session.send"):
        self.assertTrue(self.wait_for(lambda: method in self.methods()), method)


class SdkRuns(SdkRunEnv):
    def test_run_wait_done_and_json_contract(self):
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "all")
        self.assertEqual((code, out["state"]), (0, "running"), out)
        code, summary = self.cli("wait", out["run_id"], "180")
        self.quiet(summary)
        self.assertEqual((code, summary["state"]), (0, "done"), summary)
        with open(summary["answer_file"]) as f:
            self.assertEqual(f.read(), "the answer")
        self.assertEqual(summary["engine"], "sdk")
        self.assertEqual(summary["premium_requests"], 1)
        code, again = self.cli("result", out["run_id"])
        self.assertEqual((code, again["state"]), (0, "done"))

    def test_read_run_payload_sandbox_and_summary(self):
        repo = self.repo()
        code, s = self.run_sdk("--tools", "read", cwd=repo)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        p = self.create_params()[0]
        self.assertEqual(p["permissions"]["mode"], "manual")
        self.assertTrue(p["permissions"]["request"])
        sb = p["permissions"]["sandbox"]
        self.assertEqual({k: sb[k] for k in ("enabled", "allowBypass", "allowDevToolAccess",
                                             "addCurrentWorkingDirectory", "allowTempStorage")},
                         {"enabled": True, "allowBypass": False, "allowDevToolAccess": False,
                          "addCurrentWorkingDirectory": False, "allowTempStorage": False})
        fs = sb["userPolicy"]["filesystem"]
        meta = self.meta(s)
        home = meta["home"]
        self.assertEqual(fs["readonlyPaths"][0], repo)
        for path in (os.path.join(home, "session-state", meta["session_uuid"]), os.path.join(home, "gitconfig"),
                     os.path.join(cd.engine_setup.PLUGIN, "bin")):
            self.assertIn(path, fs["readonlyPaths"])
        self.assertEqual(fs["readwritePaths"], [os.path.join(s["run_dir"], "tmp")])
        self.assertEqual(fs["deniedPaths"], [])
        self.assertEqual(sb["userPolicy"]["network"], {"allowOutbound": True})
        if sys.platform == "darwin":
            self.assertEqual(sb["userPolicy"]["seatbelt"], {"keychainAccess": True})
        self.assertEqual(p["tools"], {"availableTools": list(cd.policy.READ_TOOLS + cd.policy.AGENT_TOOLS)})
        self.assertEqual((p["skills"], p["extensions"], p["enableConfigDiscovery"]),
                         ({"enabled": False}, {"enabled": False}, False))
        self.assertEqual((p["hooks"]["enableRepositoryHooks"], p["hooks"]["enableHostHooks"]), (False, False))
        self.assertEqual(p["mcp"].get("disabledServers"), ["github-mcp-server"])
        self.assertEqual(p["sessionId"], meta["session_uuid"])
        self.assertIn("sandbox.getHostSupport", self.methods())
        self.assertLess(self.methods().index("sandbox.getHostSupport"), self.methods().index("session.create"))
        self.assertEqual((s["sandbox_read_paths"], s["sandbox_git_grants"]), ([], []))
        self.assertEqual(s["files_changed"], [])
        self.assertFalse(os.path.exists(os.path.join(s["run_dir"], cd.RUNTIME_ENV)))
        self.assertEqual(sorted(n for n in os.listdir(s["run_dir"]) if n.startswith("events")), ["events.jsonl.xz"])
        sent = [e["params"]["prompt"] for e in self.runtime_calls() if e.get("method") == "session.send"]
        self.assertEqual(sent, ["Do the task."])

    def test_read_with_shell_offers_it_and_prefixes_the_read_line(self):
        code, s = self.run_sdk("--tools", "read", "--allow-shell", "tf-readonly", "--subagents", "off")
        self.assertEqual((code, s["state"]), (0, "done"), s)
        p = self.create_params()[0]
        self.assertEqual(p["tools"]["availableTools"], list(cd.policy.READ_TOOLS + cd.policy.SHELL_TOOLS))
        sent = [e["params"]["prompt"] for e in self.runtime_calls() if e.get("method") == "session.send"]
        self.assertEqual(sent, [cd.READ_SHELL_LINE + "\n" + cd.TF_READONLY_LINE + "\n\nDo the task."])
        self.assertEqual(s["disabled_tools"], ["create", "edit", "apply_patch", *cd.policy.AGENT_TOOLS, "skill",
                                               "ask_user"])

    def test_all_level_payload(self):
        code, s = self.run_sdk("--tools", "all", "--subagents", "off")
        self.assertEqual((code, s["state"]), (0, "done"), s)
        p = self.create_params()[0]
        self.assertEqual(p["permissions"]["mode"], "manual")
        self.assertNotIn("sandbox", p["permissions"])
        self.assertEqual(p["tools"], {"excludedTools": ["skill", *cd.policy.AGENT_TOOLS, "ask_user"]})
        self.assertNotIn("sandbox.getHostSupport", self.methods())
        self.assertNotIn("sandbox_read_paths", s)
        sent = [e["params"]["prompt"] for e in self.runtime_calls() if e.get("method") == "session.send"]
        self.assertEqual(sent, ["Do the task."])
        self.assertEqual(s["disabled_tools"], ["skill", *cd.policy.AGENT_TOOLS, "ask_user"])

    def test_sandbox_at_all_checks_host_support(self):
        code, s = self.run_sdk("--tools", "all", "--sandbox", "--deny-path", "/secret")
        self.assertEqual((code, s["state"]), (0, "done"), s)
        sb = self.create_params()[0]["permissions"]["sandbox"]
        self.assertEqual((sb["enabled"], sb["allowBypass"], sb["allowDevToolAccess"]), (True, False, False))
        self.assertEqual(sb["userPolicy"]["filesystem"]["deniedPaths"], ["/secret"])
        self.assertIn("sandbox.getHostSupport", self.methods())

    def test_long_context_only_when_asked(self):
        self.run_sdk("--tools", "all")
        self.run_sdk("--tools", "all", "--long-context", "--effort", "high")
        first, second = self.create_params()
        self.assertNotIn("contextTier", first.get("inference") or {})
        self.assertNotIn('"contextTier"', json.dumps(first))
        self.assertEqual(second["inference"], {"contextTier": "long_context", "reasoningEffort": "high"})

    def test_runtime_env_is_cleared_and_hardened_at_read(self):
        os.environ.update(GH_TOKEN="dummy-token-1", AWS_SECRET_ACCESS_KEY="dummy-secret-2", GIT_DIR="/elsewhere",
                          GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader", GIT_CONFIG_VALUE_0="x")
        code, s = self.run_sdk("--tools", "read", "--env", "GIT_DIR", "--env", "GIT_CONFIG_COUNT")
        self.assertEqual(code, 0, s)
        env = self.starts()[0]["env"]
        for name in ("GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "GIT_DIR"):
            self.assertNotIn(name, env)
        self.assertNotIn("http.extraHeader", env.values())
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.path.join(self.meta(s)["home"], "gitconfig"))
        pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertEqual(pairs, dict(cd.sandbox_config.GIT_HARDENING))
        self.assertNotIn("diff.external", pairs)
        self.assertEqual((env["COPILOT_BASH_PATH"], env["COPILOT_DISABLE_LOGIN_SHELL_ENV"]), ("/bin/bash", "1"))
        self.assertEqual(env[cd.RUN_MARKER], s["run_id"])
        for root, _, files in os.walk(s["run_dir"]):
            for name in files:
                with open(os.path.join(root, name), "rb") as f:
                    data = f.read()
                self.assertNotIn(b"dummy-token-1", data, name)
                self.assertNotIn(b"dummy-secret-2", data, name)

    def test_env_values_never_outlive_the_run(self):
        # C1: runtime-env.json holds every --env value; each terminal path removes it.
        os.environ["CD_DUMMY"] = "dummy-secret-c1"
        code, s = self.run_sdk("--tools", "read", "--env", "CD_DUMMY")
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(self.starts()[0]["env"]["CD_DUMMY"], "dummy-secret-c1")
        self.assert_nowhere(s["run_dir"], "dummy-secret-c1")
        # A stop requested before the supervisor starts the runtime: _supervise's early-stop return.
        os.unlink(self.runtime_record)
        run_dir = self.prepare_here("--tools", "read", "--env", "CD_DUMMY", sdk=True)
        with open(os.path.join(run_dir, cd.RUNTIME_ENV)) as f:
            self.assertEqual(json.load(f)["CD_DUMMY"], "dummy-secret-c1")
        open(os.path.join(run_dir, "stop-requested"), "w").close()
        self.assertEqual(self.supervise_here(run_dir)["state"], "aborted")
        self.assertEqual(self.runtime_calls(), [])  # the runtime never started
        self.assert_nowhere(run_dir, "dummy-secret-c1")
        # A supervisor killed before the runtime has started: settle writes the summary.
        self.save_scenario(hang="connect")
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "read", "--env", "CD_DUMMY")
        self.started("connect")
        self.assertTrue(os.path.exists(os.path.join(out["run_dir"], cd.RUNTIME_ENV)))
        sup = cd.read_json(os.path.join(out["run_dir"], "supervisor.json"))
        os.kill(sup["pid"], 9)
        self.assertTrue(self.wait_for(lambda: not cd.alive(sup["pid"], sup["start"]), 30))
        code, s = self.cli("result", out["run_id"])
        self.assertEqual((s["state"], s["failure_reason"]), ("failed", "supervisor_lost"), s)
        self.assert_nowhere(out["run_dir"], "dummy-secret-c1")

    def test_events_file_exists_after_compression(self):
        # C7: the summary's events_file names the stream that exists.
        code, s = self.run_sdk("--tools", "all")
        code, r = self.cli("result", s["run_id"])
        self.assertTrue(r["events_file"].endswith("events.jsonl.xz"), r["events_file"])
        self.assertTrue(os.path.exists(r["events_file"]))
        # Compression fails: the raw stream stays and is named.
        self.save_scenario(turn=[{"wait": 2}, {"message": "the answer"}])
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "all")
        os.mkdir(os.path.join(out["run_dir"], "events.jsonl.xz"))  # os.replace onto a directory fails
        code, s = self.cli("wait", out["run_id"], "180")
        self.quiet(s)
        code, r = self.cli("result", out["run_id"])
        self.assertEqual(r["events_file"], os.path.join(out["run_dir"], "events.jsonl"))
        self.assertTrue(os.path.exists(r["events_file"]))

    def test_recorder_keeps_the_raw_wire_events(self):
        # V7 through the pinned SDK's connection: unknown field, explicit null, unknown type, unknown enum value.
        steps = [{"event": {"type": "assistant.message", "data": {"messageId": "m9", "content": "x",
                                                                   "futureField": {"a": [1]}}}},
                 {"event": {"type": "assistant.message", "data": {"messageId": "m8", "content": "y",
                                                                   "reasoningText": None}}},
                 {"event": {"type": "model.future_thing", "data": {"x": None}}},
                 {"message": "the answer"},
                 {"event": {"type": "session.idle", "data": {"mode": "future-mode"}, "ephemeral": True}}]
        self.save_scenario(turn=steps)
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"]), (0, "done"), s)
        sent = [e["sent_event"] for e in self.runtime_calls() if "sent_event" in e]
        self.assertEqual(len(sent), 4)
        recorded = self.events(s["run_dir"])
        for e in sent:
            self.assertIn(e, recorded)

    def test_read_paths_and_git_grants_widen_only_the_sandbox(self):
        # C12: a linked worktree's git dir, ~/.aws and an --add-dir reach readonlyPaths, never the rule roots.
        repo = self.repo()
        wt = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q", wt], check=True, capture_output=True)
        aws = os.path.join(os.environ["HOME"], ".aws")
        os.makedirs(aws)
        self.addCleanup(os.rmdir, aws)  # HOME is shared by the process's tests
        extra = os.path.join(self.tmp, "extra")
        os.makedirs(extra)
        code, s = self.run_sdk("--tools", "read", "--add-dir", extra, cwd=wt)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        ro = self.create_params()[0]["permissions"]["sandbox"]["userPolicy"]["filesystem"]["readonlyPaths"]
        grant = os.path.realpath(os.path.join(repo, ".git"))
        for path in (grant, os.path.realpath(aws), os.path.realpath(extra)):
            self.assertIn(path, ro)
        roots = self.meta(s)["policy_roots"]
        self.assertNotIn(grant, roots)
        self.assertNotIn(os.path.realpath(aws), roots)
        self.assertEqual(s["sandbox_git_grants"], [grant])
        self.assertIn(os.path.realpath(aws), s["sandbox_read_paths"])

    def test_a_bad_read_path_config_stops_read_only(self):
        cfg = cd.read_config()
        cfg["sandbox_read_paths"] = ["relative"]
        cd.write_json_atomic(cd.config_path(), cfg)
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "read")
        self.assertEqual(code, cd.EXIT_USAGE, out)
        self.assertEqual(os.listdir(cd.runs_dir()) if os.path.isdir(cd.runs_dir()) else [], [])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"]), (0, "done"), s)

    def test_sandbox_flag_at_read_is_a_no_op(self):
        # C4: no git-config backup, and the read sandbox, not the opt-in one.
        repo = self.repo()
        code, s = self.run_sdk("--tools", "read", "--sandbox", cwd=repo)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertTrue(self.meta(s)["options"]["sandbox"])  # recorded as given, for pinning and resume
        self.assertFalse(os.path.exists(os.path.join(s["run_dir"], "git-config.json")))
        sb = self.create_params()[0]["permissions"]["sandbox"]
        self.assertEqual(sb["userPolicy"]["filesystem"]["readonlyPaths"][0], repo)

    def test_subagents_inherit_the_model(self):
        defs = os.path.join(self.tmp, "definitions")
        os.makedirs(defs)
        with open(os.path.join(defs, "explore.agent.yaml"), "w") as f:
            f.write("name: explore\n")
        code, s = self.run_sdk("--tools", "all")
        with open(os.path.join(self.meta(s)["home"], "settings.json")) as f:
            settings = json.load(f)
        self.assertEqual(sorted(settings["subagents"]["agents"]), ["explore", "general-purpose"])
        self.assertEqual(settings["subagents"]["agents"]["explore"], cd.INHERIT)
        self.assertNotIn("sandbox", settings)
        self.assertFalse(settings["includeCoAuthoredBy"])

    def test_all_level_gets_no_git_hardening(self):
        code, s = self.run_sdk("--tools", "all")
        env = self.starts()[0]["env"]
        self.assertNotIn("GIT_CONFIG_GLOBAL", env)
        self.assertNotIn("GIT_CONFIG_COUNT", env)


class SdkOptions(SdkRunEnv):
    def test_levels_and_options_this_release_refuses(self):
        for argv, text in ((("--tools", "edit"), "--tools edit was removed; use --tools auto"),
                           (("--tools", "all", "--allow-shell", "x"), "not valid with --tools all"),
                           (("--tools", "all", "--deny-path", "/x"), "--deny-path")):
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, *argv)
            self.assertEqual(code, cd.EXIT_USAGE, argv)
            self.assertIn(text, out["error"], argv)
        self.assertEqual(os.listdir(cd.runs_dir()) if os.path.isdir(cd.runs_dir()) else [], [])

    def test_the_default_engine_is_sdk(self):
        os.environ.pop("COPILOT_DELEGATE_ENGINE")
        self.save_scenario(turn=[{"message": "done"}])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(cd.read_json(os.path.join(s["run_dir"], "run.json"))["engine"], "sdk")
        self.assertNotIn(cd.CLI_FALLBACK, s["warnings"])
        self.assertEqual(len(self.create_params()), 1)

    def test_cli_engine_is_a_narrower_fallback(self):
        # X8, plan §1 Migration: read without shell and all only; read-shell and auto need the SDK engine.
        os.environ["COPILOT_DELEGATE_ENGINE"] = "cli"
        for argv, text in ((("--tools", "edit"), "--tools edit was removed; use --tools auto"),
                           (("--tools", "auto"), "--tools auto needs the SDK engine"),
                           (("--tools", "read", "--allow-shell", "x"), "read-shell needs the SDK engine"),
                           (("--policy", "read-shell"), "read-shell needs the SDK engine"),
                           (("--tools", "all", "--allow-shell", "x"), "not valid with --tools all")):
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, *argv)
            self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"), argv)
            self.assertIn(text, out["error"], argv)
        self.assertEqual(os.listdir(cd.runs_dir()) if os.path.isdir(cd.runs_dir()) else [], [])

    def test_unknown_model_exits_3_with_no_premium_and_no_session(self):
        code, s = self.run_sdk("--model", "nope", "--tools", "all")
        self.assertEqual((code, s["state"], s["failure_reason"]), (cd.EXIT_USAGE, "failed", "invalid_request"), s)
        self.assertEqual(s["premium_requests"], 0)
        self.assertNotIn("session.create", self.methods())

    def test_unsupported_effort_exits_3(self):
        self.save_scenario(create_error="Reasoning effort xhigh is not supported for model m1")
        code, s = self.run_sdk("--tools", "all", "--effort", "xhigh")
        self.assertEqual((code, s["failure_reason"], s["premium_requests"]), (cd.EXIT_USAGE, "invalid_request", 0))
        self.assertIn("xhigh", " ".join(s["error"]))
        self.save_scenario(create_error="session construction failed: Model 'm1' does not support reasoning effort "
                                        "configuration. Use models.list to check which models support reasoning effort.")
        code, s = self.run_sdk("--tools", "all", "--effort", "high")
        self.assertEqual((code, s["failure_reason"], s["premium_requests"]), (cd.EXIT_USAGE, "invalid_request", 0))


class HostSupport(SdkRunEnv):
    def refused(self, answer, *extra, level=("--tools", "read")):
        if os.path.exists(self.runtime_record):
            os.unlink(self.runtime_record)
        self.save_scenario(host_support=answer)
        code, s = self.run_sdk(*level, *extra)
        self.assertEqual((code, s["state"], s["failure_reason"]), (cd.EXIT_RUN_FAILED, "failed",
                                                                   "sandbox_unsupported"), s)
        self.assertNotIn("session.create", self.methods())
        self.assertEqual(s["premium_requests"], 0)
        return s

    def caps(self, **flags):
        names = ("network", "network_filtering", "denied_paths", "shell", "filesystem_enumeration")
        return [{"name": n, "supported": flags.get(n, True)} for n in names if flags.get(n, True) is not None]

    def test_top_level_unsupported(self):
        self.refused({"supported": False, "capabilities": self.caps()})

    def test_required_capability_listed_false(self):
        self.refused({"supported": True, "capabilities": self.caps(shell=False)})
        self.refused({"supported": True, "capabilities": self.caps(network=False)})

    def test_denied_paths_needed_only_with_deny_path(self):
        answer = {"supported": True, "capabilities": self.caps(denied_paths=False)}
        self.refused(answer, "--deny-path", "/secret")
        self.save_scenario(host_support=answer)
        code, s = self.run_sdk("--tools", "read")
        self.assertEqual((code, s["state"]), (0, "done"), s)

    def test_required_capability_absent(self):
        # R8-05 (decided): an absent required capability refuses.
        self.assertTrue(cd.sandbox_config.ABSENT_CAPABILITY_REFUSES)
        self.refused({"supported": True, "capabilities": self.caps(shell=None)})

    def test_opt_in_sandbox_at_all_listed_false_or_absent(self):
        # R8-05 with --sandbox at `all`: a required capability listed false, or absent (not only `shell`).
        level = ("--tools", "all", "--sandbox")
        self.refused({"supported": True, "capabilities": self.caps(network=False)}, level=level)
        self.refused({"supported": True, "capabilities": self.caps(network=None)}, level=level)
        self.refused({"supported": True, "capabilities": self.caps(denied_paths=None)}, "--deny-path", "/secret",
                     level=level)

    def test_unknown_capabilities_are_ignored(self):
        self.save_scenario(host_support={"supported": True, "capabilities": self.caps() + [
            {"name": "future_thing", "supported": False}]})
        code, s = self.run_sdk("--tools", "read")
        self.assertEqual((code, s["state"]), (0, "done"), s)

    def test_opt_in_sandbox_at_all_refuses_too(self):
        self.save_scenario(host_support={"supported": False, "capabilities": []})
        code, s = self.run_sdk("--tools", "all", "--sandbox")
        self.assertEqual((code, s["failure_reason"]), (cd.EXIT_RUN_FAILED, "sandbox_unsupported"))
        self.assertNotIn("session.create", self.methods())
        self.assertEqual(s["premium_requests"], 0)
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"]), (0, "done"))


class ExpiredLogin(SdkRunEnv):
    """An expired Copilot token (the real wording is not observed: it needs a broken login)."""

    def test_at_start_fails_the_account_gate(self):
        self.save_scenario(auth={"isAuthenticated": False, "authType": "user", "host": "https://github.com",
                                 "login": "someone", "statusMessage": "The GitHub token has expired"})
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"], s["failure_reason"]), (cd.EXIT_RUN_FAILED, "failed", "account_mismatch"),
                         s)
        self.assertEqual(s["premium_requests"], 0)
        self.assertNotIn("session.create", self.methods())

    def test_during_a_turn_fails_the_run_with_the_error(self):
        self.save_scenario(turn=[{"event": {"type": "session.error", "data": {
            "errorType": "authentication", "message": "The GitHub token has expired"}}}])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"], s["failure_reason"]), (cd.EXIT_RUN_FAILED, "failed", "copilot_error"), s)
        self.assertIn("The GitHub token has expired", " ".join(s["error"]))


class Decisions(SdkRunEnv):
    """The policy adapters end to end: the hook, the permission handler and the caller's approval timeout."""

    def tool(self, command, tcid, **extra):
        return {"tool": {"name": "bash", "args": {"command": command}, "id": tcid, **extra}}

    def test_known_read_runs_and_an_unanswered_undecided_call_is_denied_with_feedback(self):
        repo = self.repo()
        self.save_scenario(turn=[self.tool("git log --oneline", "t1"), self.tool("curl https://example.com", "t2"),
                                 {"message": "done"}])
        code, s = self.until_ended(self.run_sdk("--tools", "read", "--allow-shell", "tf-readonly",
                                                "--approval-timeout", "1", cwd=repo)[1])
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertEqual(self.outcomes(), {"t1": "ran", "t2": "denied"})
        answers = self.answers()
        # R2-09: the hook asks, the hook-kind request comes, the caller does not answer: denied with feedback.
        hook_t2 = next(a for a in answers if a.get("hook") == "t2")
        self.assertEqual(hook_t2["result"]["permissionDecision"], "ask")
        perm_t2 = [a for a in answers if "permission" in a and a["permission"]["toolCallId"] == "t2"]
        self.assertEqual([a["permission"]["kind"] for a in perm_t2], ["hook"])
        self.assertEqual(perm_t2[0]["result"]["kind"], "reject")
        self.assertIn("No approval from the caller within 1 s", perm_t2[0]["result"]["feedback"])
        self.assertEqual([d["target"] for d in s["denied"]], ["curl https://example.com"])
        self.assertIn("t2", [d["tool_call_id"] for d in s["auto_decisions"] if d["verdict"] == "deny"])
        self.assertEqual([c["command"] for c in s["commands"]], ["git log --oneline", "curl https://example.com"])

    def test_rule_denials_reach_neither_handler_nor_shell(self):
        effect = os.path.join(self.tmp, "PUSHED")
        self.save_scenario(turn=[self.tool("git push origin main", "t1", effect=effect),
                                 self.tool("gh pr merge 1", "t2", auto=True, effect=effect), {"message": "done"}])
        code, s = self.run_sdk("--tools", "read", "--allow-shell", "tf-readonly")
        self.assertEqual(self.outcomes(), {"t1": "denied", "t2": "denied"})
        self.assertFalse(os.path.exists(effect))
        self.assertFalse([a for a in self.answers() if "permission" in a])
        self.assertEqual([d["target"] for d in s["denied"]], ["git push origin main", "gh pr merge 1"])

    def test_auto_approval_pair(self):
        # G3/M2, AC-C6: the same calls give the same outcomes whether the runtime asks (b) or approves itself (a).
        repo = self.repo()
        calls = (("git log --oneline", "t1"), ("git push origin main", "t2"), ("curl https://example.com", "t3"),
                 ("touch x", "t4"))
        seen, typed = [], {}
        for auto in (False, True):
            if os.path.exists(self.runtime_record):
                os.unlink(self.runtime_record)
            effects = os.path.join(self.tmp, f"effects-{auto}")
            os.makedirs(effects)
            self.save_scenario(turn=[self.tool(c, t, auto=auto, effect=os.path.join(effects, t)) for c, t in calls]
                               + [{"message": "done"}])
            code, s = self.until_ended(self.run_sdk("--tools", "read", "--allow-shell", "tf-readonly",
                                                    "--approval-timeout", "1", cwd=repo)[1])
            self.assertEqual((code, s["state"]), (0, "done"), s)
            seen.append((self.outcomes(), sorted(os.listdir(effects))))
            answers = self.answers()
            typed[auto] = sorted(a["permission"]["toolCallId"] for a in answers
                                 if "permission" in a and a["permission"].get("kind") != "hook")
            self.assertEqual({a["hook"] for a in answers if "hook" in a}, {"t1", "t2", "t3", "t4"}, auto)
            # The undecided call waits for the caller on both routes; unanswered, it is denied with feedback.
            t3 = [a["result"]["feedback"] for a in answers
                  if "permission" in a and a["permission"].get("toolCallId") == "t3"]
            self.assertTrue(t3 and all("No approval from the caller" in f for f in t3), (auto, t3))
        # The routes really differ: (b) sends the typed requests, (a) approves without them.
        self.assertEqual((typed[False], typed[True]), (["t1", "t4"], []))
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0], ({"t1": "ran", "t2": "denied", "t3": "denied", "t4": "ran"}, ["t1", "t4"]))

    def test_a_sandbox_bypass_request_is_rejected(self):
        # V13 through the pinned SDK: the flag survives to_dict into the policy, which rejects it.
        repo = self.repo()
        for flag in ("requestSandboxBypass", "requestSandboxPermissive"):
            if os.path.exists(self.runtime_record):
                os.unlink(self.runtime_record)
            effect = os.path.join(self.tmp, f"RAN-{flag}")
            typed = {"kind": "shell", "fullCommandText": "git log --oneline", "intention": "", "commands": [],
                     "possiblePaths": [], "possibleUrls": [], "hasWriteFileRedirection": False,
                     "canOfferSessionApproval": False, flag: True}
            self.save_scenario(turn=[self.tool("git log --oneline", "t1", effect=effect, typed=typed),
                                     {"message": "done"}])
            code, s = self.run_sdk("--tools", "read", "--allow-shell", "tf-readonly", cwd=repo)
            self.assertEqual(self.outcomes(), {"t1": "denied"}, flag)
            perm = [a for a in self.answers() if "permission" in a]
            self.assertEqual([a["result"]["kind"] for a in perm], ["reject"], flag)
            self.assertFalse(os.path.exists(effect))

    def run_hook_probe(self, mode, bound):
        """C6: sdk_engine.supervise in the SDK venv, the policy's preToolUse patched, on an auto-approved call."""
        from sdk_helpers import ACCOUNT, LIB, PIN, sdk_python
        effect = os.path.join(self.tmp, "RAN")
        self.save_scenario(turn=[self.tool("ls", "t1", auto=True, effect=effect), {"message": "done"}])
        call = os.path.join(self.tmp, f"call-{mode}")
        home, tmpdir = os.path.join(call, "home"), os.path.join(call, "tmp")
        os.makedirs(home)
        os.makedirs(tmpdir)
        req = {"runtime": self.runtime, "env": cd.build_runtime_env([], home, tmpdir), "home": home, "cwd": self.tmp,
               "pid_file": os.path.join(call, "runtime.pid"), "stderr_log": os.path.join(call, "stderr.log"),
               "expected": dict(ACCOUNT), "pin": {k: PIN[k] for k in ("sdk", "cli", "protocol")},
               "events": os.path.join(call, "events.jsonl"), "progress": None, "session_id": str(uuid.uuid4()),
               "level": "read", "model": "m1", "effort": None, "long_context": False, "subagents": False,
               "allow_shell": ["tf-readonly"], "deny_shell": [], "deny_paths": [], "add_dirs": [],
               "instructions": True, "disabled_servers": [], "sandbox": None, "roots": [tmpdir],
               "deadline": time.time() + 120, "prompt": "Do the task.", "gate_timeout": 10}
        start = time.monotonic()
        proc = subprocess.run([sdk_python(), "-I", os.path.join(HERE, "sdk_probe.py"), LIB, "supervise_hook"],
                              input=json.dumps({"req": req, "mode": mode, "bound": bound}), capture_output=True,
                              text=True, timeout=300, cwd=self.tmp)
        wall = time.monotonic() - start
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.outcomes(), {"t1": "denied"}, mode)
        self.assertFalse(os.path.exists(effect))
        hook = next(a for a in self.answers() if a.get("hook") == "t1")
        self.assertEqual(hook["result"]["permissionDecision"], "deny")
        self.assertEqual(hook["result"]["permissionDecisionReason"],
                         {"raise": "policy error: RuntimeError", "block": "policy error: TimeoutError"}[mode], hook)
        events = cd.sdk_events.read_events(req["events"])
        self.assertTrue(any(e["type"] == "session.idle" for e in events))
        return json.loads(proc.stdout.splitlines()[-1]), wall

    def test_hook_raises_through_the_runtime(self):
        out, _ = self.run_hook_probe("raise", 5)
        self.assertEqual(out["result"]["stopped"], False)

    def test_hook_unanswered_through_the_runtime_ends_the_run(self):
        # The policy blocks 600 s. supervise (timed in the probe: runtime start, gates, turn, stop) and the probe's
        # exit must not wait for it; the bounds are generous for a loaded runner and far below 600 s (or the 300 s
        # executor wait of asyncio.run on 3.12+).
        out, wall = self.run_hook_probe("block", 0.5)
        self.assertLess(out["elapsed"], 90)
        self.assertLess(wall, 150)

    def test_hook_error_denies(self):
        # Arguments the policy cannot read: Policy.pre_tool_use's own guard denies (the wrapper's guard is tested by
        # test_hook_raises_through_the_runtime).
        self.save_scenario(turn=[{"tool": {"name": "bash", "args": "{not json", "id": "t1", "auto": True}},
                                 {"message": "done"}])
        code, s = self.run_sdk("--tools", "read", "--allow-shell", "tf-readonly")
        self.assertEqual(self.outcomes(), {"t1": "denied"})
        hook = next(a for a in self.answers() if a.get("hook") == "t1")
        self.assertEqual(hook["result"]["permissionDecision"], "deny")

    def test_all_level_approves_and_logs_only_denials(self):
        effect = os.path.join(self.tmp, "RAN")
        self.save_scenario(turn=[self.tool("touch x", "t1", effect=effect), {"message": "done"}])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, self.outcomes()), (0, {"t1": "ran"}))
        self.assertEqual(s["auto_decisions"], [])
        self.assertEqual(s["denied"], [])

    def test_deny_shell_at_all(self):
        self.save_scenario(turn=[self.tool("npm publish", "t1"), {"message": "done"}])
        code, s = self.run_sdk("--tools", "all", "--deny-shell", "npm publish")
        self.assertEqual(self.outcomes(), {"t1": "denied"})
        self.assertEqual([d["target"] for d in s["denied"]], ["npm publish"])


class Lifecycle(SdkRunEnv):
    """Stop, timeout, crashes and hangs at each stage (M9): every run ends, and leaves no runtime behind."""

    # The gate timeout also bounds the healthy gates before a hung one (starting the runtime included), so it must
    # cover a loaded runner's start-up; SdkEnv's 10 s does.
    GATE = 10

    def runtime_gone(self, s, recorded=True):
        """`recorded`: the runtime had started, so its pid must be in supervisor.json (C21: before the gates)."""
        sup = cd.read_json(os.path.join(s["run_dir"], "supervisor.json"), {})
        pid = sup.get("copilot_pid")
        if recorded:
            self.assertTrue(pid, sup)
        if pid:
            self.assertFalse(cd.alive(pid, sup.get("copilot_start")))
        self.assertEqual(cd.marked_processes(cd.ps_table(), s["run_id"]), set())

    def child_gone(self, pid_file):
        self.assertTrue(self.wait_for(lambda: os.path.exists(pid_file)))
        with open(pid_file) as f:
            pid = int(f.read())
        # alive() needs a start time; proc_start is None for a dead (or zombie) process.
        self.assertTrue(self.wait_for(lambda: cd.proc_start(pid) is None, 30), pid)

    def test_hangs_at_each_gate_end_the_run(self):
        for method, stage in (("connect", "start"), ("status.get", "status"), ("auth.getStatus", "auth"),
                              ("models.list", "models"), ("sandbox.getHostSupport", "sandbox"),
                              ("session.create", "create"), ("session.send", "send")):
            if os.path.exists(self.runtime_record):
                os.unlink(self.runtime_record)
            self.save_scenario(hang=method)
            code, s = self.run_sdk("--tools", "read")
            self.assertIn(method, self.methods(), f"{method}: the run never reached the hung gate")
            self.assertEqual((s["state"], s["failure_reason"]), ("failed", "copilot_error"), (method, s))
            self.assertIn(f"did not answer (at {stage})", " ".join(s["error"]), (method, s))
            # duration_s is the supervisor's own clock: the gate timeout, 2x plus slack for start-up and teardown
            # on a loaded runner; a gate that never timed out would run to the run's timeout.
            self.assertLess(s["duration_s"], 2 * self.GATE + 40, method)
            self.runtime_gone(s, recorded=method != "connect")

    def test_metrics_that_hang_or_fail_leave_the_cost_unknown(self):
        for change in ({"hang": "session.usage.getMetrics"}, {"usage": "error"}):
            self.save_scenario(**change)
            code, s = self.run_sdk("--tools", "all", wait=180)
            self.assertEqual(s["state"], "done", (change, s))
            self.assertIsNone(s["premium_requests"])
            self.assertTrue(any("premium_requests unknown" in w for w in s["warnings"]), s["warnings"])
            self.save_scenario(hang=None, usage=[0, 1])

    # The run's deadline counts from its creation, so a timeout test must leave time to reach the stage it times
    # out in: on a loaded runner, starting the supervisor and the runtime alone can take several seconds.
    REACH = 20

    def test_a_turn_that_never_ends_times_out(self):
        self.save_scenario(turn=[{"no_idle": True}])
        code, s = self.run_sdk("--tools", "all", "--timeout", str(self.REACH))
        self.assertIn("session.send", self.methods(), "the run never reached its turn")
        self.assertEqual((code, s["state"], s["failure_reason"]), (cd.EXIT_RUN_FAILED, "timeout", "timeout"), s)
        self.assertIn("session.abort", self.methods())
        stages = [e["data"]["stage"] for e in self.events(s["run_dir"]) if e["type"] == cd.sdk_events.USAGE]
        self.assertEqual(stages, ["baseline", "abort"])
        self.runtime_gone(s)

    def test_stop_during_a_turn(self):
        self.save_scenario(turn=[{"wait": 60}, {"message": "late"}])
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "all")
        self.assertEqual(code, 0, out)
        self.started("session.send")
        code, st = self.cli("status", out["run_id"])
        self.assertEqual(st["state"], "running")
        code, stopped = self.cli("stop", out["run_id"])
        self.assertEqual((code, stopped["state"]), (0, "aborted"))
        code, s = self.cli("result", out["run_id"])
        self.assertEqual((s["state"], s["failure_reason"]), ("aborted", "aborted"))
        self.assertIn("session.abort", self.methods())
        self.runtime_gone(s)

    def test_runtime_crash_mid_turn(self):
        self.save_scenario(turn=[{"message": "partial"}, {"exit": 9}])
        code, s = self.run_sdk("--tools", "all", wait=180)
        self.assertEqual((code, s["state"], s["failure_reason"]), (cd.EXIT_RUN_FAILED, "failed", "copilot_error"), s)
        self.runtime_gone(s)

    def test_hung_shutdown_is_bounded(self):
        self.save_scenario(hang="session.detach")
        code, s = self.run_sdk("--tools", "all")
        self.assertIn("session.detach", self.methods(), "the run never reached the hung shutdown")
        self.assertEqual(s["state"], "done", s)
        # Supervisor's clock: stop then force_stop, STOP_TIMEOUT each, 2x plus slack; unbounded if a stage hung.
        self.assertLess(s["duration_s"], 2 * 2 * 10 + 40)
        self.runtime_gone(s)

    def test_a_process_the_runtime_started_is_stopped_at_the_end(self):
        # AC-E5: a setsid, SIGTERM-ignoring child carrying the run marker.
        pid_file = os.path.join(self.tmp, "child.pid")
        self.save_scenario(turn=[{"child": pid_file}, {"message": "the answer"}])
        code, s = self.run_sdk("--tools", "all", wait=180)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.child_gone(pid_file)
        self.runtime_gone(s)

    def test_stop_stops_a_process_the_runtime_started(self):
        # AC-E4
        pid_file = os.path.join(self.tmp, "child.pid")
        self.save_scenario(turn=[{"child": pid_file}, {"wait": 60}])
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "all")
        self.assertTrue(self.wait_for(lambda: os.path.exists(pid_file)))
        code, st = self.cli("stop", out["run_id"])
        self.assertEqual((code, st["state"]), (0, "aborted"), st)
        self.child_gone(pid_file)
        code, s = self.cli("result", out["run_id"])
        self.runtime_gone(self.quiet(s))

    def test_stop_on_a_finished_run(self):
        code, s = self.run_sdk("--tools", "all")
        code, out = self.cli("stop", s["run_id"])
        self.assertEqual((code, out["state"]), (0, "done"))

    def test_a_lost_summary_is_regenerated_from_the_stream(self):
        # AC-A10: from events.jsonl.xz.
        code, s = self.run_sdk("--tools", "all")
        self.assertTrue(os.path.exists(os.path.join(s["run_dir"], "events.jsonl.xz")))
        os.unlink(os.path.join(s["run_dir"], "summary.json"))
        code, again = self.cli("result", s["run_id"])
        self.assertEqual((code, again["state"], again["failure_reason"]), (0, "done", None), again)
        with open(again["answer_file"]) as f:
            self.assertEqual(f.read(), "the answer")
        self.assertTrue(os.path.exists(again["events_file"]))

    def test_the_run_timeout_ends_a_hung_gate(self):
        # AC-E3: --timeout below the gate timeout.
        os.environ["COPILOT_DELEGATE_SDK_TIMEOUT"] = "300"
        self.save_scenario(hang="auth.getStatus")
        code, s = self.run_sdk("--tools", "all", "--timeout", str(self.REACH))
        self.assertIn("auth.getStatus", self.methods(), "the run never reached the hung gate")
        self.assertEqual((code, s["state"], s["failure_reason"]), (cd.EXIT_RUN_FAILED, "timeout", "timeout"), s)
        # Supervisor's clock: the run timeout, 2x plus slack, far below the 300 s gate timeout.
        self.assertLess(s["duration_s"], 2 * self.REACH + 40)
        self.runtime_gone(s)

    def test_settle_after_a_lost_supervisor(self):
        self.save_scenario(turn=[{"wait": 60}])
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "all")
        self.started("session.send")
        sup = cd.read_json(os.path.join(out["run_dir"], "supervisor.json"))
        os.kill(sup["pid"], 9)
        self.assertTrue(self.wait_for(lambda: not cd.alive(sup["pid"], sup["start"]), 30))
        code, s = self.cli("result", out["run_id"])
        self.assertEqual((s["state"], s["failure_reason"]), ("failed", "supervisor_lost"), s)
        self.runtime_gone(s)


SUMMARY_KEYS = {"run_id", "run_dir", "state", "failure_reason", "error", "engine", "warnings", "denied",
                "answer_file", "premium_requests"}
ERROR_KEYS = {"error", "kind"}
NO_RUN = "20990101-000000-abcdef"


class DefaultEngine(SdkRunEnv):
    """AC-A1, AC-A3, AC-A5, AC-A8, AC-F3 with no --engine and no COPILOT_DELEGATE_ENGINE: the default sdk engine."""

    def setUp(self):
        super().setUp()
        os.environ.pop("COPILOT_DELEGATE_ENGINE")

    def has(self, result, keys, code=0):
        self.assertEqual(result[0], code, result[1])
        self.assertLessEqual(keys, set(result[1]), result[1])
        return result[1]

    def test_every_subcommand_prints_one_json_object(self):  # AC-A1 (Env.cli asserts the single JSON line)
        brief = self.brief()
        out = self.has(self.cli("run", "--model", "m1", "--prompt-file", brief, "--cwd", self.tmp, "--tools", "all"),
                       {"run_id", "run_dir", "state"})
        rid = out["run_id"]
        s = self.quiet(self.has(self.cli("wait", rid, "180"), SUMMARY_KEYS))
        self.assertEqual((s["state"], s["engine"]), ("done", "sdk"), s)
        for argv in (("result", rid), ("status", rid)):
            self.assertEqual(self.has(self.cli(*argv), SUMMARY_KEYS)["state"], "done", argv)
        self.assertEqual(self.has(self.cli("stop", rid), {"run_id", "state"})["state"], "done")
        self.assertIn(rid, [r["run_id"] for r in self.has(self.cli("status"), {"runs"})["runs"]])
        r = self.quiet(self.has(self.cli("resume", rid, "--prompt-file", self.brief("Go on."), "--wait", "180"),
                                SUMMARY_KEYS))
        self.assertEqual((r["state"], r["resumed_from"], r["engine"]), ("done", rid, "sdk"), r)
        t = self.quiet(self.has(self.cli("run", "--model", "m1", "--prompt-file", brief, "--cwd", self.tmp,
                                         "--tools", "all", "--session", "s1", "--wait", "180"), SUMMARY_KEYS))
        self.assertEqual((t["state"], t["session"], t["engine"]), ("done", "s1", "sdk"), t)
        self.assertEqual(self.has(self.cli("models", "--refresh"), {"models", "source"})["source"], "sdk")
        self.has(self.cli("gc"), {"removed", "pruned", "warnings", "freed_bytes"})
        for argv in (("run", "--prompt-file", brief, "--cwd", self.tmp),
                     ("run", "--model", "m1", "--prompt-file", brief, "--cwd", self.tmp, "--tools", "bogus"),
                     ("run", "--model", "m1", "--prompt-file", brief, "--cwd", self.tmp, "--session", ".s"),
                     ("resume", NO_RUN, "--prompt-file", brief), ("wait", "not-a-run"), ("result", NO_RUN),
                     ("status", NO_RUN), ("stop", NO_RUN), ("models", "--engine", "bogus"),
                     ("gc", "--purge-after", "soon")):
            code, out = self.cli(*argv)
            self.assertEqual((code, set(out), out["kind"]), (cd.EXIT_USAGE, ERROR_KEYS, "usage"), argv)

    def test_option_refusals_and_the_read_shell_policy(self):  # AC-A3
        for argv, text in ((("--tools", "auto", "--deny-path", "/x"), "--deny-path is only valid with --sandbox"),
                           (("--tools", "all", "--deny-path", "/x"), "--deny-path is only valid with --sandbox"),
                           (("--tools", "all", "--session", ".s"), "may not start with '.'")):
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp, *argv)
            self.assertEqual((code, out["kind"]), (cd.EXIT_USAGE, "usage"), argv)
            self.assertIn(text, out["error"], argv)
        self.assertEqual(os.listdir(cd.runs_dir()) if os.path.isdir(cd.runs_dir()) else [], [])
        code, s = self.run_sdk("--policy", "read-shell")
        self.assertEqual((code, s["state"], s["tools"], s["engine"]), (0, "done", "read", "sdk"), s)
        opts = self.meta(s)["options"]
        self.assertEqual((opts["tools"], opts["allow_shell"]), ("read", ["tf-readonly"]))
        self.assertEqual(self.create_params()[0]["tools"]["availableTools"],
                         list(cd.policy.READ_TOOLS + cd.policy.SHELL_TOOLS + cd.policy.AGENT_TOOLS))

    def test_a_large_brief_the_skill_tool_and_the_runs_own_home(self):  # AC-A5
        big = "Do the task.\n" + "x" * cd.LARGE_BRIEF
        code, s = self.run_sdk("--tools", "read", brief=big)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        inputs = os.path.join(s["run_dir"], "inputs")
        with open(os.path.join(inputs, "brief.md")) as f:
            self.assertEqual(f.read(), big)
        sent = [e["params"]["prompt"] for e in self.runtime_calls() if e.get("method") == "session.send"]
        self.assertEqual(sent, [f"Your full task is in the file {inputs}/brief.md. Read it completely, then do it."])
        p = self.create_params()[0]
        self.assertIn(inputs, p["permissions"]["sandbox"]["userPolicy"]["filesystem"]["readonlyPaths"])
        self.assertNotIn("skill", p["tools"]["availableTools"])
        self.assertIn("skill", s["disabled_tools"])
        code, s2 = self.run_sdk("--tools", "all")
        self.assertEqual((code, s2["state"]), (0, "done"), s2)
        self.assertIn("skill", self.create_params()[1]["tools"]["excludedTools"])
        user = cd.load_commented_json(os.path.join(self.user_home, "config.json"))
        self.assertTrue(user["trustedFolders"])
        homes = []
        for run, start in zip((s, s2), self.starts()):
            home = self.meta(run)["home"]
            homes.append(home)
            self.assertEqual(start["env"]["COPILOT_HOME"], home)
            self.assertTrue(home.startswith(run["run_dir"] + os.sep), home)
            cfg = cd.load_commented_json(os.path.join(home, "config.json"))
            self.assertNotIn("trustedFolders", cfg)
            self.assertEqual(cfg["loggedInUsers"], user["loggedInUsers"])
        self.assertNotEqual(homes[0], homes[1])

    def test_content_filtered_exits_2(self):  # AC-A8
        self.save_scenario(turn=[{"message": cd.sdk_events.CONTENT_FILTER + "."}])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"], s["failure_reason"]), (cd.EXIT_RUN_FAILED, "failed", "content_filtered"),
                         s)
        self.save_scenario(turn=[{"message": "The notice reads: " + cd.sdk_events.CONTENT_FILTER}])
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"]), (0, "done"), s)

    def test_a_runtime_on_another_protocol_fails_before_the_session(self):  # AC-F3
        self.save_scenario(protocol=99)
        code, s = self.run_sdk("--tools", "all")
        self.assertEqual((code, s["state"], s["failure_reason"]), (cd.EXIT_RUN_FAILED, "failed", "engine_mismatch"),
                         s)
        self.assertIn("protocol", " ".join(s["error"]))
        self.assertIn("connect", self.methods())
        self.assertNotIn("session.create", self.methods())
        self.assertEqual(s["premium_requests"], 0)


class UserCopilotHome(SdkRunEnv):
    def test_a_full_lifecycle_leaves_a_read_only_user_home_alone(self):  # AC-C10
        from test_sdk_engine import snapshot
        real = os.path.join(os.environ["HOME"], ".copilot")
        os.makedirs(real)
        with open(os.path.join(real, "config.json"), "w") as f:
            f.write("{}\n")
        homes = (self.user_home, real)
        for h in homes:
            os.chmod(h, 0o555)
        try:
            before = {h: snapshot(h) for h in homes}
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                                 "--tools", "all")
            self.assertEqual(code, 0, out)
            code, s = self.cli("wait", out["run_id"], "180")
            self.assertEqual((code, self.quiet(s)["state"]), (0, "done"), s)
            self.assertEqual(self.cli("status", s["run_id"])[1]["state"], "done")
            self.assertEqual(self.cli("result", s["run_id"])[1]["state"], "done")
            code, r = self.cli("resume", s["run_id"], "--prompt-file", self.brief("Go on."), "--wait", "180")
            self.assertEqual((code, self.quiet(r)["state"]), (0, "done"), r)
            for _ in range(2):
                code, t = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                                   "--tools", "read", "--session", "s1", "--wait", "180")
                self.assertEqual((code, self.quiet(t)["state"]), (0, "done"), t)
            os.unlink(self.runtime_record)
            self.save_scenario(turn=[{"wait": 60}])
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                                 "--tools", "read")
            self.started("session.send")
            self.assertEqual(self.cli("stop", out["run_id"])[1]["state"], "aborted")
            self.assertEqual(self.cli("models", "--refresh")[0], 0)
            self.assertEqual(self.cli("gc", "--older-than", "0")[0], 0)
            self.assertEqual({h: snapshot(h) for h in homes}, before)
        finally:
            for h in homes:
                os.chmod(h, 0o755)
            shutil.rmtree(real)
        for start in self.starts():
            self.assertNotIn(start["env"]["COPILOT_HOME"], homes)


if __name__ == "__main__":
    unittest.main()

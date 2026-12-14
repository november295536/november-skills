import argparse
import json
import os
import shutil
import unittest

from helpers import Env, cd


def slurp(path):
    with open(path) as f:
        return f.read()


def opts(**kw):
    base = dict(cd.DEFAULTS, model="m1", cwd="/tmp")
    base.update(kw)
    return base


def args(**kw):
    ns = argparse.Namespace(**{k: None for k in cd.DEFAULTS}, policy=None)
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


class ToolLevels(unittest.TestCase):
    def test_read_level_lists_only_read_tools_and_agents(self):
        a = cd.tool_args(opts(tools="read"))
        avail = a[a.index("--available-tools") + 1: a.index("--allow-all-tools")]
        self.assertEqual(avail, ["view", "grep", "glob", "web_fetch", "web_search",
                                 "task", "read_agent", "write_agent", "list_agents"])
        self.assertIn("--allow-all-urls", a)

    def test_edit_level_adds_edit_tools_not_shell(self):
        a = cd.tool_args(opts(tools="edit", subagents=False))
        self.assertTrue({"create", "edit", "apply_patch"} <= set(a))
        self.assertFalse({"bash", "read_bash", "stop_bash", "list_bash"} & set(a))
        self.assertFalse({"task", "read_agent", "write_agent", "list_agents"} & set(a))

    def test_allow_shell_never_uses_allow_all_tools(self):
        a = cd.tool_args(opts(tools="edit", allow_shell=["ls", "git status"]))
        self.assertNotIn("--allow-all-tools", a)
        self.assertIn("shell(ls)", a)
        self.assertIn("shell(git status)", a)
        self.assertIn("bash", a)
        self.assertEqual(a[a.index("--allow-tool") + 1], "write")

    def test_all_level_excludes_skill_and_optionally_agents(self):
        a = cd.tool_args(opts(tools="all"))
        self.assertNotIn("--available-tools", a)
        self.assertEqual(a[a.index("--excluded-tools") + 1], "skill")
        a = cd.tool_args(opts(tools="all", subagents=False))
        self.assertEqual(a[a.index("--excluded-tools") + 1: a.index("--allow-all-tools")],
                         ["skill", "task", "read_agent", "write_agent", "list_agents"])


class Argv(unittest.TestCase):
    def argv(self, **kw):
        return cd.build_argv(opts(**kw), "PROMPT", [])

    def test_always_flags_and_never_dangerous(self):
        for kw in ({}, {"tools": "read"}, {"tools": "edit", "allow_shell": ["ls"]}, {"sandbox": True}):
            a = self.argv(**kw)
            for flag in ("--disable-builtin-mcps", "--no-ask-user", "--no-auto-update", "--output-format"):
                self.assertIn(flag, a)
            # Removed in Copilot CLI 1.0.105; passing them makes every launch fail.
            for removed in ("--no-remote", "--no-remote-export"):
                self.assertNotIn(removed, a)
            for bad in ("--yolo", "--allow-all", "--allow-all-paths", "--autopilot", "--fleet"):
                self.assertNotIn(bad, a)
            self.assertEqual(a[-2:], ["-p", "PROMPT"])

    def test_outward_deny_always_present_and_deny_shell_added(self):
        a = self.argv(deny_shell=["git reset"])
        denied = [a[i + 1] for i, x in enumerate(a) if x == "--deny-tool"]
        for cmd in ["git push", "gh:*", "aws:*", "terraform:*", "kubectl:*", "npm publish", "yarn npm", "git reset"]:
            self.assertIn(f"shell({cmd})", denied)

    def test_optional_flags(self):
        a = self.argv(effort="xhigh", long_context=True, add_dirs=["/x"], instructions=False, sandbox=True)
        self.assertEqual(a[a.index("--reasoning-effort") + 1], "xhigh")
        self.assertEqual(a[a.index("--context") + 1], "long_context")
        self.assertEqual(a[a.index("--add-dir") + 1], "/x")
        self.assertIn("--no-custom-instructions", a)
        self.assertIn("--experimental", a)
        a = self.argv()
        self.assertNotIn("--reasoning-effort", a)
        self.assertNotIn("--experimental", a)
        self.assertNotIn("--no-custom-instructions", a)


class Options(Env):
    def test_flags_override_policy_and_lists_merge(self):
        pol = os.path.join(self.tmp, "p.json")
        with open(pol, "w") as f:
            json.dump({"model": "a", "tools": "read", "deny_shell": ["git reset"]}, f)
        o = cd.resolve_options(args(policy=pol, model="b", deny_shell=["git clean"], cwd=self.tmp))
        self.assertEqual(o["model"], "b")
        self.assertEqual(o["tools"], "read")
        self.assertEqual(o["deny_shell"], ["git reset", "git clean"])

    def test_validation(self):
        bad = [dict(), dict(model="m", tools="x"), dict(model="m", tools="all", allow_shell=["ls"]), dict(model="m", deny_paths=["/x"]),
               dict(model="m", env=["GH_TOKEN"]), dict(model="m", cwd="/nonexistent-dir"),
               dict(model="m", timeout=0)]
        for kw in bad:
            kw.setdefault("cwd", self.tmp)
            with self.assertRaises(cd.UsageError, msg=kw):
                cd.resolve_options(args(**kw))

    def test_default_level(self):
        o = cd.resolve_options(args(model="m", cwd=self.tmp))
        self.assertEqual(o["tools"], "auto")
        self.assertEqual(cd.resolve_options(args(model="m", allow_shell=["ls"], cwd=self.tmp))["tools"], "auto")
        self.assertEqual(cd.resolve_options(args(model="m", cwd=self.tmp), engine="cli")["tools"], "all")
        self.assertEqual(cd.resolve_options(args(model="m", tools="all", cwd=self.tmp))["tools"], "all")
        # A session's next turn keeps the level its last turn recorded.
        rid = "20260101-000000-abcdef"
        os.makedirs(os.path.join(cd.runs_dir(), rid))
        cd.write_json_atomic(os.path.join(cd.runs_dir(), rid, "run.json"), {"options": {"tools": "all"}})
        os.makedirs(cd.session_dir("s1"))
        cd.write_json_atomic(os.path.join(cd.session_dir("s1"), "session.json"), {"current_run": rid})
        self.assertEqual(cd.resolve_options(args(model="m", session="s1", cwd=self.tmp))["tools"], "all")
        self.assertEqual(cd.resolve_options(args(model="m", session="s1", tools="read", cwd=self.tmp))["tools"],
                         "read")
        self.assertEqual(cd.resolve_options(args(model="m", session="new", cwd=self.tmp))["tools"], "auto")
        resolved = {}
        cd.resolve_options(args(model="m", session="s1", cwd=self.tmp), "sdk", resolved)
        self.assertEqual(resolved, {"inherited": True})
        resolved = {}
        cd.resolve_options(args(model="m", session="s1", tools="read", cwd=self.tmp), "sdk", resolved)
        self.assertEqual(resolved, {})
        # a legacy edit turn continues at auto; an auto turn cannot continue on the CLI engine without --tools
        for recorded, sdk, cli in (("edit", "auto", None), ("auto", "auto", None), ("read", "read", "read")):
            cd.write_json_atomic(os.path.join(cd.runs_dir(), rid, "run.json"), {"options": {"tools": recorded}})
            with self.subTest(recorded=recorded):
                self.assertEqual(cd.resolve_options(args(model="m", session="s1", cwd=self.tmp))["tools"], sdk)
                if cli is None:
                    with self.assertRaisesRegex(cd.UsageError, "last turn ran at --tools auto.*pass --tools"):
                        cd.resolve_options(args(model="m", session="s1", cwd=self.tmp), engine="cli")
                    self.assertEqual(cd.resolve_options(args(model="m", session="s1", tools="all", cwd=self.tmp),
                                                        engine="cli")["tools"], "all")
                else:
                    self.assertEqual(cd.resolve_options(args(model="m", session="s1", cwd=self.tmp),
                                                        engine="cli")["tools"], cli)
        # a purged last turn: the level session.json recorded
        shutil.rmtree(os.path.join(cd.runs_dir(), rid))
        cd.write_json_atomic(os.path.join(cd.session_dir("s1"), "session.json"),
                             {"current_run": rid, "last_tools": "read"})
        self.assertEqual(cd.resolve_options(args(model="m", session="s1", cwd=self.tmp))["tools"], "read")

    def test_policy_by_name(self):
        """M8: a name without a slash is a built-in policy, found through the module's own location."""
        builtin = os.path.realpath(os.path.join(os.path.dirname(cd.__file__), "..", "policies", "read-shell.json"))
        self.assertEqual(os.path.realpath(cd.policy_path("read-shell")), builtin)
        self.assertEqual(os.path.realpath(cd.policy_path("read-shell.json")), builtin)
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            with open("read-shell.json", "w") as f:  # a file of that name in the cwd is not taken for it
                json.dump({"tools": "all"}, f)
            o = cd.resolve_options(args(policy="read-shell", model="m", cwd=self.tmp))
            self.assertEqual((o["tools"], o["allow_shell"]), ("read", ["tf-readonly"]))  # X5
            self.assertEqual(o["add_dirs"], [])
            self.assertEqual(cd.resolve_options(args(policy="./read-shell.json", model="m"))["tools"], "all")
            with self.assertRaises(cd.UsageError) as e:
                cd.resolve_options(args(policy="nope", model="m"))
            self.assertIn("read-shell", str(e.exception))
        finally:
            os.chdir(cwd)

    def test_policy_unknown_field_refused(self):
        pol = os.path.join(self.tmp, "p.json")
        with open(pol, "w") as f:
            json.dump({"model": "a", "yolo": True}, f)
        with self.assertRaises(cd.UsageError):
            cd.resolve_options(args(policy=pol, cwd=self.tmp))

    def test_policy_value_types(self):
        pol = os.path.join(self.tmp, "p.json")
        for bad in ({"deny_shell": "git reset"}, {"timeout": "x"}, {"isolate": "false"}, {"add_dirs": "/data"},
                    {"subagents": "no"}, {"timeout": True}, {"model": 5}, []):
            with open(pol, "w") as f:
                json.dump(bad, f)
            with self.assertRaises(cd.UsageError, msg=bad):
                cd.resolve_options(args(policy=pol, model="m", cwd=self.tmp))
        with open(pol, "w") as f:
            json.dump({"subagents": "off", "deny_shell": ["git reset"], "timeout": 60}, f)
        o = cd.resolve_options(args(policy=pol, model="m", cwd=self.tmp))
        self.assertEqual((o["subagents"], o["deny_shell"], o["timeout"]), (False, ["git reset"], 60))

    def test_followup_option(self):
        self.assertTrue(cd.resolve_options(args(model="m", cwd=self.tmp))["followup"])
        self.assertIs(cd.make_parser().parse_args(["run", "--no-followup"]).followup, False)
        self.assertIsNone(cd.make_parser().parse_args(["run"]).followup)
        pol = os.path.join(self.tmp, "p.json")
        for policy, flag, want in (({"followup": False}, None, False), ({"followup": True}, False, False),
                                   ({"followup": True}, None, True)):
            with open(pol, "w") as f:
                json.dump(policy, f)
            o = cd.resolve_options(args(policy=pol, model="m", cwd=self.tmp, followup=flag))
            self.assertIs(o["followup"], want, (policy, flag))
        with open(pol, "w") as f:
            json.dump({"followup": "no"}, f)
        with self.assertRaises(cd.UsageError):
            cd.resolve_options(args(policy=pol, model="m", cwd=self.tmp))

    def test_passed_env_replaces_the_compile_cache_default(self):
        os.environ["NODE_DISABLE_COMPILE_CACHE"] = "0"
        self.assertEqual(cd.build_env(opts(env=["NODE_DISABLE_COMPILE_CACHE"]), "/h", "/t")["NODE_DISABLE_COMPILE_CACHE"],
                         "0")
        self.assertEqual(cd.build_env(opts(), "/h", "/t")["NODE_DISABLE_COMPILE_CACHE"], "1")

    def test_passed_env_cannot_replace_wrapper_values(self):
        os.environ.update(COPILOT_HOME="/real", TMPDIR="/other")
        env = cd.build_env(opts(env=["COPILOT_HOME", "TMPDIR"]), "/home", "/tmpdir")
        self.assertEqual((env["COPILOT_HOME"], env["TMPDIR"]), ("/home", "/tmpdir"))

    def test_session_names(self):
        for bad in (".", "..", ".hidden", "a/b", ""):
            with self.assertRaises(cd.UsageError, msg=bad):
                cd.check_session_name(bad)
        self.assertEqual(cd.check_session_name("review-2.1"), "review-2.1")

    def test_env_is_clean(self):
        os.environ.update(GH_TOKEN="secret", AWS_SECRET_ACCESS_KEY="secret", KEEP_ME="1")
        env = cd.build_env(opts(env=["KEEP_ME"]), "/home", "/tmpdir")
        self.assertEqual(set(env), {"HOME", "USER", "PATH", "LANG", "TERM", "TMPDIR", "COPILOT_HOME",
                                    "NODE_DISABLE_COMPILE_CACHE", "KEEP_ME"})
        self.assertEqual((env["COPILOT_HOME"], env["NODE_DISABLE_COMPILE_CACHE"]), ("/home", "1"))

    def test_home_copies_identity_without_trust_and_leaves_user_home(self):
        before = slurp(os.path.join(self.user_home, "config.json"))
        home = os.path.join(self.tmp, "h")
        cd.prepare_home(home, cd.build_settings(opts(), ["explore", "general-purpose"]))
        cfg = json.loads(slurp(os.path.join(home, "config.json")))
        self.assertEqual(cfg["lastLoggedInUser"]["login"], "someone")
        self.assertNotIn("trustedFolders", cfg)
        settings = json.loads(slurp(os.path.join(home, "settings.json")))
        self.assertFalse(settings["includeCoAuthoredBy"])
        self.assertFalse(settings["continueOnAutoMode"])
        self.assertEqual(settings["subagents"]["agents"]["explore"],
                         {"model": "inherit", "effortLevel": "inherit", "contextTier": "inherit"})
        self.assertNotIn("sandbox", settings)
        self.assertEqual(slurp(os.path.join(self.user_home, "config.json")), before)

    def test_existing_home_loses_trusted_folders(self):
        home = os.path.join(self.tmp, "h")
        os.makedirs(home)
        with open(os.path.join(home, "config.json"), "w") as f:
            json.dump({"trustedFolders": ["/repo"], "firstLaunchAt": "x"}, f)
        cd.prepare_home(home, {})
        cfg = json.loads(slurp(os.path.join(home, "config.json")))
        self.assertNotIn("trustedFolders", cfg)
        self.assertEqual(cfg["firstLaunchAt"], "x")

    def test_sandbox_settings(self):
        s = cd.build_settings(opts(sandbox=True, deny_paths=["/secret"]), [])
        self.assertTrue(s["sandbox"]["enabled"])
        self.assertFalse(s["sandbox"]["allowBypass"])
        self.assertFalse(s["sandbox"]["allowDevToolAccess"])
        self.assertEqual(s["sandbox"]["userPolicy"]["filesystem"]["deniedPaths"], ["/secret"])
        self.assertNotIn("auth", s["sandbox"])

    def test_prompt_prefix_and_large_brief(self):
        text, inputs = cd.compose_prompt(opts(deny_shell=["git reset"]), "BRIEF", self.tmp)
        self.assertTrue(text.startswith(cd.OUTWARD_LINE))
        self.assertIn("git reset", text)
        self.assertIsNone(inputs)
        text, inputs = cd.compose_prompt(opts(), "x" * (cd.LARGE_BRIEF + 1), self.tmp)
        self.assertLess(len(text), 2000)
        self.assertEqual(slurp(os.path.join(inputs, "brief.md")), "x" * (cd.LARGE_BRIEF + 1))

    def test_repo_agents_found(self):
        r = self.repo()
        os.makedirs(os.path.join(r, ".github", "agents"))
        with open(os.path.join(r, ".github", "agents", "x.agent.md"), "w") as f:
            f.write("---\nname: leaky\nmodel: cheap\n---\n")
        with open(os.path.join(r, ".github", "agents", "y.agent.md"), "w") as f:
            f.write("no front matter\n")
        self.assertEqual(cd.repo_agent_names(os.path.join(r, "sub")), ["leaky", "y"])


if __name__ == "__main__":
    unittest.main()

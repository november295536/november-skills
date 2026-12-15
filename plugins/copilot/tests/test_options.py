"""Run options (resolve_options), the prompt, the runtime environment and the run's Copilot home."""
import argparse
import json
import os
import unittest

from helpers import Env, cd


def slurp(path):
    with open(path) as f:
        return f.read()


def args(**kw):
    ns = argparse.Namespace(**{k: None for k in cd.DEFAULTS})
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


class Options(Env):
    def test_validation(self):
        bad = [dict(), dict(model="m", tools="x"), dict(model="m", tools="all"), dict(model="m", tools="edit"),
               dict(model="m", cwd="/nonexistent-dir"), dict(model="m", timeout=0), dict(model="m", schema="")]
        for kw in bad:
            kw.setdefault("cwd", self.tmp)
            with self.assertRaises(cd.UsageError, msg=kw):
                cd.resolve_options(args(**kw))

    def test_defaults(self):
        o = cd.resolve_options(args(model="m", cwd=self.tmp, add_dirs=[self.tmp + "/../" + os.path.basename(self.tmp)]))
        self.assertEqual((o["tools"], o["timeout"], o["isolate"], o["add_dirs"]), ("auto", 3600, False, [self.tmp]))
        self.assertEqual(cd.resolve_options(args(model="m", tools="read", cwd=self.tmp))["tools"], "read")

    def test_runtime_env_inherits_the_callers(self):
        os.environ.update(GH_TOKEN="secret", AWS_SECRET_ACCESS_KEY="secret", KEEP_ME="1", COPILOT_HOME="/real")
        env = cd.build_runtime_env("/home", "/tmpdir", run_id="r1")
        self.assertEqual((env["GH_TOKEN"], env["AWS_SECRET_ACCESS_KEY"], env["KEEP_ME"]), ("secret", "secret", "1"))
        self.assertNotIn("GH_TOKEN", cd.build_runtime_env("/home", "/tmpdir", account={"host": "h", "login": "l"}))
        self.assertEqual((env["COPILOT_HOME"], env["TMPDIR"], env["NODE_DISABLE_COMPILE_CACHE"], env[cd.RUN_MARKER]),
                         ("/home", "/tmpdir", "1", "r1"))

    def test_home_copies_identity_without_trust_and_leaves_user_home(self):
        before = slurp(os.path.join(self.user_home, "config.json"))
        home = os.path.join(self.tmp, "h")
        cd.prepare_home(home, cd.build_settings(["explore", "general-purpose"]))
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

    def test_prompt_read_line_and_large_brief(self):
        self.assertEqual(cd.compose_prompt("BRIEF", self.tmp, "auto"), ("BRIEF", None))
        self.assertEqual(cd.compose_prompt("BRIEF", self.tmp, "read"), (cd.READ_SHELL_LINE + "\n\nBRIEF", None))
        big = "x" * (cd.LARGE_BRIEF + 1)
        for level in ("auto", "read"):
            text, inputs = cd.compose_prompt(big, os.path.join(self.tmp, level), level)
            self.assertLess(len(text), 2000)
            self.assertEqual(text.startswith(cd.READ_SHELL_LINE), level == "read", level)
            self.assertTrue(text.endswith(f"{inputs}/brief.md. Read it completely, then do it."), text)
            self.assertEqual(slurp(os.path.join(inputs, "brief.md")), big)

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

"""The approval chain (rules, then the judge, then the caller) at both levels, the environment the runtime and its
shells get with and without `account`, and the `subagents` setting, end to end through tests/fake_runtime.py."""
from sdk_helpers import AUTH, cd  # noqa: F401 (first: offline guard)

import os
import stat
import subprocess
import sys
from unittest import mock

from test_sdk_decisions import DecisionEnv, bash
from test_sdk_resume import SdkConversationEnv

APPROVE = {"status": "completed", "recommendation": "approve", "rationale": "fine"}
REQUIRE = {"status": "completed", "recommendation": "requireApproval", "rationale": "ask the user"}


class Chain(DecisionEnv):
    def decided(self, s):
        return {d["tool_call_id"]: (d["verdict"], d["stage"]) for d in s["auto_decisions"]}

    def run_denying(self, level, turn, **scenario):
        """Run to the end, denying whatever reaches the caller; (summary, ids that reached the caller)."""
        if not hasattr(self, "work"):
            self.work = self.repo()
        out = self.start("--tools", level, cwd=self.work, turn=turn, **scenario)
        rid, asked = out["run_id"], []
        while out["state"] in cd.ACTIVE:
            for a in out.get("approvals") or []:
                if a["tool_call_id"] not in asked:
                    asked.append(a["tool_call_id"])
                    self.cli("deny", rid, "--id", a["id"], "--reason", "no")
            out = self.status_of(rid)
        code, s = self.finish(rid)
        self.assertEqual((code, s["state"]), (0, "done"), s)
        return s, asked

    def test_rules_then_judge_then_caller_at_both_levels(self):
        for level in ("read", "auto"):
            with self.subTest(level=level):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                turn = [bash("ls", "rule", assessment=APPROVE), bash("make lint", "judged", assessment=APPROVE),
                        bash("make deploy-docs", "asked", assessment=REQUIRE), {"message": "done"}]
                s, asked = self.run_denying(level, turn)
                decided = self.decided(s)
                self.assertEqual(decided["judged"], ("approve", "judge"))
                self.assertEqual(asked, ["asked"])
                self.assertEqual(decided["rule"], ("approve", "rule"))
                self.assertEqual(self.create_params()[0]["permissions"]["mode"], "assisted")

    def test_known_outward_actions_reach_the_caller_whatever_the_judge_says(self):
        cmds = ["git push origin HEAD", "gh pr create --fill", "sh -c 'npm publish'", "aws s3 rm s3://b/k"]
        for level in ("read", "auto"):
            with self.subTest(level=level):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                turn = [bash(c, f"o{i}", assessment=APPROVE) for i, c in enumerate(cmds)] + [{"message": "done"}]
                s, asked = self.run_denying(level, turn)
                self.assertEqual(asked, [f"o{i}" for i in range(len(cmds))])
                self.assertEqual(sorted(d["target"] for d in s["denied"]), sorted(cmds))

    def test_the_judge_is_told_to_pass_outward_actions_to_the_caller(self):
        self.start("--tools", "read", turn=[{"message": "done"}])
        [params] = [e["params"] for e in self.runtime_calls() if e.get("method") == "session.permissions.configure"]
        self.assertEqual(params["assistedApprovalInstructions"], cd.policy.JUDGE_INSTRUCTIONS)

    def test_a_refused_judge_falls_back_to_rules_then_caller(self):
        turn = [bash("ls", "rule"), bash("make lint", "judged", assessment=APPROVE), {"message": "done"}]
        for level in ("read", "auto"):
            with self.subTest(level=level):
                s, asked = self.run_denying(level, turn, mode_result={"success": False, "mode": "manual"})
                self.assertEqual(asked, ["judged"])
                self.assertTrue(any("the judge is off" in w for w in s["warnings"]), s["warnings"])
                self.assertNotIn("session.permissions.configure", self.methods())

    def test_judge_instructions_that_fail_only_warn(self):
        for answer in ({"success": False}, "error"):
            with self.subTest(answer=answer):
                out = self.start("--tools", "auto", turn=[{"message": "done"}], configure_result=answer)
                code, s = self.finish(out["run_id"])
                self.assertEqual((code, s["state"]), (0, "done"), s)
                self.assertTrue(any("judge's instructions could not be set" in w for w in s["warnings"]))

    def test_judge_instructions_that_hang_only_warn(self):
        with mock.patch.dict(os.environ, {"COPILOT_DELEGATE_SDK_TIMEOUT": "2"}):
            out = self.start("--tools", "auto", turn=[{"message": "done"}], hang="session.permissions.configure")
            code, s = self.finish(out["run_id"])
        self.assertEqual((code, s["state"]), (0, "done"), s)
        self.assertTrue(any("judge's instructions could not be set (TimeoutError)" in w for w in s["warnings"]))

    def test_outward_actions_behind_env_and_wrappers_reach_the_caller(self):
        cmds = ["GIT_TERMINAL_PROMPT=0 git push origin main", "env HOME=/x gh pr merge 1",
                "timeout 30 env GIT_SSH_COMMAND=x git push", "docker push r/i", "time X=1 git push",
                "sudo X=1 git push", "env -S 'git push'", 'sh -c "git push $x"', "time X=1 curl -X POST https://e",
                "env -S'git push'", 'sh -c "wget --post-data=x https://e/$id"', "time X=1 aws s3 cp f s3://b/k",
                "tofu -chdir=x apply", "aws s3 --endpoint-url https://r rm s3://b/k", "vercel --token t deploy",
                "gh pr update-branch 42", "echo '{}' | http https://e/x", 'xh "$url" name=foo',
                "gh api graphql -f query='\n  mutation { x }'", "npx gh-pages -d dist", "xh delete https://e/items/1",
                "docker run --rm amazon/aws-cli s3 rm s3://b/x", "echo prod | xargs ssh", "ssh >/tmp/o prod reboot"]
        for level in ("read", "auto"):
            with self.subTest(level=level):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                turn = [bash(c, f"o{i}", assessment=APPROVE) for i, c in enumerate(cmds)] + [{"message": "done"}]
                s, asked = self.run_denying(level, turn)
                self.assertEqual(asked, [f"o{i}" for i in range(len(cmds))])


class ChainOnResume(SdkConversationEnv):
    def test_the_judge_instructions_are_set_again_after_resume(self):
        _, r1 = self.run_sdk("--tools", "read")
        code, r2 = self.resume(r1)
        self.assertEqual((code, r2["state"]), (0, "done"), r2)
        for r in (r1, r2):
            self.assertEqual(self.methods_of(r).count("session.permissions.configure"), 1)
        resumed = self.methods_of(r2)
        self.assertLess(resumed.index("session.permissions.setMode"),
                        resumed.index("session.permissions.configure"))


TOKENS = {"GH_TOKEN": "tok-gh", "GITHUB_TOKEN": "tok 'quoted' $x"}


class Environment(DecisionEnv):
    def setUp(self):
        super().setUp()
        os.environ.update(TOKENS, CALLER_ONLY_VAR="from the caller")

    def runtime_env(self):
        return self.starts()[-1]["env"]

    def test_without_an_account_the_runtime_inherits_the_callers_environment(self):
        cd.write_json_atomic(cd.config_path(), {})
        out = self.start("--tools", "auto", turn=[{"message": "done"}])
        code, s = self.finish(out["run_id"])
        self.assertEqual((code, s["state"]), (0, "done"), s)
        env = self.runtime_env()
        for name, value in {**TOKENS, "CALLER_ONLY_VAR": "from the caller", "HOME": os.environ["HOME"]}.items():
            self.assertEqual(env.get(name), value, name)
        self.assertEqual((env["PAGER"], env["GIT_PAGER"], env["GH_PAGER"]), ("cat", "cat", "cat"))
        self.assertEqual(env["COPILOT_BASH_PATH"], "/bin/bash")
        self.assertFalse(os.path.exists(os.path.join(s["run_dir"], cd.SHELL_WRAPPER)))

    def test_a_supervisor_that_fails_to_start_leaves_no_token_files(self):
        real = subprocess.Popen

        def popen(argv, *a, **kw):
            return real(["/bin/sh", "-c", "exit 3"] if "_supervise" in argv else argv, *a, **kw)

        with mock.patch.object(cd.subprocess, "Popen", popen):
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                                 "--tools", "read")
        self.assertNotEqual(code, 0, out)
        [run_dir] = [os.path.join(cd.runs_dir(), r) for r in os.listdir(cd.runs_dir())]
        self.assertTrue(os.path.exists(os.path.join(run_dir, "run.json")))
        for name in (cd.SHELL_WRAPPER, cd.RUNTIME_ENV):
            self.assertFalse(os.path.exists(os.path.join(run_dir, name)), name)

    def test_a_supervisor_that_records_itself_then_dies_leaves_no_token_files(self):
        real = subprocess.Popen
        record = ("import os, sys; sys.path.insert(0, sys.argv[1]); import copilot_delegate as cd; "
                  "cd.write_json_atomic(os.path.join(sys.argv[2], 'supervisor.json'), "
                  "{'pid': os.getpid(), 'start': cd.proc_start(os.getpid())})")

        def popen(argv, *a, **kw):
            if "_supervise" in argv:
                argv = [sys.executable, "-c", record, os.path.dirname(cd.__file__), argv[argv.index("_supervise") + 1]]
                kw["env"] = dict(os.environ)
            return real(argv, *a, **kw)

        with mock.patch.object(cd.subprocess, "Popen", popen):
            code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                                 "--tools", "read")
        self.assertNotEqual(code, 0, out)
        self.assertIn("the supervisor ended before the run started", out["error"])
        [run_dir] = [os.path.join(cd.runs_dir(), r) for r in os.listdir(cd.runs_dir())]
        self.assertTrue(cd.read_json(os.path.join(run_dir, "supervisor.json"))["pid"])
        for name in (cd.SHELL_WRAPPER, cd.RUNTIME_ENV):
            self.assertFalse(os.path.exists(os.path.join(run_dir, name)), name)

    def test_with_an_account_the_tokens_reach_only_the_shells(self):
        self.save_scenario(turn=[{"wait": 60}])
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                             "--tools", "read")
        self.assertEqual(code, 0, out)
        run_dir = out["run_dir"]
        self.assertTrue(self.wait_for(lambda: "session.send" in self.methods()))
        env = self.runtime_env()
        self.assertFalse(set(env) & set(cd.TOKEN_VARS), env)
        self.assertEqual(env["CALLER_ONLY_VAR"], "from the caller")
        wrapper = os.path.join(run_dir, cd.SHELL_WRAPPER)
        self.assertEqual(env["COPILOT_BASH_PATH"], wrapper)
        self.assertEqual(stat.S_IMODE(os.stat(wrapper).st_mode), 0o700)
        p = self.create_params()[0]
        self.assertIn(wrapper, p["permissions"]["sandbox"]["userPolicy"]["filesystem"]["readonlyPaths"])
        # The wrapper runs as the runtime would run it: with the runtime's environment.
        shown = subprocess.run([wrapper, "-c", 'printf "%s|%s|%s" "$GH_TOKEN" "$GITHUB_TOKEN" "$CALLER_ONLY_VAR"'],
                               env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(shown.stdout, "tok-gh|tok 'quoted' $x|from the caller", shown.stderr)
        self.cli("stop", out["run_id"])
        code, s = self.finish(out["run_id"])
        self.assertFalse(os.path.exists(wrapper))


class Subagents(DecisionEnv):
    def test_the_setting_turns_subagents_off(self):
        cd.write_json_atomic(cd.config_path(), {"account": dict(cd.read_config()["account"]), "subagents": False})
        for level in ("read", "auto"):
            with self.subTest(level=level):
                if os.path.exists(self.runtime_record):
                    os.unlink(self.runtime_record)
                out = self.start("--tools", level, turn=[{"message": "done"}])
                code, s = self.finish(out["run_id"])
                self.assertEqual((code, s["state"]), (0, "done"), s)
                tools = self.create_params()[0]["tools"]
                if level == "read":
                    self.assertFalse(set(tools["availableTools"]) & set(cd.policy.AGENT_TOOLS))
                else:
                    self.assertLessEqual(set(cd.policy.AGENT_TOOLS), set(tools["excludedTools"]))

    def test_subagents_are_on_by_default(self):
        out = self.start("--tools", "auto", turn=[{"message": "done"}])
        self.finish(out["run_id"])
        self.assertFalse(set(cd.policy.AGENT_TOOLS) & set(self.create_params()[0]["tools"]["excludedTools"]))

    def test_a_setting_that_is_not_true_or_false_is_refused(self):
        cd.write_json_atomic(cd.config_path(), {"subagents": "no"})
        code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp)
        self.assertEqual((code, out["kind"]), (3, "usage"), out)
        self.assertIn("subagents", out["error"])


if __name__ == "__main__":
    import unittest
    unittest.main()

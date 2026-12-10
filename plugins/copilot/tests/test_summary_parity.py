"""AC-A4: the same recorded scenario run end to end on the CLI engine (tests/fake_copilot.py replaying the fixture)
and on the SDK engine (tests/fake_runtime.py emitting the fixture's session events) gives the same summary.json."""
from sdk_helpers import cd  # noqa: F401 (first: offline guard)

import os
import unittest

from helpers import fixture
from test_sdk_runs import SdkRunEnv

# The fields AC-A4 lists, isolated-session ones aside (session_patch, session_apply_cmd).
DOCUMENTED = ("run_id", "run_dir", "state", "failure_reason", "error", "model_requested", "models_used",
              "model_fallback", "effort", "tools", "disabled_tools", "premium_requests", "duration_s", "answer_file",
              "messages_file", "diff_file", "apply_cmd", "undo_cmd", "pre_tree", "post_tree", "files_changed",
              "tool_calls", "commands", "denied", "subagents", "session", "session_uuid", "resumed", "resumed_from",
              "followup", "concurrent_writers", "cwd", "warnings")
# Per run by nature (ids, paths, times, the engine's own notes); their types are still compared.
PER_RUN = {"run_id", "run_dir", "duration_s", "answer_file", "messages_file", "diff_file", "apply_cmd", "undo_cmd",
           "pre_tree", "post_tree", "session_uuid", "warnings"}
EXCLUDED_AT_ALL = ("skill", "ask_user")
SCENARIOS = ("normal.jsonl", "subagents.jsonl", "denied.jsonl", "deny_rule.jsonl", "disabled_tools.jsonl",
             "long_answer.jsonl", "empty_answer.jsonl", "content_filtered.jsonl")


def json_type(v):
    """The JSON type: 1 and 1.0 are the same number (the runtime's usage totals are floats)."""
    if isinstance(v, bool) or v is None:
        return type(v)
    return float if isinstance(v, (int, float)) else type(v)


def sdk_turn(name):
    """The fixture's session events as fake-runtime steps: the CLI's own lines and the prompt (the runtime sends
    its own user.message) dropped."""
    steps = []
    for e in cd.parse_events(fixture(name)):
        t = e.get("type")
        if t in ("result", "raw_output", "assistant.idle") or (t == "user.message" and not e.get("agentId")):
            continue
        steps.append({"event": {k: e[k] for k in ("type", "data", "ephemeral", "agentId") if k in e}})
    return steps


def premium_of(name):
    for e in cd.parse_events(fixture(name)):
        if e.get("type") == "result":
            return (e.get("usage") or {}).get("premiumRequests")
    return None


class SummaryParity(SdkRunEnv):
    def run_both(self, name, isolate=False):
        repo = self.repo(name.split(".")[0] + ("-iso" if isolate else ""))
        os.environ["FAKE_FIXTURE"] = fixture(name)
        steps = sdk_turn(name)
        if isolate:
            # Both engines' fakes create one file in the session's clone.
            os.environ.update(FAKE_MODE="create,replay", FAKE_CREATE="made.txt")
            steps = [{"append": {"path": "made.txt", "text": ""}}] + steps
        code_cli, cli = self.cli("run", "--engine", "cli", "--model", "m1", "--prompt-file", self.brief(),
                                 "--cwd", repo, "--tools", "all", "--wait", "180",
                                 *(("--session", "iso-cli", "--isolate") if isolate else ()))
        self.save_scenario(turn=steps, usage=[0, premium_of(name) or 0])
        code_sdk, sdk = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", repo,
                                 "--tools", "all", "--wait", "180",
                                 *(("--session", "iso-sdk", "--isolate") if isolate else ()))
        os.environ["FAKE_MODE"] = "replay"
        return (code_cli, self.quiet(cli)), (code_sdk, self.quiet(sdk))

    def text(self, path):
        with open(path) as f:
            return f.read()

    def test_same_summary(self):
        for name, isolate in [(n, False) for n in SCENARIOS] + [("normal.jsonl", True)]:
            with self.subTest(name, isolate=isolate):
                (c1, old), (c2, new) = self.run_both(name, isolate)
                self.assertEqual(c1, c2, (old, new))
                keys = DOCUMENTED + (("session_patch", "session_apply_cmd") if isolate else ())
                per_run = PER_RUN | ({"session", "cwd", "session_patch", "session_apply_cmd"} if isolate else set())
                diffs = {}
                for key in keys:
                    if key not in old or key not in new:
                        diffs[key] = ("missing", key in old, key in new)
                    elif json_type(new[key]) != json_type(old[key]) or (key not in per_run and new[key] != old[key]):
                        diffs[key] = (old[key], new[key])
                for f in ("answer_file", "messages_file"):
                    if self.text(new[f]) != self.text(old[f]):
                        diffs[f] = (self.text(old[f])[:200], self.text(new[f])[:200])
                # Documented source difference (plan §3 summary table): without a "Disabled tools" session.info the
                # SDK engine reports the tools it removed itself, which the CLI engine never removes at `all`.
                if diffs.get("disabled_tools") == ([], list(EXCLUDED_AT_ALL)):
                    del diffs["disabled_tools"]
                self.assertEqual(diffs, {})
                # Every fixture answers on another model than the requested m1: the fallback path on both.
                self.assertTrue(new["model_fallback"], new)
                if isolate:
                    self.assertEqual(new["files_changed"], [{"status": "A", "path": "made.txt"}])


if __name__ == "__main__":
    unittest.main()

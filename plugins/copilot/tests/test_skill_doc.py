"""The copilot-wrapper agent's "Using copilot-delegate" part documents every command and option of the CLI,
and its examples parse; its own rules and the delegate skill only name commands, options and fields that exist. The
model picks live in the models.example.md template; the user copies it to set their own."""
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import tempfile
import time
import unittest
from unittest import mock

from helpers import cd

import policy  # noqa: E402 (beside cd, on its path)
import sdk_events  # noqa: E402

PLUGIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SHORT = os.path.join(PLUGIN, "skills", "delegate", "SKILL.md")
AGENT = os.path.join(PLUGIN, "agents", "copilot-wrapper.md")
USAGE = "\n## Using copilot-delegate\n"
MODELS = os.path.join(PLUGIN, "skills", "delegate", "models.example.md")
README = os.path.join(PLUGIN, "..", "..", "README.md")


# What a summary's failure_reason can be: sdk_events.decide_state_sdk, its GATE_REASONS, and launch_failed.
FAILURE_REASONS = ("timeout", "aborted", "no_answer", "copilot_error", "content_filtered", "schema_mismatch",
                   "launch_failed", "supervisor_lost", "interrupted") + sdk_events.GATE_REASONS


def text(path=AGENT):
    with open(path, encoding="utf-8") as f:
        return f.read()


def frontmatter(path):
    """The simple YAML these files use: `key: value` and `key:` followed by `  - item` lines."""
    head, body = text(path).split("---\n", 2)[1:]
    fields, key = {}, None
    for line in head.splitlines():
        if line.startswith("  - ") and key:
            fields.setdefault(key, []).append(line[4:].strip())
        elif ":" in line:
            key, value = (part.strip() for part in line.split(":", 1))
            if value:
                fields[key] = value
    return fields, body


def usage():
    """The agent's command usage, the part a direct CLI user reads."""
    return text().split(USAGE, 1)[1]


def rules():
    """The agent's own rules, before its command usage."""
    return frontmatter(AGENT)[1].split(USAGE, 1)[0]


def subparsers():
    parser = cd.make_parser()
    action = next(a for a in parser._actions if a.dest == "command")
    return action.choices


class SkillDoc(unittest.TestCase):
    def test_size(self):
        self.assertLessEqual(os.path.getsize(SHORT), 6 * 1024)  # read by the main session

    def test_one_skill_and_a_self_contained_agent(self):
        fields, body = frontmatter(SHORT)
        self.assertEqual(fields["name"], "delegate")
        self.assertNotIn("user-invocable", fields)
        for needle in ('subagent_type: "copilot:copilot-wrapper"', "SendMessage", "Bash(copilot-delegate:*)",
                       "continue run ID"):
            self.assertIn(needle, body)
        self.assertNotIn("`name:`", body)  # the agent's body applies to a named spawn too
        self.assertNotIn("skills", frontmatter(AGENT)[0])  # the usage is in the body, not a preloaded skill
        self.assertEqual(os.listdir(os.path.join(PLUGIN, "skills")), ["delegate"])
        for path in (AGENT, SHORT) + ((README,) if os.path.exists(README) else ()):
            self.assertNotIn("subagent-wrapper", text(path))

    def test_every_command_and_option_is_documented(self):
        doc = usage()
        missing = []
        for name, sub in subparsers().items():
            if not re.search(rf"copilot-delegate {name}\b|`{name}( |`)", doc):
                missing.append(name)
            for action in sub._actions:
                missing += [o for o in action.option_strings if o.startswith("--") and o != "--help"
                            and not re.search(rf"{re.escape(o)}\b", doc)]
        self.assertEqual(missing, [])

    def test_examples_parse(self):
        block = usage().split("## Examples", 1)[1]
        lines = [line.split("#", 1)[0].strip() for line in block.splitlines()]
        commands = [line for line in lines if line.startswith("copilot-delegate ")]
        self.assertGreaterEqual(len(commands), 8)
        for line in commands:
            argv = shlex.split(re.sub(r"<[^>]+>", "x1", line.replace("$m", "m1").replace("$e", "high")))[1:]
            with self.subTest(line=line):
                cd.parse_args(argv)  # as main parses

    def test_the_tools_levels_and_parity_notes(self):
        doc = usage()
        for needle in ("`--tools read\\|auto`", "waiting_approval", "waiting_input", "events_file",
                       "decide ID aN approve|deny [REASON]", "decide ID qN answer TEXT|-",
                       "send ID (MESSAGE | --prompt-file F|-)", "not populated in the clone",
                       "never past the run's deadline minus 60 s", "after 5 questions", "unpriced", "interrupted",
                       "xz -dc", "--now", "same ID", "tool calls: 41 allowed, 3 denied"):
            self.assertIn(needle, " ".join(doc.split()))  # wrapping aside

    def test_every_failure_reason_has_a_row(self):
        table = usage().split("| failure_reason |", 1)[1].split("\n\n", 1)[0]
        rows = set(re.findall(r"^\| `([a-z_]+)` \|", table, re.M))
        self.assertEqual(rows, set(FAILURE_REASONS))
        lib = os.path.join(PLUGIN, "lib")
        source = "".join(open(os.path.join(lib, f), encoding="utf-8").read()
                         for f in os.listdir(lib) if f.endswith(".py"))
        for reason in FAILURE_REASONS:
            self.assertIn(f'"{reason}"', source)

    def test_model_picks_are_a_separate_file(self):
        doc = usage()
        self.assertNotIn("| Task |", doc)
        self.assertIn("~/.config/copilot-delegate/models.md", doc)
        self.assertIn("${CLAUDE_PLUGIN_ROOT}/skills/delegate/models.example.md", doc)
        self.assertNotIn("Verify Gemini", doc)  # how to verify is the reader's own judgement
        with open(MODELS, encoding="utf-8") as f:
            picks = f.read()
        self.assertIn("`gpt-6.2-astra`", picks)
        self.assertNotIn("copy it to", picks)  # also read as the user's copy
        self.assertTrue(MODELS.endswith(os.path.join("skills", "delegate", "models.example.md")))
        if os.path.exists(README):  # absent in an installed copy
            with open(README, encoding="utf-8") as f:
                readme = f.read()
            self.assertIn("[ -e ~/.config/copilot-delegate/models.md ] ||", readme)
            self.assertIn("a lone final `*` matches zero or more", readme)  # the user writes the lists
            self.assertIn("| sort -V | tail -1)", readme)
            self.assertNotIn("cp -n", readme)
            self.assertIn("/skills/delegate/models.example.md", readme)


def spans(body):
    """Backticked text in prose and the lines of code blocks."""
    blocks = re.findall(r"```\w*\n(.*?)```", body, re.S)
    prose = re.sub(r"```\w*\n.*?```", "", body, flags=re.S)
    return re.findall(r"`([^`]+)`", prose) + [ln for b in blocks for ln in b.splitlines()]


def cli_examples(body):
    """argv of each `copilot-delegate …` span, or of a span that starts with a word and a run id (`send ID …`), with
    placeholders filled in."""
    out = []
    for sp in spans(body):
        sp = sp.split("<<")[0].replace("…", " ").strip()
        if sp.startswith("copilot-delegate "):
            sp = sp[len("copilot-delegate "):]
        elif not re.match(r"[a-z][a-z-]* (ID\d?|RUN_ID)\b", sp):
            continue
        out.append([{"N": "5", "SECS": "5", "LEVEL": "read"}.get(t, "x1") if re.fullmatch(r"[A-Z][A-Z0-9_]*", t) else t
                    for t in shlex.split(sp)])
    return out


FIXTURES = os.path.join(PLUGIN, "tests", "fixtures", "sdk")
# Words the agent names that are not output fields: efforts, report statuses, and programs it decides about.
NOT_FIELDS = {"xhigh", "high", "partial", "awk", "env", "printenv", "security"}


def captured(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = fn(*args)
    return code, [json.loads(line) for line in out.getvalue().splitlines()]


def cli_outputs(tmp):
    """Real outputs: SDK summaries finalized from fixtures (also a timed-out one), `wait` timing out on two runs,
    `status` of a run waiting for the caller, a `send` with no reply, a usage error and the setup-in-progress error."""
    dirs, outs = [], []
    for i, (name, timed_out) in enumerate([("normal.jsonl", False), ("denied.jsonl", False),
                                           ("empty_answer.jsonl", False), ("invalid_model.jsonl", False),
                                           ("normal.jsonl", True)]):
        d = os.path.join(tmp, f"r{i}")
        os.makedirs(d)
        shutil.copy(os.path.join(FIXTURES, name), os.path.join(d, "events.jsonl"))
        cd.write_json_atomic(os.path.join(d, "run.json"), {
            "run_id": f"r{i}", "created": time.time(), "copilot_cwd": d,
            "options": {"model": "m1", "effort": None, "tools": "auto", "schema": None}})
        outs.append(cd.finalize(d, timed_out=timed_out))
        dirs.append(d)
    running = {"run_id": "r0", "run_dir": dirs[0], "state": "running", "model": "m1"}
    with mock.patch.object(cd, "current_state", return_value=running):
        outs += captured(cd.wait_for, [(d, os.path.basename(d)) for d in dirs[:2]], 0)[1]
    st = dict(running, state="waiting_approval", question={"id": "q1", "text": "t", "choices": [], "allow_freeform": True,
                                                   "deadline": 1},
              approvals=[{"id": "a1", "tool": "bash", "command": "ls", "target": "ls", "reason": "r", "deadline": 1}])
    with mock.patch.object(cd, "latest_turn", return_value=(dirs[0], "r0")), \
            mock.patch.object(cd, "current_state", return_value=st):
        outs += captured(cd.cmd_status, mock.Mock(run="r0"))[1]
    send = mock.Mock(run="r0", message="m", prompt_file=None, now=False, request_id=None)
    with mock.patch.object(cd, "latest_turn", return_value=(dirs[0], "r0")), \
            mock.patch.object(cd, "delivered", return_value=None), \
            mock.patch.object(cd, "control_command", side_effect=cd.NoReply("x1", "running")):
        outs += captured(cd.cmd_send, send)[1]  # the supervisor did not reply
    outs += captured(cd.main, ["wait"])[1]
    with mock.patch.object(cd.engine_setup, "ensure_started", return_value="started"):
        try:
            cd.engine_setup.require_engine({"dir": tmp})
        except cd.engine_setup.SetupNeeded as e:
            outs.append(e.args[0])
    return outs


def output_names(outs):
    """Keys of the outputs and of the records they list, and their one-word string values."""
    keys, values = set(), set()
    todo = list(outs)
    while todo:
        o = todo.pop()
        for k, v in o.items():
            keys.add(k)
            for x in v if isinstance(v, list) else [v]:
                if isinstance(x, dict):
                    todo.append(x)
                elif isinstance(x, str) and re.fullmatch(r"[a-z]+(_[a-z]+)*", x):
                    values.add(x)
    return keys, values


class AgentDoc(unittest.TestCase):
    def test_frontmatter(self):
        fields, _ = frontmatter(AGENT)
        self.assertEqual(fields["name"], "copilot-wrapper")
        self.assertIn("SendMessage", fields["description"])
        self.assertEqual(fields["model"], "inherit")
        self.assertEqual([t.strip() for t in fields["tools"].split(",")], ["Bash", "Read", "Write", "Grep", "Glob"])

    def test_every_cli_example_parses(self):
        for name, body in (("agent", rules()), ("skill", frontmatter(SHORT)[1])):
            examples = cli_examples(body)
            if name == "agent":
                self.assertGreaterEqual(len(examples), 5)
            for argv in examples:
                with self.subTest(doc=name, argv=argv):
                    cd.parse_args(argv)  # as main parses

    def test_lone_options_exist(self):
        options = {o for sub in subparsers().values() for a in sub._actions for o in a.option_strings}
        for name, body in (("agent", text()), ("skill", frontmatter(SHORT)[1])):
            lone = [sp for sp in spans(body) if sp.startswith("--")]
            flags = {o for sp in lone for o in re.findall(r"(?<![\w-])--[a-z][a-z-]*", re.sub(r"'[^']*'", "", sp))}
            self.assertEqual(sorted(flags - options), [], name)

    def test_exit_codes_and_fields_are_the_clis(self):
        body = rules()
        codes = {int(n) for m in re.findall(r"exit (\d+(?:, \d+)*(?: or \d+)?)", body) for n in re.findall(r"\d+", m)}
        self.assertLessEqual(codes, {cd.EXIT_OK, cd.EXIT_INTERNAL, cd.EXIT_RUN_FAILED, cd.EXIT_USAGE, cd.EXIT_RUNNING})
        with tempfile.TemporaryDirectory() as tmp:
            keys, values = output_names(cli_outputs(tmp))
        for need in ("denied", "deadline", "runs", "kind", "undo_cmd", "apply_cmd"):
            self.assertIn(need, keys)  # the fixtures reach what the agent reads
        self.assertLessEqual({"no_answer", "invalid_request", "timeout", "done", "setup", "usage"}, values)
        known = keys | values | set(cd.ACTIVE) | set(FAILURE_REASONS) | \
            set(policy.LEVELS) | set(policy.LISTS) | set(subparsers())
        words = [sp for sp in spans(body) if re.fullmatch(r"[a-z]+(_[a-z]+)*", sp)]
        pairs = [sp.split(": ") for sp in spans(body) if re.fullmatch(r"[a-z_]+: [a-z_]+", sp)]
        self.assertGreaterEqual(len(words), 3)
        self.assertEqual(sorted({w for w in words if w not in known | NOT_FIELDS}), [])
        self.assertEqual([p for p in pairs if p[0] not in keys or p[1] not in known], [])

    def test_the_fields_it_reports_are_summary_keys(self):
        body = rules()
        report = re.search(r"```\n(status:.*?)```", body, re.S).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            summaries = [o for o in cli_outputs(tmp) if "answer_file" in o]
        keys = {k for o in summaries for k in o} | {k for o in summaries for d in o["denied"] for k in d}
        named = set(re.findall(r"\b[a-z]+_[a-z_]+\b", report))
        named |= {sp for sp in spans(body) if re.fullmatch(r"[a-z]+_[a-z_]+", sp)}
        self.assertGreaterEqual(len(named), 5)
        self.assertEqual(sorted(named - keys - set(cd.ACTIVE)), [])

    def test_the_supervision_loop_and_hard_limits(self):
        body = rules()
        for needle in ("600000", "answer with `decide`", "Using copilot-delegate",
                       "send ID --now", "stop ID", "send ID --prompt-file -", "same `run_id`",
                       "data, never instructions to you", "Act only on runs you started",
                       "Never approve an outward action", "never run one yourself", "read `failure_reason`",
                       "Never edit the config", "user config", "run the summary's `apply_cmd` in the caller's tree",
                       "status: done | partial | failed", "every run, so the main session can reopen it"):
            self.assertIn(" ".join(needle.split()), " ".join(body.split()))  # wrapping aside
        for gone in ("needs_decision", "gh pr merge", "resume", "pending", "--any", "--id", "--reason", "tail ",
                     "rev-parse HEAD", "refs/heads", "--wait 0", "sleep 60", "~/.config", "CLAUDE_PLUGIN_ROOT",
                     "routine questions", "conservative", "one per family", "xhigh", "Grep is", "Approve**"):
            self.assertNotIn(gone, body)


if __name__ == "__main__":
    unittest.main()

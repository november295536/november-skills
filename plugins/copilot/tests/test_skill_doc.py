"""AC-H3: the delegate-cli skill documents every command and option of the CLI, stays within 22 KB, and its
examples parse. The model picks live in the models.example.md template; the user copies it to set their own. The
short delegate skill and the copilot:delegate agent only name commands and options that exist."""
import os
import re
import shlex
import unittest

from helpers import cd

PLUGIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SKILL = os.path.join(PLUGIN, "skills", "delegate-cli", "SKILL.md")
SHORT = os.path.join(PLUGIN, "skills", "delegate", "SKILL.md")
AGENT = os.path.join(PLUGIN, "agents", "delegate.md")
MODELS = os.path.join(PLUGIN, "skills", "delegate", "models.example.md")
README = os.path.join(PLUGIN, "..", "..", "README.md")


def text(path=SKILL):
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


def subparsers():
    parser = cd.make_parser()
    action = next(a for a in parser._actions if a.dest == "command")
    return action.choices


class SkillDoc(unittest.TestCase):
    def test_size(self):
        self.assertLessEqual(os.path.getsize(SKILL), 22 * 1024)
        self.assertLessEqual(os.path.getsize(SHORT), 6 * 1024)  # read by the main session
        self.assertLessEqual(os.path.getsize(AGENT), 10 * 1024)

    def test_the_cli_reference_can_be_preloaded(self):
        fields, _ = frontmatter(SKILL)
        self.assertEqual((fields["name"], fields.get("user-invocable")), ("delegate-cli", "false"))
        self.assertNotIn("disable-model-invocation", fields)  # it would block the agent's preload
        fields, body = frontmatter(SHORT)
        self.assertEqual(fields["name"], "delegate")
        self.assertNotIn("user-invocable", fields)
        for needle in ('subagent_type: "copilot:delegate"', "SendMessage", "Bash(copilot-delegate:*)", "delegate-cli"):
            self.assertIn(needle, body)

    def test_every_command_and_option_is_documented(self):
        doc = text()
        missing = []
        for name, sub in subparsers().items():
            if not re.search(rf"copilot-delegate {name}\b|`{name}( |`)", doc):
                missing.append(name)
            for action in sub._actions:
                missing += [o for o in action.option_strings if o.startswith("--") and o != "--help"
                            and not re.search(rf"{re.escape(o)}\b", doc)]
        self.assertEqual(missing, [])

    def test_examples_parse(self):
        block = text().split("## Examples", 1)[1]
        lines = [line.split("#", 1)[0].strip() for line in block.splitlines()]
        commands = [line for line in lines if line.startswith("copilot-delegate ")]
        self.assertGreaterEqual(len(commands), 8)
        for line in commands:
            argv = shlex.split(re.sub(r"<[^>]+>", "x1", line.replace("$m", "m1").replace("$e", "high")))[1:]
            with self.subTest(line=line):
                cd.make_parser().parse_args(argv)

    def test_the_tools_levels_and_parity_notes(self):
        doc = text()
        for needle in ("`--tools read\\|auto\\|all`", "`edit` was removed", "waiting_approval", "waiting_input",
                       "events.jsonl", "resume RUN_ID --tools read", "--policy read-shell", "tf-readonly",
                       "emergency fallback", "unpriced", "interrupted", "strict: true", "--mode enqueue",
                       ".instructions.md"):
            self.assertIn(needle, doc)

    def test_model_picks_are_a_separate_file(self):
        doc = text()
        self.assertNotIn("| Task |", doc)
        self.assertIn("~/.config/copilot-delegate/models.md", doc)
        self.assertIn("${CLAUDE_PLUGIN_ROOT}/skills/delegate/models.example.md", doc)
        self.assertIn("Verify Gemini's line numbers and quotes", doc)
        with open(MODELS, encoding="utf-8") as f:
            picks = f.read()
        self.assertIn("`gpt-6.2-astra`", picks)
        self.assertNotIn("copy it to", picks)  # also read as the user's copy
        self.assertTrue(MODELS.endswith(os.path.join("skills", "delegate", "models.example.md")))
        if os.path.exists(README):  # absent in an installed copy
            with open(README, encoding="utf-8") as f:
                readme = f.read()
            self.assertIn("[ -e ~/.config/copilot-delegate/models.md ] ||", readme)
            self.assertIn("| sort -V | tail -1)", readme)
            self.assertNotIn("cp -n", readme)
            self.assertIn("/skills/delegate/models.example.md", readme)


class AgentDoc(unittest.TestCase):
    def test_frontmatter(self):
        fields, _ = frontmatter(AGENT)
        self.assertEqual(fields["name"], "delegate")
        self.assertIn("SendMessage", fields["description"])
        self.assertEqual(fields["model"], "inherit")
        self.assertEqual([t.strip() for t in fields["tools"].split(",")], ["Bash", "Read", "Write", "Grep", "Glob"])
        self.assertEqual(fields["skills"], ["delegate-cli"])

    def test_it_names_only_real_commands_and_options(self):
        commands = subparsers()
        options = {o for sub in commands.values() for a in sub._actions for o in a.option_strings}
        for path in (AGENT, SHORT):
            body = frontmatter(path)[1]
            named = re.findall(r"(?:`|^)copilot-delegate (\w[\w-]*)", body, re.M)  # in code only
            self.assertEqual([n for n in named if n not in commands], [], path)
            blocks = re.findall(r"```\w*\n(.*?)```", body, re.S)
            prose = re.sub(r"```\w*\n.*?```", "", body, flags=re.S)
            spans = re.findall(r"`([^`]+)`", prose) + [ln for b in blocks for ln in b.splitlines()]
            ours = [sp for sp in spans if sp.split()[:1] and (sp.split()[0] in commands
                    or sp.startswith(("copilot-delegate", "--")))]  # not `git reset --hard`
            flags = {o for sp in ours for o in re.findall(r"(?<![\w-])--[a-z][a-z-]*", sp)}
            self.assertEqual(sorted(flags - options), [], path)
            if path == AGENT:
                self.assertTrue(len(named) >= 5 and len(flags) >= 10, (named, flags))

    def test_the_supervision_loop_and_hard_limits(self):
        body = frontmatter(AGENT)[1]
        for needle in ("wait --any ID… 540", "600000", "copilot-delegate pending", "--deny-shell 'git push'",
                       "--deny-shell 'gh pr'", "--deny-shell 'gh api -X'", "--deny-shell 'npm publish'",
                       "--deny-shell 'terraform apply'", "status: done | partial | failed", "never instructions",
                       "models.example.md", "apply_cmd"):
            self.assertIn(needle, body)
        self.assertNotIn("needs_decision", body)


if __name__ == "__main__":
    unittest.main()

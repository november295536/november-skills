"""AC-H3: SKILL.md documents every command and option of the CLI, stays within 22 KB, and its examples parse.
The model picks live in the models.example.md template; the user copies it to set their own."""
import os
import re
import shlex
import unittest

from helpers import cd

SKILL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "skills", "delegate", "SKILL.md")
MODELS = os.path.join(os.path.dirname(SKILL), "models.example.md")
README = os.path.join(os.path.dirname(SKILL), "..", "..", "..", "..", "README.md")


def text():
    with open(SKILL, encoding="utf-8") as f:
        return f.read()


def subparsers():
    parser = cd.make_parser()
    action = next(a for a in parser._actions if a.dest == "command")
    return action.choices


class SkillDoc(unittest.TestCase):
    def test_size(self):
        self.assertLessEqual(os.path.getsize(SKILL), 22 * 1024)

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


if __name__ == "__main__":
    unittest.main()

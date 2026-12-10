"""AC-H3: SKILL.md documents every command and option of the CLI, stays within 22 KB, and its examples parse."""
import os
import re
import shlex
import unittest

from helpers import cd

SKILL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "skills", "copilot", "SKILL.md")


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


if __name__ == "__main__":
    unittest.main()

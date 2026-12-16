"""Comments and docstrings in lib/, bin/ and tests/ carry no plan, acceptance or review codes (AC-B4, R5-13, V12,
"plan §1", "phase 8"): they mean nothing to a reader without the deleted plan documents. Say why instead."""
import io
import os
import re
import tokenize
import unittest

import offline  # noqa: F401

PLUGIN = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
# Ids match case-sensitively, so lowercase names like "a1" or "q1" pass; FREE matches in any case.
CASED = re.compile(r"\b(?:AC|UD)-[A-Z]?\d+\b|\b[A-Z]{1,2}\d+-\d+\b|\b[RVMGCTX]\d{1,2}\b")
FREE = re.compile(r"\bplan\s+§|§\s*\d|\bphase[- ]\d+[a-z]?\b|\brd\d+\b", re.IGNORECASE)


def codes(text):
    return CASED.findall(text) + FREE.findall(text)


def python_prose(src):
    """(line, text) of every comment and docstring; other strings are data, where ids like "S1" are fine."""
    out, depth, start = [], 0, True
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.COMMENT:
            out.append((tok.start[0], re.sub(r"#\s*noqa\b.*", "", tok.string)))
        elif tok.type == tokenize.STRING and depth == 0 and start:
            out.append((tok.start[0], tok.string))
        if tok.type == tokenize.OP and tok.string in "([{":
            depth += 1
        elif tok.type == tokenize.OP and tok.string in ")]}":
            depth -= 1
        if tok.type not in (tokenize.COMMENT, tokenize.NL):
            start = tok.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT)
    return out


def shell_prose(src):
    return [(n, line[line.index("#"):]) for n, line in enumerate(src.splitlines(), 1) if "#" in line]


def files():
    for top in ("lib", "bin", "tests"):
        for root, dirs, names in os.walk(os.path.join(PLUGIN, top)):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", "fixtures")]
            for name in names:
                path = os.path.join(root, name)
                if name.endswith(".py"):
                    yield path, python_prose
                elif top == "bin":
                    yield path, shell_prose


class NoPlanCodes(unittest.TestCase):
    def test_comments_and_docstrings_have_no_plan_codes(self):
        found = []
        for path, prose in files():
            if os.path.basename(path) == os.path.basename(__file__):
                continue
            with open(path, encoding="utf-8") as f:
                src = f.read()
            for line, text in prose(src):
                hits = codes(text)
                if hits:
                    found.append(f"{os.path.relpath(path, PLUGIN)}:{line}: {', '.join(hits)}")
        self.assertEqual(found, [])

    def test_the_pattern_catches_codes_and_spares_identifiers(self):
        for text in ("# AC-B4", "# (R5-13)", "# V12: freeform", "# plan §1", "# phase-4a", "# Phase 8", "# rd12",
                     "# F2-2", "# UD-7", "# G7"):
            self.assertTrue(codes(text), text)
        for text in ("# HTTP 404 and 500", "# sha256 d45da049", "# E402", "# the S1 session id", "# python3.11",
                     "# x86_64", "# a1, a2 and q1", "# BLE001", "# utf-8", "# Q6 is the sixth question"):
            self.assertFalse(codes(text), text)

    def test_only_comments_and_docstrings_are_prose(self):
        src = 'X = "V5"\n# a comment\ndef f():\n    """Doc."""\n    g(\n      "R5-13")\n    return "R5-13"\n'
        self.assertEqual([t for _, t in python_prose(src)], ["# a comment", '"""Doc."""'])


if __name__ == "__main__":
    unittest.main()

"""Comments and docstrings in lib/, bin/ and tests/ carry no plan, acceptance or review codes (AC-B4, R5-13, V12,
"plan §1", "phase 8"): they mean nothing to a reader without the deleted plan documents. Say why instead."""
import ast
import io
import os
import re
import tokenize
import unittest

import offline  # noqa: F401

PLUGIN = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
# Ids match case-sensitively, so lowercase names like "a1" or "q1" pass; FREE matches in any case. C and X are left
# out of the single-letter ids: C11 and X11 are real names.
CASED = re.compile(r"\b(?:AC|UD)-[A-Z]?\d+\b|\b[A-Z]{1,2}\d+-\d+\b|\b[A-Z]-\d+\b|\b[RVMGTD]\d{1,2}\b")
FREE = re.compile(r"\bplan\s+§|§\s*\d|\bphase[- ]\d+[a-z]?\b|\brd\d+\w*", re.IGNORECASE)


def codes(text):
    return CASED.findall(text) + FREE.findall(text)


def python_prose(src):
    """(line, text) of every comment and docstring; other strings are data, where ids like "S1" are fine."""
    out = [(t.start[0], re.sub(r"#\s*noqa\b.*", "", t.string))
           for t in tokenize.generate_tokens(io.StringIO(src).readline) if t.type == tokenize.COMMENT]
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc is not None:
                out.append((node.body[0].lineno, doc))
    return out


def shell_prose(src):
    """(line, text) of every comment: a `#` at the line start or after whitespace, outside quotes (not `$#`)."""
    out = []
    for n, line in enumerate(src.splitlines(), 1):
        quote, escaped = None, False
        for i, ch in enumerate(line):
            if escaped:
                escaped = False
            elif ch == "\\" and quote != "'":  # a backslash escapes the next character, except in single quotes
                escaped = True
            elif quote:
                quote = None if ch == quote else quote
            elif ch in "'\"":
                quote = ch
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                out.append((n, line[i:]))
                break
    return out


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
                     "# F2-2", "# UD-7", "# G7", "# D2", "# N-3", "# F-6", "# rd21p5"):
            self.assertTrue(codes(text), text)
        for text in ("# HTTP 404 and 500", "# sha256 d45da049", "# E402", "# the S1 session id", "# python3.11",
                     "# x86_64", "# a1, a2 and q1", "# BLE001", "# utf-8", "# Q6 is the sixth question",
                     "# C11 and X11", "# pre-commit", "# a.b-3"):
            self.assertFalse(codes(text), text)

    def test_only_comments_and_docstrings_are_prose(self):
        src = ('"""Mod."""\nX = "V5"\n# a comment\nclass K:\n    """Cls."""\n    def f(self):\n        """Doc."""\n'
               '        g(\n          "R5-13")\n        return "R5-13"\n')
        self.assertEqual(sorted(t for _, t in python_prose(src)), ["# a comment", "Cls.", "Doc.", "Mod."])

    def test_shell_comments(self):
        src = '# top\nn=$#  # args\necho "a # b" \'c # d\'\necho x#y\necho "q \\" # in" # out\n'
        self.assertEqual(shell_prose(src), [(1, "# top"), (2, "# args"), (5, "# out")])

if __name__ == "__main__":
    unittest.main()

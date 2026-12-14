"""AC-I7: the repository holds no personal data. Generic patterns (home paths, e-mail addresses, token shapes) plus
salted hashes of known personal strings, so the test does not publish the list it enforces. Scans the repository
(tracked and untracked, unignored files) when the plugin sits in one, else the plugin directory."""
import hashlib
import json
import lzma
import os
import re
import subprocess
import unittest

import offline  # noqa: F401

PLUGIN = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
REPO = os.path.realpath(os.path.join(PLUGIN, "..", ".."))
ROOT = REPO if os.path.exists(os.path.join(REPO, ".claude-plugin", "marketplace.json")) else PLUGIN

SALT = b"november-skills:no-personal-data:v1:"
# sha256(SALT + the string lowercased, as its [a-z0-9] runs joined by single spaces), first 32 hex digits.
# Only high-entropy ids that cannot be guessed: a public salted hash of a name, login, e-mail or host is
# reversible by guessing, so those are checked by a local scan before every push. E-mails and home paths are also
# caught by the generic patterns below.
PERSONAL = {"1ec729f24b517d35a0b03a002ce98c82", "f5544249dbb6c791f8668ba949ad4b77"}
MAX_TOKENS = 6

HOME_PATH = re.compile(r"/(?:Users|home)/(?!Shared\b)[A-Za-z0-9_][A-Za-z0-9._-]*")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
ALLOWED_EMAIL = re.compile(r".*@(?:example\.(?:com|org|net)|[A-Za-z0-9.-]+\.invalid)$|^git@github\.com$")
TOKENS = [re.compile(p) for p in (
    r"\bgh[pousr]_[A-Za-z0-9]{30,}", r"\bgithub_pat_[A-Za-z0-9_]{20,}", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}", r"\bxox[abprs]-[A-Za-z0-9-]{10,}", r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"\bAIza[0-9A-Za-z_-]{35}\b")]


def files():
    try:
        out = subprocess.run(["git", "-C", ROOT, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                             capture_output=True, text=True, check=True).stdout
        names = [n for n in out.split("\0") if n]
    except (OSError, subprocess.CalledProcessError):  # not in a git checkout (an installed copy)
        names = []
        for d, dirs, fs in os.walk(ROOT):
            dirs[:] = [x for x in dirs if x not in (".git", "__pycache__")]
            names += [os.path.relpath(os.path.join(d, f), ROOT) for f in fs]
    return sorted(n for n in names if os.path.isfile(os.path.join(ROOT, n)))


def text_of(name):
    with open(os.path.join(ROOT, name), "rb") as f:
        data = f.read()
    if name.endswith(".xz"):
        data = lzma.decompress(data)
    return data.decode("utf-8", errors="replace")


def digest(phrase):
    return hashlib.sha256(SALT + phrase.encode()).hexdigest()[:32]


def personal_hits(text):
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    hits = set()
    for n in range(1, MAX_TOKENS + 1):
        for i in range(len(tokens) - n + 1):
            phrase = " ".join(tokens[i:i + n])
            if digest(phrase) in PERSONAL:
                hits.add(phrase)
    return hits


class NoPersonalData(unittest.TestCase):
    def setUp(self):
        self.names = files()
        self.assertIn("plugins/copilot/.claude-plugin/plugin.json" if ROOT == REPO else ".claude-plugin/plugin.json",
                      self.names)

    def test_no_known_personal_strings(self):
        found = {}
        for name in self.names:
            hits = personal_hits(name + "\n" + text_of(name))
            if hits:
                found[name] = len(hits)  # the strings themselves are not printed
        self.assertEqual(found, {}, "files holding personal strings (run the local denylist scan to see them)")

    def test_generic_patterns(self):
        found = []
        for name in self.names:
            text = text_of(name)
            found += [(name, m) for m in HOME_PATH.findall(text)]
            found += [(name, m) for m in EMAIL.findall(text) if not ALLOWED_EMAIL.match(m)]
            found += [(name, p.pattern) for p in TOKENS if p.search(text)]
        self.assertEqual(found, [])

    def test_no_backups_or_raw_spike_results(self):
        bad = [n for n in self.names if re.search(r"\.bak(-|$)|~$|\.orig$", n)
               or ("/docs/" in "/" + n and n.endswith(".json"))]
        self.assertEqual(bad, [])

    def test_policies_and_skill_cite_no_local_paths(self):
        with open(os.path.join(PLUGIN, "policies", "read-shell.json")) as f:
            self.assertNotIn("add_dirs", json.load(f))
        docs = [("skills", "delegate-cli", "SKILL.md"), ("skills", "delegate", "SKILL.md"), ("agents", "delegate.md")]
        for doc in docs:
            with open(os.path.join(PLUGIN, *doc)) as f:
                text = f.read()
            self.assertNotRegex(text, r"~/\.claude/skills|~/\.local/bin|/policies/[a-z-]+\.json")
            if doc == docs[0]:
                self.assertIn("--policy read-shell", text)

    def test_the_patterns_work(self):
        # Built from pieces, so this file does not trip its own scan.
        users, home, at = "/" + "Users/", "/" + "home/", "@"
        self.assertTrue(HOME_PATH.search(f"cd {users}somebody/x") and HOME_PATH.search(f"{home}runner/work"))
        self.assertFalse(HOME_PATH.search(f"~/.cache and {users}<name> and {home}.aws"))
        self.assertEqual([m for m in EMAIL.findall(f"a{at}b.io, t{at}example.invalid, x{at}example.com")
                          if not ALLOWED_EMAIL.match(m)], [f"a{at}b.io"])
        self.assertTrue(any(p.search("ghp_" + "a" * 36) for p in TOKENS))
        self.assertEqual(personal_hits("nothing personal here"), set())

    def test_hashes_are_found(self):
        global PERSONAL
        saved = PERSONAL
        PERSONAL = saved | {digest("zq synthetic marker")}
        try:
            self.assertEqual(personal_hits("a ZQ-synthetic  marker b"), {"zq synthetic marker"})
        finally:
            PERSONAL = saved


if __name__ == "__main__":
    unittest.main()

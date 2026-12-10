#!/usr/bin/env python3
"""Release rules per plugin (semver, version only in plugins/<name>/.claude-plugin/plugin.json).

check_release.py BASE    pull request check: every plugin with a change under plugins/<name>/ since BASE has a
                         higher version than at BASE and a `## X.Y.Z` heading in its CHANGELOG.md.
check_release.py --tag   after merge: create and push the tag <name>-vX.Y.Z on the first main-line commit of every
                         version in plugin.json's history that has no tag yet (a queued release run may have been
                         skipped).

Assumes squash-only merging: each pull request is one first-parent commit on main, the commit CI tested
before Release ran, so the first commit of a version is the one tagged."""
import json
import os
import re
import subprocess
import sys

ROOT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


def git(*args, check=True):
    return subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True, check=check)


def plugins():
    with open(os.path.join(ROOT, ".claude-plugin", "marketplace.json")) as f:
        return {e["name"]: e["source"].removeprefix("./") for e in json.load(f)["plugins"]}


def version_at(ref, source):
    proc = git("show", f"{ref}:{source}/.claude-plugin/plugin.json", check=False)
    return json.loads(proc.stdout)["version"] if proc.returncode == 0 else None


def key(version):
    return tuple(int(x) for x in SEMVER.match(version).groups())


def check(base):
    problems = []
    changed = [p for p in git("diff", "-z", "--no-renames", "--name-only", f"{base}...HEAD").stdout.split("\0") if p]
    for name, source in plugins().items():
        if not any(p.startswith(source + "/") for p in changed):
            continue
        with open(os.path.join(ROOT, source, ".claude-plugin", "plugin.json")) as f:
            new = json.load(f).get("version", "")
        old = version_at(base, source)
        if not SEMVER.match(new):
            problems.append(f"{name}: version {new!r} is not X.Y.Z")
            continue
        if old is not None and SEMVER.match(old) and key(new) <= key(old):
            problems.append(f"{name}: {source}/ changed, so its version must go above {old} (it is {new})")
        with open(os.path.join(ROOT, source, "CHANGELOG.md")) as f:
            if not re.search(rf"^## \[?{re.escape(new)}\]?(\s|$)", f.read(), re.M):
                problems.append(f"{name}: {source}/CHANGELOG.md has no '## {new}' heading")
        print(f"{name}: {old or '(new)'} -> {new}")
    for p in problems:
        print(f"::error::{p}")
    return 1 if problems else 0


def tag():
    for name, source in plugins().items():
        manifest = f"{source}/.claude-plugin/plugin.json"
        first = {}
        for commit in git("log", "--first-parent", "--reverse", "--format=%H", "HEAD", "--", manifest).stdout.split():
            version = version_at(commit, source)
            if version and SEMVER.match(version):
                first.setdefault(version, commit)
        for version, commit in first.items():
            tag_name = f"{name}-v{version}"
            if git("rev-parse", "-q", "--verify", f"refs/tags/{tag_name}", check=False).returncode == 0:
                print(f"{tag_name}: exists")
                continue
            git("tag", tag_name, commit)
            git("push", "origin", f"refs/tags/{tag_name}")
            print(f"{tag_name}: created at {commit[:12]}")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--tag"]:
        try:
            sys.exit(tag())
        except subprocess.CalledProcessError as e:  # git's own reason, which capture_output would hide
            sys.exit(f"::error::{' '.join(e.cmd[3:])} failed ({e.returncode}): {(e.stderr or '').strip()}")
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sys.exit(check(sys.argv[1]))

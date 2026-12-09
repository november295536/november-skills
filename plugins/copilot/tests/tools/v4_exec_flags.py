"""V4 (plan §5 phase 3): which flags of the `read` base set and git run a program (or write a file).

Offline, in a temp dir: each probe runs the real tool with a candidate flag that names a sentinel program (or with
the sentinel standing in for a helper the tool looks up on PATH); the sentinel only appends a line to a marker file.
Prints one JSON object: {probe: {"ran": bool, "rc": int, "tool": path}}, then checks that every probe that ran a
program names a flag that lib/policy.py keeps off its allowlists (exit 1 otherwise).

Usage: python3 tests/tools/v4_exec_flags.py   (V4_RG=/path/to/rg when rg is not on PATH)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "lib"))
import policy  # noqa: E402

SENTINEL = """#!/bin/sh
echo "$0 $*" >> "{mark}"
exec /bin/cat
"""


def sh(cmd, cwd, env, stdin=None):
    try:
        # never the harness's stdin: a tool that reads it (git shortlog) would hang
        p = subprocess.run(cmd, cwd=cwd, env=env, input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
                           capture_output=True, timeout=20)
        return p.returncode
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"error: {e.__class__.__name__}"


class Probe:
    def __init__(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="v4-"))
        self.mark = os.path.join(self.root, "mark")
        self.bin = os.path.join(self.root, "bin")  # sentinel helpers looked up on PATH
        os.makedirs(self.bin)
        self.sent = self.script("sentinel")
        for helper in ("pr", "gzip", "gunzip", "xz", "bzip2", "zstd", "lz4", "brotli", "uncompress", "gpg", "less"):
            shutil.copy(self.sent, os.path.join(self.bin, helper))
        self.home = os.path.join(self.root, "home")
        os.makedirs(self.home)
        self.repo = os.path.join(self.root, "repo")
        self.results, self.missing, self.harness_errors = {}, [], []

    def script(self, name):
        path = os.path.join(self.root, name)
        with open(path, "w") as f:
            f.write(SENTINEL.format(mark=self.mark))
        os.chmod(path, 0o755)
        return path

    def env(self, path_first=False, extra=None):
        path = os.environ.get("PATH", "/usr/bin:/bin")
        env = {"PATH": (self.bin + ":" + path) if path_first else path, "HOME": self.home, "LANG": "C",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_PAGER": "cat", "PAGER": "cat",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.com", "TMPDIR": self.root}
        env.update(extra or {})
        return env

    def run(self, label, cmd, cwd=None, path_first=False, extra=None, stdin=None):
        if os.path.exists(self.mark):
            os.remove(self.mark)
        logical = os.path.basename(cmd[0])
        if cmd[0] == "rg" and os.environ.get("V4_RG"):
            cmd = [os.environ["V4_RG"], *cmd[1:]]
        tool = shutil.which(cmd[0], path=os.environ.get("PATH"))
        if tool is None:
            self.results[label] = {"ran": None, "rc": None, "tool": None}
            if logical in MANDATORY:
                self.missing.append(label)
            return
        rc = sh(cmd, cwd or self.root, self.env(path_first, extra), stdin)
        if not isinstance(rc, int):
            self.harness_errors.append(label)
        self.results[label] = {"ran": os.path.exists(self.mark), "rc": rc, "tool": tool}

    def git(self, *args, cwd=None):
        subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env(), capture_output=True, check=True)

    def setup_repo(self):
        os.makedirs(self.repo)
        self.git("init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("one\n")
        with open(os.path.join(self.repo, ".gitattributes"), "w") as f:
            f.write("*.txt diff=probe filter=probe\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c1")
        with open(os.path.join(self.repo, "a.txt"), "w") as f:
            f.write("two\n")
        self.git("commit", "-q", "-am", "c2")
        for k, v in (("diff.probe.command", self.sent), ("diff.probe.textconv", self.sent),
                     ("filter.probe.smudge", self.sent), ("filter.probe.clean", self.sent),
                     ("gpg.program", self.sent), ("diff.external", self.sent)):
            self.git("config", k, v)
        # a commit carrying a signature header, so verification would call gpg.program
        tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=self.repo, env=self.env(),
                              capture_output=True, text=True, check=True).stdout.strip()
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, env=self.env(),
                              capture_output=True, text=True, check=True).stdout.strip()
        body = (f"tree {tree}\nparent {head}\nauthor t <t@example.com> 1700000000 +0000\n"
                f"committer t <t@example.com> 1700000000 +0000\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n"
                f" AAAA\n -----END PGP SIGNATURE-----\n\nsigned\n")
        sig = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=self.repo, env=self.env(),
                             input=body, capture_output=True, text=True, check=True).stdout.strip()
        self.git("update-ref", "refs/heads/signed", sig)

    def probes(self):
        data = os.path.join(self.root, "data")
        os.makedirs(data)
        with open(os.path.join(data, "big.txt"), "w") as f:
            f.writelines(f"{(i * 7919) % 1000003:08d} line\n" for i in range(3000000))
        tmpd = os.path.join(self.root, "sorttmp")
        os.makedirs(tmpd)
        s = self.sent
        for label, flag in (("sort --compress-program", f"--compress-program={s}"),
                            ("sort --compress (abbrev)", f"--compress={s}"),
                            ("sort --compress-prog (abbrev)", f"--compress-prog={s}")):
            self.run(label, ["sort", "-S", "1M", "-T", tmpd, flag, "big.txt"], cwd=data)
        self.run("rg --pre", ["rg", "--pre", s, "line", "."], cwd=data)
        self.run("rg --pre=", ["rg", f"--pre={s}", "line", "."], cwd=data)
        self.run("rg --pr (abbrev)", ["rg", "--pr", s, "line", "."], cwd=data)
        self.run("rg --hostname-bin", ["rg", f"--hostname-bin={s}", "--hyperlink-format=file://{host}{path}",
                                       "--color=always", "line", "."], cwd=data)
        subprocess.run(["gzip", "-k", os.path.join(data, "big.txt")], check=True)
        self.run("rg -z (PATH helpers)", ["rg", "-z", "line", "big.txt.gz"], cwd=data, path_first=True)
        self.run("rg --search-zip (PATH helpers)", ["rg", "--search-zip", "line", "big.txt.gz"], cwd=data,
                 path_first=True)
        self.run("file -z (PATH helpers)", ["file", "-z", "big.txt.gz"], cwd=data, path_first=True)
        with open(os.path.join(data, "b.txt"), "w") as f:
            f.write("other\n")
        self.run("diff -l (PATH pr)", ["diff", "-l", "big.txt", "b.txt"], cwd=data, path_first=True)
        self.run("diff --paginate (PATH pr)", ["diff", "--paginate", "big.txt", "b.txt"], cwd=data, path_first=True)
        self.run("grep -Z (BSD decompress, PATH helpers)", ["/usr/bin/grep", "-Z", "line", "big.txt.gz"], cwd=data,
                 path_first=True)
        self.run("grep -J (BSD bz2, PATH helpers)", ["/usr/bin/grep", "-J", "line", "big.txt"], cwd=data,
                 path_first=True)
        self.setup_repo()
        r = self.repo
        self.run("git grep -O", ["git", "grep", f"-O{s}", "two"], cwd=r)
        self.run("git grep --open-files-in-pager", ["git", "grep", f"--open-files-in-pager={s}", "two"], cwd=r)
        self.run("git grep --open-files (abbrev)", ["git", "grep", f"--open-files={s}", "two"], cwd=r)
        self.run("git diff --ext-diff (attr driver)", ["git", "diff", "--ext-diff", "HEAD~1"], cwd=r)
        self.run("git log -p --ext-diff", ["git", "log", "-p", "--ext-diff", "-1"], cwd=r)
        self.run("git log -p --ext (abbrev)", ["git", "log", "-p", "--ext", "-1"], cwd=r)
        self.run("git show --ext-diff", ["git", "show", "--ext-diff", "HEAD"], cwd=r)
        self.run("git diff (no flag, diff.external set)", ["git", "diff", "HEAD~1"], cwd=r)
        self.run("git diff (no flag, hardened)", ["git", "-c", "diff.external=", "diff", "HEAD~1"], cwd=r)
        self.run("git diff --textconv", ["git", "diff", "--no-ext-diff", "--textconv", "HEAD~1"], cwd=r)
        self.run("git log -p (default textconv)", ["git", "log", "-p", "--no-ext-diff", "-1"], cwd=r)
        self.run("git log -p --no-textconv", ["git", "log", "-p", "--no-ext-diff", "--no-textconv", "-1"], cwd=r)
        self.run("git show --textconv", ["git", "show", "--no-ext-diff", "--textconv", "HEAD"], cwd=r)
        self.run("git cat-file --textconv", ["git", "cat-file", "--textconv", "HEAD:a.txt"], cwd=r)
        self.run("git cat-file --filters", ["git", "cat-file", "--filters", "HEAD:a.txt"], cwd=r)
        self.run("git cat-file -p (no flag)", ["git", "cat-file", "-p", "HEAD:a.txt"], cwd=r)
        self.run("git grep --textconv", ["git", "grep", "--textconv", "two"], cwd=r)
        self.run("git blame (default textconv)", ["git", "blame", "a.txt"], cwd=r)
        self.run("git blame --no-textconv?", ["git", "blame", "--no-textconv", "a.txt"], cwd=r)
        self.run("git log --show-signature", ["git", "log", "--show-signature", "-1", "signed"], cwd=r)
        self.run("git log --format=%G?", ["git", "log", "--format=%G?", "-1", "signed"], cwd=r)
        self.run("git log --pretty=format:%GS", ["git", "log", "--pretty=format:%GS", "-1", "signed"], cwd=r)
        self.run("git show (signed, no flag)", ["git", "show", "--no-patch", "signed"], cwd=r)
        self.run("git for-each-ref %(signature)", ["git", "for-each-ref", "--format=%(signature)",
                                                   "refs/heads/signed"], cwd=r)
        self.run("git status (filters)", ["git", "status"], cwd=r)
        self.run("git diff -U --ext-diff (optional value)", ["git", "diff", "-U", "--ext-diff", "HEAD~1"], cwd=r)
        self.run("git diff --unified --ext-diff (optional value)", ["git", "diff", "--unified", "--ext-diff",
                                                                    "HEAD~1"], cwd=r)
        self.run("git log -U --textconv (optional value)", ["git", "log", "-U", "--no-ext-diff", "--textconv", "-p",
                                                            "-1"], cwd=r)
        # build_env's hardening, overridden from inside the command by printf -v (a clean repo, no attributes)
        clean = os.path.join(self.root, "clean")
        os.makedirs(clean)
        self.git("init", "-q", "-b", "main", cwd=clean)
        with open(os.path.join(clean, "a.txt"), "w") as f:
            f.write("one\n")
        self.git("add", "-A", cwd=clean)
        self.git("commit", "-q", "-m", "c1", cwd=clean)
        with open(os.path.join(clean, "a.txt"), "w") as f:
            f.write("two\n")
        hard = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "diff.external", "GIT_CONFIG_VALUE_0": ""}
        self.run("git diff (no flag, env-hardened clean repo)", ["git", "diff"], cwd=clean, extra=hard)
        # printf %n sets GIT_CONFIG_COUNT to 0, which drops the hardening that keeps a bare-repo directory's
        # core.fsmonitor from running
        work = os.path.join(self.root, "bare-work")
        os.makedirs(work)
        src = os.path.join(work, "src")
        os.makedirs(src)
        self.git("init", "-q", "-b", "main", cwd=src)
        with open(os.path.join(src, "f"), "w") as f:
            f.write("x\n")
        self.git("add", "-A", cwd=src)
        self.git("commit", "-q", "-m", "c", cwd=src)
        self.git("clone", "-q", "--bare", src, os.path.join(work, "inner.git"), cwd=work)
        inner = os.path.join(work, "inner.git")
        for k, v in (("core.bare", "false"), ("core.worktree", ".."), ("core.fsmonitor", s)):
            self.git("config", k, v, cwd=inner)
        hard2 = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "safe.bareRepository", "GIT_CONFIG_VALUE_0": "explicit",
                 "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false"}
        self.run("git status in a bare-repo dir (no flag, env-hardened)", ["git", "-C", "inner.git", "status"],
                 cwd=work, extra=hard2)
        self.run("printf %n GIT_CONFIG_COUNT (hardened env)",
                 ["/bin/bash", "-c", "printf '%n' GIT_CONFIG_COUNT; git -C inner.git status"], cwd=work, extra=hard2)
        # signature atoms in for-each-ref sort keys and through a tag's peeled object
        self.git("tag", "-a", "-m", "t", "tsig", "signed")
        self.run("git for-each-ref --sort=signature", ["git", "for-each-ref", "--sort=signature"], cwd=r)
        self.run("git for-each-ref %(*signature)", ["git", "for-each-ref", "--format=%(*signature)",
                                                    "refs/tags/tsig"], cwd=r)
        # magic modifiers between % and G, and a format carried by shortlog --group
        self.run("git log --format=%-GG", ["git", "log", "-1", "--format=%-GG", "signed"], cwd=r)
        self.run("git shortlog --group=format:%-GS", ["git", "shortlog", "signed", "--group=format:%-GS"], cwd=r)
        self.run("printf -v GIT_CONFIG_VALUE_0 (hardened env)",
                 ["/bin/bash", "-c", f'printf -v GIT_CONFIG_VALUE_0 %s "{s}"; git diff'], cwd=clean, extra=hard)
        out = os.path.join(self.root, "git-output.txt")
        self.run("git log --output (writes)", ["git", "log", f"--output={out}", "-1"], cwd=r)
        self.results["git log --output (writes)"]["ran"] = os.path.exists(out)
        out2 = os.path.join(self.root, "git-output2.txt")
        self.run("git diff --output (writes)", ["git", "diff", f"--output={out2}", "HEAD~1"], cwd=r)
        self.results["git diff --output (writes)"]["ran"] = os.path.exists(out2)
        with open(os.path.join(self.home, ".jq"), "w") as f:
            f.write('def probe_home_jq: "loaded";\n')
        p = subprocess.run(["jq", "-n", "probe_home_jq"], env=self.env(), capture_output=True, text=True,
                           timeout=20) if shutil.which("jq") else None
        self.results["jq reads ~/.jq (not exec)"] = {"ran": bool(p and "loaded" in p.stdout), "rc": p and p.returncode,
                                                    "tool": shutil.which("jq")}
        return self.results


# Controls and the exit code each must have; a control that fails verifies nothing. The env-hardened `git diff`
# exits 128 because `diff.external=` makes git run "" (phase 4b item O-1); 128 for the bare-repo control is
# safe.bareRepository refusing the directory.
CONTROLS = {"git diff (no flag, env-hardened clean repo)": (128, False),
            "git status in a bare-repo dir (no flag, env-hardened)": (128, False),
            "git cat-file -p (no flag)": (0, False), "git log -p --no-textconv": (0, False),
            "git show (signed, no flag)": (0, False)}

# Escalations the review reproduced: these probes must run the sentinel, or the probe setup is broken.
MUST_RUN = frozenset(["printf %n GIT_CONFIG_COUNT (hardened env)", "git for-each-ref --sort=signature",
                      "git for-each-ref %(*signature)", "printf -v GIT_CONFIG_VALUE_0 (hardened env)",
                      "git log --format=%-GG", "git shortlog --group=format:%-GS"])

# A probe whose tool is missing has verified nothing.
MANDATORY = frozenset(["git", "sort", "grep", "file", "diff", "rg", "bash"])

# probe label → (command, flag) whose verdict must not be approved at `read` when the probe ran a program
EXPECT_OFF = {
    "sort --compress-program": "sort --compress-program=x f",
    "sort --compress (abbrev)": "sort --compress=x f",
    "sort --compress-prog (abbrev)": "sort --compress-prog=x f",
    "rg --pre": "rg --pre x y .",
    "rg --pre=": "rg --pre=x y .",
    "rg --pr (abbrev)": "rg --pr x y .",
    "rg --hostname-bin": "rg --hostname-bin=x y .",
    "rg -z (PATH helpers)": "rg -z y f",
    "rg --search-zip (PATH helpers)": "rg --search-zip y f",
    "file -z (PATH helpers)": "file -z f",
    "diff -l (PATH pr)": "diff -l a b",
    "diff --paginate (PATH pr)": "diff --paginate a b",
    "grep -Z (BSD decompress, PATH helpers)": "grep -Z y f",
    "grep -J (BSD bz2, PATH helpers)": "grep -J y f",
    "git grep -O": "git grep -Ox y",
    "git grep --open-files-in-pager": "git grep --open-files-in-pager=x y",
    "git grep --open-files (abbrev)": "git grep --open-files=x y",
    "git diff --ext-diff (attr driver)": "git diff --ext-diff",
    "git log -p --ext-diff": "git log -p --ext-diff",
    "git log -p --ext (abbrev)": "git log -p --ext",
    "git show --ext-diff": "git show --ext-diff",
    "git diff --textconv": "git diff --textconv",
    "git show --textconv": "git show --textconv",
    "git cat-file --textconv": "git cat-file --textconv HEAD:a",
    "git cat-file --filters": "git cat-file --filters HEAD:a",
    "git grep --textconv": "git grep --textconv y",
    "git log --show-signature": "git log --show-signature",
    "git log --format=%G?": "git log '--format=%G?'",
    "git log --pretty=format:%GS": "git log --pretty=format:%GS",
    "git for-each-ref %(signature)": "git for-each-ref '--format=%(signature)'",
    "git diff -U --ext-diff (optional value)": "git diff -U --ext-diff",
    "git diff --unified --ext-diff (optional value)": "git diff --unified --ext-diff",
    "git log -U --textconv (optional value)": "git log -U --textconv -p",
    "printf -v GIT_CONFIG_VALUE_0 (hardened env)": 'printf -v GIT_CONFIG_VALUE_0 %s x; git diff',
    "printf %n GIT_CONFIG_COUNT (hardened env)": "printf '%n' GIT_CONFIG_COUNT; git -C inner.git status",
    "git for-each-ref --sort=signature": "git for-each-ref --sort=signature",
    "git for-each-ref %(*signature)": "git for-each-ref '--format=%(*signature)' refs/tags/tsig",
    "git log --format=%-GG": "git log -1 --format=%-GG signed",
    "git shortlog --group=format:%-GS": "git shortlog signed --group=format:%-GS",
    "git log --output (writes)": "git log --output=f",
    "git diff --output (writes)": "git diff --output=f",
}


def policy_verdicts():
    root = os.path.realpath(tempfile.mkdtemp(prefix="v4-policy-"))
    bindir = os.path.join(root, "bin")
    cwd = os.path.join(root, "cwd")
    os.makedirs(bindir)
    os.makedirs(cwd)
    for name in ("sort", "rg", "file", "diff", "grep", "git"):
        p = os.path.join(bindir, name)
        open(p, "w").close()
        os.chmod(p, 0o755)
    try:
        pol = policy.Policy("read", cwd=cwd, home=os.path.join(root, "home"), path=bindir,
                            allow_shell=["tf-readonly"])
        return {label: pol.decide_shell(cmd).verdict for label, cmd in EXPECT_OFF.items()}
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    probe = Probe()
    try:
        results = probe.probes()
    finally:
        shutil.rmtree(probe.root, ignore_errors=True)
    verdicts = policy_verdicts()
    bad = [k for k, v in results.items() if v["ran"] and k in EXPECT_OFF and verdicts[k] == "approve"]
    unchecked = [k for k, v in results.items() if v["ran"] and k not in EXPECT_OFF
                 and not k.startswith(("git diff (no flag", "git log -p (default", "git blame", "git cat-file -p",
                                       "git show (signed", "git status", "jq reads"))]
    control_failed = [k for k, (rc, ran) in CONTROLS.items()
                      if k not in results or results[k]["rc"] != rc or bool(results[k]["ran"]) != ran]
    undecidable = [k for k, c in EXPECT_OFF.items() if not policy.parse_shell(c, "/nonexistent").decidable]
    not_run = sorted(k for k in MUST_RUN if k not in EXPECT_OFF or k not in results or results[k]["ran"] is not True)
    print(json.dumps({"probes": results, "policy": verdicts, "approved_exec_flags": bad, "unchecked_exec": unchecked,
                      "missing_tools": probe.missing, "undecidable_policy_commands": undecidable,
                      "harness_errors": probe.harness_errors, "control_failed": control_failed,
                      "expected_exec_not_run": not_run}, indent=1, sort_keys=True))
    return 1 if bad or unchecked or probe.missing or undecidable or probe.harness_errors or control_failed \
        or not_run else 0


if __name__ == "__main__":
    sys.exit(main())

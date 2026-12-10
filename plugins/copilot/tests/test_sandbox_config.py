"""lib/sandbox_config.py: the read sandbox builder, host support, sandbox_read_paths, git grants and the run's git
configuration (plan §1 Read level, §4 Git hardening)."""
from helpers import cd  # noqa: F401 (first: offline guard)

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import sandbox_config as sc


def git(*args, cwd=None, env=None):
    base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ["HOME"], "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t"}
    base.update(env or {})
    return subprocess.run(["git", *args], cwd=cwd, env=base, capture_output=True, text=True, check=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cd-sb-"))
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def repo(self, path):
        os.makedirs(path, exist_ok=True)
        git("init", "-q", path)
        with open(os.path.join(path, "a.txt"), "w") as f:
            f.write("a\n")
        git("-C", path, "add", ".")
        git("-C", path, "commit", "-qm", "one")
        return path


class ReadPaths(Base):
    def test_defaults_missing_are_skipped_silently(self):
        self.assertEqual(sc.read_paths(None, self.home), ([], []))

    def test_defaults_present_are_realpaths(self):
        os.makedirs(os.path.join(self.home, ".config", "gh"))
        real_aws = os.path.join(self.tmp, "aws-real")
        os.makedirs(real_aws)
        os.symlink(real_aws, os.path.join(self.home, ".aws"))
        self.assertEqual(sc.read_paths(None, self.home), ([os.path.join(self.home, ".config", "gh"), real_aws], []))

    def test_user_entries_missing_or_not_a_directory_warn(self):
        with open(os.path.join(self.home, "file"), "w"):
            pass
        paths, warnings = sc.read_paths(["~/.kube", "~/file"], self.home)
        self.assertEqual(paths, [])
        self.assertEqual(len(warnings), 2)
        self.assertIn("does not exist", warnings[0])
        self.assertIn("not a directory", warnings[1])

    def test_realpaths_are_deduplicated(self):
        os.makedirs(os.path.join(self.home, ".kube"))
        os.symlink(os.path.join(self.home, ".kube"), os.path.join(self.home, "kube-link"))
        self.assertEqual(sc.read_paths(["~/.kube", "~/kube-link", self.home + "/.kube"], self.home)[0],
                         [os.path.join(self.home, ".kube")])

    def test_hard_errors(self):
        os.makedirs(os.path.join(self.home, ".aws"))
        os.symlink(self.home, os.path.join(self.tmp, "home-link"))
        for entry in ("relative/dir", "~other/x", "/", "~", self.home, os.path.dirname(self.home),
                      os.path.join(self.tmp, "home-link"), "~/.aws/.."):
            with self.assertRaises(sc.ConfigError, msg=entry):
                sc.read_paths([entry], self.home)
        for bad in ("x", ["ok", 3], [""]):
            with self.assertRaises(sc.ConfigError):
                sc.read_paths(bad, self.home)


class Builder(Base):
    def test_read_config_every_flag_explicit(self):
        cfg = sc.read_config(cwd="/c", add_dirs=["/a", "/c"], readonly=["/r"], readwrite=["/t"], denied=["/d"])
        self.assertEqual({k: cfg[k] for k in ("enabled", "allowBypass", "allowDevToolAccess",
                                              "addCurrentWorkingDirectory", "allowTempStorage")},
                         {"enabled": True, "allowBypass": False, "allowDevToolAccess": False,
                          "addCurrentWorkingDirectory": False, "allowTempStorage": False})
        fs = cfg["userPolicy"]["filesystem"]
        self.assertEqual((fs["readonlyPaths"], fs["readwritePaths"], fs["deniedPaths"]),
                         (["/c", "/a", "/r"], ["/t"], ["/d"]))
        self.assertEqual(cfg["userPolicy"]["network"], {"allowOutbound": True})
        self.assertNotIn("allowedHosts", cfg["userPolicy"]["network"])

    def test_seatbelt_only_on_darwin(self):
        for platform, present in (("darwin", True), ("linux", False)):
            with mock.patch.object(sc.sys, "platform", platform):
                cfg = sc.read_config(cwd="/c", add_dirs=[], readonly=[], readwrite=[], denied=[])
            self.assertEqual("seatbelt" in cfg["userPolicy"], present, platform)
        self.assertTrue(sc.platform_supported("darwin"))
        self.assertFalse(sc.platform_supported("linux"))

    def test_opt_in_config(self):
        self.assertEqual(sc.opt_in_config(["/d"]), {"enabled": True, "allowBypass": False,
                                                    "allowDevToolAccess": False,
                                                    "userPolicy": {"filesystem": {"deniedPaths": ["/d"]}}})


class HostSupport(unittest.TestCase):
    MAC = {"supported": True, "capabilities": [{"name": n, "supported": True} for n in (
        "network", "network_filtering", "denied_paths", "shell", "filesystem_enumeration")]}

    def caps(self, **flags):
        return {"supported": True, "capabilities": [dict(c, supported=flags.get(c["name"], True))
                                                    for c in self.MAC["capabilities"]
                                                    if flags.get(c["name"], True) is not None]}

    def test_the_recorded_macos_answer_passes(self):
        sc.check_host_support(self.MAC, False)
        sc.check_host_support(self.MAC, True)

    def test_refusals(self):
        for answer, deny in (({"supported": False, "capabilities": []}, False), (None, False), ({}, False),
                             (self.caps(shell=False), False), (self.caps(network=False), False),
                             (self.caps(denied_paths=False), True), (self.caps(shell="yes"), False)):
            with self.assertRaises(sc.Unsupported, msg=(answer, deny)):
                sc.check_host_support(answer, deny)
        sc.check_host_support(self.caps(denied_paths=False, network_filtering=False), False)

    def test_absent_required_capability(self):
        with self.assertRaises(sc.Unsupported):
            sc.check_host_support(self.caps(shell=None), False)
        with mock.patch.object(sc, "ABSENT_CAPABILITY_REFUSES", False):
            sc.check_host_support(self.caps(shell=None), False)
        sc.check_host_support(self.caps(denied_paths=None), False)  # not required without --deny-path

    def test_unknown_names_are_ignored(self):
        answer = self.caps()
        answer["capabilities"].append({"name": "future", "supported": False})
        sc.check_host_support(answer, True)


class GitGrants(Base):
    def test_plain_repository_needs_no_grant(self):
        repo = self.repo(os.path.join(self.tmp, "r"))
        self.assertEqual(sc.git_grants([repo], [repo], self.home), ([], []))

    def test_subdirectory_cwd_grants_the_toplevel_and_git_dir(self):
        repo = self.repo(os.path.join(self.tmp, "r"))
        sub = os.path.join(repo, "sub")
        os.makedirs(sub)
        grants, _ = sc.git_grants([sub], [sub], self.home)
        self.assertEqual(grants, [repo])  # .git and the common dir are inside the toplevel

    def test_linked_worktree(self):
        repo = self.repo(os.path.join(self.tmp, "r"))
        wt = os.path.join(self.tmp, "wt")
        git("-C", repo, "worktree", "add", "-q", wt)
        grants, warnings = sc.git_grants([wt], [wt], self.home)
        self.assertEqual(grants, [os.path.join(repo, ".git")])  # its worktrees/wt is inside
        self.assertEqual(warnings, [])

    def test_submodule(self):
        inner = self.repo(os.path.join(self.tmp, "inner"))
        outer = self.repo(os.path.join(self.tmp, "outer"))
        git("-C", outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", inner, "mod")
        mod = os.path.join(outer, "mod")
        grants, _ = sc.git_grants([mod], [mod], self.home)
        self.assertEqual(grants, [os.path.join(outer, ".git", "modules", "mod")])

    def test_alternates_relative_and_cycle(self):
        a = self.repo(os.path.join(self.tmp, "a"))
        b = self.repo(os.path.join(self.tmp, "b"))
        c = self.repo(os.path.join(self.tmp, "c"))
        b_objects, c_objects = (os.path.join(x, ".git", "objects") for x in (b, c))
        with open(os.path.join(a, ".git", "objects", "info", "alternates"), "w") as f:
            f.write("# comment\n\n../../../b/.git/objects\n")
        with open(os.path.join(b_objects, "info", "alternates"), "w") as f:
            f.write(c_objects + "\n")
        with open(os.path.join(c_objects, "info", "alternates"), "w") as f:
            f.write(os.path.join(a, ".git", "objects") + "\n" + b_objects + "\n")
        grants, warnings = sc.git_grants([a], [a], self.home)
        self.assertEqual(grants, [b_objects, c_objects])
        self.assertEqual(warnings, [])

    def test_outer_location_variables_are_ignored(self):
        repo = self.repo(os.path.join(self.tmp, "r"))
        other = self.repo(os.path.join(self.tmp, "other"))
        env = dict(os.environ, GIT_DIR=os.path.join(other, ".git"), GIT_WORK_TREE=other,
                   GIT_COMMON_DIR=os.path.join(other, ".git"))
        self.assertEqual(sc.git_grants([repo], [repo], self.home, env=env), ([], []))

    def test_repository_at_home_is_skipped_with_a_warning(self):
        self.repo(self.home)
        sub = os.path.join(self.home, "project")
        os.makedirs(sub)
        grants, warnings = sc.git_grants([sub], [sub], self.home)
        self.assertEqual(grants, [])
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn(self.home, warnings[0])

    def test_not_a_repository(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        self.assertEqual(sc.git_grants([plain], [plain], self.home), ([], []))


class GitConfig(Base):
    def test_allowlist(self):
        text = sc.run_gitconfig([("user.name", 'A "B"'), ("user.email", "a@b"), ("core.quotepath", "false"),
                                 ("log.date", "iso"), ("log.showsignature", "true"), ("format.pretty", "%G?"),
                                 ("include.path", "/x"), ("includeif.gitdir:/x/.path", "/y"),
                                 ("core.excludesfile", "/z"), ("color.ui", "auto"), ("diff.renames", "copies"),
                                 ("core.autocrlf", "input"), ("gpg.program", "/evil"), ("core.pager", "less")])
        path = os.path.join(self.tmp, "gitconfig")
        with open(path, "w") as f:
            f.write(text)
        got = git("config", "--file", path, "--list")
        self.assertEqual(sorted(got.splitlines()), sorted([
            'user.name=A "B"', "user.email=a@b", "core.quotepath=false", "log.date=iso", "color.ui=auto",
            "diff.renames=copies", "core.autocrlf=input"]))

    def test_user_values_read_from_home(self):
        with open(os.path.join(self.home, ".gitconfig"), "w") as f:
            f.write("[user]\n\tname = N\n[log]\n\tshowSignature = true\n")
        self.assertEqual(sc.user_git_values(self.home), [("user.name", "N"), ("log.showsignature", "true")])
        self.assertEqual(sc.user_git_values(os.path.join(self.tmp, "nohome")), [])


class Hardening(Base):
    def env(self, **extra):
        e = {"GIT_CONFIG_GLOBAL": "/dev/null", **sc.hardening_env(), **extra}
        return e

    def test_entries(self):
        env = sc.hardening_env()
        pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertEqual(pairs, {"safe.bareRepository": "explicit", "core.fsmonitor": "false",
                                 "core.hooksPath": "/dev/null", "core.pager": "cat", "log.showSignature": "false",
                                 "format.pretty": "medium"})

    def test_git_diff_works_with_a_change(self):
        # diff.external= (empty) made every `git diff` with a change fail with exit 128 on git 2.50.
        repo = self.repo(os.path.join(self.tmp, "r"))
        with open(os.path.join(repo, "a.txt"), "a") as f:
            f.write("b\n")
        self.assertIn("+b", git("-C", repo, "diff", env=self.env()))

    def test_committed_repository_directory_runs_nothing(self):
        # V3: a bare repository committed inside the tree, with core.worktree and an fsmonitor sentinel.
        outer = self.repo(os.path.join(self.tmp, "outer"))
        inner = os.path.join(outer, "inner.git")
        git("init", "-q", "--bare", inner)
        sentinel = os.path.join(self.tmp, "SENTINEL")
        hook = os.path.join(self.tmp, "monitor.sh")
        with open(hook, "w") as f:
            f.write(f"#!/bin/sh\ntouch {sentinel}\n")
        os.chmod(hook, 0o755)
        git("--git-dir", inner, "config", "core.worktree", outer)
        git("--git-dir", inner, "config", "core.fsmonitor", hook)
        git("--git-dir", inner, "config", "diff.external", hook)
        for args in (["-C", inner, "status"], ["-C", inner, "diff"]):
            res = subprocess.run(["git", *args], env=dict(os.environ, **self.env()), capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0, args)
        self.assertIn("bare", subprocess.run(["git", "-C", inner, "status"], env=dict(os.environ, **self.env()),
                                             capture_output=True, text=True).stderr)
        self.assertFalse(os.path.exists(sentinel))

    def test_repository_signature_settings_run_no_gpg(self):
        repo = self.repo(os.path.join(self.tmp, "r"))
        sentinel = os.path.join(self.tmp, "GPG-RAN")
        gpg = os.path.join(self.tmp, "gpg.sh")
        with open(gpg, "w") as f:
            f.write(f"#!/bin/sh\ntouch {sentinel}\nexit 1\n")
        os.chmod(gpg, 0o755)
        git("-C", repo, "config", "gpg.program", gpg)
        git("-C", repo, "config", "log.showSignature", "true")
        git("-C", repo, "config", "format.pretty", "%h %G?")
        git("-C", repo, "log", "-1", env=self.env())
        git("-C", repo, "show", "--stat", env=self.env())
        self.assertFalse(os.path.exists(sentinel))
        # The command-scope values win over the repository's.
        self.assertEqual(git("-C", repo, "config", "--get", "log.showSignature", env=self.env()).strip(), "false")
        self.assertEqual(git("-C", repo, "config", "--get", "format.pretty", env=self.env()).strip(), "medium")


if __name__ == "__main__":
    unittest.main()

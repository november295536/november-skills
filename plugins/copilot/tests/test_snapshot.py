import os
import subprocess
import unittest

from helpers import Env, cd


def git_out(repo, *args, **kw):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True, **kw).stdout


def status(repo):
    return subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True, text=True).stdout


class Snapshots(Env):
    def test_second_edit_to_dirty_file_is_detected(self):
        r = self.repo()
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("caller edit\n")
        pre = cd.snapshot(r)
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("copilot edit\n")
        post = cd.snapshot(r)
        self.assertEqual(cd.tree_changes(r, pre, post), [{"status": "M", "path": "a.txt"}])
        patch = cd.tree_patch(r, pre, post).decode()
        self.assertIn("+copilot edit", patch)
        self.assertNotIn("+caller edit", patch)

    def test_new_deleted_binary_symlink_mode(self):
        r = self.repo()
        pre = cd.snapshot(r)
        os.remove(os.path.join(r, "sub", "b.txt"))
        with open(os.path.join(r, "new.bin"), "wb") as f:
            f.write(bytes(range(256)))
        os.symlink("a.txt", os.path.join(r, "link"))
        os.chmod(os.path.join(r, "a.txt"), 0o755)
        post = cd.snapshot(r)
        got = {c["path"]: c["status"] for c in cd.tree_changes(r, pre, post)}
        self.assertEqual(got, {"sub/b.txt": "D", "new.bin": "A", "link": "A", "a.txt": "M"})
        patch = cd.tree_patch(r, pre, post)
        self.assertIn(b"GIT binary patch", patch)
        self.assertIn(b"new file mode 120000", patch)

    def test_snapshot_leaves_index_refs_and_status_alone(self):
        r = self.repo()
        with open(os.path.join(r, "untracked.txt"), "w") as f:
            f.write("u\n")
        with open(os.path.join(r, ".git", "index"), "rb") as f:
            index = f.read()
        before = status(r)
        head = subprocess.run(["git", "-C", r, "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        cd.snapshot(r)
        with open(os.path.join(r, ".git", "index"), "rb") as f:
            self.assertEqual(f.read(), index)
        self.assertEqual(status(r), before)
        self.assertEqual(subprocess.run(["git", "-C", r, "rev-parse", "HEAD"], capture_output=True,
                                        text=True).stdout, head)

    def test_ignored_files_excluded(self):
        r = self.repo()
        with open(os.path.join(r, ".gitignore"), "w") as f:
            f.write("*.log\n")
        pre = cd.snapshot(r)
        with open(os.path.join(r, "x.log"), "w") as f:
            f.write("noise\n")
        self.assertEqual(cd.tree_changes(r, pre, cd.snapshot(r)), [])

    def test_clone_reproduces_dirty_state_and_patch_applies_from_subdir(self):
        r = self.repo()
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("dirty\n")
        with open(os.path.join(r, "sub", "untracked.txt"), "w") as f:
            f.write("u\n")
        with open(os.path.join(r, ".git", "index"), "rb") as f:
            index = f.read()
        work = os.path.join(self.tmp, "work")
        top, rel = cd.make_clone(os.path.join(r, "sub"), work)
        self.assertEqual((top, rel), (r, "sub"))
        with open(os.path.join(r, ".git", "index"), "rb") as f:
            self.assertEqual(f.read(), index)
        self.assertEqual(git_out(work, "remote"), "")
        with open(os.path.join(work, "a.txt")) as f:
            self.assertIn("dirty", f.read())
        self.assertTrue(os.path.exists(os.path.join(work, "sub", "untracked.txt")))
        pre = cd.snapshot(work)
        with open(os.path.join(work, "a.txt"), "a") as f:
            f.write("copilot\n")
        with open(os.path.join(work, "brand-new.txt"), "w") as f:
            f.write("n\n")
        patch_path = os.path.join(self.tmp, "diff.patch")
        with open(patch_path, "wb") as f:
            f.write(cd.tree_patch(work, pre, cd.snapshot(work)))
        res = subprocess.run(["git", "-C", r, "apply", "--binary", patch_path], cwd=os.path.join(r, "sub"),
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(os.path.join(r, "a.txt")) as f:
            self.assertEqual(f.read(), "one\ndirty\ncopilot\n")
        self.assertTrue(os.path.exists(os.path.join(r, "brand-new.txt")))

    def test_clone_from_detached_head_and_linked_worktree(self):
        r = self.repo()
        subprocess.run(["git", "-C", r, "commit", "-qm", "second", "--allow-empty"], check=True)
        first = subprocess.run(["git", "-C", r, "rev-parse", "HEAD~1"], capture_output=True, text=True).stdout.strip()
        wt = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "-C", r, "worktree", "add", "-q", "--detach", wt, first], check=True)
        work = os.path.join(self.tmp, "work2")
        cd.make_clone(wt, work)
        head = subprocess.run(["git", "-C", work, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(head, first)

    def test_patches_ignore_user_diff_settings(self):
        r = self.repo()
        cfg = os.path.join(self.tmp, "gitconfig")
        with open(cfg, "w") as f:
            f.write("[diff]\n\tnoprefix = true\n\texternal = /usr/bin/false\n[color]\n\tui = always\n\tdiff = always\n")
        os.environ["GIT_CONFIG_GLOBAL"] = cfg
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("dirty\n")
        work = os.path.join(self.tmp, "work")
        cd.make_clone(r, work)
        pre = cd.snapshot(work)
        with open(os.path.join(work, "sub", "b.txt"), "a") as f:
            f.write("copilot\n")
        patch = cd.tree_patch(work, pre, cd.snapshot(work))
        self.assertNotIn(b"\x1b[", patch)
        self.assertIn(b"--- a/sub/b.txt", patch)
        res = subprocess.run(["git", "-C", r, "apply", "--binary", "-"], input=patch, capture_output=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_assume_unchanged_file_edit_detected(self):
        r = self.repo()
        subprocess.run(["git", "-C", r, "update-index", "--assume-unchanged", "a.txt"], check=True)
        pre = cd.snapshot(r)
        with open(os.path.join(r, "a.txt"), "a") as f:
            f.write("hidden edit\n")
        self.assertEqual(cd.tree_changes(r, pre, cd.snapshot(r)), [{"status": "M", "path": "a.txt"}])

    def test_unusual_file_names(self):
        r = self.repo()
        pre = cd.snapshot(r)
        for name in ("tab\there.txt", "日本.txt", "sp ace.txt"):
            with open(os.path.join(r, name), "w") as f:
                f.write("x\n")
        got = sorted(c["path"] for c in cd.tree_changes(r, pre, cd.snapshot(r)))
        self.assertEqual(got, sorted(["tab\there.txt", "日本.txt", "sp ace.txt"]))

    def test_caller_git_location_env_ignored(self):
        r = self.repo()
        stray = os.path.join(self.tmp, "stray-index")
        os.environ.update(GIT_INDEX_FILE=stray, GIT_DIR=os.path.join(self.tmp, "nowhere"))
        work = os.path.join(self.tmp, "work")
        cd.make_clone(r, work)
        cd.snapshot(r)
        self.assertFalse(os.path.exists(stray))
        self.assertTrue(os.path.exists(os.path.join(work, "a.txt")))

    def test_clone_tracks_staged_ignored_file(self):
        r = self.repo()
        with open(os.path.join(r, ".gitignore"), "w") as f:
            f.write("*.gen\n")
        with open(os.path.join(r, "x.gen"), "w") as f:
            f.write("v1\n")
        subprocess.run(["git", "-C", r, "add", "-f", "x.gen", ".gitignore"], check=True)
        work = os.path.join(self.tmp, "work")
        cd.make_clone(r, work)
        pre = cd.snapshot(work)
        with open(os.path.join(work, "x.gen"), "w") as f:
            f.write("v2\n")
        self.assertEqual(cd.tree_changes(work, pre, cd.snapshot(work)), [{"status": "M", "path": "x.gen"}])

    def test_clone_refuses_repo_without_commits(self):
        r = os.path.join(self.tmp, "empty")
        os.makedirs(r)
        subprocess.run(["git", "-C", r, "init", "-q"], check=True)
        with self.assertRaises(cd.UsageError):
            cd.make_clone(r, os.path.join(self.tmp, "w"))

    def test_clone_refuses_non_git(self):
        with self.assertRaises(cd.UsageError):
            cd.make_clone(self.tmp, os.path.join(self.tmp, "w"))


if __name__ == "__main__":
    unittest.main()

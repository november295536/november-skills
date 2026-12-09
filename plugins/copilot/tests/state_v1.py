"""The format-1 state in fixtures/state-v1: records written by the CLI-engine code before format_version existed,
generated against the fake (tools/make_state_v1.py), never copied from real runs. Absolute paths in them are stored
as ROOT; materialize() puts the state back under a new root and recreates the repository the runs worked in."""
import lzma
import os
import shutil
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(HERE, "fixtures", "state-v1")
ROOT = "@ROOT@"
# A fixed author and date make the commit, and so every tree the runs recorded, the same on every machine.
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_AUTHOR_DATE": "2026-10-01T00:00:00Z",
           "GIT_COMMITTER_DATE": "2026-10-01T00:00:00Z", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_CONFIG_NOSYSTEM": "1"}
REPO_FILES = {"a.txt": "one\n", "sub/b.txt": "bee\n"}


def make_repo(path):
    """The repository the runs worked in; returns its HEAD."""
    os.makedirs(path)
    for name, text in REPO_FILES.items():
        os.makedirs(os.path.dirname(os.path.join(path, name)), exist_ok=True)
        with open(os.path.join(path, name), "w") as f:
            f.write(text)
    env = dict(os.environ, **GIT_ENV)
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "init"]):
        subprocess.run(["git", "-C", path, *args], check=True, env=env, capture_output=True)
    return subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], check=True, env=env, capture_output=True,
                          text=True).stdout.strip()


def rewrite(tree, old, new):
    """Replace `old` with `new` in every file under `tree`, inside .xz streams too."""
    for d, _, files in os.walk(tree):
        for name in files:
            path = os.path.join(d, name)
            with open(path, "rb") as f:
                data = f.read()
            xz = name.endswith(".xz")
            text = lzma.decompress(data) if xz else data
            if old.encode() in text:
                text = text.replace(old.encode(), new.encode())
                with open(path, "wb") as f:
                    f.write(lzma.compress(text) if xz else text)


def materialize(root):
    """The state-v1 fixture under `root` (state/, repo/, user-copilot/); returns the repo's HEAD."""
    shutil.copytree(os.path.join(FIXTURE, "root"), root, symlinks=True, dirs_exist_ok=True)
    rewrite(root, ROOT, root)
    return make_repo(os.path.join(root, "repo"))

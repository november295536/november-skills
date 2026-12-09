"""Keeps the suite offline and away from the caller's home and accounts. Imported first by every test module (through
helpers), so it applies to the whole process: HOME is an empty temp directory, the token variables are unset, and a
connection to anything but loopback or a Unix socket fails the test. Child Pythons get the same network guard
through sitecustomize/ on PYTHONPATH."""
import atexit
import os
import shutil
import sys
import tempfile

GUARD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sitecustomize")
sys.path.insert(0, GUARD_DIR)
import netguard  # noqa: E402

sys.path.remove(GUARD_DIR)
NetworkBlocked = netguard.NetworkBlocked
loopback = netguard.loopback

TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_SDK_AUTH_TOKEN")
HOME = [None]  # the empty home this process uses


def install():
    home = os.path.realpath(tempfile.mkdtemp(prefix="cd-test-home-"))
    atexit.register(shutil.rmtree, home, True)
    os.environ["HOME"] = HOME[0] = home
    for name in TOKEN_VARS:
        os.environ.pop(name, None)
    netguard.install()
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (GUARD_DIR, os.environ.get("PYTHONPATH")) if p)


install()

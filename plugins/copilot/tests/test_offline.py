"""G6: the suite runs with an empty HOME, without token variables and without the network."""
import os
import socket
import subprocess
import sys
import unittest

from helpers import Env, cd
import offline


class Offline(unittest.TestCase):
    def test_home_is_an_empty_temp_dir(self):
        self.assertEqual(os.environ["HOME"], offline.HOME[0])
        self.assertEqual(os.path.expanduser("~"), offline.HOME[0])
        self.assertFalse(os.path.exists(os.path.join(offline.HOME[0], ".copilot")))

    def test_no_token_variables(self):
        self.assertEqual([v for v in offline.TOKEN_VARS if v in os.environ], [])

    def test_network_is_refused(self):
        for family, address in ((socket.AF_INET, ("192.0.2.1", 9)), (socket.AF_INET6, ("2001:db8::1", 9))):
            with socket.socket(family, socket.SOCK_STREAM) as s:
                with self.assertRaises(offline.NetworkBlocked):
                    s.connect(address)
                with self.assertRaises(offline.NetworkBlocked):
                    s.connect_ex(address)
        with self.assertRaises(offline.NetworkBlocked):
            socket.create_connection(("api.github.com", 443), timeout=1)
        with self.assertRaises(offline.NetworkBlocked):
            socket.getaddrinfo("github.com", 443)

    def test_loopback_is_allowed(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            with socket.create_connection(server.getsockname(), timeout=5):
                pass
        socket.getaddrinfo("localhost", 80)


CHILD_CONNECT = """
import socket, sys
try:
    socket.create_connection(("192.0.2.1", 9), timeout=1)
except AssertionError as e:
    sys.exit("blocked: " + type(e).__name__)
sys.exit("connected")
"""


class ChildPythons(unittest.TestCase):
    """Child Pythons that honour PYTHONPATH (pip, a venv's Python, a supervisor) load the same guard."""

    def child(self, code, *flags):
        return subprocess.run([sys.executable, *flags, "-c", code], capture_output=True, text=True, timeout=60)

    def test_child_connection_is_refused(self):
        proc = self.child(CHILD_CONNECT)
        self.assertEqual(proc.stderr.strip().splitlines()[-1], "blocked: NetworkBlocked")

    def test_child_lookup_is_refused(self):
        proc = self.child("import socket\ntry:\n socket.getaddrinfo('github.com', 443)\n"
                          "except AssertionError:\n raise SystemExit(7)")
        self.assertEqual(proc.returncode, 7, proc.stderr)

    def test_grandchild_connection_is_refused(self):
        code = (f"import subprocess, sys; sys.exit(subprocess.run([sys.executable, '-c', {CHILD_CONNECT!r}])"
                ".returncode)")
        proc = self.child(code)
        self.assertIn("blocked: NetworkBlocked", proc.stderr)

    def test_child_loopback_is_allowed(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            proc = self.child(f"import socket; socket.create_connection(('127.0.0.1', {port}), timeout=5).close()")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_isolated_child_is_not_covered(self):
        # `python -I` ignores PYTHONPATH: the suite runs only fake code that way (the engine's venv Python).
        proc = self.child("import sys; sys.exit('netguard' in sys.modules)", "-I")
        self.assertEqual(proc.returncode, 0, proc.stderr)


class NoRealState(Env):
    def test_tests_never_use_the_real_state(self):
        self.assertTrue(cd.state_dir().startswith(self.tmp))
        self.assertTrue(cd.user_copilot_home().startswith(self.tmp))


if __name__ == "__main__":
    unittest.main()

"""G6: the suite runs with an empty HOME, without token variables and without the network."""
import os
import socket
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


class NoRealState(Env):
    def test_tests_never_use_the_real_state(self):
        self.assertTrue(cd.state_dir().startswith(self.tmp))
        self.assertTrue(cd.user_copilot_home().startswith(self.tmp))


if __name__ == "__main__":
    unittest.main()

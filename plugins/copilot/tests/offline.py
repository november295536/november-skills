"""Keeps the suite offline and away from the caller's home and accounts. Imported first by every test module (through
helpers), so it applies to the whole process: HOME is an empty temp directory, the token variables are unset, and a
connection to anything but loopback or a Unix socket fails the test."""
import atexit
import ipaddress
import os
import shutil
import socket
import tempfile

TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "COPILOT_SDK_AUTH_TOKEN")
HOME = [None]  # the empty home this process uses


class NetworkBlocked(AssertionError):
    pass


def loopback(host):
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _check(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6) and not loopback(address[0]):
        raise NetworkBlocked(f"the offline suite opened a network connection to {address!r}")


_connect, _connect_ex, _getaddrinfo = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo


def connect(self, address):
    _check(self, address)
    return _connect(self, address)


def connect_ex(self, address):
    _check(self, address)
    return _connect_ex(self, address)


def getaddrinfo(host, *args, **kwargs):
    if not loopback(host.decode() if isinstance(host, bytes) else host):
        raise NetworkBlocked(f"the offline suite looked up {host!r}")
    return _getaddrinfo(host, *args, **kwargs)


def install():
    home = os.path.realpath(tempfile.mkdtemp(prefix="cd-test-home-"))
    atexit.register(shutil.rmtree, home, True)
    os.environ["HOME"] = HOME[0] = home
    for name in TOKEN_VARS:
        os.environ.pop(name, None)
    socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = connect, connect_ex, getaddrinfo


install()

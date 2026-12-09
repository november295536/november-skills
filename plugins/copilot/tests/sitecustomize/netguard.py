"""The offline suite's network guard: a connection or name lookup for anything but loopback or a Unix socket raises
NetworkBlocked. offline.py installs it in the test process; sitecustomize.py, through PYTHONPATH, in every child
Python that honours PYTHONPATH (not `python -I`)."""
import ipaddress
import socket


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
    socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = connect, connect_ex, getaddrinfo

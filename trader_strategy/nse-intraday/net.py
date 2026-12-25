"""Internet connections that try IPv4 before IPv6.

On some networks IPv6 addresses never answer. Python tries them first and waits about
20 seconds for each, on every request. IPv6 is still used if IPv4 fails.
"""
import http.client
import socket
import urllib.request


def connect(address, timeout=30, source_address=None):
    """Like socket.create_connection, with IPv4 addresses first."""
    found = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    error = None
    for family, kind, proto, _, where in sorted(found, key=lambda x: x[0] != socket.AF_INET):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(where)
            return sock
        except OSError as e:
            sock.close()
            error = error or e                                # the IPv4 problem is the useful one
    raise error or OSError("no address found")


class _Connection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = connect


class _Handler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_Connection, request, context=self._context)


urlopen = urllib.request.build_opener(_Handler).open

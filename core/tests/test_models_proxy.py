"""NFR-5 as ruled for fix round 1 of L06 (M7): a download connects only to the catalogue's
hosts, so a proxy set for the system or the environment is not used. The proxy here is a
loopback listener that records what it receives; the stand-in file is served from loopback.
"""
import os
import socket
import threading
import unittest
from unittest import mock

from tests.models_fixtures import ModelWorld

MODEL = bytes(range(256)) * 100


class LoopbackProxy:
    """Listens on 127.0.0.1, records the first bytes of each connection, and refuses it."""

    def __init__(self):
        self.received = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(0.05)
        self.url = "http://127.0.0.1:%d" % self._listener.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(2)
                try:
                    self.received.append(conn.recv(4096))
                    conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        self._thread.join()
        self._listener.close()


class ProxyTests(unittest.TestCase):
    def test_a_proxy_set_in_the_environment_receives_nothing(self):
        proxy = LoopbackProxy()
        self.addCleanup(proxy.close)
        with ModelWorld() as world, mock.patch.dict(os.environ, {"http_proxy": proxy.url,
                                                                 "https_proxy": proxy.url}):
            for name in ("no_proxy", "NO_PROXY"):
                os.environ.pop(name, None)
            world.offer("speech-1", MODEL)
            final = world.download("speech-1")
            self.assertEqual(proxy.received, [])
            self.assertEqual(final["state"], "done", final)
            self.assertEqual([r[1] for r in world.server.requests], ["/files/speech-1.bin"])


if __name__ == "__main__":
    unittest.main()

"""build/sat19_proxy.py: the logging proxy of SAT-19's download step (plan T0-6).

It listens on loopback only, logs every request with the host it names, forwards a
CONNECT only to a host the catalogue lists (an entry's host or a delivery host), and
refuses any other host before looking it up, and every plain-http request. ``check``
reads the log back and names each host outside the catalogue. Real sockets, all on
loopback.
"""
import importlib.util
import json
import socket
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("sat19_proxy", REPO / "build" / "sat19_proxy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sat19_proxy = _load()


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        data = self.request.recv(1024)
        self.request.sendall(b"echo:" + data)


class ProxyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "proxy.jsonl"
        self.upstream = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)
        self.addCleanup(self.upstream.server_close)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.shutdown)
        self.proxy = sat19_proxy.make_server(0, self.log, {"127.0.0.1"}, ports=(self.upstream.server_address[1],))
        self.addCleanup(self.proxy.server_close)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.addCleanup(self.proxy.shutdown)

    def ask(self, head: bytes) -> socket.socket:
        conn = socket.create_connection(self.proxy.server_address, timeout=5)
        conn.sendall(head)
        self.addCleanup(conn.close)
        return conn

    def entries(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_it_listens_on_loopback_only(self):
        self.assertEqual(self.proxy.server_address[0], "127.0.0.1")

    def test_a_catalogue_host_is_tunnelled_and_logged(self):
        port = self.upstream.server_address[1]
        conn = self.ask(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        self.assertIn(b" 200 ", conn.recv(1024))
        conn.sendall(b"hello")
        self.assertEqual(conn.recv(1024), b"echo:hello")
        self.assertEqual([(e["method"], e["host"], e["port"], e["allowed"]) for e in self.entries()],
                         [("CONNECT", "127.0.0.1", port, True)])

    def test_another_host_is_refused_and_logged(self):
        conn = self.ask(b"CONNECT elsewhere.invalid:443 HTTP/1.1\r\n\r\n")
        self.assertIn(b" 403 ", conn.recv(1024))
        self.assertEqual([(e["host"], e["allowed"]) for e in self.entries()], [("elsewhere.invalid", False)])

    def test_plain_http_is_refused_and_logged(self):
        conn = self.ask(b"GET http://127.0.0.1/x HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        self.assertIn(b" 403 ", conn.recv(1024))
        self.assertEqual([(e["method"], e["host"], e["allowed"]) for e in self.entries()],
                         [("GET", "127.0.0.1", False)])

    def test_check_names_each_host_outside_the_catalogue(self):
        self.ask(b"CONNECT elsewhere.invalid:443 HTTP/1.1\r\n\r\n").recv(1024)
        found = sat19_proxy.outside(self.log, {"127.0.0.1"})
        self.assertEqual(found, ["elsewhere.invalid"])


class CatalogueHostsTest(unittest.TestCase):
    def test_the_hosts_are_every_entrys_host_and_delivery_hosts(self):
        hosts = sat19_proxy.catalogue_hosts(REPO / "core" / "escuchito_core" / "models" / "catalog.json")
        catalogue = json.loads((REPO / "core" / "escuchito_core" / "models" / "catalog.json").read_text())
        for model in catalogue["models"]:
            self.assertIn(model["host"].lower(), hosts)
            for host in model["delivery_hosts"]:
                self.assertIn(host.lower(), hosts)


if __name__ == "__main__":
    unittest.main()

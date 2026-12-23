"""build/sat19_proxy.py: which requests are tunnelled, what the log records, and when ``check`` passes.

A CONNECT is tunnelled only to a catalogue host on port 443; anything else is refused
(403) before any lookup. Each request is logged once with its outcome: ``refused``,
``connected``, or ``failed`` with the reason, answered 502 (a dead upstream must not read
as allowed traffic). ``check`` fails on an empty log, which is no evidence (deferred L14
row 6). The allow rule is held by a seeded sweep of request lines against an oracle
(pinned seeds and a fresh one, printed). No request leaves the machine: the upstream
connect is a stand-in that is refused.
"""
import contextlib
import io
import json
import random
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.test_models_catalog import HF_DELIVERY
from tests.test_run_scratch_roots import SEEDS, _fresh_seed
from tests.test_sat19_proxy import REPO, sat19_proxy

CATALOGUE = REPO / "core" / "escuchito_core" / "models" / "catalog.json"


class RulesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "proxy.jsonl"
        self.hosts = sorted(sat19_proxy.catalogue_hosts(CATALOGUE))
        self.looked_up = []

        def refused_upstream(address, *args, **kwargs):
            self.looked_up.append(address)
            raise ConnectionRefusedError(61, "Connection refused (a stand-in)")
        patch = mock.patch.object(sat19_proxy.socket, "create_connection", refused_upstream)
        patch.start()
        self.addCleanup(patch.stop)
        self.proxy = sat19_proxy.make_server(0, self.log, set(self.hosts))
        self.addCleanup(self.proxy.server_close)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.addCleanup(self.proxy.shutdown)

    def ask(self, line):
        with contextlib.closing(socket.socket()) as conn:
            conn.settimeout(5)
            conn.connect(self.proxy.server_address)
            conn.sendall(line.encode() + b"\r\n\r\n")
            return conn.recv(1024).split(b" ")[1].decode()

    def entries(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_a_catalogue_host_on_another_port_is_refused_without_a_lookup(self):
        self.assertEqual(self.ask(f"CONNECT {self.hosts[0]}:80 HTTP/1.1"), "403")
        self.assertEqual((self.looked_up, [e["outcome"] for e in self.entries()]), ([], ["refused"]))

    def test_a_failed_upstream_is_answered_502_and_logged_as_failed(self):
        self.assertEqual(self.ask(f"CONNECT {self.hosts[0]}:443 HTTP/1.1"), "502")
        (entry,) = self.entries()
        self.assertEqual((entry["allowed"], entry["outcome"].split(":")[0]), (True, "failed"))

    def test_a_generated_sweep_of_request_lines(self):
        """Oracle: tunnelled (here: looked up, then 502) only for CONNECT, a catalogue host
        in any case, and port 443; every other line is 403 with no lookup."""
        for seed in (*SEEDS, _fresh_seed()):
            rng = random.Random(seed)
            for _ in range(60):
                method = rng.choice(["CONNECT", "CONNECT", "GET", "POST", "connect"])
                host = rng.choice(self.hosts)
                host = rng.choice([host, host.upper(), "evil" + host, host + ".evil.example", "elsewhere.invalid"])
                port = rng.choice([443, 443, 80, 8443, 1, 65535])
                line = (f"{method} {host}:{port} HTTP/1.1" if method.upper() == "CONNECT"
                        else f"{method} http://{host}:{port}/x HTTP/1.1")
                allowed = method == "CONNECT" and host.lower() in self.hosts and port == 443
                self.looked_up.clear()
                with self.subTest(seed=seed, line=line):
                    self.assertEqual(self.ask(line), "502" if allowed else "403")
                    self.assertEqual(self.looked_up, [(host.lower(), 443)] if allowed else [])


class CatalogueHostsTest(unittest.TestCase):
    def test_the_allowed_hosts_are_exactly_the_catalogues(self):
        # Read from core/escuchito_core/models/catalog.json by hand: each entry's host and delivery hosts.
        self.assertEqual(sat19_proxy.catalogue_hosts(CATALOGUE),
                         {"huggingface.co", *HF_DELIVERY, "github.com", "release-assets.githubusercontent.com"})


class CheckTest(unittest.TestCase):
    def check(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "proxy.jsonl"
            log.write_text(text)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = sat19_proxy.main(["check", "--log", str(log), "--catalogue", str(CATALOGUE)])
        return code, json.loads(out.getvalue())

    def test_an_empty_log_fails(self):
        code, report = self.check("")
        self.assertEqual((code, report["requests"]), (1, 0))

    def test_a_log_of_catalogue_hosts_passes(self):
        host = sorted(sat19_proxy.catalogue_hosts(CATALOGUE))[0]
        code, _report = self.check(json.dumps({"host": host, "allowed": True, "outcome": "connected"}) + "\n")
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()

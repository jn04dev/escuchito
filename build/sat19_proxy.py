#!/usr/bin/env python3
"""A logging proxy on loopback for SAT-19's download step (plan T0-6). Standard library only.

``serve`` listens on 127.0.0.1 only and writes one JSON line per request: when, the
method, the host and port it names, whether it was let through and its outcome
(``refused``; ``connected``; or ``failed`` with the reason, answered 502). A CONNECT is
tunnelled only to a host the catalogue lists, an entry's host or one of its delivery
hosts, on port 443; any other host or port is refused before it is looked up, and so is
every plain-http request (the app downloads over https only). ``check`` reads a log back
and names each host outside the catalogue (exit 1), so the step's pass, "only the hosts
in the catalogue are contacted", is read from the log; an empty log is no evidence, and
fails too.

A client reaches it only if it uses the proxy (``HTTPS_PROXY=http://127.0.0.1:<port>``).
The core's model downloader uses no proxy by design (``models/downloader.py``); under
``build/sat19.sb`` a client that goes around the proxy is refused by the sandbox.

    python3 build/sat19_proxy.py serve --log <proxy.jsonl> [--port 0] [--catalogue <catalog.json>]
    python3 build/sat19_proxy.py check --log <proxy.jsonl> [--catalogue <catalog.json>]
"""
from __future__ import annotations

import argparse
import json
import select
import socket
import socketserver
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

CATALOGUE = Path(__file__).resolve().parents[1] / "core" / "escuchito_core" / "models" / "catalog.json"
HEAD_LIMIT = 65536
HTTPS_PORT = 443  # the app downloads over https only


def catalogue_hosts(path: Path = CATALOGUE) -> set[str]:
    models = json.loads(Path(path).read_text(encoding="utf-8"))["models"]
    return {h.lower() for m in models for h in (m["host"], *m["delivery_hosts"])}


def _target(method: str, target: str) -> tuple[str, int]:
    if method == "CONNECT":
        host, _, port = target.rpartition(":")
        return host.strip("[]").lower(), int(port)
    parts = urlsplit(target)
    return (parts.hostname or "").lower(), parts.port or 80


def _relay(a: socket.socket, b: socket.socket) -> None:
    pair = {a: b, b: a}
    while True:
        ready, _, _ = select.select(list(pair), [], [], 60)
        if not ready:
            return
        for sock in ready:
            data = sock.recv(65536)
            if not data:
                return
            pair[sock].sendall(data)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        head = b""
        while b"\r\n\r\n" not in head and len(head) < HEAD_LIMIT:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            head += chunk
        try:
            method, target, _version = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ", 2)
            host, port = _target(method, target)
        except ValueError:
            self.request.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            return
        allowed = method == "CONNECT" and host in self.server.allowed and port in self.server.ports
        entry = {"at": datetime.now(timezone.utc).isoformat(), "method": method, "host": host, "port": port,
                 "allowed": allowed}
        if not allowed:
            self.server.record({**entry, "outcome": "refused"})
            self.request.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        try:
            upstream = socket.create_connection((host, port), timeout=30)
        except OSError as exc:
            self.server.record({**entry, "outcome": f"failed: {exc}"})
            self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        self.server.record({**entry, "outcome": "connected"})
        with upstream:
            self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            _relay(self.request, upstream)


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port: int, log: Path, allowed: set[str], ports: frozenset[int]):
        super().__init__(("127.0.0.1", port), _Handler)
        self.allowed, self.ports, self.log, self.lock = allowed, ports, Path(log), threading.Lock()

    def record(self, entry: dict) -> None:
        with self.lock, self.log.open("a", encoding="utf-8") as out:
            out.write(json.dumps(entry) + "\n")


def make_server(port: int, log: Path, allowed: set[str], *, ports=(HTTPS_PORT,)) -> _Server:
    """The proxy on ``port`` (0: any free one). ``ports`` are the upstream ports it
    tunnels to: 443 only, unless a test names its own."""
    return _Server(port, log, {h.lower() for h in allowed}, frozenset(ports))


def outside(log: Path, allowed: set[str]) -> list[str]:
    """The hosts in the log that the catalogue does not list, each once, in order."""
    hosts = [json.loads(line)["host"] for line in Path(log).read_text(encoding="utf-8").splitlines() if line]
    return list(dict.fromkeys(h for h in hosts if h not in allowed))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=("serve", "check"))
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--catalogue", type=Path, default=CATALOGUE)
    args = parser.parse_args(argv)
    allowed = catalogue_hosts(args.catalogue)
    if args.action == "check":
        found = outside(args.log, allowed)
        lines = len([line for line in args.log.read_text(encoding="utf-8").splitlines() if line])
        print(json.dumps({"requests": lines, "hosts_outside_the_catalogue": found,
                          **({"error": "the log holds no request, so it is no evidence"} if not lines else {})}))
        return 1 if found or not lines else 0
    server = make_server(args.port, args.log, allowed)
    print(json.dumps({"listening": "%s:%d" % server.server_address, "allowed": sorted(allowed)}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

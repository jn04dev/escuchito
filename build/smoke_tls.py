#!/usr/bin/env python3
"""HTTPS from a frozen core on a Mac without the build Mac's package manager.

The frozen core bundles the build Mac's OpenSSL, whose default certificate paths
(``OPENSSLDIR``) sit under that package manager's prefix; build and test Macs have them, so a
plain run cannot show a Mac that does not. ``--hide-openssl-defaults`` runs the core under a
``sandbox-exec`` profile that refuses every read of ``OPENSSLDIR`` (read from the bundled
``libcrypto``) and of the files its certificate file and folder resolve to, as if they were
absent. ``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` are removed from the core's environment.

Through the core's own RPC, as the app makes them, it checks:

* an update check: the signed release manifest, from GitHub;
* a model download that GitHub redirects to its release-asset host (the 7 MB segmentation
  model, downloaded in full and checked against the catalogue's sha256);
* the start of a Hugging Face model download (2 MB, then cancelled).

All state is under a fresh temporary folder, never the real home. It needs the network.

    python3 build/smoke_tls.py --core <Escuchito.app>/Contents/Resources/core/escuchito-core \
        [--hide-openssl-defaults]

Prints one JSON line per check. Exit 0: every check passed; 1: a check failed; 2: it could
not run.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SEGMENTATION = "sherpa-onnx-pyannote-segmentation-3-0"
SPEECH = "parakeet-ultra-Q8_0"
SPEECH_BYTES = 2_000_000
PROFILE = """(version 1)
(allow default)
(deny file-read* (subpath (param "OPENSSLDIR")) (literal (param "CAFILE")) (subpath (param "CAPATH")))
"""


def openssl_dir(core: Path) -> str | None:
    """The ``OPENSSLDIR`` compiled into the core's bundled ``libcrypto``, or ``None``."""
    for lib in sorted((core.parent / "_internal").glob("libcrypto*.dylib")):
        found = re.search(rb'OPENSSLDIR: "([^"]+)"', lib.read_bytes())
        if found:
            return found.group(1).decode()
    return None


def sandbox(ssldir: str, folder: Path) -> list[str]:
    """``sandbox-exec`` with the profile; it matches canonical paths, so each is resolved."""
    ssldir = os.path.realpath(ssldir)
    profile = folder / "hide-openssl-defaults.sb"
    profile.write_text(PROFILE, encoding="ascii")
    return ["sandbox-exec", "-D", f"OPENSSLDIR={ssldir}",
            "-D", f"CAFILE={os.path.realpath(os.path.join(ssldir, 'cert.pem'))}",
            "-D", f"CAPATH={os.path.realpath(os.path.join(ssldir, 'certs'))}", "-f", str(profile)]


class Core:
    def __init__(self, argv: list[str], folder: Path) -> None:
        from escuchito_core.rpc import RpcClient

        env = {k: v for k, v in os.environ.items() if k not in ("SSL_CERT_FILE", "SSL_CERT_DIR")}
        env.update(ESCUCHITO_HOME=str(folder / "home"), ESCUCHITO_TRANSCRIPTS_DIR=str(folder / "out"),
                   HF_HUB_CACHE=str(folder / "hf"))
        self.log = open(folder / "core-stderr.log", "wb")
        self.proc = subprocess.Popen(argv + ["app"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.log, env=env)
        self.client = RpcClient.over_process(self.proc)

    def call(self, method: str, params: dict) -> dict:
        return self.client.call(method, params, timeout=60)

    def job(self, job_id, *, limit: float, until_bytes: int = 0) -> dict:
        """The job's last ``job_progress`` push: when it ends, or once ``until_bytes`` are in."""
        end, last = time.monotonic() + limit, {}
        while time.monotonic() < end:
            try:
                event = self.client.next_event(timeout=2)
            except queue.Empty:
                continue
            push = event.get("payload") or {}
            if event.get("event") != "job_progress" or push.get("job_id") != job_id:
                continue
            last = push
            if push.get("state") in ("done", "failed", "cancelled"):
                break
            if until_bytes and (push.get("progress") or {}).get("done", 0) >= until_bytes:
                break
        return last

    def close(self) -> None:
        self.client.close()
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()
        self.log.close()


def run(core: Core) -> list[dict]:
    results = []
    started = core.call("updater.check", {"user_initiated": True})
    if started.get("job_id"):
        core.job(started["job_id"], limit=60)
    status = core.call("updater.status", {})
    results.append({"check": "update check (github.com, signed manifest)",
                    "ok": status.get("state") in ("available", "up_to_date") and bool(status.get("last_checked_at")),
                    "state": status.get("state"), "error": status.get("error")})

    push = core.job(core.call("models.download", {"id": SEGMENTATION})["job_id"], limit=300)
    results.append({"check": f"download {SEGMENTATION} (github.com, redirected)",
                    "ok": push.get("state") == "done", "state": push.get("state"), "error": push.get("error")})

    push = core.job(core.call("models.download", {"id": SPEECH})["job_id"], limit=120, until_bytes=SPEECH_BYTES)
    core.call("models.cancel", {"id": SPEECH})
    got = (push.get("progress") or {}).get("done", 0)
    results.append({"check": f"download {SPEECH} (huggingface.co, first {SPEECH_BYTES} bytes, then cancelled)",
                    "ok": push.get("state") in ("running", "done") and got >= SPEECH_BYTES, "bytes": got,
                    "state": push.get("state"), "error": push.get("error")})
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--core", required=True, type=Path, help="the frozen escuchito-core executable")
    parser.add_argument("--hide-openssl-defaults", action="store_true",
                        help="refuse the bundled OpenSSL its default certificate paths")
    parser.add_argument("--keep", action="store_true", help="keep the temporary folder")
    ns = parser.parse_args()
    if not ns.core.is_file():
        print(f"smoke_tls: not a file: {ns.core}", file=sys.stderr)
        return 2
    ssldir = openssl_dir(ns.core) if ns.hide_openssl_defaults else None
    if ns.hide_openssl_defaults and not ssldir:
        print(f"smoke_tls: no bundled libcrypto with an OPENSSLDIR beside {ns.core}", file=sys.stderr)
        return 2
    sys.path.insert(0, str(REPO / "core"))
    folder = Path(tempfile.mkdtemp(prefix="escuchito-smoke-tls-"))
    argv = (sandbox(ssldir, folder) if ssldir else []) + [str(ns.core)]
    core = Core(argv, folder)
    try:
        results = run(core)
    finally:
        core.close()
    for result in results:
        print(json.dumps(result))
    passed = all(r["ok"] for r in results)
    print(json.dumps({"verdict": "PASS" if passed else "FAIL", "hidden_openssl_defaults": ns.hide_openssl_defaults,
                      "folder": str(folder) if ns.keep or not passed else None}))
    if ns.keep or not passed:
        return 0 if passed else 1
    shutil.rmtree(folder, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

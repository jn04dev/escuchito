"""A scratch world for the model tests: a home, an ``HF_HUB_CACHE``, a test catalogue of
small stand-in files put in place of the shipped one, a loopback server that serves them,
and a service context whose job pushes are recorded (lane L06; no real model, and no
network beyond loopback).
"""
import hashlib
import io
import json
import logging
import os
import shutil
import tarfile
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from escuchito_core import services
from escuchito_core.config import Paths
from escuchito_core.jobs import JobRunner
from escuchito_core.models import service, store

REAL_OBSOLETE = ["mlx-community/whisper-large-v3-turbo", "mlx-community/Qwen3-4B-Instruct-2507-4bit"]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stand_in(model_id, data, *, port=9, kind="speech", **fields):
    """A catalogue entry for the stand-in bytes ``data``, served from loopback at
    ``/files/<file>``; ``fields`` replace any default."""
    file = fields.pop("file", f"{model_id}.bin")
    entry = {"id": model_id, "kind": kind, "name": model_id, "host": "127.0.0.1",
             "delivery_hosts": ["localhost"], "repository": "test/stand-ins", "release": "r1",
             "file": file, "url": f"http://127.0.0.1:{port}/files/{file}", "size": len(data),
             "sha256": sha256(data), "licence": "MIT", "notice": f"{model_id} notice", "archive": False}
    entry.update(fields)
    return entry


def make_archive(members, links=()):
    """A ``.tar.bz2`` holding ``members`` (name to bytes) and ``links`` (name to target)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:bz2") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, target in dict(links).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
    return buffer.getvalue()


def extract_list(use, members):
    """The catalogue's ``extract`` for ``members`` (name to the bytes the list expects)."""
    return {"use": use, "files": [{"member": name, "size": len(data), "sha256": sha256(data)}
                                  for name, data in members.items()]}


class ModelWorld:
    """``with ModelWorld() as world``: ``world.paths`` (a scratch home), ``world.cache`` (the
    ``HF_HUB_CACHE`` folder) and ``world.catalogue_file`` (read in place of the shipped
    catalogue while the block runs)."""

    def __init__(self, *, obsolete=None, models=()):
        self.obsolete = list(REAL_OBSOLETE if obsolete is None else obsolete)
        self.models = list(models)

    def __enter__(self):
        self.server = LoopbackServer()
        self.port = self.server.port
        self.pushes = Pushes()
        self.root = Path(tempfile.mkdtemp(prefix="l06-models-"))
        self.paths = Paths(home=self.root / "home", transcripts_dir=self.root / "out")
        self.cache = self.root / "hf-cache"
        self.catalogue_file = self.root / "catalog.json"
        self.write_catalogue()
        self._patches = [mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(self.cache)}),
                         mock.patch.object(store, "CATALOGUE_FILE", self.catalogue_file)]
        for patch in self._patches:
            patch.start()
        self.ctx = services.ServiceContext(
            conn=lambda: None, paths=lambda: self.paths, settings=lambda: None,
            jobs=JobRunner(self.pushes), push=self.pushes, blocked_reason=lambda: None,
            stop=threading.Event())
        self.methods = service.handlers(self.ctx)
        # Failures the tests provoke are logged by the job runner and the model modules;
        # their records are kept here, out of the suite's output.
        self.logged = []
        self._capture = _Capture(self.logged)
        self._loggers = [(logging.getLogger(name), logging.getLogger(name).propagate)
                         for name in ("escuchito_core.jobs", "escuchito_core.models")]
        for logger, _propagate in self._loggers:
            logger.addHandler(self._capture)
            logger.propagate = False
        return self

    def __exit__(self, *exc):
        for logger, propagate in self._loggers:
            logger.removeHandler(self._capture)
            logger.propagate = propagate
        for patch in reversed(self._patches):
            patch.stop()
        self.server.close()
        shutil.rmtree(self.root, ignore_errors=True)
        return False

    def offer(self, model_id, data, **fields):
        """Add a stand-in entry served at ``/files/<file>`` from loopback, and rewrite the
        catalogue; returns the entry."""
        entry = stand_in(model_id, data, port=self.port, **fields)
        self.models.append(entry)
        self.server.files["/files/" + entry["file"]] = data
        self.write_catalogue()
        return entry

    def call(self, method, params=None):
        return self.methods[method](params)

    def download(self, model_id, timeout=20):
        """``models.download``, then the job's last push."""
        job_id = self.call("models.download", {"id": model_id})["job_id"]
        return self.pushes.final(job_id, timeout)

    def install(self, model_id, data, name=None):
        """Put ``data`` where a finished download of ``model_id`` lives:
        ``<home>/models/<id>/<file>`` (or ``name``, for an archive's extracted file)."""
        entry = next(e for e in self.models if e["id"] == model_id)
        path = self.paths.models_dir / model_id / (name or entry["file"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def put_in_cache(self, model_id, data, revision="0123abcd"):
        """Lay ``data`` out as the Hugging Face hub does: the file under
        ``blobs/<sha256>``, linked from ``snapshots/<revision>/<file>``. Returns the link."""
        entry = next(e for e in self.models if e["id"] == model_id)
        repo = self.cache / ("models--" + entry["repository"].replace("/", "--"))
        blob = repo / "blobs" / sha256(data)
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(data)
        link = repo / "snapshots" / revision / entry["file"]
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(Path("../..") / "blobs" / blob.name)
        return link

    def tree(self, folder):
        """Every entry under ``folder`` with its link target, bytes and mtime, to show
        that nothing was written there."""
        found = {}
        for path in sorted(Path(folder).rglob("*")):
            info = path.lstat()
            found[str(path)] = (os.readlink(path) if path.is_symlink() else
                                path.read_bytes() if path.is_file() else None, info.st_mtime_ns)
        return found

    def write_catalogue(self):
        self.catalogue_file.write_text(json.dumps({"version": 1, "models": self.models,
                                                   "obsolete": self.obsolete}), encoding="utf-8")


class Pushes:
    """The push function of a test context: records every ``job_progress`` push."""

    def __init__(self):
        self.seen = []
        self._changed = threading.Condition()

    def __call__(self, event, payload=None):
        with self._changed:
            self.seen.append((event, payload))
            self._changed.notify_all()

    def of(self, job_id):
        with self._changed:
            return [p for e, p in self.seen if e == "job_progress" and p["job_id"] == job_id]

    def final(self, job_id, timeout=20):
        """The job's terminal push (``done``, ``failed`` or ``cancelled``)."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                done = [p for e, p in self.seen if e == "job_progress" and p["job_id"] == job_id
                        and p["state"] != "running"]
                if done:
                    return done[-1]
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"job {job_id} did not finish in {timeout} s")
                self._changed.wait(left)


class LoopbackServer:
    """Serves ``files`` (path to bytes) on 127.0.0.1, with ``Range`` support. ``redirects``
    maps a path to the URL it answers 302 with; ``cut`` maps a path to a byte count after
    which the connection is closed (once per entry in the list); ``ignore_range`` holds paths
    answered whole whatever the request asks; ``pause`` is seconds between 4 KB writes.
    ``requests`` records ``(host header, path, range header)`` of each request."""

    def __init__(self):
        self.files, self.redirects, self.cut = {}, {}, {}
        self.ignore_range, self.pause, self.requests = set(), 0.0, []
        world = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                world.requests.append((self.headers.get("Host"), self.path, self.headers.get("Range")))
                if self.path in world.redirects:
                    self.send_response(302)
                    self.send_header("Location", world.redirects[self.path])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                data = world.files.get(self.path)
                if data is None:
                    self.send_error(404)
                    return
                start, wanted = 0, self.headers.get("Range")
                if wanted and self.path not in world.ignore_range:
                    start = int(wanted.split("=")[1].split("-")[0])
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                else:
                    self.send_response(200)
                self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
                body, cuts = data[start:], world.cut.get(self.path) or []
                limit = cuts.pop(0) - start if cuts else None
                for at in range(0, len(body), 4096):
                    piece = body[at:at + 4096]
                    if limit is not None and at + len(piece) > limit:
                        self.wfile.write(piece[:max(0, limit - at)])
                        self.wfile.flush()
                        self.close_connection = True
                        return
                    self.wfile.write(piece)
                    if world.pause:
                        self.wfile.flush()
                        time.sleep(world.pause)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


class _Capture(logging.Handler):
    def __init__(self, records):
        super().__init__()
        self.records = records

    def emit(self, record):
        self.records.append(record)

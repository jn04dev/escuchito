"""A store, a published file and ``export.write`` through the service list (lane L13).

Every recording here is synthetic: made-up words, speakers by number, people by role
(``Person A``). ``ExportCase`` publishes a recording with the frozen publisher, so the
file the export reads is the file the worker writes, and runs ``export.write`` through
``services.collect`` with a job runner that runs each job at once on the test's thread,
so a test reads the finished job's ``job_progress`` pushes.
"""
import threading
from pathlib import Path

from escuchito_core import services
from escuchito_core.db import open_db
from escuchito_core.jobs import JobRunner
from escuchito_core.pipeline.publish import publish_session
from escuchito_core.settings import Settings

from tests._library_store import StoreCase

STARTED = "2026-11-17T14:05:00-07:00"   # a Tuesday, the Mac's local time


class ExportCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.settings = Settings()
        self.pushes = []
        self.after_push = None   # a test's hook, called with each push's payload
        self.runner = JobRunner(self._pushed, start=lambda target, _name: target())
        self.ctx = services.ServiceContext(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                           settings=lambda: self.settings, jobs=self.runner,
                                           push=lambda *a: None, blocked_reason=lambda: None,
                                           stop=threading.Event())
        self.table = services.collect({}, self.ctx)

    def _pushed(self, name, payload):
        self.pushes.append((name, payload))
        if self.after_push is not None:
            self.after_push(payload)

    def recording(self, title="Weekly sync", **kwargs) -> int:
        """A published recording of one line, at ``STARTED``; ``kwargs`` go to ``session``."""
        ident = self.session(STARTED, title=title, **{"title_source": "user_start", **kwargs})
        self.segment(ident, [(0.0, 4.0, "alpha bravo")], duration_s=60.0)
        self.publish(ident)
        return ident

    def publish(self, session_id) -> Path:
        """Publish ``session_id`` into ``<home>/library`` as the worker does; the file's path."""
        result = publish_session(self.conn, session_id, self.paths.library_dir, self.paths.staging_dir,
                                 model="test-model")
        return result.path

    def write(self, params):
        """Call ``export.write``; the finished job's last push."""
        answer = self.table["export.write"](params)
        finals = [p for name, p in self.pushes if name == "job_progress" and p["job_id"] == answer["job_id"]
                  and p["state"] != "running"]
        self.assertEqual(len(finals), 1, self.pushes)
        return finals[0]

    def export(self, ids, **options):
        """Export ``ids`` and return the written files' paths, in the order asked."""
        done = self.write({"ids": list(ids), **options})
        self.assertEqual(done["state"], "done", done)
        self.assertEqual(done["result"]["failed"], [], done)
        return [Path(entry["path"]) for entry in done["result"]["files"]]

    def folder(self) -> list:
        """Every entry of the export folder, hidden ones included, by name."""
        out = self.paths.transcripts_dir
        return sorted(p.name for p in out.iterdir()) if out.exists() else []

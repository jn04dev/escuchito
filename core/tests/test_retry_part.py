"""``library.retry_part`` (ENG-7, spec appendix B): the front end's one way to retry a part.

It sets the part's crash count to 0 and then enqueues today's ``retry_segment`` worker
command unchanged. Driven here through the handler the service list collects, on a real
store, and through the app's registered table.
"""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import services
from escuchito_core.app_service import AppService
from escuchito_core.asr import retry_service
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.settings import Settings

NOW = "2026-11-20T12:00:00+00:00"


class RetryPartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = Paths(home=root / "home", transcripts_dir=root / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        ctx = services.ServiceContext(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                      settings=Settings, jobs=None, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=threading.Event())
        self.retry_part = retry_service.handlers(ctx)["library.retry_part"]

    def part(self, status, attempts_so_far):
        session = self.conn.execute(
            "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) "
            "VALUES (?,'live','ended',?,?,?)", (f"s-{status}", NOW, NOW, NOW)).lastrowid
        return self.conn.execute(
            "INSERT INTO segments(session_id,seq,source,status,started_at,start_reason,asr_attempts) "
            "VALUES (?,0,'mic',?,?,'user_start',?)", (session, status, NOW, attempts_so_far)).lastrowid

    def state(self, segment):
        count = self.conn.execute("SELECT asr_attempts FROM segments WHERE id=?", (segment,)).fetchone()[0]
        rows = self.conn.execute("SELECT kind, payload FROM commands ORDER BY id").fetchall()
        return count, [(kind, json.loads(payload)) for kind, payload in rows]

    def test_a_retry_sets_the_count_to_0_and_enqueues_today_s_retry_segment(self):
        segment = self.part("failed", 2)
        result = self.retry_part({"segment_id": segment})
        self.assertEqual(self.state(segment), (0, [("retry_segment", {"segment_id": segment})]))
        command = self.conn.execute("SELECT id FROM commands").fetchone()[0]
        self.assertEqual(result, {"command_id": command})

    def test_a_part_that_has_not_failed_is_refused_and_keeps_its_count(self):
        for status in ("captured", "transcribing", "transcribed"):
            with self.subTest(status=status):
                segment = self.part(status, 1)
                with self.assertRaisesRegex(ValueError, "failed"):
                    self.retry_part({"segment_id": segment})
                self.assertEqual(self.state(segment), (1, []))

    def test_an_unknown_part_and_bad_params_are_refused_with_nothing_enqueued(self):
        for params in ({"segment_id": 9999}, None, {}, {"segment_id": "1"}, {"segment_id": True},
                       {"segment_id": 0}, [1]):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.retry_part(params)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0], 0)


class ServedTests(unittest.TestCase):
    def test_the_app_serves_library_retry_part(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = AppService(home=Path(tmp.name) / "home", transcripts_dir=Path(tmp.name) / "out",
                         popen_factory=mock.Mock(), settings=Settings())
        server = mock.Mock()
        app._register(server)
        served = {call.args[0] for call in server.register.call_args_list}
        self.assertIn("library.retry_part", served)


if __name__ == "__main__":
    unittest.main()

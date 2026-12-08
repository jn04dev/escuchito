"""The new backend through the worker, the store and publish (ENG-2, ENG-8, OD-3), lane L05.

A recording made by the capture controller's fake microphone is transcribed by the
``transcribe_cpp`` backend over the stand-in engine, then published by the frozen
pipeline. The two readers of the language field read for the plan (``pipeline/
transcribe.py:403-429`` and ``pipeline/transcript_render.py:337``) accept none.
"""
import itertools
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.capture.controller import MicCaptureController
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.sessions import SessionEngine
from escuchito_core.settings import Settings
from escuchito_core.worker import WorkerCoordinator
from escuchito_core import asr
from escuchito_core.asr.backend import ASRBackend
from tests import _fake_transcribe_cpp as fake
from tests.test_capture_flow import FakeMicSource


class PublishedTranscriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = Paths(home=root / "home", transcripts_dir=root / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        self.model = root / "parakeet-ultra-Q8_0.gguf"
        self.model.write_bytes(b"")

    def record(self, seconds=5.0):
        controller = MicCaptureController(
            self.conn, self.paths, SessionEngine(self.conn),
            source_factory=lambda device, on_frames: FakeMicSource(device, on_frames, seconds=seconds))
        controller.start_capture(None)
        controller.stop_capture(None)
        controller.end_session(None)

    def test_the_published_header_reads_language_unknown_and_names_the_model_file(self):
        engine = fake.FakeEngine([fake.result(
            ("Hola mundo.", 500, 1500, [("Hola", 500, 900), ("mundo.", 1000, 1500)]), language="es")])
        fake.install(self, engine.module())
        self.record()
        with mock.patch("escuchito_core.models.store.resolve", return_value=self.model):
            backend = asr.worker_backend(Settings(), self.paths)
            result = WorkerCoordinator(self.conn, self.paths, backend).tick()
        self.assertEqual(len(result.published), 1)
        session = self.conn.execute("SELECT * FROM sessions WHERE id=?", (result.published[0],)).fetchone()
        segment = self.conn.execute("SELECT * FROM segments WHERE session_id=?", (session["id"],)).fetchone()
        self.assertEqual((session["model"], session["language"]), ("parakeet-ultra-Q8_0", None))
        self.assertIsNone(segment["asr_language"])
        self.assertEqual(json.loads(segment["asr_words"]), [[0.5, 0.9, "Hola"], [1.0, 1.5, "mundo."]])
        self.assertEqual(json.loads(segment["asr_segments"]), [[0.5, 1.5, "Hola mundo.", None]])
        body = Path(session["transcript_path"]).read_text(encoding="utf-8")
        self.assertIn("- Language (auto-detected): unknown", body)
        self.assertIn("- Transcribed with: parakeet-ultra-Q8_0", body)
        self.assertIn("Hola mundo.", body)
        self.assertEqual((len(engine.opened), engine.closed), (1, 1))  # ENG-6, after the batch

    def test_an_engine_stop_fails_the_segment_with_its_audio_kept_and_publishes_none_of_its_text(self):
        """ENG-7 as ruled (E2): the stop's partial text is not stored or published, and the
        segment's error names the piece and the stop."""
        stop = fake.OutputRepetition("repetition guard")
        stop.partial_result = fake.result(("Partial line.", 0, 900, [("Partial", 0, 400), ("line.", 450, 900)]))
        fake.install(self, fake.FakeEngine([stop]).module())
        self.record()
        with mock.patch("escuchito_core.models.store.resolve", return_value=self.model):
            WorkerCoordinator(self.conn, self.paths, asr.worker_backend(Settings(), self.paths)).tick()
        segment = self.conn.execute("SELECT * FROM segments").fetchone()
        self.assertEqual((segment["status"], segment["asr_segments"], segment["asr_words"]), ("failed", None, None))
        self.assertIn("piece 1", segment["error"])
        self.assertIn("OutputRepetition", segment["error"])
        self.assertTrue(Path(segment["media_path"]).exists())
        published = [p.read_text(encoding="utf-8") for p in self.paths.transcripts_dir.rglob("*") if p.is_file()]
        self.assertFalse([body for body in published if "Partial" in body])


    def test_a_model_that_fails_to_load_leaves_the_rest_of_the_queue_queued(self):
        """E5 (MOD-6): ``available()`` said yes, then the load raised (a Metal or file error).
        The drain stops there: the other recordings stay queued, and the backend reports
        itself unavailable for that file until the file changes, the retry time passes, or
        the worker restarts (``RETRY_LOAD_S``, ``test_asr_load_failed``). The claimed recording is
        the driver's (row 8): the tests below."""
        engine = fake.FakeEngine([fake.result()] * 3, load_error=fake.TranscribeError("metal: no device"))
        fake.install(self, engine.module())
        for _ in range(3):
            self.record()
        with mock.patch("escuchito_core.models.store.resolve", return_value=self.model):
            backend = asr.worker_backend(Settings(), self.paths)
            WorkerCoordinator(self.conn, self.paths, backend).tick()
            statuses = [r["status"] for r in self.conn.execute("SELECT status FROM segments ORDER BY id")]
            self.assertEqual(statuses[1:], ["captured", "captured"])
            self.assertFalse(backend.available())
            engine.load_error = None
            self.model.write_bytes(b"a new download")
            self.assertTrue(backend.available())
            WorkerCoordinator(self.conn, self.paths, backend).tick()
        statuses = [r["status"] for r in self.conn.execute("SELECT status FROM segments ORDER BY id")]
        self.assertEqual(statuses[1:], ["transcribed", "transcribed"])

    def fail_one_load(self, engine, recordings=3):
        """``recordings`` queued, then one worker tick whose model load raises (a Metal or
        file error after ``available()`` said yes). Returns the segment rows, oldest first."""
        engine.load_error = fake.TranscribeError("metal: no device")
        fake.install(self, engine.module())
        for _ in range(recordings):
            self.record()
        with mock.patch("escuchito_core.models.store.resolve", return_value=self.model):
            WorkerCoordinator(self.conn, self.paths, asr.worker_backend(Settings(), self.paths)).tick()
        return self.conn.execute("SELECT * FROM segments ORDER BY id").fetchall()

    def test_a_model_that_fails_to_load_keeps_the_claimed_recording_queued_with_its_audio(self):
        """E5's driver half (row 8, MOD-6): the recording the drain had claimed goes back to
        ``captured``, not ``failed``, with no error and its audio in place; the rest stay
        queued; and the drain stops after that one load."""
        engine = fake.FakeEngine()
        rows = self.fail_one_load(engine)
        self.assertEqual([r["status"] for r in rows], ["captured"] * 3)
        self.assertIsNone(rows[0]["error"])
        self.assertTrue(all(Path(r["media_path"]).is_file() for r in rows))
        self.assertEqual(engine.loads, 1)

    def test_a_later_successful_load_transcribes_every_queued_recording(self):
        """After the failed load, the worker restarts (a new backend) and the error has
        passed: the next tick transcribes all three, the one claimed before included."""
        engine = fake.FakeEngine([fake.result(("Hola.", 0, 500, [("Hola.", 0, 500)]))] * 3)
        self.fail_one_load(engine)
        engine.load_error = None
        with mock.patch("escuchito_core.models.store.resolve", return_value=self.model):
            WorkerCoordinator(self.conn, self.paths, asr.worker_backend(Settings(), self.paths)).tick()
        rows = self.conn.execute("SELECT status, asr_words FROM segments ORDER BY id").fetchall()
        self.assertEqual([r["status"] for r in rows], ["transcribed"] * 3)
        self.assertEqual([json.loads(r["asr_words"]) for r in rows], [[[0.0, 0.5, "Hola."]]] * 3)

    def test_an_ordinary_transcription_error_still_fails_its_recording_and_the_drain_goes_on(self):
        """The model loaded; the engine then raised on the second recording. That one is
        ``failed`` with the error, as before row 8; the first and third are transcribed."""
        engine = fake.FakeEngine([fake.result(), fake.TranscribeError("decoder: bad input"), fake.result()])
        fake.install(self, engine.module())
        for _ in range(3):
            self.record()
        asks = itertools.count()

        def resolve(*args):  # after 20 asks, none: a driver that loops fails here, not hangs
            return self.model if next(asks) < 20 else None

        with mock.patch("escuchito_core.models.store.resolve", side_effect=resolve):
            WorkerCoordinator(self.conn, self.paths, asr.worker_backend(Settings(), self.paths)).tick()
        rows = self.conn.execute("SELECT status, error FROM segments ORDER BY id").fetchall()
        self.assertEqual([r["status"] for r in rows], ["transcribed", "failed", "transcribed"])
        self.assertIn("decoder: bad input", rows[1]["error"])
        self.assertEqual(engine.loads, 1)

    def test_a_load_error_the_backend_does_not_report_still_fails_and_cannot_loop(self):
        """A backend still ``available()`` after its load raised keeps today's path: each
        recording ``failed``, and the drain moves on instead of claiming one forever."""

        class Unreported(ASRBackend):
            name, asked, loads = "unreported", 0, 0

            def available(self):
                self.asked += 1
                return self.asked <= 10  # a looping driver stops here rather than hang

            def load(self):
                self.loads += 1
                raise RuntimeError("load failed")

            def transcribe(self, wav_path):
                raise AssertionError("not reached: the load raised")

        for _ in range(2):
            self.record()
        backend = Unreported()
        WorkerCoordinator(self.conn, self.paths, backend).tick()
        rows = self.conn.execute("SELECT status, error FROM segments ORDER BY id").fetchall()
        self.assertEqual([r["status"] for r in rows], ["failed", "failed"])
        self.assertIn("load failed", rows[0]["error"])
        self.assertEqual(backend.loads, 2)

    def test_a_transcription_error_still_fails_even_when_the_model_is_gone_by_then(self):
        """Only a failed load puts a recording back: one whose transcription raised is
        ``failed`` even if the backend reports no usable model afterwards (the drain stops)."""

        class GoneMidway(ASRBackend):
            name, gone = "gone", False

            def available(self):
                return not self.gone

            def load(self):
                pass

            def transcribe(self, wav_path):
                self.gone = True
                raise RuntimeError("decoder: the model file went away")

        for _ in range(2):
            self.record()
        WorkerCoordinator(self.conn, self.paths, GoneMidway()).tick()
        rows = self.conn.execute("SELECT status, error FROM segments ORDER BY id").fetchall()
        self.assertEqual([r["status"] for r in rows], ["failed", "captured"])
        self.assertIn("went away", rows[0]["error"])

if __name__ == "__main__":
    unittest.main()

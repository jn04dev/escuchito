"""The transcription driver and worker after lane L03: AUD-1, ENG-2, MOD-6 and the wiring."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import asr, config, reconciler
from escuchito_core.asr import attempts
from escuchito_core.asr.backend import ASRBackend, Segment, TranscriptionResult, Word
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.transcribe import TranscriptionDriver
from escuchito_core.settings import Settings
from escuchito_core.worker import WorkerCoordinator, run_loop
from tests._realstore import BASE, RealStoreTestCase

CORE = Path(__file__).resolve().parents[1]
CHILD = "import sys; from tests.test_transcribe_v1 import crash_in_first_drain; crash_in_first_drain(sys.argv[1])"


class Backend(ASRBackend):
    name = "fake"

    def __init__(self, results=(), available=True):
        self.results, self.is_available = list(results), available
        self.loaded = 0

    def available(self):
        return self.is_available

    def load(self):
        self.loaded += 1

    def transcribe(self, wav_path):
        return self.results.pop(0)


def words_result():
    return TranscriptionResult(text="hola mundo", language="es",
                               segments=[Segment(0.0, 1.0, "hola mundo")],
                               words=[Word(0.0, 0.4, "hola"), Word(0.5, 1.0, "mundo")])


def crash_in_first_drain(events):
    """The child of ``FirstPassTests``: the ``worker`` role, with PD-4's real marker, the
    start-up reclaim's own count noted, and a backend whose first transcription kills the
    process (a native crash: no ``finally`` runs). Each event is one line of ``events``."""
    from escuchito_core import worker
    paths = config.load()
    marker = paths.locks_dir / attempts.STOP_MARKER

    def note(event):
        with open(events, "a", encoding="utf-8") as out:
            out.write(f"{event} marker={marker.exists()}\n")

    count, tick = attempts.count_reclaim, reconciler.Reconciler.tick

    def noted_count(conn, kind, row_id, paths):
        verdict = count(conn, kind, row_id, paths)
        note("reclaim " + verdict)
        return verdict

    def noted_tick(self):
        done = tick(self)
        note("pass")
        return done

    class Crashing(Backend):
        def available(self):   # asked before each claim
            note("claim")
            return True

        def transcribe(self, wav_path):
            os.kill(os.getpid(), signal.SIGKILL)

    attempts.count_reclaim = noted_count
    reconciler.Reconciler.tick = noted_tick
    asr.worker_backend = lambda settings, paths: Crashing()
    worker.run_worker([])


class DriverTests(RealStoreTestCase):
    def queued(self, n=1, source="mic", kind="live"):
        session = self.insert_session(n=n, kind=kind)
        media = self.root / f"audio-{n}.wav"
        media.write_bytes(b"synthetic audio")
        reason = {"mic": "user_start", "omi_offline": "offline_drain", "file": "ingest"}[source]
        seg = self.insert_segment(session, seq=0, source=source, media_path=str(media),
                                  ended_at=BASE.isoformat(), start_reason=reason)
        return seg, media

    def test_the_source_stays_after_a_successful_transcription_for_every_source(self):
        for n, (source, kind) in enumerate((("mic", "live"), ("omi_offline", "offline"),
                                            ("file", "ingest")), 1):
            with self.subTest(source=source):
                seg, media = self.queued(n, source, kind)
                driver = TranscriptionDriver(self.conn, Backend([words_result()]))
                self.assertEqual(driver.run_once(), seg)
                self.assertEqual(self.segment_row(seg)["status"], "transcribed")
                self.assertTrue(media.is_file())

    def test_word_timings_are_written_to_asr_words_and_segments_are_unchanged(self):
        seg, _ = self.queued()
        TranscriptionDriver(self.conn, Backend([words_result()])).run_once()
        row = self.segment_row(seg)
        self.assertEqual(json.loads(row["asr_words"]), [[0.0, 0.4, "hola"], [0.5, 1.0, "mundo"]])
        self.assertEqual(json.loads(row["asr_segments"]), [[0.0, 1.0, "hola mundo", "es"]])

    def test_a_backend_without_word_timings_leaves_asr_words_null(self):
        seg, _ = self.queued()
        plain = TranscriptionResult(text="x", language=None, segments=[Segment(0.0, 1.0, "x")])
        self.assertIsNone(plain.words)
        TranscriptionDriver(self.conn, Backend([plain])).run_once()
        self.assertIsNone(self.segment_row(seg)["asr_words"])

    def test_nothing_is_claimed_while_no_model_is_available(self):
        seg, media = self.queued()
        prepare = mock.Mock(return_value=None)
        backend = Backend([words_result()], available=False)
        driver = TranscriptionDriver(self.conn, backend, prepare=prepare)
        self.assertEqual(driver.drain(), [])
        self.assertEqual(self.segment_row(seg)["status"], "captured")
        prepare.assert_not_called()
        self.assertEqual(backend.loaded, 0)
        backend.is_available = True
        self.assertEqual(driver.drain(), [seg])
        self.assertTrue(media.is_file())

    def test_a_model_that_disappears_mid_batch_leaves_the_rest_queued(self):
        first, _ = self.queued(1)
        second, _ = self.queued(2)
        backend = Backend([words_result(), words_result()])
        original = backend.transcribe

        def transcribe_then_vanish(path):
            backend.is_available = False
            return original(path)
        backend.transcribe = transcribe_then_vanish
        self.assertEqual(TranscriptionDriver(self.conn, backend).drain(), [first])
        self.assertEqual(self.segment_row(second)["status"], "captured")

    def test_available_is_true_by_default(self):
        class Plain(ASRBackend):
            name = "plain"
            def load(self): pass
            def transcribe(self, wav_path): pass
        self.assertTrue(Plain().available())


class WorkerWiringTests(RealStoreTestCase):
    def paths(self):
        paths = Paths(home=self.root / "home", transcripts_dir=self.root / "out")
        paths.ensure_dirs()
        return paths

    def test_every_tick_ends_with_one_reconciler_pass_after_publish(self):
        order = []
        worker = WorkerCoordinator(self.conn, self.paths(), Backend(), settings=Settings())
        with mock.patch.object(worker, "_publish_ready", side_effect=lambda: order.append("publish") or []), \
                mock.patch.object(worker.reconciler, "tick", side_effect=lambda: order.append("reconcile") or {}):
            worker.tick()
            worker.tick()
        self.assertEqual(order, ["publish", "reconcile", "publish", "reconcile"])

    def test_a_raising_drain_still_runs_one_reconciler_pass_and_reaches_run_loop(self):
        # C7: an earlier part of the tick that raises skips no reconciler pass; the error
        # still ends run_loop, as before, for the supervisor to restart the worker.
        worker = WorkerCoordinator(self.conn, self.paths(), Backend(), settings=Settings())
        with mock.patch.object(worker, "_drain_transcription_pipeline", side_effect=RuntimeError("synthetic")), \
                mock.patch.object(worker, "_publish_ready", return_value=[]) as publish, \
                mock.patch.object(worker.reconciler, "tick", return_value={}) as reconcile, \
                self.assertRaisesRegex(RuntimeError, "synthetic"):
            run_loop(None, worker, stop=threading.Event())
        reconcile.assert_called_once_with()
        publish.assert_not_called()

    def test_the_reconciler_gets_the_worker_stop_and_answers_commands_between_units(self):
        stop = threading.Event()
        worker = WorkerCoordinator(self.conn, self.paths(), Backend(), settings=Settings(), stop=stop)
        self.assertIs(worker.reconciler.stop, stop)
        seen = []
        with mock.patch.object(reconciler, "STEPS", (("probe", lambda ctx: seen.append(ctx) or 0),)), \
                mock.patch.object(worker, "dispatch_commands", return_value=0) as dispatch:
            worker.tick()
            seen[0].between_units()
        dispatch.assert_called_once_with()
        self.assertEqual(seen[0].settings, Settings())
        worker._shutdown_requested = True   # a shutdown_for_update answered between units
        with mock.patch.object(worker, "dispatch_commands", return_value=1):
            seen[0].between_units()
        self.assertTrue(stop.is_set())


class FirstPassTests(unittest.TestCase):
    """C9 (ENG-7, PD-4, plan 6.2): the worker runs its reconciler's first pass, which clears
    the stop marker, after the start-up reclaims and before its first claim."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = Paths(home=root / "home", transcripts_dir=root / "out")
        self.paths.ensure_dirs()
        self.events = root / "events.txt"
        (root / "audio.wav").write_bytes(b"synthetic audio")
        now = BASE.isoformat()
        conn = open_db(self.paths.store)
        try:   # a segment the app's deliberate stop left mid-transcription, and the marker
            sid = conn.execute(
                "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) "
                "VALUES ('s-1','live','ended',?,?,?)", (now, now, now)).lastrowid
            conn.execute(
                "INSERT INTO segments(session_id,seq,source,status,started_at,ended_at,start_reason,"
                "media_path) VALUES (?,0,'mic','transcribing',?,?,'user_start',?)",
                (sid, now, now, str(root / "audio.wav")))
        finally:
            conn.close()
        attempts.mark_deliberate_stop(self.paths)

    def start(self):
        """One worker start in a child process, killed in its first drain; the events so far."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("ESCUCHITO_")}
        env.update(ESCUCHITO_HOME=str(self.paths.home),
                   ESCUCHITO_TRANSCRIPTS_DIR=str(self.paths.transcripts_dir))
        done = subprocess.run([sys.executable, "-c", CHILD, str(self.events)], cwd=CORE, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, -signal.SIGKILL, done.stderr)
        return self.events.read_text(encoding="utf-8").splitlines()

    def test_a_native_crash_in_the_first_drain_leaves_no_marker_and_the_next_start_counts(self):
        # F1: a marker that outlived the crash left every later reclaim uncounted (FAIL_AT never trips).
        self.start()
        marker_left = (self.paths.locks_dir / attempts.STOP_MARKER).exists()
        reclaims = [event.split()[1] for event in self.start() if event.startswith("reclaim ")]
        conn = open_db(self.paths.store)
        self.addCleanup(conn.close)
        row = conn.execute("SELECT status, asr_attempts FROM segments").fetchone()
        self.assertEqual((marker_left, reclaims, row["asr_attempts"]),
                         (False, ["not_counted", "requeued"], 1))
        self.assertEqual(row["status"], "transcribing")   # the second start's claim, cut short

    def test_the_first_pass_runs_after_the_start_up_reclaim_and_before_the_first_claim(self):
        self.assertEqual(self.start(), ["reclaim not_counted marker=True", "pass marker=False",
                                        "claim marker=False"])

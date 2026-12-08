"""Slice A unit 4: mic capture controller + worker coordinator, end to end.

Exercises the whole headless path a live ``record --mic`` drives, with a FAKE mic
source (writes a real 16 kHz mono PCM16 WAV, no device) and a FAKE ASR backend (no
mlx): start_capture -> stop_capture -> end_session on the controller, then a worker
tick that transcribes the captured segment and publishes the ended session to a
transcript file via atomic move. The only thing this cannot cover is the live audio
device itself (the live 2-min hardware test, which requires an operator at the machine).
"""
import json
import signal
import tempfile
import threading
import unittest
import unittest.mock
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from escuchito_core import cli
from escuchito_core.asr.backend import ASRBackend, Segment, TranscriptionResult
from escuchito_core.capture import heartbeat as _heartbeat
from escuchito_core.capture.controller import MicCaptureController
from escuchito_core.config import STORE_FILENAME, Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.sessions import SessionEngine, Thresholds
from escuchito_core.worker import PUBLISH_RETRY_BASE_S, WorkerCoordinator

ROTATION_BASE = datetime(2026, 7, 23, 9, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    """A hand-advanced timezone-aware clock so rotation boundaries are exact and
    deterministic (no wall-clock sleeps)."""

    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t = self.t + timedelta(seconds=seconds)
        return self


def _write_wav(path: Path, seconds: float, rate: int = 16000) -> int:
    """Write ``seconds`` of 16 kHz mono PCM16 silence; return the frame count."""
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * frames)
    return frames


class FakeMicSource:
    """Stand-in for MicCaptureSource: writes a real WAV, no device. Matches the
    interface the controller uses (start/stop, .writer.frames_written,
    .overflow_events)."""

    def __init__(self, device, on_frames, *, seconds=5.0, overflow=0, on_thread=False,
                 raise_on_start=False, raise_on_stop=False):
        self.device = device
        self._on_frames = on_frames
        self._seconds = seconds
        self.overflow_events = overflow
        self._on_thread = on_thread
        self._raise_on_start = raise_on_start
        self._raise_on_stop = raise_on_stop
        self.writer = None

    def start(self, wav_path):
        if self._raise_on_start:
            raise RuntimeError("fake device-open failure")
        frames = _write_wav(Path(wav_path), self._seconds)
        self.writer = SimpleNamespace(
            frames_written=frames, overflow_events=self.overflow_events
        )
        if self._on_frames is None:
            return
        if self._on_thread:
            # Fire the frame callback from a WORKER thread, as PortAudio does, so a
            # test exercises the controller's on_frames off the main thread.
            t = threading.Thread(target=self._on_frames, args=(frames,))
            t.start()
            t.join()
        else:
            self._on_frames(frames)

    def stop(self):
        if self._raise_on_stop:
            raise RuntimeError("fake stream-stop failure")
        return None  # the WAV was written and closed in start(); nothing to flush


class FakeBackend(ASRBackend):
    name = "fake"

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.load_calls = 0

    def load(self):
        self.load_calls += 1

    def transcribe(self, wav_path):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _result(language, spans):
    return TranscriptionResult(
        text=" ".join(s.text for s in spans), language=language, segments=list(spans)
    )


class CaptureFlowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = Paths(
            home=self.root / "home", transcripts_dir=self.root / "transcripts"
        )
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _controller(self, seconds=5.0, overflow=0):
        sessions = SessionEngine(self.conn)
        factory = lambda device, on_frames: FakeMicSource(  # noqa: E731
            device, on_frames, seconds=seconds, overflow=overflow
        )
        return MicCaptureController(
            self.conn, self.paths, sessions, source_factory=factory
        )

    # -- the acceptance path ---------------------------------------------------

    def test_record_to_published_transcript(self):
        controller = self._controller(seconds=5.0)
        controller.start_capture({"device": None})

        rec = self.conn.execute(
            "SELECT * FROM segments WHERE status='recording'"
        ).fetchone()
        self.assertIsNotNone(rec)
        self.assertEqual(rec["source"], "mic")
        self.assertTrue(Path(rec["media_path"]).is_file())  # WAV is being written
        segment_id = int(rec["id"])
        session_id = int(rec["session_id"])

        controller.stop_capture(None)
        seg = self.conn.execute(
            "SELECT * FROM segments WHERE id=?", (segment_id,)
        ).fetchone()
        self.assertEqual(seg["status"], "captured")
        self.assertAlmostEqual(seg["duration_s"], 5.0, places=3)  # authoritative length
        self.assertEqual(seg["frame_count"], 5 * 16000)

        controller.end_session(None)
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM sessions WHERE id=?", (session_id,)
            ).fetchone()["status"],
            "ended",
        )

        backend = FakeBackend([_result("es", [Segment(0.0, 1.0, "hola mundo")])])
        coordinator = WorkerCoordinator(self.conn, self.paths, backend)
        result = coordinator.tick()

        self.assertEqual(result.transcribed, [segment_id])
        self.assertEqual(result.published, [session_id])

        srow = self.conn.execute(
            "SELECT status, transcript_path FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertEqual(srow["status"], "published")
        transcript = Path(srow["transcript_path"])
        self.assertTrue(transcript.is_file())
        # Completed transcripts stay in the local review library until explicit export.
        self.assertTrue(
            str(transcript.resolve()).startswith(str(self.paths.library_dir.resolve()))
        )
        body = transcript.read_text()
        self.assertIn("hola mundo", body)
        # session ASR metadata rolled up (not 'unknown') and rendered in the header
        self.assertIn("Language (auto-detected): es", body)
        self.assertIn("Transcribed with: fake", body)
        # AUD-2: the reconciler kept the audio as <id>.m4a
        self.assertTrue((self.paths.kept_dir / f"{segment_id}.m4a").is_file())

    def test_second_tick_does_not_republish(self):
        controller = self._controller(seconds=5.0)
        controller.start_capture(None)
        controller.stop_capture(None)
        controller.end_session(None)
        coordinator = WorkerCoordinator(
            self.conn, self.paths, FakeBackend([_result("en", [Segment(0.0, 1.0, "hi")])])
        )
        first = coordinator.tick()
        self.assertEqual(len(first.published), 1)
        second = coordinator.tick()
        self.assertEqual(second.published, [])
        self.assertEqual(second.transcribed, [])

    def test_ended_session_not_published_until_segment_transcribed(self):
        # An ended session whose segment is still 'captured' must NOT publish; it
        # becomes publishable only after the driver transcribes it (same tick).
        controller = self._controller(seconds=5.0)
        controller.start_capture(None)
        controller.stop_capture(None)
        controller.end_session(None)
        session_id = self.conn.execute(
            "SELECT id FROM sessions WHERE status='ended'"
        ).fetchone()["id"]

        # A backend that never returns (empty outcomes) would raise; instead assert the
        # publish gate directly by checking the coordinator's ready-query excludes it
        # while a captured segment remains.
        coordinator = WorkerCoordinator(
            self.conn, self.paths, FakeBackend([])
        )
        ready = coordinator._publish_ready()  # nothing transcribed yet
        self.assertEqual(ready, [])
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM sessions WHERE id=?", (session_id,)
            ).fetchone()["status"],
            "ended",
        )

    def test_start_capture_is_idempotent_and_stop_without_capture_is_noop(self):
        controller = self._controller(seconds=5.0)
        controller.start_capture(None)
        recs = self.conn.execute(
            "SELECT COUNT(*) AS n FROM segments WHERE status='recording'"
        ).fetchone()["n"]
        self.assertEqual(recs, 1)
        controller.start_capture(None)  # second start is a no-op
        recs2 = self.conn.execute(
            "SELECT COUNT(*) AS n FROM segments WHERE status='recording'"
        ).fetchone()["n"]
        self.assertEqual(recs2, 1)
        # a fresh controller with no in-flight capture: stop_capture is a clean no-op
        fresh = self._controller()
        fresh.stop_capture(None)  # must not raise

    def test_overflow_marks_segment_error(self):
        controller = self._controller(seconds=5.0, overflow=2)
        controller.start_capture(None)
        seg_id = self.conn.execute(
            "SELECT id FROM segments WHERE status='recording'"
        ).fetchone()["id"]
        controller.stop_capture(None)
        seg = self.conn.execute(
            "SELECT status, error FROM segments WHERE id=?", (seg_id,)
        ).fetchone()
        self.assertEqual(seg["status"], "captured")
        self.assertIn("input_overflow", seg["error"])

    def test_heartbeat_written_by_pump_not_the_audio_callback(self):
        # on_frames must only record the frame count; the heartbeat DB write happens
        # in pump_heartbeat on the main thread. Revert on_frames to call beat() and
        # this fails: a heartbeat would exist before pump ever runs.
        controller = self._controller(seconds=5.0)
        controller.start_capture(None)
        seg_id = self.conn.execute(
            "SELECT id FROM segments WHERE status='recording'"
        ).fetchone()["id"]
        self.assertIsNone(_heartbeat.read(self.conn))  # nothing stamped by the callback
        controller.pump_heartbeat()
        payload = _heartbeat.read(self.conn)
        self.assertIsNotNone(payload)
        self.assertEqual(int(payload["segment_id"]), seg_id)
        self.assertIsNotNone(_heartbeat.last_frame_at(self.conn, seg_id))
        # No new frames -> a second pump does not error and does not lose the record.
        controller.pump_heartbeat()
        self.assertEqual(int(_heartbeat.read(self.conn)["segment_id"]), seg_id)

    def test_on_frames_off_the_main_thread_is_db_safe(self):
        # Regression for the bug where the heartbeat wrote from PortAudio's callback
        # thread against the supervisor's main-thread connection, raising a swallowed
        # sqlite3.ProgrammingError so nothing ever persisted. on_frames now does no DB
        # I/O, so firing it off the main thread is safe and the main-thread pump still
        # persists the heartbeat.
        sessions = SessionEngine(self.conn)
        factory = lambda device, on_frames: FakeMicSource(  # noqa: E731
            device, on_frames, seconds=5.0, on_thread=True
        )
        controller = MicCaptureController(
            self.conn, self.paths, sessions, source_factory=factory
        )
        controller.start_capture(None)  # on_frames runs on a worker thread; must not raise
        seg_id = self.conn.execute(
            "SELECT id FROM segments WHERE status='recording'"
        ).fetchone()["id"]
        controller.pump_heartbeat()
        payload = _heartbeat.read(self.conn)
        self.assertIsNotNone(payload)
        self.assertEqual(int(payload["segment_id"]), seg_id)

    def test_publish_gate_excludes_recording_and_transcribing(self):
        # The publish gate must hold back an ended session whose segment is 'recording'
        # or 'transcribing', not just 'captured'. Revert worker._NONTERMINAL to only
        # ('captured',) and _publish_ready tries to publish these, and publish_session
        # raises on the unfinished segment.
        from datetime import datetime, timezone

        iso = datetime(2026, 7, 23, tzinfo=timezone.utc).isoformat()
        for status in ("recording", "transcribing"):
            cur = self.conn.execute(
                "INSERT INTO sessions (uuid, kind, status, started_at, created_at, "
                "updated_at) VALUES (?,?,?,?,?,?)",
                (f"sess-{status}", "live", "ended", iso, iso, iso),
            )
            self.conn.execute(
                "INSERT INTO segments (session_id, seq, source, status, started_at, "
                "start_reason) VALUES (?,?,?,?,?,?)",
                (int(cur.lastrowid), 0, "mic", status, iso, "user_start"),
            )
        coordinator = WorkerCoordinator(self.conn, self.paths, FakeBackend([]))
        self.assertEqual(coordinator._publish_ready(), [])

    def test_start_capture_device_failure_leaves_no_session_or_segment(self):
        # Source is started BEFORE any DB state, so a device-open failure must leave no
        # session and no 'recording' segment (which would hold the one_recording slot
        # and brick future capture). Revert to opening the session first and this fails.
        sessions = SessionEngine(self.conn)
        factory = lambda device, on_frames: FakeMicSource(  # noqa: E731
            device, on_frames, raise_on_start=True
        )
        controller = MicCaptureController(
            self.conn, self.paths, sessions, source_factory=factory
        )
        with self.assertRaises(RuntimeError):
            controller.start_capture(None)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"], 0
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM segments").fetchone()["n"], 0
        )
        # the one_recording slot is free, so a good start afterwards still works
        good = MicCaptureController(
            self.conn, self.paths, sessions,
            source_factory=lambda d, o: FakeMicSource(d, o, seconds=5.0),
        )
        good.start_capture(None)
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT id FROM segments WHERE status='recording'"
            ).fetchone()
        )

    def test_stop_capture_failure_retains_handle_and_leaves_segment_recording(self):
        # stop() runs before controller state is cleared, so a stop failure keeps the
        # handle (retryable) and does NOT finalize the segment. Revert to clearing state
        # before stop() and _source is None here -> the handle is lost.
        sessions = SessionEngine(self.conn)
        factory = lambda device, on_frames: FakeMicSource(  # noqa: E731
            device, on_frames, seconds=5.0, raise_on_stop=True
        )
        controller = MicCaptureController(
            self.conn, self.paths, sessions, source_factory=factory
        )
        controller.start_capture(None)
        seg_id = self.conn.execute(
            "SELECT id FROM segments WHERE status='recording'"
        ).fetchone()["id"]
        with self.assertRaises(RuntimeError):
            controller.stop_capture(None)
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM segments WHERE id=?", (seg_id,)
            ).fetchone()["status"],
            "recording",
        )
        self.assertIsNotNone(controller._source)  # handle retained for a retry

    def test_publish_disabled_gates_publishing_but_not_transcription(self):
        # When startup publish-intent recovery failed, publish_enabled is False: the
        # worker still transcribes but does not publish (never republishes a crash
        # orphan under a new name). Revert the _publish_ready guard and it publishes.
        controller = self._controller(seconds=5.0)
        controller.start_capture(None)
        controller.stop_capture(None)
        controller.end_session(None)
        seg_id = self.conn.execute(
            "SELECT id FROM segments WHERE status='captured'"
        ).fetchone()["id"]
        session_id = self.conn.execute(
            "SELECT id FROM sessions WHERE status='ended'"
        ).fetchone()["id"]
        coordinator = WorkerCoordinator(
            self.conn, self.paths,
            FakeBackend([_result("en", [Segment(0.0, 1.0, "hi")])]),
            publish_enabled=False,
        )
        # Hold the startup-disabled gate closed for this assertion: the in-run recovery
        # retry would otherwise re-enable publishing (an empty staging reconciles
        # cleanly). That self-heal path is covered by PublishRecoveryRetryTests; here we
        # isolate the gate itself by keeping the reconcile failing.
        with unittest.mock.patch(
            "escuchito_core.worker.reconcile_publish_intents",
            side_effect=OSError("recovery still failing"),
        ):
            result = coordinator.tick()
        self.assertEqual(result.transcribed, [seg_id])  # transcription still runs
        self.assertEqual(result.published, [])          # publishing gated off
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM sessions WHERE id=?", (session_id,)
            ).fetchone()["status"],
            "ended",
        )
        # enabling publish then publishes the already-transcribed session
        coordinator.publish_enabled = True
        self.assertEqual(coordinator.tick().published, [session_id])


class RecordCommandTests(unittest.TestCase):
    def test_record_enqueues_start_stop_end(self):
        import os

        from escuchito_core import logsetup

        # cli.main installs log handlers, one of them a FileHandler under ESCUCHITO_HOME.
        # Without this the handler outlives the TemporaryDirectory below, holding an fd on
        # an unlinked file and swallowing every later test's log records into it.
        self.addCleanup(logsetup.uninstall)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home = root / "home"
        old_int = signal.getsignal(signal.SIGINT)
        old_term = signal.getsignal(signal.SIGTERM)
        old_env = {
            k: os.environ.get(k)
            for k in ("ESCUCHITO_HOME", "ESCUCHITO_TRANSCRIPTS_DIR")
        }
        os.environ["ESCUCHITO_HOME"] = str(home)
        os.environ["ESCUCHITO_TRANSCRIPTS_DIR"] = str(root / "tx")
        try:
            rc = cli.main(["record", "--mic", "--seconds", "0"])
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.assertEqual(rc, 0)
        conn = open_db(home / STORE_FILENAME)
        try:
            rows = [
                (r["kind"], r["payload"])
                for r in conn.execute("SELECT kind, payload FROM commands ORDER BY id")
            ]
        finally:
            conn.close()
        kinds = [k for k, _ in rows]
        self.assertEqual(kinds, ["start_capture", "stop_capture", "end_session"])

        # The PAYLOAD is the half that matters, and asserting only `kinds` is what let a
        # real end-to-end break ship: CaptureRouter.start_capture routes on `source` and
        # DEFAULTS TO THE DEVICE, so a start_capture that names no source is a request for
        # the Omi. `record --mic` enqueued exactly that, and the mic was unreachable from
        # the shipped command even though the mic controller itself worked.
        start_payload = json.loads(rows[0][1])
        self.assertEqual(
            start_payload.get("source"),
            "mic",
            "record must NAME its source; without it CaptureRouter defaults to the device",
        )


class ModuleEntryTests(unittest.TestCase):
    def test_python_dash_m_escuchito_core_prints_usage(self):
        # `python -m escuchito_core` (no args) must reach cli.main via __main__.py and
        # print usage (exit 2). Without the __main__.py shim it dies with returncode 1
        # ("package cannot be directly executed").
        import subprocess
        import sys

        core_dir = Path(__file__).resolve().parent.parent  # .../core
        result = subprocess.run(
            [sys.executable, "-B", "-m", "escuchito_core"],
            cwd=str(core_dir), capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage", result.stderr.lower())


class PublishRecoveryRetryTests(unittest.TestCase):
    """In-run publish-intent recovery retry (Slice A gate follow-up #2).

    When the startup reconcile pass RAISED, publishing starts gated off. Instead of
    requiring a manual restart, the coordinator re-runs the reconcile in-run on an
    exponential backoff and re-enables publishing the moment a pass completes without
    raising -- the same safety bar run_worker applies at startup.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = Paths(
            home=self.root / "home", transcripts_dir=self.root / "transcripts"
        )
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _coordinator(self, publish_enabled, clock):
        return WorkerCoordinator(
            self.conn, self.paths, FakeBackend([]), now=clock,
            publish_enabled=publish_enabled,
        )

    def test_retry_reenables_publishing_once_a_pass_completes_cleanly(self):
        clock = FakeClock(ROTATION_BASE)
        coord = self._coordinator(publish_enabled=False, clock=clock)
        calls = {"n": 0}

        def flaky(conn, staging, now=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("staging briefly unavailable")
            return {"adopted": [], "discarded": [], "failed": []}

        with unittest.mock.patch(
            "escuchito_core.worker.reconcile_publish_intents", side_effect=flaky
        ):
            coord.tick()  # first (immediate) attempt raises -> still gated, backoff set
            self.assertFalse(coord.publish_enabled)
            self.assertEqual(calls["n"], 1)

            clock.advance(1)  # within the backoff window: no retry
            coord.tick()
            self.assertEqual(calls["n"], 1)

            clock.advance(PUBLISH_RETRY_BASE_S)  # backoff elapsed: retry succeeds
            coord.tick()
            self.assertEqual(calls["n"], 2)
            self.assertTrue(coord.publish_enabled)

        # Once enabled, recovery is never attempted again.
        with unittest.mock.patch(
            "escuchito_core.worker.reconcile_publish_intents",
            side_effect=AssertionError("must not retry once publishing is enabled"),
        ):
            coord.tick()

    def test_persistent_failure_keeps_publishing_off_with_growing_backoff(self):
        clock = FakeClock(ROTATION_BASE)
        coord = self._coordinator(publish_enabled=False, clock=clock)

        def always_fail(conn, staging, now=None):
            raise OSError("still broken")

        with unittest.mock.patch(
            "escuchito_core.worker.reconcile_publish_intents", side_effect=always_fail
        ) as m:
            coord.tick()  # attempt 1 (immediate); schedule +BASE, backoff -> 2*BASE
            self.assertEqual(coord._publish_retry_backoff_s, 2 * PUBLISH_RETRY_BASE_S)
            coord.tick()  # same instant: within backoff, no retry
            self.assertEqual(m.call_count, 1)

            clock.advance(PUBLISH_RETRY_BASE_S)
            coord.tick()  # attempt 2; the interval DOUBLED (needs 2*BASE, not BASE)
            self.assertEqual(m.call_count, 2)
            self.assertEqual(coord._publish_retry_backoff_s, 4 * PUBLISH_RETRY_BASE_S)

            clock.advance(PUBLISH_RETRY_BASE_S)  # only BASE elapsed: still backing off
            coord.tick()
            self.assertEqual(m.call_count, 2)

            clock.advance(PUBLISH_RETRY_BASE_S)  # now 2*BASE since attempt 2: retry
            coord.tick()
            self.assertEqual(m.call_count, 3)
            self.assertEqual(coord._publish_retry_backoff_s, 8 * PUBLISH_RETRY_BASE_S)

        self.assertFalse(coord.publish_enabled)

    def test_enabled_coordinator_never_runs_recovery(self):
        clock = FakeClock(ROTATION_BASE)
        coord = self._coordinator(publish_enabled=True, clock=clock)
        with unittest.mock.patch(
            "escuchito_core.worker.reconcile_publish_intents",
            side_effect=AssertionError("an enabled coordinator must not run recovery"),
        ):
            coord.tick()
        self.assertTrue(coord.publish_enabled)

    def test_recovery_ok_predicate_gates_on_completed_and_no_unresolved(self):
        from escuchito_core.worker import publish_intent_recovery_ok

        self.assertFalse(publish_intent_recovery_ok(None))  # raised pass: no summary
        self.assertFalse(publish_intent_recovery_ok({}))    # defensive: empty summary
        self.assertTrue(
            publish_intent_recovery_ok({"adopted": [], "discarded": [], "failed": []})
        )
        self.assertTrue(
            publish_intent_recovery_ok({"adopted": [1], "discarded": [2], "failed": []})
        )
        self.assertFalse(
            publish_intent_recovery_ok(
                {"adopted": [], "discarded": [], "failed": ["x.json"]}
            )
        )

    def test_unresolved_intents_keep_publishing_gated(self):
        # A reconcile pass that COMPLETES but retains an unresolved intent (reported in
        # its ``failed`` list, NOT raised) must NOT re-enable publishing: that intent may
        # be a revealed-but-unstamped transcript the worker would republish as a
        # duplicate. It stays gated, backs off, and re-enables only once a pass comes
        # back with no unresolved intent.
        clock = FakeClock(ROTATION_BASE)
        coord = self._coordinator(publish_enabled=False, clock=clock)

        def leaves_unresolved(conn, staging, now=None):
            return {"adopted": [], "discarded": [], "failed": ["publish-intent-7.json"]}

        with unittest.mock.patch(
            "escuchito_core.worker.reconcile_publish_intents",
            side_effect=leaves_unresolved,
        ) as m:
            coord.tick()  # completed but unresolved -> stay gated, back off
            self.assertFalse(coord.publish_enabled)
            self.assertEqual(m.call_count, 1)

            clock.advance(PUBLISH_RETRY_BASE_S)
            coord.tick()  # retried; still unresolved -> still gated
            self.assertEqual(m.call_count, 2)
            self.assertFalse(coord.publish_enabled)

        def clean(conn, staging, now=None):
            return {"adopted": [], "discarded": [], "failed": []}

        with unittest.mock.patch(
            "escuchito_core.worker.reconcile_publish_intents", side_effect=clean
        ):
            clock.advance(2 * PUBLISH_RETRY_BASE_S)  # past the grown backoff
            coord.tick()
            self.assertTrue(coord.publish_enabled)


class RotationFlowTests(unittest.TestCase):
    """Controller-owned segment rotation (Slice A gate follow-up #1).

    A live capture longer than the 30-min rotation interval must roll over to a fresh
    segment + WAV WITHOUT ending the session or letting audio keep landing in the old
    WAV. These drive a FakeMicSource on a hand-advanced clock across one and several
    rotation boundaries, plus the two failure paths (transient stop, successor open).
    """

    ROTATION_S = Thresholds().rotation_s  # 1800

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = Paths(
            home=self.root / "home", transcripts_dir=self.root / "transcripts"
        )
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.clock = FakeClock(ROTATION_BASE)
        # ONE clock shared by the engine (rotation-due age, segment timestamps) and the
        # controller (its stop/start stamps), so the boundary is exact on both sides.
        self.sessions = SessionEngine(self.conn, self.clock, Thresholds())

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _controller(self, factory=None, seconds=5.0):
        if factory is None:
            factory = lambda device, on_frames: FakeMicSource(  # noqa: E731
                device, on_frames, seconds=seconds
            )
        return MicCaptureController(
            self.conn, self.paths, self.sessions, source_factory=factory, now=self.clock
        )

    def _recording(self):
        return self.conn.execute(
            "SELECT * FROM segments WHERE status='recording'"
        ).fetchone()

    def test_start_and_rotation_never_write_media_in_a_second_statement(self):
        """FR-58's atomicity half, asserted where it can actually fail.

        Every segment-creating capture path used to INSERT the row and then set its
        media in a SEPARATE statement. That window is not theoretical: a crash inside it
        leaves a 'recording' segment with media_path NULL, reattach finalizes it to
        'captured', and the worker fails it with "no media_path on captured segment"
        while the audio sits on disk referenced by nothing. Reproduced 2026-07-28.

        The property is structural, so the assertion is too: across a start and a
        rotation, no statement may UPDATE media_path. Asserting the final row value
        instead would pass under either implementation and prove nothing, which is
        exactly how three earlier tests on this branch turned out vacuous.

        SCOPE, named rather than implied by a broader test name: this covers the two
        paths a MicCaptureController drives here, start and rotation. The third
        segment-creating path, the failover continuation, has no controller in this
        fixture and is covered by
        test_accept_writes_the_continuation_media_inside_its_own_transaction, which
        asserts the engine itself has already written the media by the time it returns.
        """
        seen = []
        # set_trace_callback sees every statement SQLite actually executes on this
        # connection, which is the level the claim is about. sqlite3.Connection.execute
        # cannot be patched (read-only attribute), and wrapping the connection object
        # would only observe the calls that happen to go through the wrapper.
        self.conn.set_trace_callback(
            lambda sql: seen.append(" ".join(str(sql).split()).lower())
        )
        try:
            c = self._controller(seconds=5.0)
            c.start_capture({"device": None})
            self.clock.advance(self.ROTATION_S + 1)
            self.assertIsNotNone(c.rotate_capture())
        finally:
            self.conn.set_trace_callback(None)

        self.assertEqual(
            [s for s in seen if "update segments set media_path" in s],
            [],
            "media must be written by the INSERT that creates the segment",
        )
        # ...and it really is set, so the assertion above cannot be satisfied vacuously
        # by a path that simply never writes media at all.
        self.assertIsNotNone(self._recording()["media_path"])

    def test_rotation_rolls_segment_keeps_session_and_swaps_the_wav(self):
        c = self._controller(seconds=5.0)
        c.start_capture({"device": None})
        rec0 = self._recording()
        seg0, session_id, wav0 = int(rec0["id"]), int(rec0["session_id"]), rec0["media_path"]
        self.assertTrue(Path(wav0).is_file())

        # Not due before the interval.
        self.clock.advance(self.ROTATION_S - 5)
        self.assertIsNone(c.rotate_capture())
        self.assertEqual(self._recording()["id"], seg0)

        # Cross the boundary: rotate.
        self.clock.advance(6)
        new_seg = c.rotate_capture()
        self.assertIsNotNone(new_seg)
        self.assertNotEqual(new_seg, seg0)

        # Old segment capped as captured/rotation with the AUTHORITATIVE frame count.
        old = self.conn.execute(
            "SELECT status, end_reason, frame_count, duration_s FROM segments WHERE id=?",
            (seg0,),
        ).fetchone()
        self.assertEqual(old["status"], "captured")
        self.assertEqual(old["end_reason"], "rotation")
        self.assertEqual(old["frame_count"], 5 * 16000)
        self.assertAlmostEqual(old["duration_s"], 5.0, places=3)

        # Exactly one recording segment now (the successor), same session, FRESH WAV.
        recs = self.conn.execute(
            "SELECT * FROM segments WHERE status='recording'"
        ).fetchall()
        self.assertEqual(len(recs), 1)
        self.assertEqual(int(recs[0]["id"]), new_seg)
        self.assertEqual(int(recs[0]["session_id"]), session_id)
        self.assertEqual(recs[0]["start_reason"], "rotation")
        self.assertEqual(recs[0]["source"], "mic")
        self.assertTrue(Path(recs[0]["media_path"]).is_file())
        # The desync this fix exists to prevent: the successor writes a DIFFERENT WAV,
        # so audio never keeps landing in the rotated-out file.
        self.assertNotEqual(recs[0]["media_path"], wav0)

        # Rotation never ends the session.
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM sessions WHERE id=?", (session_id,)
            ).fetchone()["status"],
            "open",
        )
        # Controller in-flight state advanced to the successor.
        self.assertEqual(c._segment_id, new_seg)
        self.assertIsNotNone(c._source)

    def test_rotation_rebinds_heartbeat_to_the_new_segment(self):
        c = self._controller(seconds=5.0)
        c.start_capture(None)
        self.clock.advance(self.ROTATION_S + 1)
        new_seg = c.rotate_capture()
        c.pump_heartbeat()
        payload = _heartbeat.read(self.conn)
        self.assertIsNotNone(payload)
        self.assertEqual(int(payload["segment_id"]), new_seg)

    def test_multi_rotation_meeting_is_one_session_with_every_segment_accounted_for(self):
        c = self._controller(seconds=5.0)
        c.start_capture(None)
        session_id = int(
            self.conn.execute("SELECT id FROM sessions WHERE status='open'").fetchone()["id"]
        )
        for _ in range(3):
            self.clock.advance(self.ROTATION_S + 1)
            self.assertIsNotNone(c.rotate_capture())

        rows = self.conn.execute(
            "SELECT status, end_reason, media_path FROM segments WHERE session_id=? "
            "ORDER BY seq",
            (session_id,),
        ).fetchall()
        # 3 rotations -> 3 captured/rotation segments + 1 still recording.
        self.assertEqual([r["status"] for r in rows], ["captured", "captured", "captured", "recording"])
        self.assertEqual([r["end_reason"] for r in rows[:3]], ["rotation"] * 3)
        # Every segment has its own distinct WAV (no shared/overwritten file).
        paths = [r["media_path"] for r in rows]
        self.assertEqual(len(set(paths)), len(paths))
        # Still exactly ONE session, still open.
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"], 1
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM sessions WHERE id=?", (session_id,)
            ).fetchone()["status"],
            "open",
        )

    def test_rotate_capture_is_noop_without_capture_or_before_due(self):
        c = self._controller(seconds=5.0)
        self.assertIsNone(c.rotate_capture())  # no live capture
        c.start_capture(None)
        self.clock.advance(100)
        self.assertIsNone(c.rotate_capture())  # not yet due
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM segments").fetchone()["n"], 1
        )

    def test_rotation_stop_failure_leaves_capture_in_place_for_retry(self):
        # A source that raises on stop must NOT be dropped: state stays intact so the
        # next tick retries, never leaving a live stream with no handle.
        factory = lambda device, on_frames: FakeMicSource(  # noqa: E731
            device, on_frames, seconds=5.0, raise_on_stop=True
        )
        c = self._controller(factory=factory)
        c.start_capture(None)
        seg0 = int(self._recording()["id"])
        self.clock.advance(self.ROTATION_S + 1)
        self.assertIsNone(c.rotate_capture())  # best-effort no-op on stop failure
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM segments WHERE id=?", (seg0,)
            ).fetchone()["status"],
            "recording",
        )
        self.assertIsNotNone(c._source)  # handle retained for the retry

    def test_rotation_successor_open_failure_finalizes_session(self):
        # If the mic device fails to reopen at the boundary, the rotated-out audio is
        # already safely captured; finalize the session so it still publishes rather
        # than hang 'open' with no recorder.
        calls = {"n": 0}

        def factory(device, on_frames):
            calls["n"] += 1
            return FakeMicSource(
                device, on_frames, seconds=5.0, raise_on_start=(calls["n"] >= 2)
            )

        c = self._controller(factory=factory)
        c.start_capture(None)
        seg0 = int(self._recording()["id"])
        session_id = int(
            self.conn.execute("SELECT id FROM sessions WHERE status='open'").fetchone()["id"]
        )
        self.clock.advance(self.ROTATION_S + 1)
        self.assertIsNone(c.rotate_capture())

        old = self.conn.execute(
            "SELECT status, end_reason FROM segments WHERE id=?", (seg0,)
        ).fetchone()
        self.assertEqual(old["status"], "captured")
        self.assertEqual(old["end_reason"], "rotation")
        # Session finalized (viable captured audio -> 'ended', publishable).
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM sessions WHERE id=?", (session_id,)
            ).fetchone()["status"],
            "ended",
        )
        # No dangling source, no zombie recording segment.
        self.assertIsNone(c._source)
        self.assertIsNone(self._recording())

    def test_rotation_store_failure_finalizes_and_reraises(self):
        # A store-level failure opening the SUCCESSOR row (here: start_segment raises)
        # is fatal by the tick's doctrine, but the rotated-out audio is already captured;
        # the successor source is stopped, the session finalized (no zombie), and the
        # error re-raised so restart recovery runs. start_capture runs BEFORE the patch,
        # so the only start_segment call inside it is the rotation's.
        c = self._controller(seconds=5.0)
        c.start_capture(None)
        seg0 = int(self._recording()["id"])
        session_id = int(
            self.conn.execute("SELECT id FROM sessions WHERE status='open'").fetchone()["id"]
        )
        self.clock.advance(self.ROTATION_S + 1)
        with unittest.mock.patch(
            "escuchito_core.pipeline.segments.start_segment",
            side_effect=RuntimeError("segment INSERT failed"),
        ):
            with self.assertRaises(RuntimeError):
                c.rotate_capture()

        old = self.conn.execute(
            "SELECT status, end_reason FROM segments WHERE id=?", (seg0,)
        ).fetchone()
        self.assertEqual(old["status"], "captured")  # rotated-out audio preserved
        self.assertEqual(old["end_reason"], "rotation")
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM sessions WHERE id=?", (session_id,)
            ).fetchone()["status"],
            "ended",
        )
        self.assertIsNone(c._source)  # successor stopped, no dangling handle
        self.assertIsNone(self._recording())

    def test_rotation_stamps_overflow_on_the_rotated_out_segment(self):
        factory = lambda device, on_frames: FakeMicSource(  # noqa: E731
            device, on_frames, seconds=5.0, overflow=3
        )
        c = self._controller(factory=factory)
        c.start_capture(None)
        seg0 = int(self._recording()["id"])
        self.clock.advance(self.ROTATION_S + 1)
        self.assertIsNotNone(c.rotate_capture())
        old = self.conn.execute(
            "SELECT status, error FROM segments WHERE id=?", (seg0,)
        ).fetchone()
        self.assertEqual(old["status"], "captured")
        self.assertIn("input_overflow", old["error"])


if __name__ == "__main__":
    unittest.main()

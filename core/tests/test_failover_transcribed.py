"""Regression tests for PR #100: failover accept/decline after worker advances dead segment.

On 1.0.0, Parakeet Ultra transcribes a short source_failed segment in < 1 s while the
25 s failover grace window is still open, moving segments.status from 'captured' to
'transcribing'/'transcribed'/'gated'/'failed' before the user clicks Resume or End.
"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from escuchito_core.capture.controller import MicCaptureController
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.failover import FailoverEngine
from escuchito_core.pipeline.publish import publish_session
from escuchito_core.pipeline.sessions import SessionEngine, Thresholds

BASE = datetime(2026, 11, 26, 13, 41, 43, tzinfo=timezone.utc)


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> "_Clock":
        self.t = self.t + timedelta(seconds=seconds)
        return self


class _FakeMicSource:
    def __init__(self) -> None:
        self.wav_path = None
        self.started = False
        self.stopped = False

    def start(self, wav_path: Path) -> None:
        self.wav_path = Path(wav_path)
        self.started = True

    def stop(self) -> Path:
        self.stopped = True
        return self.wav_path


class FailoverAfterWorkerProgressTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = Paths(home=self.root / "home", transcripts_dir=self.root / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.clock = _Clock(BASE)
        self.sessions = SessionEngine(self.conn, self.clock, Thresholds())
        self.failover = FailoverEngine(self.conn, self.clock, grace_s=25.0)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _kill_live_omi(self):
        sid, seg0 = self.sessions.start("omi", "live")
        self.clock.advance(31.3)
        gen = self.failover.bind_capture_link(seg0)
        self.assertIsNotNone(gen)
        offered = self.failover.source_died(seg0, gen, duration_s=31.3, frame_count=1565)
        self.assertEqual(offered, sid)
        return sid, seg0

    def test_accept_failover_succeeds_after_worker_advances_dead_segment(self):
        for worker_status in ("transcribing", "transcribed", "gated", "failed"):
            with self.subTest(worker_status=worker_status):
                sid, seg0 = self._kill_live_omi()
                self.conn.execute(
                    "UPDATE segments SET status=? WHERE id=?",
                    (worker_status, seg0),
                )
                self.clock.advance(9.0)  # well inside 25 s grace window

                accepted = self.failover.accept_failover(seg0, source="mic")
                self.assertIsNotNone(accepted)
                cont_sid, cont_seg = accepted
                self.assertEqual(cont_sid, sid)
                self.assertNotEqual(cont_seg, seg0)

                sess = self.conn.execute(
                    "SELECT status, live_state, idle_close_at FROM sessions WHERE id=?",
                    (sid,),
                ).fetchone()
                self.assertEqual(sess["status"], "open")
                self.assertEqual(sess["live_state"], "capturing")
                self.assertIsNone(sess["idle_close_at"])

                self.sessions.close_session(sid)

    def test_accept_after_transcribed_publishes_both_segments_in_one_session(self):
        sid, seg0 = self._kill_live_omi()
        self.conn.execute(
            "UPDATE segments SET status='transcribed', asr_segments=?, asr_language='en' WHERE id=?",
            (json.dumps([[0.0, 4.0, "pendant part before drop", "en"]]), seg0),
        )
        self.clock.advance(9.0)
        accepted = self.failover.accept_failover(seg0, source="mic")
        self.assertIsNotNone(accepted)
        _, seg1 = accepted
        self.clock.advance(15.0)
        self.sessions.close_session(sid)
        self.conn.execute(
            "UPDATE segments SET status='transcribed', asr_segments=?, asr_language='en' WHERE id=?",
            (json.dumps([[0.0, 5.0, "mic continuation after drop", "en"]]), seg1),
        )

        out = publish_session(self.conn, sid, self.paths.transcripts_dir, self.paths.staging_dir)
        text = out.path.read_text(encoding="utf-8")
        self.assertIn("pendant part before drop", text)
        self.assertIn("mic continuation after drop", text)

    def test_decline_failover_succeeds_after_worker_advances_dead_segment(self):
        expected = {
            "transcribing": "ended",
            "transcribed": "ended",
            "failed": "ended",
            "gated": "void",
        }
        for worker_status, terminal in expected.items():
            with self.subTest(worker_status=worker_status):
                sid, seg0 = self._kill_live_omi()
                self.conn.execute(
                    "UPDATE segments SET status=? WHERE id=?",
                    (worker_status, seg0),
                )
                self.clock.advance(5.0)
                status = self.failover.decline_failover(seg0)
                self.assertEqual(status, terminal)
                row = self.conn.execute(
                    "SELECT status, live_state FROM sessions WHERE id=?", (sid,)
                ).fetchone()
                self.assertEqual(row["status"], terminal)
                self.assertIsNone(row["live_state"])

    def test_late_accept_after_transcribed_expires_and_closes_session(self):
        sid, seg0 = self._kill_live_omi()
        self.conn.execute("UPDATE segments SET status='transcribed' WHERE id=?", (seg0,))
        self.clock.advance(25.0)
        self.assertIsNone(self.failover.accept_failover(seg0, source="mic"))
        row = self.conn.execute(
            "SELECT status, live_state FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        self.assertEqual(row["status"], "ended")
        self.assertIsNone(row["live_state"])

    def test_stale_transcribed_dead_segment_does_not_match_later_offer(self):
        sid, seg0 = self._kill_live_omi()
        self.conn.execute("UPDATE segments SET status='transcribed' WHERE id=?", (seg0,))
        self.clock.advance(5.0)
        _, seg1 = self.failover.accept_failover(seg0, source="mic")
        self.clock.advance(10.0)
        gen1 = self.failover.bind_capture_link(seg1)
        self.failover.source_died(seg1, gen1, duration_s=10.0, frame_count=500)
        self.conn.execute("UPDATE segments SET status='transcribed' WHERE id=?", (seg1,))

        # Replaying the older dead segment id must stay a no-op even when transcribed.
        self.assertIsNone(self.failover.accept_failover(seg0, source="mic"))
        self.assertIsNone(self.failover.decline_failover(seg0))
        # The newer dead segment id still resolves normally.
        accepted = self.failover.accept_failover(seg1, source="mic")
        self.assertIsNotNone(accepted)
        self.assertEqual(accepted[0], sid)

    def test_mic_controller_accept_failover_opens_mic_after_dead_segment_transcribed(self):
        sources = []

        def factory(_device, _on_frames):
            src = _FakeMicSource()
            sources.append(src)
            return src

        sid, seg0 = self._kill_live_omi()
        self.conn.execute("UPDATE segments SET status='transcribed' WHERE id=?", (seg0,))
        self.clock.advance(8.7)

        ctrl = MicCaptureController(
            self.conn, self.paths, self.sessions, self.failover,
            source_factory=factory, now=self.clock,
        )
        ctrl.accept_failover({"dead_segment_id": seg0})

        self.assertEqual(len(sources), 1)
        self.assertTrue(sources[0].started)
        self.assertFalse(sources[0].stopped)
        self.assertEqual(ctrl._session_id, sid)
        sess = self.conn.execute(
            "SELECT status, live_state FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        self.assertEqual(sess["status"], "open")
        self.assertEqual(sess["live_state"], "capturing")

    def test_post_stop_statuses_cover_every_non_recording_schema_status(self):
        import re
        from escuchito_core.pipeline import failover as failover_mod

        sql = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='segments'"
        ).fetchone()[0]
        match = re.search(r"status\s+TEXT\s+NOT\s+NULL\s+CHECK\s*\(status\s+IN\s*\(([^)]+)\)\)", sql)
        self.assertIsNotNone(match)
        schema_statuses = set(re.findall(r"'([^']+)'", match.group(1)))
        post_stop = set(re.findall(r"'([^']+)'", failover_mod._POST_STOP_STATUSES))
        self.assertEqual(post_stop, schema_statuses - {"recording"})


if __name__ == "__main__":
    unittest.main()

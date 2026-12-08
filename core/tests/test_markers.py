"""Live marker-path tests for plan task 25.

Stdlib unittest only. The tests drive the real device button classifier, the
decoded-sample clock, the frozen markers table, and task 16's existing publish
placement model. No BLE device or wall-clock sleeps are required.
"""

import json
import sqlite3
import struct
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from escuchito_core.capture.device_control.buttons import ButtonClassifier, Tap
from escuchito_core.db import open_db
from escuchito_core.pipeline.markers import SegmentAudioClock, record_tap
from escuchito_core.pipeline.publish import _load_segments, rebase, render_body


BASE = datetime(2026, 7, 14, 9, 0, 0, tzinfo=timezone(timedelta(hours=-7)))
SAMPLE_RATE = 16_000
SAMPLES_PER_FRAME = 320
SINGLE_RAW = struct.pack("<ii", 1, 0)
DOUBLE_RAW = struct.pack("<ii", 2, 0)
RELEASE_RAW = struct.pack("<ii", 5, 0)


class MarkerLivePathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "state.db")
        self.conn = open_db(self.path)
        self._uuid_seq = 0

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _session(
        self,
        *,
        kind: str = "live",
        status: str = "open",
        live_state: str | None = "capturing",
    ) -> int:
        self._uuid_seq += 1
        iso = BASE.isoformat()
        cur = self.conn.execute(
            "INSERT INTO sessions "
            "(uuid, kind, status, live_state, started_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"marker-session-{self._uuid_seq}", kind, status, live_state, iso, iso, iso),
        )
        return int(cur.lastrowid)

    def _segment(
        self,
        session_id: int,
        *,
        source: str = "omi",
        status: str = "recording",
        seq: int = 0,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO segments "
            "(session_id, seq, source, status, started_at, start_reason) "
            "VALUES (?,?,?,?,?,?)",
            (session_id, seq, source, status, BASE.isoformat(), "user_start"),
        )
        return int(cur.lastrowid)

    def _live_clock(self, *, started_mono: float = 100.0):
        session_id = self._session()
        segment_id = self._segment(session_id)
        clock = SegmentAudioClock(
            session_id,
            segment_id,
            sample_rate=SAMPLE_RATE,
            segment_started_mono=started_mono,
        )
        return session_id, segment_id, clock

    def _markers(self):
        return self.conn.execute("SELECT * FROM markers ORDER BY id").fetchall()

    def test_notify_stream_three_taps_place_publish_markers_on_audio_clock(self) -> None:
        session_id, segment_id, audio_clock = self._live_clock()
        classifier = ButtonClassifier()
        ground_truth_s = (2.0, 7.0, 12.0)
        prior_audio_s = 0.0

        for audio_s in ground_truth_s:
            audio_clock.advance_samples(int((audio_s - prior_audio_s) * SAMPLE_RATE))
            tap_mono = 100.0 + audio_s
            tap = classifier.feed(SINGLE_RAW, now=tap_mono)
            self.assertIs(tap, Tap.SINGLE)
            marker_id = record_tap(
                self.conn,
                tap,
                audio_clock,
                tap_mono=tap_mono,
                wall_clock=BASE + timedelta(seconds=audio_s),
            )
            self.assertIsNotNone(marker_id)
            self.assertIsNone(classifier.feed(RELEASE_RAW, now=tap_mono + 0.05))
            prior_audio_s = audio_s

        rows = self._markers()
        self.assertEqual(len(rows), 3)
        self.assertEqual({int(row["session_id"]) for row in rows}, {session_id})
        self.assertEqual({int(row["segment_id"]) for row in rows}, {segment_id})
        self.assertEqual([float(row["audio_offset_s"]) for row in rows], list(ground_truth_s))
        self.assertEqual([float(row["mono_offset_s"]) for row in rows], list(ground_truth_s))
        self.assertTrue(all(row["created_at"] == row["wall_clock"] for row in rows))

        # Put the actual rows through task 16's DB loader, rebase, and renderer.
        # This verifies numeric placement and the fixed display contract together.
        asr = [
            [0, 4, "first", "en"],
            [4, 9, "second", "en"],
            [9, 13, "third", "en"],
            [13, 15, "fourth", "en"],
        ]
        self.conn.execute(
            "UPDATE segments SET status='transcribed', ended_at=?, duration_s=?, "
            "asr_segments=? WHERE id=?",
            ((BASE + timedelta(seconds=15)).isoformat(), 15.0, json.dumps(asr), segment_id),
        )
        self.conn.execute(
            "UPDATE sessions SET status='ended', live_state=NULL, ended_at=?, updated_at=? "
            "WHERE id=?",
            (
                (BASE + timedelta(seconds=15)).isoformat(),
                (BASE + timedelta(seconds=15)).isoformat(),
                session_id,
            ),
        )
        segs = _load_segments(self.conn, session_id)
        rebase(segs)
        published_offsets = [segs[0].base + marker.audio_offset_s for marker in segs[0].markers]
        for published, expected in zip(published_offsets, ground_truth_s):
            self.assertLessEqual(abs(published - expected), 2.0)
        self.assertEqual(
            render_body(segs).splitlines(),
            [
                "[0:00:00 - 0:00:04] first",
                "[MARKED 09:00:02]",
                "[0:00:04 - 0:00:09] second",
                "[MARKED 09:00:07]",
                "[0:00:09 - 0:00:13] third",
                "[MARKED 09:00:12]",
                "[0:00:13 - 0:00:15] fourth",
            ],
        )

    def test_v14_packet_loss_uses_decoded_audio_not_monotonic_elapsed(self) -> None:
        _session_id, _segment_id, audio_clock = self._live_clock(started_mono=500.0)

        # Ten seconds pass on the monotonic clock. Of 500 expected 20 ms frames,
        # every fifth frame is lost, so only 400 frames enter decoded audio.
        for frame_index in range(500):
            if frame_index % 5:
                audio_clock.advance_samples(SAMPLES_PER_FRAME)

        tap = ButtonClassifier().feed(SINGLE_RAW, now=510.0)
        marker_id = record_tap(
            self.conn,
            tap,
            audio_clock,
            tap_mono=510.0,
            wall_clock=BASE + timedelta(seconds=10),
        )
        self.assertIsNotNone(marker_id)
        row = self._markers()[0]
        self.assertAlmostEqual(float(row["audio_offset_s"]), 8.0)
        self.assertAlmostEqual(float(row["mono_offset_s"]), 10.0)
        self.assertNotEqual(row["audio_offset_s"], row["mono_offset_s"])

    def test_muted_and_idle_taps_create_no_row(self) -> None:
        session_id, segment_id, audio_clock = self._live_clock()
        audio_clock.advance_samples(SAMPLE_RATE)
        self.conn.execute(
            "UPDATE segments SET status='captured', ended_at=?, duration_s=? WHERE id=?",
            ((BASE + timedelta(seconds=1)).isoformat(), 1.0, segment_id),
        )
        self.conn.execute(
            "UPDATE sessions SET live_state='muted', updated_at=? WHERE id=?",
            ((BASE + timedelta(seconds=1)).isoformat(), session_id),
        )

        muted_result = record_tap(
            self.conn,
            Tap.SINGLE,
            audio_clock,
            tap_mono=101.0,
            wall_clock=BASE + timedelta(seconds=1),
        )
        self.assertIsNone(muted_result)

        self.conn.execute(
            "UPDATE sessions SET status='ended', live_state=NULL, ended_at=? WHERE id=?",
            ((BASE + timedelta(seconds=2)).isoformat(), session_id),
        )
        idle_result = record_tap(
            self.conn,
            Tap.SINGLE,
            audio_clock,
            tap_mono=102.0,
            wall_clock=BASE + timedelta(seconds=2),
        )
        self.assertIsNone(idle_result)
        self.assertEqual(self._markers(), [])

    def test_double_tap_does_not_create_marker(self) -> None:
        _session_id, _segment_id, audio_clock = self._live_clock()
        tap = ButtonClassifier().feed(DOUBLE_RAW, now=101.0)
        self.assertIs(tap, Tap.DOUBLE)
        self.assertIsNone(
            record_tap(
                self.conn,
                tap,
                audio_clock,
                tap_mono=101.0,
                wall_clock=BASE + timedelta(seconds=1),
            )
        )
        self.assertEqual(self._markers(), [])

    def test_offline_away_segment_never_gets_device_marker(self) -> None:
        # Use recording/capturing states to prove the explicit live-kind and
        # live-source gates reject away audio even if malformed upstream state
        # makes it look current.
        session_id = self._session(kind="offline")
        segment_id = self._segment(session_id, source="omi_offline")
        audio_clock = SegmentAudioClock(session_id, segment_id, SAMPLE_RATE, 200.0)
        audio_clock.advance_samples(SAMPLE_RATE)

        marker_id = record_tap(
            self.conn,
            Tap.SINGLE,
            audio_clock,
            tap_mono=201.0,
            wall_clock=BASE + timedelta(seconds=1),
        )
        self.assertIsNone(marker_id)
        self.assertEqual(self._markers(), [])

    def test_composite_fk_rejects_segment_from_different_session(self) -> None:
        session_a = self._session(status="ended", live_state=None)
        segment_a = self._segment(session_a, status="captured")
        session_b = self._session(status="ended", live_state=None)

        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO markers "
                "(session_id, segment_id, wall_clock, audio_offset_s, mono_offset_s, "
                "created_at) VALUES (?,?,?,?,?,?)",
                (
                    session_b,
                    segment_a,
                    BASE.isoformat(),
                    1.0,
                    1.0,
                    BASE.isoformat(),
                ),
            )


if __name__ == "__main__":
    unittest.main()

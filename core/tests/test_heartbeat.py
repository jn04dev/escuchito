"""Capture heartbeat tests (plan task 18, Slice A unit 2).

The heartbeat exists for exactly one decision: whether ``SessionEngine.reattach``
treats a crashed recording segment as resumable or stale. So the load-bearing test is
not "the value round-trips" but the reattach case the old code got wrong -- a crash
LATE in a long, healthy segment, which used to finalize a meeting that was alive one
second earlier.

Stdlib unittest, no third-party deps.
"""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from escuchito_core.capture import heartbeat
from escuchito_core.db import open_db
from escuchito_core.pipeline import segments
from escuchito_core.pipeline.sessions import SessionEngine, Thresholds

from . import _locks

BASE = datetime(2026, 7, 22, 9, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t = self.t + timedelta(seconds=seconds)
        return self


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = open_db(str(Path(self.tmp.name) / "state.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()


class StampAndReadTests(_Base):
    def test_absent_heartbeat_reads_as_none(self):
        self.assertIsNone(heartbeat.read(self.conn))
        self.assertIsNone(heartbeat.last_frame_at(self.conn, 1))

    def test_stamp_round_trips_for_its_own_segment(self):
        when = heartbeat.stamp(self.conn, 7, BASE)
        self.assertEqual(heartbeat.last_frame_at(self.conn, 7), when)

    def test_heartbeat_for_another_segment_is_ignored(self):
        # The whole reason the record carries an identity: a heartbeat left by a
        # PREVIOUS capture must never vouch for a later segment it never observed.
        heartbeat.stamp(self.conn, 7, BASE)
        self.assertIsNone(heartbeat.last_frame_at(self.conn, 8))

    def test_stamp_overwrites_rather_than_accumulates(self):
        heartbeat.stamp(self.conn, 7, BASE)
        later = heartbeat.stamp(self.conn, 7, BASE + timedelta(seconds=30))
        rows = self.conn.execute(
            "SELECT COUNT(*) FROM meta WHERE key=?", (heartbeat.META_KEY,)
        ).fetchone()[0]
        self.assertEqual(rows, 1)
        self.assertEqual(heartbeat.last_frame_at(self.conn, 7), later)

    def test_corrupt_record_reads_as_absent(self):
        # A corrupt heartbeat must degrade to "no heartbeat" (the conservative,
        # pre-existing behaviour), never raise into crash recovery.
        for value in ("not json", "[]", '{"segment_id": 1}', '{"at": "x"}', "null"):
            with self.subTest(value=value):
                self.conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (heartbeat.META_KEY, value),
                )
                self.assertIsNone(heartbeat.last_frame_at(self.conn, 1))

    def test_non_integer_segment_id_reads_as_absent(self):
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)",
            (heartbeat.META_KEY, json.dumps({"segment_id": "abc", "at": "2026-01-01"})),
        )
        self.assertIsNone(heartbeat.last_frame_at(self.conn, 1))

    def test_clear_removes_it(self):
        heartbeat.stamp(self.conn, 7, BASE)
        heartbeat.clear(self.conn)
        self.assertIsNone(heartbeat.read(self.conn))


class ThrottleTests(_Base):
    def test_first_beat_always_writes(self):
        # A segment that dies inside the first interval is exactly the short-crash
        # case where resumability matters most, so it must not be heartbeat-less.
        clock = [0.0]
        hb = heartbeat.ThrottledHeartbeat(
            self.conn, 1, interval_s=5.0, now=lambda: BASE, monotonic=lambda: clock[0]
        )
        self.assertTrue(hb.beat())
        self.assertEqual(hb.writes, 1)

    def test_second_beat_inside_the_interval_is_skipped(self):
        clock = [0.0]
        hb = heartbeat.ThrottledHeartbeat(
            self.conn, 1, interval_s=5.0, now=lambda: BASE, monotonic=lambda: clock[0]
        )
        hb.beat()
        clock[0] = 4.9
        self.assertFalse(hb.beat())
        self.assertEqual(hb.writes, 1)

    def test_beat_after_the_interval_writes_again(self):
        clock = [0.0]
        hb = heartbeat.ThrottledHeartbeat(
            self.conn, 1, interval_s=5.0, now=lambda: BASE, monotonic=lambda: clock[0]
        )
        hb.beat()
        clock[0] = 5.0
        self.assertTrue(hb.beat())
        self.assertEqual(hb.writes, 2)

    def test_force_ignores_the_throttle(self):
        clock = [0.0]
        hb = heartbeat.ThrottledHeartbeat(
            self.conn, 1, interval_s=5.0, now=lambda: BASE, monotonic=lambda: clock[0]
        )
        hb.beat()
        self.assertTrue(hb.beat(force=True))
        self.assertEqual(hb.writes, 2)

    def test_a_write_failure_is_counted_not_raised(self):
        # This runs on PortAudio's callback thread, where an exception kills the audio
        # stream. Losing the recording to protect a diagnostic timestamp would be a
        # straight downgrade.
        self.conn.close()
        hb = heartbeat.ThrottledHeartbeat(self.conn, 1, now=lambda: BASE)
        self.assertFalse(hb.beat())
        self.assertEqual(hb.write_failures, 1)
        self.assertEqual(hb.writes, 0)
        self.conn = open_db(":memory:")  # so tearDown has something closable

    def test_throttle_uses_a_monotonic_clock(self):
        # The throttle asks "how long since the last write", which a wall clock
        # answers wrongly across an NTP step or a DST change.
        hb = heartbeat.ThrottledHeartbeat(self.conn, 1)
        import time as _time

        self.assertIs(hb._monotonic, _time.monotonic)


class ReattachStalenessTests(_Base):
    """The decision the heartbeat exists to change."""

    def _crashed_long_segment(self, clock):
        engine = SessionEngine(self.conn, clock, Thresholds())
        session_id, segment_id = engine.start(source="mic")
        return engine, session_id, segment_id

    def test_long_healthy_segment_survives_a_quick_restart(self):
        # THE regression. A 20-minute-old segment that was streaming until one second
        # before the crash is past the 15-minute idle ceiling measured from
        # started_at, and used to be FINALIZED. With a heartbeat it resumes.
        clock = FakeClock(BASE)
        engine, session_id, segment_id = self._crashed_long_segment(clock)
        clock.advance(20 * 60)
        heartbeat.stamp(self.conn, segment_id, clock())
        clock.advance(2)  # crash, restart two seconds later

        restarted = SessionEngine(self.conn, clock, Thresholds())
        self.assertEqual(restarted.reattach(_locks.held()), session_id)
        row = self.conn.execute(
            "SELECT status, live_state FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertEqual((row["status"], row["live_state"]), ("open", "muted"))

    def test_a_genuinely_stale_crash_still_finalizes(self):
        # The heartbeat must not turn the ceiling off: audio that really did stop
        # 20 minutes ago is still stale.
        clock = FakeClock(BASE)
        engine, session_id, segment_id = self._crashed_long_segment(clock)
        clock.advance(60)
        heartbeat.stamp(self.conn, segment_id, clock())
        clock.advance(20 * 60)  # nothing landed for 20 minutes

        restarted = SessionEngine(self.conn, clock, Thresholds())
        self.assertEqual(restarted.reattach(_locks.held()), session_id)
        row = self.conn.execute(
            "SELECT status FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertNotEqual(row["status"], "open")

    def test_no_heartbeat_falls_back_to_started_at(self):
        # The conservative pre-heartbeat behaviour, unchanged, for a crash before the
        # first stamp.
        clock = FakeClock(BASE)
        engine, session_id, segment_id = self._crashed_long_segment(clock)
        clock.advance(20 * 60)

        restarted = SessionEngine(self.conn, clock, Thresholds())
        restarted.reattach(_locks.held())
        row = self.conn.execute(
            "SELECT status FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertNotEqual(row["status"], "open")

    def test_a_heartbeat_naming_another_segment_does_not_rescue(self):
        clock = FakeClock(BASE)
        engine, session_id, segment_id = self._crashed_long_segment(clock)
        clock.advance(20 * 60)
        heartbeat.stamp(self.conn, segment_id + 999, clock())  # someone else's
        clock.advance(2)

        restarted = SessionEngine(self.conn, clock, Thresholds())
        restarted.reattach(_locks.held())
        row = self.conn.execute(
            "SELECT status FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertNotEqual(row["status"], "open")

    def test_a_heartbeat_before_the_segment_start_cannot_age_the_session(self):
        # A clock step (or a hand-edited store) must not make the session look OLDER
        # than its own segment.
        clock = FakeClock(BASE)
        engine, session_id, segment_id = self._crashed_long_segment(clock)
        heartbeat.stamp(self.conn, segment_id, BASE - timedelta(hours=2))
        clock.advance(60)

        restarted = SessionEngine(self.conn, clock, Thresholds())
        restarted.reattach(_locks.held())
        row = self.conn.execute(
            "SELECT status, live_state FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertEqual((row["status"], row["live_state"]), ("open", "muted"))


if __name__ == "__main__":
    unittest.main()

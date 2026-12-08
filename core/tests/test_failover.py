"""Source failover + deliberate switch tests (plan task 23; FR-13, SAT-G2).

Stdlib unittest, no third-party deps (pytest is not an approved dependency). Time is
injected via a FakeClock the tests advance by hand, so there are no wall-clock sleeps
and every grace boundary is exact and deterministic.

Coverage:
  - source_died surfaces a ``failover_offer`` event within the grace window, holds the
    session open in 'waiting_source', and stops the dead segment (audio preserved).
  - SAT-G2 (the fail-on-revert regression): a simulated source-death, then accept,
    yields ONE session with TWO segments, a ``[SOURCE]`` boundary and a continuous
    rebased timeline when published. Reverting accept to open a new session, or to drop
    the same-session continuation, fails this test.
  - grace expiry with no response closes the session cleanly, preserving captured audio.
  - decline closes cleanly, preserving captured audio.
  - idempotency: repeat source_died does not re-arm/re-emit; a response resolves only
    its identified offer, including across later offers; a deliberate switch to the
    current source is a no-op.
  - deliberate switch: same session, two segments, user_switch reasons.
"""
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from escuchito_core.db import open_db
from escuchito_core.pipeline import segments
from escuchito_core.pipeline.failover import GRACE_S_DEFAULT, FailoverEngine
from escuchito_core.pipeline.publish import publish_session
from escuchito_core.pipeline.sessions import SessionEngine, Thresholds, open_session_row

BASE = datetime(2026, 7, 14, 9, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    """A hand-advanced clock, callable so it drops straight into the injected ``now``
    seam of both engines. No sleeps anywhere."""

    def __init__(self, start: datetime):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> "FakeClock":
        self.t = self.t + timedelta(seconds=seconds)
        return self


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.path = str(root / "state.db")
        self.out_dir = root / "vault" / "transcripts"
        self.staging = root / "appsupport" / "staging"
        self.conn = open_db(self.path)
        self.clock = FakeClock(BASE)
        self.eng = SessionEngine(self.conn, self.clock, Thresholds())
        self.fo = FailoverEngine(self.conn, self.clock, grace_s=25.0)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # -- readers --------------------------------------------------------------

    def _session(self, sid):
        return self.conn.execute(
            "SELECT * FROM sessions WHERE id=?", (sid,)
        ).fetchone()

    def _segments(self, sid):
        return self.conn.execute(
            "SELECT * FROM segments WHERE session_id=? ORDER BY seq", (sid,)
        ).fetchall()

    def _session_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]

    def _events(self, kind):
        return self.conn.execute(
            "SELECT * FROM events WHERE kind=? ORDER BY id", (kind,)
        ).fetchall()

    def _bind(self, segment_id, engine=None):
        engine = self.fo if engine is None else engine
        generation = engine.bind_capture_link(segment_id)
        self.assertIsNotNone(generation)
        return generation

    def _source_died(self, segment_id):
        generation = self._bind(segment_id)
        return self.fo.source_died(segment_id, generation)

    def _arm_waiting(self, sid, segid):
        """Build the durable state immediately before accept, without using failover."""
        segments.stop_segment(
            self.conn, segid, "source_failed", self.clock(), 3.0
        )
        self.conn.execute(
            "UPDATE sessions SET live_state='waiting_source', idle_close_at=?, "
            "mute_end_at=NULL, updated_at=? WHERE id=?",
            (
                (self.clock() + timedelta(seconds=25)).isoformat(),
                self.clock().isoformat(),
                sid,
            ),
        )


class OfferTests(_Base):
    def test_source_death_emits_offer_within_grace_and_holds_session(self):
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)  # 30 s of omi audio, then the device dies mid-sentence
        died = BASE + timedelta(seconds=30)

        out = self._source_died(seg0)

        self.assertEqual(out, sid)
        row = self._session(sid)
        self.assertEqual(row["status"], "open")                 # not ended: held open
        self.assertEqual(row["live_state"], "waiting_source")   # awaiting the decision
        # the offer event exists and lands within the 25 s grace window
        events = self._events("failover_offer")
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0]["payload"])["dead_segment_id"], seg0)
        deadline = datetime.fromisoformat(row["idle_close_at"])
        self.assertEqual(deadline, died + timedelta(seconds=25))
        self.assertLessEqual((deadline - died).total_seconds(), GRACE_S_DEFAULT)
        # the dead segment was stopped and its audio preserved (captured, not discarded)
        seg = self._segments(sid)[0]
        self.assertEqual(seg["id"], seg0)
        self.assertEqual(seg["status"], "captured")
        self.assertEqual(seg["end_reason"], "source_failed")

    def test_no_open_session_is_a_noop(self):
        self.assertIsNone(self.fo.source_died(999, "not-bound"))
        self.assertEqual(len(self._events("failover_offer")), 0)

    def test_source_death_requires_segment_and_generation_identity(self):
        with self.assertRaises(TypeError):
            self.fo.source_died()
        with self.assertRaises(TypeError):
            self.fo.source_died(1)

    def test_resolution_requires_dead_segment_identity(self):
        with self.assertRaises(TypeError):
            self.fo.accept_failover()
        with self.assertRaises(TypeError):
            self.fo.decline_failover()

    def test_correct_segment_with_wrong_or_missing_generation_is_ignored(self):
        sid, seg0 = self.eng.start("omi", "live")
        generation = self._bind(seg0)

        self.assertIsNone(self.fo.source_died(seg0, "wrong-generation"))
        self.assertIsNone(self.fo.source_died(seg0, None))
        self.assertEqual(self._session(sid)["live_state"], "capturing")
        self.assertEqual(self._segments(sid)[0]["status"], "recording")
        self.assertEqual(self._events("failover_offer"), [])

        self.assertEqual(self.fo.source_died(seg0, generation), sid)

    def test_repeat_death_does_not_rearm_or_reemit(self):
        _, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        generation = self._bind(seg0)
        self.fo.source_died(seg0, generation)
        first_deadline = self._session(1)["idle_close_at"]
        self.clock.advance(10)  # a second, spurious death signal 10 s later
        self.assertIsNone(
            self.fo.source_died(seg0, generation)
        )  # no recorder: no-op
        # deadline unchanged (not pushed out) and no second offer emitted
        self.assertEqual(self._session(1)["idle_close_at"], first_deadline)
        self.assertEqual(len(self._events("failover_offer")), 1)


class AcceptSATG2Tests(_Base):
    def test_sat_g2_accept_one_session_two_segments_source_boundary_continuous(self):
        """SAT-G2 (fail-on-revert regression). Omi session, source dies mid-sentence,
        accept within grace -> ONE session, TWO segments; published transcript has a
        ``[SOURCE mic]`` boundary and a continuous rebased timeline (segment two
        continues at 0:00:30, not reset to 0). Pins the same-session continuation: if
        accept were reverted to open a NEW session, session_count would be 2 and the
        [SOURCE] boundary would vanish."""
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(seg0)
        self.clock.advance(5)  # user reacts 5 s in, well inside the 25 s grace
        res = self.fo.accept_failover(seg0, "mic")

        self.assertIsNotNone(res)
        sid2, seg1 = res
        self.assertEqual(sid2, sid)                 # SAME session
        self.assertEqual(self._session_count(), 1)  # exactly one session
        segs = self._segments(sid)
        self.assertEqual(len(segs), 2)              # two segments
        self.assertEqual(segs[0]["source"], "omi")
        self.assertEqual(segs[1]["source"], "mic")
        self.assertEqual(segs[1]["start_reason"], "failover_accept")
        self.assertEqual(self._session(sid)["live_state"], "capturing")
        self.assertIsNone(self._session(sid)["idle_close_at"])  # grace cleared

        # Simulate the ASR pipeline finishing both segments, then close+publish and
        # assert the SAT-G2 structure "sans UI" (publish renders the [SOURCE] boundary).
        self.conn.execute(
            "UPDATE segments SET status='transcribed', duration_s=30.0, ended_at=?, "
            "asr_segments=? WHERE id=?",
            ((BASE + timedelta(seconds=30)).isoformat(),
             '[[0,10,"before the device died","es"]]', seg0),
        )
        self.conn.execute(
            "UPDATE segments SET status='transcribed', duration_s=20.0, ended_at=?, "
            "asr_segments=? WHERE id=?",
            ((BASE + timedelta(seconds=55)).isoformat(),
             '[[0,10,"continued on the mic","es"]]', seg1),
        )
        self.conn.execute(
            "UPDATE sessions SET status='ended', ended_at=?, live_state=NULL WHERE id=?",
            ((BASE + timedelta(seconds=55)).isoformat(), sid),
        )
        res = publish_session(self.conn, sid, self.out_dir, self.staging, now=BASE)

        self.assertTrue(res.path.exists())
        # exactly one published transcript file in the vault dir
        self.assertEqual([p.name for p in self.out_dir.iterdir()], [res.path.name])
        content = res.path.read_text(encoding="utf-8")
        self.assertIn("[SOURCE mic]", content)          # boundary at the switch
        self.assertNotIn("[PAUSED]", content)           # seamless, no wall-clock break
        self.assertIn("segments: 2", content)
        self.assertIn("sources: [omi, mic]", content)
        self.assertIn("] before the device died", content)
        # second segment continues on the rebased clock at 30 s, NOT reset to 0
        self.assertIn("[0:00:30 - 0:00:40] continued on the mic", content)

    def test_accept_writes_the_continuation_media_inside_its_own_transaction(self):
        """FR-58 at the failover seam, and the reason it is not only about adoption.

        The continuation's media used to be written by the CALLER, in a separate
        autocommit UPDATE after this method had already committed. A crash in that
        window left a 'recording' continuation with media_path NULL; reattach finalizes
        that to 'captured' and the worker then fails it with "no media_path on captured
        segment" while the continuation's audio sits on disk referenced by nothing.
        Reproduced 2026-07-28.

        Asserted against the ENGINE directly, with no controller present, because that
        is the whole point: the media has to be durable by the time this returns, not by
        the time some caller gets around to a second statement.
        """
        _, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(seg0)
        self.clock.advance(5)

        accepted = self.fo.accept_failover(
            seg0, "mic", media=segments.SegmentMedia("/tmp/continuation.wav")
        )

        self.assertIsNotNone(accepted)
        _session_id, segment_id = accepted
        row = self.conn.execute(
            "SELECT status, media_path, media_format FROM segments WHERE id=?",
            (segment_id,),
        ).fetchone()
        self.assertEqual(row["status"], "recording")
        self.assertEqual(row["media_path"], "/tmp/continuation.wav")
        self.assertEqual(row["media_format"], "wav")

    def test_accept_is_idempotent_after_resolution(self):
        _, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(seg0)
        self.clock.advance(5)
        first = self.fo.accept_failover(seg0, "mic")
        self.assertIsNotNone(first)
        # a re-dispatched accept (command-bus reclaim) is a no-op: no third segment
        self.assertIsNone(self.fo.accept_failover(seg0, "mic"))
        self.assertEqual(len(self._segments(1)), 2)

    def test_redispatched_accept_does_not_resolve_a_later_offer(self):
        sid, first_dead_segment = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(first_dead_segment)
        self.clock.advance(5)
        accepted = self.fo.accept_failover(first_dead_segment, "mic")
        self.assertIsNotNone(accepted)
        _, mic_segment = accepted

        self.clock.advance(60)
        self._source_died(mic_segment)
        offers = self._events("failover_offer")
        self.assertEqual(len(offers), 2)
        self.assertEqual(
            json.loads(offers[1]["payload"])["dead_segment_id"], mic_segment
        )
        second_deadline = self._session(sid)["idle_close_at"]

        self.assertIsNone(self.fo.accept_failover(first_dead_segment, "mic"))
        segs = self._segments(sid)
        self.assertEqual(len(segs), 2)
        self.assertEqual(
            [seg["status"] for seg in segs], ["captured", "captured"]
        )
        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "waiting_source")
        self.assertEqual(row["idle_close_at"], second_deadline)

    def test_delayed_previous_link_generation_cannot_stop_reconnected_omi(self):
        # A delayed callback can look up the replacement segment id at dispatch time.
        # Its closed-over generation must still identify the old link and fail.
        sid, old_omi = self.eng.start("omi", "live")
        self.clock.advance(30)
        old_generation = self._bind(old_omi)
        self.fo.source_died(old_omi, old_generation)
        self.clock.advance(5)
        accepted = self.fo.accept_failover(old_omi, "omi")
        self.assertIsNotNone(accepted)
        _, new_omi = accepted
        new_generation = self._bind(new_omi)
        self.assertEqual(self._session(sid)["live_state"], "capturing")

        self.clock.advance(3)
        self.assertIsNone(self.fo.source_died(new_omi, old_generation))

        row = self._session(sid)
        self.assertEqual(row["live_state"], "capturing")    # still live
        self.assertIsNone(row["idle_close_at"])             # grace NOT re-armed
        segs = self._segments(sid)
        self.assertEqual(len(segs), 2)                      # no extra segment
        live = [s for s in segs if s["status"] == "recording"]
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0]["id"], new_omi)
        self.assertEqual(live[0]["source"], "omi")
        self.assertEqual(len(self._events("failover_offer")), 1)  # no second offer
        self.assertEqual(self.fo.source_died(new_omi, new_generation), sid)

    def test_late_accept_past_grace_does_not_resume_and_closes_cleanly(self):
        # Accepting AFTER the 25 s deadline (before the expiry sweep ticks) must not
        # revive the session; it resolves as the expiry it is, closed cleanly with the
        # captured audio preserved, so the outcome never depends on sweep timing.
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(seg0)
        self.clock.advance(26)  # past the 25 s grace

        self.assertIsNone(self.fo.accept_failover(seg0, "mic"))
        row = self._session(sid)
        self.assertIn(row["status"], ("ended", "void"))
        self.assertNotEqual(row["live_state"], "capturing")
        # no mic continuation segment was opened; the captured omi audio survives
        self.assertEqual(len(self._segments(sid)), 1)


class ExpiryDeclineTests(_Base):
    def test_grace_expiry_closes_cleanly_preserving_audio(self):
        """Fail-on-revert regression for the never-lose-audio default: no response,
        grace expires -> session closed cleanly ('ended'), the captured omi segment
        preserved, and NO mic segment silently added."""
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(seg0)

        # before the deadline: nothing expires
        self.clock.advance(20)  # t=50 s, deadline is t=55 s
        self.assertEqual(self.fo.expire_offers(), [])
        self.assertEqual(self._session(sid)["status"], "open")

        # past the deadline: closed cleanly
        self.clock.advance(10)  # t=60 s > 55 s deadline
        closed = self.fo.expire_offers()
        self.assertEqual(closed, [sid])
        row = self._session(sid)
        self.assertEqual(row["status"], "ended")     # cleanly ended, not void
        self.assertIsNone(row["live_state"])
        segs = self._segments(sid)
        self.assertEqual(len(segs), 1)               # NO mic segment silently added
        self.assertEqual(segs[0]["id"], seg0)
        self.assertEqual(segs[0]["status"], "captured")  # already-captured audio kept

    def test_decline_closes_cleanly_preserving_audio(self):
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(seg0)
        self.clock.advance(5)

        status = self.fo.decline_failover(seg0)

        self.assertEqual(status, "ended")
        self.assertEqual(self._session(sid)["status"], "ended")
        segs = self._segments(sid)
        self.assertEqual(len(segs), 1)                   # no mic segment added
        self.assertEqual(segs[0]["status"], "captured")  # captured audio preserved
        # a re-dispatched decline is a no-op
        self.assertIsNone(self.fo.decline_failover(seg0))

    def test_redispatched_decline_does_not_resolve_a_later_offer(self):
        sid, first_dead_segment = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(first_dead_segment)
        self.clock.advance(5)
        accepted = self.fo.accept_failover(first_dead_segment, "mic")
        self.assertIsNotNone(accepted)
        _, mic_segment = accepted

        self.clock.advance(60)
        self._source_died(mic_segment)
        offers = self._events("failover_offer")
        self.assertEqual(len(offers), 2)
        self.assertEqual(
            json.loads(offers[1]["payload"])["dead_segment_id"], mic_segment
        )
        second_deadline = self._session(sid)["idle_close_at"]

        self.assertIsNone(self.fo.decline_failover(first_dead_segment))
        self.assertEqual(len(self._segments(sid)), 2)
        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "waiting_source")
        self.assertEqual(row["idle_close_at"], second_deadline)

    def test_micro_only_capture_voids_on_decline(self):
        # A sub-viable (<3 s) omi blip that then dies has nothing viable: closing the
        # session micro-voids it (the uniform micro-discard exception), not 'ended'.
        _, seg0 = self.eng.start("omi", "live")
        self.clock.advance(1)  # 1 s < 3 s min_viable
        self._source_died(seg0)
        self.assertEqual(self.fo.decline_failover(seg0), "void")


class TransactionRegressionTests(_Base):
    def test_source_death_crash_after_segment_stop_rolls_back_every_write(self):
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        generation = self._bind(seg0)
        real_stop = segments.stop_segment

        def stop_then_crash(*args, **kwargs):
            real_stop(*args, **kwargs)
            raise RuntimeError("simulated crash after segment stop")

        with mock.patch(
            "escuchito_core.pipeline.failover.segments.stop_segment",
            side_effect=stop_then_crash,
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                self.fo.source_died(seg0, generation)

        row = self._session(sid)
        seg = self._segments(sid)[0]
        self.assertEqual(row["live_state"], "capturing")
        self.assertIsNone(row["idle_close_at"])
        self.assertEqual(seg["status"], "recording")
        self.assertIsNone(seg["ended_at"])
        self.assertEqual(self._events("failover_offer"), [])
        self.assertFalse(self.conn.in_transaction)

    def test_deliberate_switch_crash_rolls_back_stop_and_successor_insert(self):
        sid, seg0 = self.eng.start("mic", "live")
        self.clock.advance(30)
        real_start = segments.start_segment

        def start_then_crash(*args, **kwargs):
            real_start(*args, **kwargs)
            raise RuntimeError("simulated crash after switch insert")

        with mock.patch(
            "escuchito_core.pipeline.failover.segments.start_segment",
            side_effect=start_then_crash,
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                self.fo.deliberate_switch("omi")

        segs = self._segments(sid)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["id"], seg0)
        self.assertEqual(segs[0]["status"], "recording")
        self.assertIsNone(segs[0]["ended_at"])
        self.assertEqual(self._session(sid)["live_state"], "capturing")
        self.assertFalse(self.conn.in_transaction)

    def test_decline_crash_after_finalization_rolls_back_close(self):
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(seg0)
        real_close = self.fo.sessions.close_session

        def close_then_crash(*args, **kwargs):
            real_close(*args, **kwargs)
            raise RuntimeError("simulated crash after decline finalization")

        with mock.patch.object(
            self.fo.sessions, "close_session", side_effect=close_then_crash
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                self.fo.decline_failover(seg0)

        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "waiting_source")
        self.assertIsNotNone(row["idle_close_at"])
        self.assertFalse(self.conn.in_transaction)

    def test_expiry_crash_after_finalization_rolls_back_per_session_close(self):
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._source_died(seg0)
        self.clock.advance(30)
        real_close = self.fo.sessions.close_session

        def close_then_crash(*args, **kwargs):
            real_close(*args, **kwargs)
            raise RuntimeError("simulated crash after expiry finalization")

        with mock.patch.object(
            self.fo.sessions, "close_session", side_effect=close_then_crash
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                self.fo.expire_offers()

        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "waiting_source")
        self.assertIsNotNone(row["idle_close_at"])
        self.assertFalse(self.conn.in_transaction)

    def test_accept_crash_after_insert_rolls_back_then_sweep_cannot_kill_retry(self):
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._arm_waiting(sid, seg0)
        original_deadline = self._session(sid)["idle_close_at"]
        real_start = segments.start_segment

        def start_then_crash(*args, **kwargs):
            real_start(*args, **kwargs)
            raise RuntimeError("simulated crash after continuation insert")

        with mock.patch(
            "escuchito_core.pipeline.failover.segments.start_segment",
            side_effect=start_then_crash,
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                self.fo.accept_failover(seg0, "mic")

        self.assertEqual(self._session(sid)["live_state"], "waiting_source")
        self.assertEqual(self._session(sid)["idle_close_at"], original_deadline)
        self.assertEqual(len(self._segments(sid)), 1)
        self.assertFalse(self.conn.in_transaction)

        accepted = self.fo.accept_failover(seg0, "mic")
        self.assertIsNotNone(accepted)
        _, live_segment = accepted
        self.clock.advance(30)
        self.assertEqual(self.fo.expire_offers(), [])
        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "capturing")
        self.assertIsNone(row["idle_close_at"])
        live = segments.recording_segment(self.conn, sid)
        self.assertIsNotNone(live)
        self.assertEqual(live["id"], live_segment)

    def test_accept_and_expiry_interleave_to_one_serial_outcome(self):
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._arm_waiting(sid, seg0)
        self.clock.advance(20)

        accept_read = threading.Event()
        expiry_finished = threading.Event()

        class CoordinatedConnection:
            def __init__(self, conn):
                self._conn = conn
                self.transaction_active = False

            def execute(self, sql, parameters=()):
                if sql == "BEGIN IMMEDIATE":
                    self.transaction_active = True
                cur = self._conn.execute(sql, parameters)
                if (
                    "SELECT * FROM sessions" in sql
                    and "live_state='waiting_source'" in sql
                ):
                    accept_read.set()
                    if not self.transaction_active:
                        if not expiry_finished.wait(5):
                            raise AssertionError("expiry did not complete")
                if sql in ("COMMIT", "ROLLBACK"):
                    self.transaction_active = False
                return cur

            def __getattr__(self, name):
                return getattr(self._conn, name)

        accept_conn = CoordinatedConnection(self.conn)
        accept_engine = FailoverEngine(accept_conn, self.clock, grace_s=25.0)
        expiry_result = []
        expiry_errors = []

        def run_expiry():
            other = open_db(self.path)
            try:
                if not accept_read.wait(5):
                    raise AssertionError("accept did not read the offer")
                self.clock.advance(10)
                engine = FailoverEngine(other, self.clock, grace_s=25.0)
                expiry_result.extend(engine.expire_offers())
            except BaseException as exc:
                expiry_errors.append(exc)
            finally:
                other.close()
                expiry_finished.set()

        thread = threading.Thread(target=run_expiry)
        thread.start()
        accepted = accept_engine.accept_failover(seg0, "mic")
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(expiry_errors, [])

        self.assertIsNotNone(accepted)
        self.assertEqual(expiry_result, [])
        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "capturing")
        self.assertIsNone(row["idle_close_at"])
        self.assertIsNotNone(segments.recording_segment(self.conn, sid))

    def test_session_sweep_cannot_close_successfully_accepted_failover(self):
        sid, seg0 = self.eng.start("omi", "live")
        self.clock.advance(30)
        self._arm_waiting(sid, seg0)
        self.clock.advance(24)

        accept_updated = threading.Event()
        sweep_selected = threading.Event()
        accept_finished = threading.Event()

        class AcceptConnection:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, parameters=()):
                cur = self._conn.execute(sql, parameters)
                if sql.startswith(
                    "UPDATE sessions SET live_state='capturing', idle_close_at=NULL"
                ):
                    accept_updated.set()
                    if not sweep_selected.wait(5):
                        raise AssertionError("session sweep did not select")
                return cur

            def __getattr__(self, name):
                return getattr(self._conn, name)

        class SweepCursor:
            def __init__(self, cursor):
                self._cursor = cursor

            def fetchall(self):
                rows = self._cursor.fetchall()
                sweep_selected.set()
                if not accept_finished.wait(5):
                    raise AssertionError("accept did not commit")
                return rows

            def __getattr__(self, name):
                return getattr(self._cursor, name)

        class SweepConnection:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, parameters=()):
                cur = self._conn.execute(sql, parameters)
                if sql.startswith("SELECT id, idle_close_at FROM sessions"):
                    return SweepCursor(cur)
                return cur

            def __getattr__(self, name):
                return getattr(self._conn, name)

        accept_engine = FailoverEngine(
            AcceptConnection(self.conn), self.clock, grace_s=25.0
        )
        swept = []
        sweep_errors = []

        def run_sweep():
            try:
                if not accept_updated.wait(5):
                    raise AssertionError("accept did not update")
                self.clock.advance(2)
                other = open_db(self.path)
                try:
                    engine = SessionEngine(
                        SweepConnection(other), self.clock, Thresholds()
                    )
                    swept.extend(engine.sweep())
                finally:
                    other.close()
            except BaseException as exc:
                sweep_errors.append(exc)

        thread = threading.Thread(target=run_sweep)
        thread.start()
        try:
            accepted = accept_engine.accept_failover(seg0, "mic")
        finally:
            accept_finished.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())

        self.assertEqual(sweep_errors, [])
        self.assertIsNotNone(accepted)
        self.assertEqual(swept, [])
        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "capturing")
        self.assertIsNone(row["idle_close_at"])
        self.assertIsNotNone(segments.recording_segment(self.conn, sid))


class DeliberateSwitchTests(_Base):
    def test_switch_same_session_two_segments_user_switch(self):
        sid, seg0 = self.eng.start("mic", "live")
        self.clock.advance(60)
        res = self.fo.deliberate_switch("omi")

        self.assertIsNotNone(res)
        sid2, seg1 = res
        self.assertEqual(sid2, sid)                 # same session, seamless
        self.assertEqual(self._session_count(), 1)
        segs = self._segments(sid)
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["source"], "mic")
        self.assertEqual(segs[0]["end_reason"], "user_switch")
        self.assertEqual(segs[1]["source"], "omi")
        self.assertEqual(segs[1]["start_reason"], "user_switch")
        self.assertEqual(segs[1]["status"], "recording")

    def test_switch_to_current_source_is_noop(self):
        sid, seg0 = self.eng.start("mic", "live")
        self.clock.advance(60)
        res = self.fo.deliberate_switch("mic")  # already on mic
        self.assertEqual(res, (sid, seg0))
        self.assertEqual(len(self._segments(sid)), 1)  # no spurious extra segment

    def test_switch_with_no_session_is_noop(self):
        self.assertIsNone(self.fo.deliberate_switch("omi"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

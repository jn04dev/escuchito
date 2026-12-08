"""Session/segment state-machine tests (plan task 14).

Stdlib unittest, no third-party deps (pytest is not an approved dependency). Time
is injected via a FakeClock the tests advance by hand, so there are no wall-clock
sleeps and every boundary is exact and deterministic.

Acceptance criteria covered (see the task):
  - rotation-never-ends-session: a rotation makes a new segment, same session id
  - a 104-minute continuous meeting replay yields exactly ONE session (many segs)
  - two back-to-back meetings past the thresholds yield exactly TWO sessions
  - 5-min mute-resume boundary (just-inside resumes, just-outside splits)
  - 15-min idle auto-close
  - micro-discard (segment and session level)
  - void
  - crash re-attach
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from escuchito_core.db import connect, open_db
from escuchito_core.pipeline import segments
from escuchito_core.pipeline.sessions import (
    MICRO_VOID,
    SessionEngine,
    Thresholds,
    open_session_row,
)

from . import _locks

# A fixed, timezone-aware base instant. Real thresholds (30/5/15 min) are used
# throughout; only the clock is faked.
BASE = datetime(2026, 7, 14, 9, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    """A hand-advanced clock. Callable so it drops straight into SessionEngine's
    injected ``now`` seam; no sleeps anywhere."""

    def __init__(self, start: datetime):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> "FakeClock":
        self.t = self.t + timedelta(seconds=seconds)
        return self

    def at(self, seconds: float) -> None:
        self.t = BASE + timedelta(seconds=seconds)


class SessionEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "state.db")
        self.conn = open_db(self.path)
        self.clock = FakeClock(BASE)
        self.eng = SessionEngine(self.conn, self.clock, Thresholds())

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # -- small readers ---------------------------------------------------------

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

    # -- rotation --------------------------------------------------------------

    def test_rotation_never_ends_session(self):
        sid, seg0 = self.eng.start(source="mic")
        self.clock.advance(30 * 60)  # reach the rotation interval exactly
        new_seg = self.eng.rotate_if_due()

        self.assertIsNotNone(new_seg)
        self.assertNotEqual(new_seg, seg0)
        # SAME session, still open
        self.assertEqual(self._session_count(), 1)
        self.assertEqual(self._session(sid)["status"], "open")
        # two segments, the rotated-out one captured with end_reason='rotation',
        # the new one recording with start_reason='rotation'
        segs = self._segments(sid)
        self.assertEqual([s["seq"] for s in segs], [0, 1])
        self.assertEqual(segs[0]["status"], "captured")
        self.assertEqual(segs[0]["end_reason"], "rotation")
        self.assertEqual(segs[1]["status"], "recording")
        self.assertEqual(segs[1]["start_reason"], "rotation")

    def test_rotate_not_due_before_interval_is_noop(self):
        sid, _ = self.eng.start()
        self.clock.advance(30 * 60 - 1)  # one second short
        self.assertIsNone(self.eng.rotate_if_due())
        self.assertEqual(len(self._segments(sid)), 1)

    def test_104_minute_meeting_is_one_session(self):
        # A continuous 104-minute meeting, driven minute by minute. Rotation caps
        # segments at 30 min; idle-sweep must never fire while recording.
        sid, _ = self.eng.start(source="mic")
        for _ in range(104):
            self.clock.advance(60)
            self.eng.rotate_if_due()
            self.eng.sweep()  # proves an actively-recording session is never swept

        self.assertEqual(self._session_count(), 1)
        self.assertEqual(self._session(sid)["status"], "open")
        # rotations at 30, 60, 90 min -> 4 segments (seq 0..3), last still recording
        segs = self._segments(sid)
        self.assertEqual([s["seq"] for s in segs], [0, 1, 2, 3])
        self.assertEqual([s["status"] for s in segs[:3]], ["captured"] * 3)
        self.assertEqual(segs[3]["status"], "recording")

    # -- back-to-back sessions -------------------------------------------------

    def test_two_back_to_back_meetings_are_two_sessions(self):
        # Meeting 1, then a deliberate stop, then a gap larger than BOTH the
        # mute-resume (5 min) and idle-close (15 min) windows, then meeting 2.
        sid1, _ = self.eng.start()
        self.clock.advance(10 * 60)  # 10 min of meeting 1
        self.eng.deliberate_stop()   # muted; idle_close_at = +15 min

        self.clock.advance(20 * 60)  # 20-min gap (> 5 and > 15)
        self.eng.sweep()             # the daemon's idle timer closes meeting 1
        self.assertEqual(self._session(sid1)["status"], "ended")

        sid2, _ = self.eng.start()   # a fresh start opens meeting 2
        self.assertNotEqual(sid2, sid1)
        self.assertEqual(self._session_count(), 2)
        self.assertEqual(self._session(sid2)["status"], "open")

    # -- mute-resume boundary --------------------------------------------------

    def test_mute_resume_just_inside_resumes_same_session(self):
        sid, seg0 = self.eng.start()
        self.clock.advance(10 * 60)
        self.eng.deliberate_stop()   # mute_end_at = stop + 5 min

        self.clock.advance(5 * 60 - 1)  # 4:59 after the stop, inside the window
        sid_r, seg_r = self.eng.start()

        self.assertEqual(sid_r, sid)          # SAME session
        self.assertNotEqual(seg_r, seg0)      # but a new segment
        self.assertEqual(self._session_count(), 1)
        segs = self._segments(sid)
        self.assertEqual([s["seq"] for s in segs], [0, 1])
        self.assertEqual(segs[1]["start_reason"], "reconnect")
        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "capturing")
        self.assertIsNone(row["mute_end_at"])  # window cleared on resume

    def test_mute_resume_just_outside_splits_into_new_session(self):
        sid1, _ = self.eng.start()
        self.clock.advance(10 * 60)
        self.eng.deliberate_stop()

        self.clock.advance(5 * 60 + 1)  # 5:01 after the stop, past the window
        sid2, _ = self.eng.start()

        self.assertNotEqual(sid2, sid1)
        self.assertEqual(self._session_count(), 2)
        self.assertEqual(self._session(sid1)["status"], "ended")  # stale one closed
        self.assertEqual(self._session(sid2)["status"], "open")

    # -- idle auto-close -------------------------------------------------------

    def test_idle_close_fires_only_after_15_min(self):
        sid, _ = self.eng.start()
        self.clock.advance(10 * 60)
        self.eng.deliberate_stop()   # idle_close_at = stop + 15 min

        self.clock.advance(15 * 60 - 1)  # 14:59 after the stop
        self.assertEqual(self.eng.sweep(), [])         # not yet
        self.assertEqual(self._session(sid)["status"], "open")

        self.clock.advance(2)            # cross 15:00
        self.assertEqual(self.eng.sweep(), [sid])      # now it closes
        self.assertEqual(self._session(sid)["status"], "ended")

    def test_sweep_never_closes_a_waiting_source_session_past_its_deadline(self):
        # Ownership boundary, added when sweep was narrowed to live_state='muted'.
        # `idle_close_at` carries BOTH the muted idle deadline and the waiting_source
        # failover grace deadline, but only FailoverEngine.expire_offers may act on
        # the latter. Nothing pinned that split: 'waiting_source' appeared in this
        # module only inside a comment, so a sweep that widened back to every open
        # session with a past deadline would go unnoticed here.
        #
        # This is load-bearing rather than cosmetic. expire_offers currently has no
        # timer driving it (it is one of the Wave-3 obligations, closed when the
        # daemon is wired), so if sweep silently reclaimed waiting_source it would
        # MASK that missing tick -- sessions would close, the hole would look fixed,
        # and the failover offer would never be properly expired.
        sid, _ = self.eng.start()
        self.clock.advance(10 * 60)
        self.eng.deliberate_stop()   # arms idle_close_at 15 min out
        deadline = self._session(sid)["idle_close_at"]
        self.conn.execute(
            "UPDATE sessions SET live_state='waiting_source' WHERE id=?", (sid,)
        )

        self.clock.advance(15 * 60 + 60)  # a full minute PAST the armed deadline

        self.assertEqual(self.eng.sweep(), [])
        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "waiting_source")
        self.assertEqual(row["idle_close_at"], deadline)  # untouched, still expirable

        # and the control: the SAME session, same past deadline, closes as soon as it
        # is muted again -- so the skip above is the live_state predicate doing the
        # work, not a stale or missing deadline.
        self.conn.execute(
            "UPDATE sessions SET live_state='muted' WHERE id=?", (sid,)
        )
        self.assertEqual(self.eng.sweep(), [sid])
        self.assertEqual(self._session(sid)["status"], "ended")

    # -- micro-discard ---------------------------------------------------------

    def test_micro_discard_segment_below_min_viable(self):
        # A sub-viable capture (1 s, floor is 3 s) discards rather than captures.
        sid, seg0 = self.eng.start()
        self.clock.advance(1)  # 1 second
        self.eng.deliberate_stop()

        segs = self._segments(sid)
        self.assertEqual(segs[0]["status"], "discarded")
        # the session itself stays open (muted) after a deliberate stop
        self.assertEqual(self._session(sid)["status"], "open")

    def test_micro_discard_session_voids_when_nothing_viable(self):
        # Closing a session whose only segment was a blip yields 'void', not
        # 'ended', with a distinguishing error note.
        sid, _ = self.eng.start()
        self.clock.advance(1)
        status = self.eng.close_session()

        self.assertEqual(status, "void")
        row = self._session(sid)
        self.assertEqual(row["status"], "void")
        # system micro-void is marked by the reserved sentinel, not prose, so it is
        # unambiguously distinguishable from a caller-supplied user void reason.
        self.assertEqual(row["error"], MICRO_VOID)
        self.assertEqual(self._segments(sid)[0]["status"], "discarded")

    def test_viable_session_closes_ended(self):
        # Control for the micro-discard test: a real-length capture ends normally.
        sid, _ = self.eng.start()
        self.clock.advance(60)
        status = self.eng.close_session()

        self.assertEqual(status, "ended")
        self.assertEqual(self._session(sid)["status"], "ended")
        self.assertEqual(self._segments(sid)[0]["status"], "captured")

    # -- void ------------------------------------------------------------------

    def test_void_invalidates_session_and_discards_inflight_segment(self):
        sid, seg0 = self.eng.start()
        self.clock.advance(10 * 60)  # a long, otherwise-viable capture
        self.eng.void(reason="user discarded")

        row = self._session(sid)
        self.assertEqual(row["status"], "void")
        self.assertEqual(row["error"], "user discarded")
        # even a long segment is thrown away by an explicit void
        self.assertEqual(self._segments(sid)[0]["status"], "discarded")
        # no open session remains
        self.assertIsNone(open_session_row(self.conn))

    # -- crash re-attach -------------------------------------------------------

    def test_crash_reattach_continues_same_session(self):
        # Meeting running, then the process "crashes" (nothing is closed). A fresh
        # engine on the same store re-attaches: the crashed segment is finalized and
        # the session stays open for continuation.
        sid, seg0 = self.eng.start(source="mic")
        self.clock.advance(5 * 60)  # 5 min captured before the crash

        # Restart: a new connection + engine sharing the same faked clock.
        conn2 = connect(self.path)
        eng2 = SessionEngine(conn2, self.clock, Thresholds())
        reattached = eng2.reattach(_locks.held())
        self.assertEqual(reattached, sid)

        crashed = conn2.execute(
            "SELECT * FROM segments WHERE id=?", (seg0,)
        ).fetchone()
        self.assertEqual(crashed["status"], "captured")     # audio preserved
        self.assertEqual(crashed["end_reason"], "crash")
        self.assertEqual(self._session(sid)["status"], "open")  # not ended

        # A resume within the window continues the SAME session with a new segment.
        self.clock.advance(60)
        sid_r, seg_r = eng2.start(source="mic")
        self.assertEqual(sid_r, sid)
        self.assertNotEqual(seg_r, seg0)
        segs = conn2.execute(
            "SELECT seq, status, start_reason FROM segments WHERE session_id=? "
            "ORDER BY seq",
            (sid,),
        ).fetchall()
        self.assertEqual([s["seq"] for s in segs], [0, 1])
        self.assertEqual(segs[1]["start_reason"], "reconnect")
        conn2.close()

    def test_reattach_finalizes_capturing_session_with_no_recording_segment(self):
        # OPEN + 'capturing' with NO recording segment is an unrecoverable half
        # transition: deliberate_stop and _open_new each run two autocommit
        # statements, so a hard kill between them leaves exactly this. It carries no
        # deadline, so reattach's idle_close branch cannot catch it, sweep() skips it
        # (not muted) and failover expiry skips it (not waiting_source): the session
        # stayed open forever and its meeting never published.
        sid, seg = self.eng.start("mic", "live")
        self.clock.advance(30)
        # simulate the crash window: the segment stopped but the session row did not
        # follow, leaving a capturing session with no recorder
        self.conn.execute(
            "UPDATE segments SET status='captured', ended_at=?, duration_s=30.0 "
            "WHERE id=?",
            ((BASE + timedelta(seconds=30)).isoformat(), seg),
        )
        row = self._session(sid)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "capturing")
        self.assertIsNone(row["idle_close_at"])

        self.clock.advance(60)
        self.assertEqual(self.eng.reattach(_locks.held()), sid)

        row = self._session(sid)
        self.assertIn(row["status"], ("ended", "void"))
        # the captured audio survives the finalize
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM segments WHERE session_id=? AND status='captured'",
                (sid,),
            ).fetchone()[0],
            1,
        )

    def test_reattach_noop_when_no_open_session(self):
        # Clean shutdown left nothing open: re-attach is a no-op.
        self.assertIsNone(self.eng.reattach(_locks.held()))

    def test_crash_reattach_long_gap_finalizes_not_resurrected(self):
        # A crash whose in-flight segment is older than the idle-close ceiling
        # (15 min) must FINALIZE the session, not resurrect it as resumable, and
        # must NOT stamp a wall-clock duration on the crashed segment.
        sid, seg0 = self.eng.start(source="mic")
        self.clock.advance(20 * 60)  # 20 min > 15-min idle ceiling; nothing ran

        conn2 = connect(self.path)
        eng2 = SessionEngine(conn2, self.clock, Thresholds())
        result = eng2.reattach(_locks.held())
        self.assertEqual(result, sid)

        # session is finalized (ended), not left open/resumable
        self.assertEqual(self._session(sid)["status"], "ended")
        self.assertIsNone(open_session_row(conn2))

        # crashed segment retained pending decode, but duration is NOT a wall-clock
        # lie (left NULL for the decoder to fill authoritatively later)
        crashed = conn2.execute(
            "SELECT status, duration_s, end_reason FROM segments WHERE id=?", (seg0,)
        ).fetchone()
        self.assertEqual(crashed["status"], "captured")
        self.assertIsNone(crashed["duration_s"])
        self.assertEqual(crashed["end_reason"], "crash")
        conn2.close()

    def test_within_ceiling_crash_reattach_leaves_duration_null(self):
        # Even the resumable (within-ceiling) crash path must not fabricate a
        # duration from wall-clock; the decoder owns duration_s.
        sid, seg0 = self.eng.start(source="mic")
        self.clock.advance(5 * 60)  # 5 min < 15-min ceiling -> re-arm

        conn2 = connect(self.path)
        eng2 = SessionEngine(conn2, self.clock, Thresholds())
        self.assertEqual(eng2.reattach(_locks.held()), sid)

        crashed = conn2.execute(
            "SELECT status, duration_s FROM segments WHERE id=?", (seg0,)
        ).fetchone()
        self.assertEqual(crashed["status"], "captured")
        self.assertIsNone(crashed["duration_s"])  # no wall-clock lie
        self.assertEqual(self._session(sid)["status"], "open")  # resumable
        conn2.close()

    def test_muted_crash_reattach_does_not_revive_expired_resume_window(self):
        # A session already MUTED at crash whose resume window has since expired must
        # NOT have its deadlines reset from the restart instant. Before the fix,
        # reattach re-armed both deadlines from now (gap_s=0 -> _enter_muted),
        # reviving the 5-min resume window and merging later audio into the old
        # session. It must instead preserve the persisted mute_end/idle_close so a
        # later start() correctly SPLITS into a new session.
        sid, _ = self.eng.start()
        self.clock.advance(60)          # 60 s viable capture
        self.eng.deliberate_stop()      # muted: mute_end=+5 min, idle_close=+15 min
        row_before = self._session(sid)
        mute_end_before = row_before["mute_end_at"]
        idle_close_before = row_before["idle_close_at"]

        # "crash", then restart 8 min after the stop: PAST mute_end (5), BEFORE
        # idle_close (15) -- i.e. the resume window has already expired.
        self.clock.advance(8 * 60)
        conn2 = connect(self.path)
        eng2 = SessionEngine(conn2, self.clock, Thresholds())
        self.assertEqual(eng2.reattach(_locks.held()), sid)

        # deadlines preserved verbatim (not reset from restart); still open + muted
        row_after = conn2.execute(
            "SELECT status, live_state, mute_end_at, idle_close_at FROM sessions WHERE id=?",
            (sid,),
        ).fetchone()
        self.assertEqual(row_after["status"], "open")
        self.assertEqual(row_after["live_state"], "muted")
        self.assertEqual(row_after["mute_end_at"], mute_end_before)
        self.assertEqual(row_after["idle_close_at"], idle_close_before)

        # a start now is PAST the (preserved) mute_end -> SPLITS into a new session,
        # it does NOT merge into the old one.
        self.clock.advance(1)
        sid2, _ = eng2.start()
        self.assertNotEqual(sid2, sid)
        self.assertEqual(self._session(sid)["status"], "ended")  # stale one closed
        self.assertEqual(self._session_count(), 2)
        conn2.close()

    def test_muted_crash_reattach_before_mute_end_still_resumes(self):
        # The control for the fix: a muted session reattached while STILL inside the
        # persisted resume window resumes the SAME session on the next start().
        sid, seg0 = self.eng.start()
        self.clock.advance(60)
        self.eng.deliberate_stop()      # muted at +60 s: mute_end = +5 min

        # "crash", restart 3 min after the stop: still inside the 5-min window
        self.clock.advance(3 * 60)
        conn2 = connect(self.path)
        eng2 = SessionEngine(conn2, self.clock, Thresholds())
        self.assertEqual(eng2.reattach(_locks.held()), sid)
        self.assertEqual(self._session(sid)["status"], "open")

        # a start still within the (preserved) window resumes the SAME session
        self.clock.advance(30)
        sid_r, seg_r = eng2.start()
        self.assertEqual(sid_r, sid)
        self.assertNotEqual(seg_r, seg0)
        self.assertEqual(self._session_count(), 1)
        self.assertEqual(self._session(sid)["status"], "open")
        conn2.close()

    # -- idempotency / terminal-status guards ----------------------------------

    def test_repeated_deliberate_stop_does_not_extend_idle_deadline(self):
        # A second (or third) deliberate stop while already muted must NOT push the
        # idle-close deadline out; the deadline stays anchored to the first stop.
        sid, _ = self.eng.start()
        self.clock.advance(60)
        self.eng.deliberate_stop()  # arms deadlines from here
        row1 = self._session(sid)
        first_idle = row1["idle_close_at"]
        first_mute = row1["mute_end_at"]
        first_updated = row1["updated_at"]

        self.clock.advance(60)
        self.eng.deliberate_stop()  # no recorder -> true no-op
        self.clock.advance(60)
        self.eng.deliberate_stop()  # still a no-op
        row2 = self._session(sid)
        self.assertEqual(row2["idle_close_at"], first_idle)
        self.assertEqual(row2["mute_end_at"], first_mute)
        self.assertEqual(row2["updated_at"], first_updated)
        self.assertEqual(row2["status"], "open")

    def test_close_session_twice_is_noop(self):
        # Re-running end on an already-ended session changes nothing (command-bus
        # idempotency: reclaim_inflight may re-dispatch end_session after a crash).
        sid, _ = self.eng.start()
        self.clock.advance(60)
        self.assertEqual(self.eng.close_session(sid), "ended")
        row1 = self._session(sid)

        self.clock.advance(60)
        self.assertEqual(self.eng.close_session(sid), "ended")  # no-op
        row2 = self._session(sid)
        self.assertEqual(row2["status"], "ended")
        self.assertEqual(row2["ended_at"], row1["ended_at"])
        self.assertEqual(row2["updated_at"], row1["updated_at"])

    def test_void_twice_is_noop(self):
        # Re-running void on an already-void session leaves status, timestamps, and
        # the original reason untouched.
        sid, _ = self.eng.start()
        self.clock.advance(60)
        self.eng.void(sid, reason="user discarded")
        row1 = self._session(sid)

        self.clock.advance(60)
        self.eng.void(sid, reason="second attempt should not overwrite")  # no-op
        row2 = self._session(sid)
        self.assertEqual(row2["status"], "void")
        self.assertEqual(row2["error"], "user discarded")
        self.assertEqual(row2["ended_at"], row1["ended_at"])
        self.assertEqual(row2["updated_at"], row1["updated_at"])

    def test_void_on_ended_session_is_noop(self):
        # Voiding an already-ended session must not flip it to void.
        sid, _ = self.eng.start()
        self.clock.advance(60)
        self.eng.close_session(sid)
        ended = self._session(sid)

        self.clock.advance(60)
        self.eng.void(sid, reason="too late")  # terminal guard -> no-op
        row = self._session(sid)
        self.assertEqual(row["status"], "ended")
        self.assertEqual(row["updated_at"], ended["updated_at"])
        self.assertIsNone(row["error"])

    def test_close_on_voided_session_does_not_resurrect_to_ended(self):
        # A session voided AFTER capturing a viable segment must NOT be resurrected
        # to 'ended' by a later close_session, even though a captured segment exists.
        sid, _ = self.eng.start()
        self.clock.advance(60)
        self.eng.deliberate_stop()  # seg0 captured (60s viable), session muted
        self.assertEqual(self._segments(sid)[0]["status"], "captured")

        self.eng.void(sid, reason="user discarded")
        self.assertEqual(self._session(sid)["status"], "void")

        self.clock.advance(60)
        # close_session sees a viable captured segment but must respect the terminal
        # guard and leave the session void.
        self.assertEqual(self.eng.close_session(sid), "void")
        self.assertEqual(self._session(sid)["status"], "void")

    def test_void_rejects_reserved_system_sentinel_reason(self):
        # A caller cannot smuggle the reserved micro-void sentinel in as a user
        # reason; it is rejected so user reasons never collide with system voids.
        sid, _ = self.eng.start()
        self.clock.advance(60)
        with self.assertRaises(ValueError):
            self.eng.void(sid, reason=MICRO_VOID)
        # session untouched by the rejected call
        self.assertEqual(self._session(sid)["status"], "open")

    # -- one-recording invariant across the state machine ----------------------

    def test_only_one_recording_segment_at_a_time(self):
        # The engine must always stop-then-start; at no point are two segments
        # recording. Exercise a start, rotate, stop, resume sequence and assert the
        # global recording count is never above one.
        self.eng.start()
        self.assertEqual(self._recording_count(), 1)
        self.clock.advance(30 * 60)
        self.eng.rotate_if_due()
        self.assertEqual(self._recording_count(), 1)
        self.eng.deliberate_stop()
        self.assertEqual(self._recording_count(), 0)
        self.clock.advance(60)
        self.eng.start()
        self.assertEqual(self._recording_count(), 1)

    def test_start_refuses_a_recording_segment_orphaned_outside_the_open_session(self):
        """The state FR-58's case table missed: one_recording is GLOBAL, but the check
        used to be scoped to the OPEN session.

        A 'recording' row can outlive its session (an inconsistent store, which is what
        crash recovery exists for). Scoped to the open session, start could not see it,
        so it fell through every case into _open_new -- which INSERTED the session row,
        then died on the global index with a bare `UNIQUE constraint failed:
        segments.status`, leaving a fresh empty session behind on every attempt. The
        orphan holds the global recording slot, so it bricks ALL capture until cleared;
        the refusal has to name it rather than surface as an index error.
        """
        self.conn.execute(
            "INSERT INTO sessions (uuid, kind, status, started_at, created_at, "
            "updated_at) VALUES ('orphan','offline','ended',?,?,?)",
            (self.clock().isoformat(),) * 3,
        )
        orphan_session = int(
            self.conn.execute("SELECT id FROM sessions WHERE uuid='orphan'").fetchone()[0]
        )
        self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, "
            "start_reason) VALUES (?,0,'omi_offline','recording',?,'offline_drain')",
            (orphan_session, self.clock().isoformat()),
        )
        before = self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]

        with self.assertRaises(RuntimeError) as caught:
            self.eng.start()

        message = str(caught.exception)
        self.assertIn("already recording", message)
        self.assertIn(str(orphan_session), message, "the refusal must name the session "
                      "holding the global slot; it is the only thing that unblocks it")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            before,
            "a refused start must not leave a stranded session behind",
        )

    def _recording_count(self):
        return self.conn.execute(
            "SELECT COUNT(*) FROM segments WHERE status='recording'"
        ).fetchone()[0]


if __name__ == "__main__":
    unittest.main()

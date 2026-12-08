"""Session state machine (plan task 14).

A session is a user-meaningful recording (one meeting). It owns an ordered run of
segments. This module drives the session through the frozen v1 lifecycle and
coordinates the segment primitives in segments.py.

State, mapped onto the frozen ``sessions`` columns:
  - status:      open -> ended | void   (plus published/failed, owned by later
                 pipeline tasks, not this state machine)
  - live_state:  'capturing' while a segment records, 'muted' while open with no
                 recording segment (after a deliberate stop or a crash re-attach)
  - mute_end_at: the deliberate-stop resume deadline. A start at/under it resumes
                 the SAME session; a start past it opens a NEW one.
  - idle_close_at: the auto-close deadline while open with no recording segment.
                 sweep() ends sessions that reach it.

Boundary model (the three windows and how they compose):
  - Rotation (default 30 min) is SEGMENT-ONLY: it caps the current segment and opens
    the next in the same session, never ending the session or changing its status. The
    LIVE mic path drives it from the capture controller (rotate_capture), which swaps
    the audio source in lockstep; rotate_if_due is the DB-only equivalent for a caller
    with no audio side. The sessions row is left untouched apart from an updated_at bump
    (rotate_if_due does the bump; rotate_capture does not).
  - Mute-resume (default 5 min): after deliberate_stop the session stays 'open' but
    'muted'. start() within the window resumes it (new segment, same id); past the
    window start() ends the muted session and opens a fresh one. There can be only
    one open session (one_open_session index), so the old one is always closed
    before the new one is inserted.
  - Idle auto-close (default 15 min): sweep() ends a muted session that is never
    resumed. Because 5 < 15, the ordering is: 0-5 min a start resumes, 5-15 min a
    start splits (new session) while no-start still waits, and at 15 min sweep
    closes it. While a segment is actively recording, idle_close_at is NULL, so an
    active session is never idle-closed no matter how long it runs (this is what
    makes a 104-minute meeting one session).

Micro-discard: a segment below min_viable_s stops as 'discarded' (see segments.py).
A session that ends with zero non-discarded segments is itself not viable; it is
recorded as status='void' (there is no session-level 'discarded' status in the
frozen schema) with the reserved system sentinel ``MICRO_VOID`` in ``error``,
distinguishing a system micro-void from an explicit user void (whose error is NULL
or a caller-supplied human-readable reason). The sentinel is a namespaced machine
token, not prose, so a user reason can never masquerade as one. NOTE: on any
status='void' row, ``error`` is a REASON/CAUSE, NOT a fault -- downstream
failure-detection keys on status='failed' and MUST exclude status='void'.

Assumptions NOT pinned by the plan (surfaced for review):
  - min_viable_s default = 3.0 s. The plan says "below a minimum viable length"
    without a number. 3 s kills true blips (a stray device tap, a second of
    silence) while keeping a short real utterance (e.g. a one-sentence tail after a
    rotation). It is a single, injectable constant, trivial to retune.
  - Resumed/continued segments use start_reason='reconnect' (continuation of an
    existing session), reserving 'user_start' for the first segment of a brand-new
    session.
  - A voided session's in-flight segment is discarded; already-captured segments
    are left as-is and excluded downstream by the publish projection skipping void
    sessions (per schema header). Per-segment teardown beyond the in-flight one is
    intentionally out of scope here.
  - Crash re-attach finalizes the crashed segment (end_reason='crash') WITHOUT
    inventing a duration (duration_s stays NULL; the decoder sets the real length),
    then either re-arms the session OPEN with fresh mute/idle deadlines (a
    within-ceiling crash, so a quick restart resumes the SAME meeting) or FINALIZES
    it (a beyond-ceiling crash, where the session would already have been
    idle-closed had the process stayed up). The staleness ceiling reuses
    idle_close_s (15 min), measured from the last instant capture is KNOWN alive:
    the persisted capture heartbeat when there is one for that exact segment, else
    the segment's started_at. See reattach() for the full rationale.

HEARTBEAT (recording-segment crash path, closed in task 18 Slice A unit 2). This
path used to measure staleness from started_at alone, so an immediate restart LATE
in an otherwise-healthy long segment (20 min in, past the 15-min ceiling but before
the 30-min rotation) read as stale and FINALIZED a meeting that was alive one second
earlier. capture.heartbeat now persists a last-frame timestamp bound to the segment
id, and reattach prefers it, so downtime is measured from when audio actually
stopped rather than from when the segment began. The conservative fallback is
unchanged and still correct when no heartbeat exists (a crash before the first
stamp, a heartbeat naming a different segment, or a corrupt record): such a segment
is judged by started_at exactly as before. The already-muted crash path never had
this limitation -- it preserves its persisted deadlines and defers the resume/split
decision to the next start()/sweep().
"""
from __future__ import annotations

import sqlite3
import uuid as _uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, List, Optional, Tuple

from . import segments
from .. import runtime as _runtime
from ..capture import heartbeat as _heartbeat
from ._timeutil import iso as _iso, now as _default_now, parse as _parse

# Structured, reserved sentinel written to sessions.error when the SYSTEM voids a
# session that captured nothing viable (micro-void). It is a machine token, not a
# human-readable reason, and is deliberately namespaced (double-underscore) so it
# cannot collide with any caller-supplied user void reason. IMPORTANT: on a
# status='void' row, ``error`` is a REASON/CAUSE (why the session was voided), NOT
# a fault. Downstream failure-detection must therefore key on status (e.g.
# status='failed'), and MUST exclude status='void' rows -- a micro-void or a
# user-void is an intentional discard, never an error condition.
MICRO_VOID = "__micro_void__"


@dataclass(frozen=True)
class Thresholds:
    """The four lifecycle windows, in seconds. Defaults are the plan's stated
    figures (rotation 30 min, mute-resume 5 min, idle-close 15 min) plus the
    documented micro-discard floor. Injectable so tests and future tuning do not
    edit code paths."""

    rotation_s: float = 30 * 60
    mute_window_s: float = 5 * 60
    idle_close_s: float = 15 * 60
    min_viable_s: float = 3.0


NowFn = Callable[[], datetime]


def open_session_row(conn):
    """The single open session, or None (one_open_session guarantees at most one)."""
    return conn.execute("SELECT * FROM sessions WHERE status='open'").fetchone()


class SessionEngine:
    """Drives session/segment lifecycle against one connection with an injected
    clock. All time reads go through ``self._now`` so a test can advance a fake
    clock instead of sleeping. The connection is opened in autocommit
    (isolation_level=None) by db.connect, so each statement here self-commits: the
    close-old-then-open-new ordering that respects one_open_session is therefore a
    true sequence of committed steps, not one deferred transaction."""

    def __init__(
        self,
        conn,
        now: Optional[NowFn] = None,
        thresholds: Optional[Thresholds] = None,
    ) -> None:
        self.conn = conn
        self._now: NowFn = now if now is not None else _default_now
        self.thresholds = thresholds if thresholds is not None else Thresholds()

    # -- helpers ---------------------------------------------------------------

    def _touch(self, session_id: int, now: datetime) -> None:
        self.conn.execute(
            "UPDATE sessions SET updated_at=? WHERE id=?", (_iso(now), session_id)
        )

    def _open_new(
        self,
        now: datetime,
        source: str,
        kind: str,
        start_reason: str,
        media: Optional[segments.SegmentMedia] = None,
    ) -> Tuple[int, int]:
        iso = _iso(now)
        cur = self.conn.execute(
            "INSERT INTO sessions "
            "(uuid, kind, status, live_state, started_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (_uuid.uuid4().hex, kind, "open", "capturing", iso, iso, iso),
        )
        session_id = int(cur.lastrowid)
        segment_id = segments.start_segment(
            self.conn, session_id, source, start_reason, now, media=media
        )
        return session_id, segment_id

    def _finalize(
        self,
        session_id: int,
        now: datetime,
        end_reason: str = "session_end",
    ) -> str:
        """End an open session: stop its recording segment (if any), then set
        status. A session with no surviving (non-discarded) segment is micro-void,
        not 'ended'. Returns the final status.

        Idempotent by the terminal-status guard: if the session is already terminal
        (ended/void/published/failed) this is a true no-op -- it early-returns the
        existing status without touching status, ended_at, or updated_at, and the
        finalize UPDATEs additionally carry ``AND status='open'`` so a lost race
        cannot re-stamp a terminal row. This upholds the command-bus idempotency
        contract (commands.reclaim_inflight: re-running stop/end must be a no-op)."""
        cur = self.conn.execute(
            "SELECT status FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        if cur is None:
            raise ValueError(f"_finalize: no session id={session_id!r}")
        if cur["status"] != "open":
            return str(cur["status"])
        rec = segments.recording_segment(self.conn, session_id)
        if rec is not None:
            segments.stop_segment(
                self.conn, rec["id"], end_reason, now, self.thresholds.min_viable_s
            )
        viable = self.conn.execute(
            "SELECT COUNT(*) FROM segments "
            "WHERE session_id=? AND status NOT IN ('discarded','gated')",
            (session_id,),
        ).fetchone()[0]
        iso = _iso(now)
        if viable == 0:
            self.conn.execute(
                "UPDATE sessions SET status='void', live_state=NULL, ended_at=?, "
                "idle_close_at=NULL, mute_end_at=NULL, "
                "error=?, updated_at=? WHERE id=? AND status='open'",
                (iso, MICRO_VOID, iso, session_id),
            )
            return "void"
        self.conn.execute(
            "UPDATE sessions SET status='ended', live_state=NULL, ended_at=?, "
            "idle_close_at=NULL, mute_end_at=NULL, updated_at=? "
            "WHERE id=? AND status='open'",
            (iso, iso, session_id),
        )
        return "ended"

    def _enter_muted(self, session_id: int, now: datetime) -> None:
        """Move an open session with no recording segment into the muted/waiting
        state, arming both deadlines from ``now``: the 5-min resume window and the
        15-min idle-close. Shared by deliberate_stop and crash re-attach."""
        iso = _iso(now)
        mute_end = _iso(now + timedelta(seconds=self.thresholds.mute_window_s))
        idle_close = _iso(now + timedelta(seconds=self.thresholds.idle_close_s))
        self.conn.execute(
            "UPDATE sessions SET live_state='muted', mute_end_at=?, idle_close_at=?, "
            "updated_at=? WHERE id=?",
            (mute_end, idle_close, iso, session_id),
        )

    # -- entry points ----------------------------------------------------------

    def start(
        self,
        source: str = "mic",
        kind: str = "live",
        start_reason: str = "user_start",
        media: Optional[segments.SegmentMedia] = None,
    ) -> Tuple[int, int]:
        """The unified "capture begins" entry (user pressed record, or voice
        detected). Returns (session_id, segment_id) for a segment THIS CALL CREATED.

        THE CONTRACT, spec FR-58: **start never returns a segment it did not create**,
        and writes the segment's media as it creates it. The rulings behind each case,
        and the six failed attempts that preceded them, are in FR-58; they are not
        restated here, because a docstring copy of a spec goes stale silently.

        The cases, exhaustive for a store with no orphaned recorder (see the RAISE):
          - no open session: open a new one and its first segment.
          - ANY segment recording, anywhere: RAISE.
          - open + no recorder, within mute_end_at: resume the SAME session with a new
            segment of the requested source, whatever source it used before.
          - open + no recorder, past mute_end_at or with none set: finalize the stale
            session, open a new one (one_open_session forces close-before-open). A
            waiting_source session and a zero-segment session both land here.
        """
        now = self._now()
        row = open_session_row(self.conn)

        # GLOBAL, not scoped to the open session. one_recording is a global partial
        # unique index, so a 'recording' row can outlive its session (an inconsistent
        # store, which is exactly what crash recovery exists for). Asking only the open
        # session missed it, and _open_new then died on the index with a bare
        # IntegrityError AFTER inserting the session row, stranding a fresh empty
        # session. Asking globally turns that into this refusal, which names the row
        # holding the slot -- and that row bricks all capture until it is cleared, so
        # saying which one it is matters more than anything else this error can say.
        rec = segments.recording_segment(self.conn)
        if rec is not None:
            raise RuntimeError(
                f"refusing to start {source!r} capture: segment {int(rec['id'])} "
                f"(source {str(rec['source'])!r}, session {int(rec['session_id'])}) is "
                f"already recording. start never hands back a segment it did not "
                f"create; stop the live capture first"
            )

        if row is None:
            return self._open_new(now, source, kind, start_reason, media)

        mute_end = _parse(row["mute_end_at"]) if row["mute_end_at"] else None
        if mute_end is not None and now <= mute_end:
            segment_id = segments.start_segment(
                self.conn, row["id"], source, "reconnect", now, media=media
            )
            self.conn.execute(
                "UPDATE sessions SET live_state='capturing', mute_end_at=NULL, "
                "idle_close_at=NULL, updated_at=? WHERE id=?",
                (_iso(now), row["id"]),
            )
            return int(row["id"]), segment_id

        # Past the resume window (or none set): the old session is stale. This is also
        # what unblocks a partially opened session -- a hard kill between the two
        # autocommit statements in _open_new leaves an open session with zero segments
        # and mute_end_at NULL, which _finalize micro-voids here so a retry proceeds.
        self._finalize(row["id"], now)
        return self._open_new(now, source, kind, start_reason, media)

    def rotation_due(self) -> Optional[sqlite3.Row]:
        """The current recording segment if it has reached the rotation interval,
        else None. Split out of ``rotate_if_due`` so a caller that must move audio in
        lockstep with the DB (the mic controller's ``rotate_capture``) can DECIDE
        without performing the DB-only rotation. Calling ``rotate_if_due`` from such a
        caller would cap the old segment and open the new one while the running
        capture source kept writing the OLD WAV, desyncing audio from the segment
        rows; the controller instead checks this predicate, closes the old WAV for its
        authoritative frame count, then drives the segment pair itself."""
        now = self._now()
        row = open_session_row(self.conn)
        if row is None:
            return None
        rec = segments.recording_segment(self.conn, row["id"])
        if rec is None:
            return None
        age = (now - _parse(rec["started_at"])).total_seconds()
        if age < self.thresholds.rotation_s:
            return None
        return rec

    def rotate_if_due(self) -> Optional[int]:
        """If the current recording segment has reached the rotation interval,
        rotate it (segment-only, seamless) and return the new segment id; else None.
        The session is untouched apart from an updated_at bump.

        DB-ONLY: length is taken from the wall clock, which is correct for a caller
        with no audio side (a headless rotation). The live mic path does NOT use this;
        it uses ``rotation_due`` + a controller-owned rotation that supplies the exact
        recorded frame count, because a WAV that is still being written cannot have its
        length read off the clock."""
        rec = self.rotation_due()
        if rec is None:
            return None
        now = self._now()
        session_id = int(rec["session_id"])
        new_id = segments.rotate(self.conn, session_id, now, self.thresholds.min_viable_s)
        self._touch(session_id, now)
        return new_id

    def deliberate_stop(self) -> None:
        """User stopped recording. Close the current segment (end_reason='user_stop',
        micro-discard applied) and hold the session OPEN in the muted state with the
        resume + idle deadlines armed. A start within the resume window continues
        this same session.

        Idempotent when already muted: if there is no recording segment (the session
        is already in the muted/waiting state from a prior stop), this is a no-op --
        it does NOT re-arm mute_end_at/idle_close_at. Re-arming on a repeat stop
        would let a caller push the idle-close deadline out indefinitely, defeating
        auto-close; the deadlines stay anchored to the ORIGINAL stop."""
        now = self._now()
        row = open_session_row(self.conn)
        if row is None:
            return
        rec = segments.recording_segment(self.conn, row["id"])
        if rec is None:
            return  # already muted / no recorder: do not push the deadlines
        segments.stop_segment(
            self.conn, rec["id"], "user_stop", now, self.thresholds.min_viable_s
        )
        self._enter_muted(row["id"], now)

    def close_session(self, session_id: Optional[int] = None) -> str:
        """Deliberately end a session now (the end_session command). Defaults to the
        open session. Returns the final status ('ended', or 'void' if nothing viable
        was captured)."""
        now = self._now()
        if session_id is None:
            row = open_session_row(self.conn)
            if row is None:
                return "ended"
            session_id = int(row["id"])
        return self._finalize(session_id, now)

    def void(self, session_id: Optional[int] = None, reason: Optional[str] = None) -> None:
        """Explicitly invalidate a session. Its in-flight recording segment is
        discarded (thrown away, not preserved) and the session is marked 'void'.
        Defaults to the open session.

        The optional ``reason`` is a caller-supplied, human-readable cause stored in
        sessions.error. It must NOT be the reserved system sentinel ``MICRO_VOID``
        (that token is namespaced to the system micro-void path); passing it raises
        ValueError so user reasons cannot masquerade as a system micro-void.

        Idempotent by the terminal-status guard: on an already-terminal session
        (ended/void/published/failed) this is a true no-op -- no discard, and the
        UPDATE carries ``AND status='open'`` so status, ended_at, updated_at, and
        error are all left untouched. A terminal session is never resurrected."""
        if reason == MICRO_VOID:
            raise ValueError(
                "void reason may not be the reserved system sentinel "
                f"{MICRO_VOID!r}; supply a human-readable reason or None"
            )
        now = self._now()
        if session_id is None:
            row = open_session_row(self.conn)
            if row is None:
                return
            session_id = int(row["id"])
        cur = self.conn.execute(
            "SELECT status FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        if cur is None or cur["status"] != "open":
            return  # gone or already terminal: no-op, do not re-stamp
        rec = segments.recording_segment(self.conn, session_id)
        if rec is not None:
            segments.discard_segment(self.conn, rec["id"], now, end_reason="user_stop")
        iso = _iso(now)
        self.conn.execute(
            "UPDATE sessions SET status='void', live_state=NULL, ended_at=?, "
            "idle_close_at=NULL, mute_end_at=NULL, error=?, updated_at=? "
            "WHERE id=? AND status='open'",
            (iso, reason, iso, session_id),
        )

    def sweep(self) -> List[int]:
        """Time-driven idle auto-close for muted sessions. ``idle_close_at`` also
        carries the grace deadline for ``waiting_source`` sessions, but those are
        owned and expired exclusively by ``FailoverEngine.expire_offers``. An
        actively recording session has no deadline and is never swept. Returns the
        closed muted-session ids. The daemon calls this on its timer tick."""
        now = self._now()
        rows = self.conn.execute(
            "SELECT id, idle_close_at FROM sessions "
            "WHERE status='open' AND live_state='muted' "
            "AND idle_close_at IS NOT NULL"
        ).fetchall()
        closed: List[int] = []
        for r in rows:
            if now >= _parse(r["idle_close_at"]):
                self._finalize(int(r["id"]), now, end_reason="silence_gap")
                closed.append(int(r["id"]))
        return closed

    def reattach(self, lock) -> Optional[int]:
        """Crash recovery for the session/segment layer, run once at daemon startup
        (the analogue of commands.reclaim_inflight). Requires the SUPERVISOR's held
        ``runtime.InstanceLock``: the open session it re-attaches or finalizes is only
        provably abandoned by a dead predecessor while no other supervisor is alive,
        and the supervisor is the role that owns session lifecycle. Passing the token
        makes that ordering a property of the call rather than of a docstring.
        Finalizes the crashed in-flight segment via
        ``segments.finalize_crashed`` (end_reason='crash', duration_s left NULL so
        the decoder sets the authoritative length -- NOT a wall-clock lie counting
        the dead time to restart). Returns the re-attached-or-finalized session id,
        or None if there was nothing open.

        Staleness ceiling. Whether the session is RE-ARMED (held open, muted, for a
        resume) or FINALIZED depends on how stale the crash is:
          - Within the ceiling: re-arm as a resumable muted session (fresh deadlines
            from now), so a quick restart continues the SAME meeting.
          - Beyond the ceiling: FINALIZE instead (status 'ended', or micro-void if
            nothing viable was captured). If the process had stayed up this long the
            session would already have been idle-closed, so resurrecting it as
            resumable would be wrong.

        Staleness proxy: the LAST INSTANT CAPTURE IS KNOWN ALIVE. That is the
        persisted ``capture.heartbeat`` when one exists for this exact segment, and
        the segment's ``started_at`` otherwise. Preferring the heartbeat is what
        makes a long healthy segment survive a quick restart; falling back to
        started_at keeps the old, conservative answer whenever the heartbeat is
        absent, stale-by-segment, or unreadable. If the session crashed while already
        muted (no recorder), the armed idle_close_at is the proxy instead.

        THRESHOLD CHOICE: the
        ceiling reuses the existing ``Thresholds.idle_close_s`` (15 min) rather than
        inventing a new constant -- it is exactly "the session would already have
        been idle-closed." The rotation-vs-ceiling tension this note used to carry
        (rotation 30 min against a 15-min ceiling, so a healthy 15-30 minute segment
        read as stale) is resolved by the heartbeat: elapsed is now measured from the
        last frame, not from the segment start, so a healthy long segment is only
        stale if capture really did stop 15 minutes ago.
        """
        _runtime.require_lock(lock, "session reattach", _runtime.SUPERVISOR)
        now = self._now()
        row = open_session_row(self.conn)
        if row is None:
            return None
        session_id = int(row["id"])
        rec = segments.recording_segment(self.conn, session_id)
        if rec is not None:
            # RECORDING-segment crash. Staleness is measured from the last instant
            # capture was known alive: the heartbeat for THIS segment if there is one,
            # else its started_at. Ceiling behaviour is otherwise unchanged: within the
            # ceiling, re-arm fresh muted deadlines from restart (a quick restart
            # resumes the SAME meeting); beyond it, finalize as if idle-close had run.
            alive_at = _heartbeat.last_frame_at(self.conn, int(rec["id"]))
            last_alive = _parse(alive_at) if alive_at else _parse(rec["started_at"])
            # A heartbeat from BEFORE the segment started cannot be about this capture
            # (a clock step, or a hand-edited store); never let it make the session look
            # older than its own segment.
            started = _parse(rec["started_at"])
            if last_alive < started:
                last_alive = started
            gap_s = (now - last_alive).total_seconds()
            # crash-safe finalize: preserve the audio, do NOT invent a duration
            segments.finalize_crashed(self.conn, rec["id"], now)
            if gap_s > self.thresholds.idle_close_s:
                self._finalize(session_id, now, end_reason="crash")
                return session_id
            self._enter_muted(session_id, now)
            return session_id

        # ALREADY MUTED at crash (no in-flight recorder). The mute_end_at /
        # idle_close_at that were persisted BEFORE the crash are the source of truth
        # and MUST be preserved -- resetting them from the restart instant (the old
        # bug) revived an already-expired resume window and merged later audio into
        # the old session. Leave the persisted deadlines exactly as they are: a
        # subsequent start() then resumes-if-still-within-window or splits, and
        # sweep() idle-closes if the window already passed. Only if idle_close has
        # ALREADY passed at restart do we finalize now (it would already have been
        # swept had the process stayed up).
        ic = _parse(row["idle_close_at"]) if row["idle_close_at"] else None
        if ic is not None and now >= ic:
            self._finalize(session_id, now, end_reason="crash")
            return session_id
        # OPEN and 'capturing' with NO recording segment is an unrecoverable half
        # transition: deliberate_stop and _open_new each run two separate autocommit
        # statements, so a hard kill between them leaves exactly this. It carries NO
        # deadline (only muted and waiting_source ever do), so the branch above cannot
        # catch it, sweep() skips it (not muted), and expire_offers skips it (not
        # waiting_source). It would stay open forever and its meeting would never
        # publish. Finalize it here, where crash recovery belongs. Captured audio is
        # preserved: _finalize projects the segments that did commit.
        if str(row["live_state"] or "") == "capturing":
            self._finalize(session_id, now, end_reason="crash")
        return session_id

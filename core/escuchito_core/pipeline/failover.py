"""Transactional source failover and deliberate source switching.

When the active capture link dies, ``source_died`` stops its exact segment, holds
the session open in ``waiting_source``, stores the grace deadline in
``idle_close_at``, and emits a prompted ``failover_offer``. Accept opens a
same-session continuation segment. Decline and expiry close cleanly through
``SessionEngine.close_session`` so captured audio remains publishable.

``FailoverEngine.expire_offers`` exclusively owns ``waiting_source`` expiry.
``SessionEngine.sweep`` owns the separate muted-session idle deadline. The grace
deadline never uses ``mute_end_at``, which remains the deliberate-stop resume
window.

A failover response carries the ``dead_segment_id`` emitted with its offer. Accept
and decline resolve only while that exact ``source_failed`` segment identifies the
current unanswered offer. Once an identified offer is resolved, re-dispatching its
response is a no-op, including while a later offer is outstanding.

A database segment id alone is not a capture-link identity. The link owner must
call ``bind_capture_link`` when it establishes a link and close over the returned
opaque generation. ``source_died`` requires both that generation and the segment
id. The pair is checked and consumed inside the same write-locked transaction as
the segment stop, session compare-and-set, and event append.

Every failover transition uses ``BEGIN IMMEDIATE`` and rolls back as a unit.
There are therefore no partial failover writes to reconcile after restart. Crash
recovery for a capturing session belongs to ``SessionEngine.reattach``.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timedelta
from typing import Callable, List, Optional, Tuple

from ..db.tx import immediate_transaction
from . import segments
from ._timeutil import iso as _iso, now as _default_now, parse as _parse
from .sessions import SessionEngine, Thresholds

# FR-13: the failover offer must reach the user within this grace window. Injectable
# (constructor arg) so a test can drive the boundary on a fake clock without sleeping.
GRACE_S_DEFAULT = 25.0
_CAPTURE_LINK_META_KEY = "failover.active_capture_link"
# Any post-stop status for the dead segment: once source_died stops it as 'captured',
# the worker may advance it to transcribing/transcribed/gated/failed while the 25 s
# failover grace window is still open.
_POST_STOP_STATUSES = (
    "('captured','discarded','transcribing','transcribed','gated','failed')"
)
_OFFER_IDENTITY_PREDICATE = (
    "AND EXISTS (SELECT 1 FROM segments AS failed "
    "WHERE failed.id=? AND failed.session_id=sessions.id "
    f"AND failed.status IN {_POST_STOP_STATUSES} "
    "AND failed.end_reason='source_failed')"
)
_CURRENT_OFFER_PREDICATE = (
    "AND EXISTS (SELECT 1 FROM segments AS failed "
    "WHERE failed.id=? AND failed.session_id=sessions.id "
    f"AND failed.status IN {_POST_STOP_STATUSES} "
    "AND failed.end_reason='source_failed' "
    "AND NOT EXISTS (SELECT 1 FROM segments AS later "
    "WHERE later.session_id=failed.session_id AND later.seq>failed.seq))"
)

NowFn = Callable[[], datetime]


def _emit_event(
    conn: sqlite3.Connection, kind: str, payload: dict, now: datetime
) -> None:
    """Append a server-initiated event for projection by the RPC layer."""
    conn.execute(
        "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
        (kind, json.dumps(payload), _iso(now)),
    )


def _require_one(cur: sqlite3.Cursor, transition: str) -> None:
    """Abort a transition whose compare-and-set no longer matches its evidence."""
    if cur.rowcount != 1:
        raise RuntimeError(
            f"{transition}: state compare-and-set matched {cur.rowcount} rows"
        )


def _capture_link_value(segment_id: int, generation: str) -> str:
    return json.dumps(
        {"generation": generation, "segment_id": segment_id},
        separators=(",", ":"),
        sort_keys=True,
    )


class FailoverEngine:
    """Drive failover and deliberate switching with an injected clock."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        now: Optional[NowFn] = None,
        grace_s: float = GRACE_S_DEFAULT,
        thresholds: Optional[Thresholds] = None,
        session_engine: Optional[SessionEngine] = None,
    ) -> None:
        self.conn = conn
        self._now: NowFn = now if now is not None else _default_now
        self.grace_s = grace_s
        self.thresholds = thresholds if thresholds is not None else Thresholds()
        self.sessions = (
            session_engine
            if session_engine is not None
            else SessionEngine(conn, self._now, self.thresholds)
        )

    # -- involuntary path: source death -> offer -> accept/decline/expire ------

    def bind_capture_link(self, segment_id: int) -> Optional[str]:
        """Bind a fresh opaque generation to the exact active capture segment.

        The capture-link owner must call this when the link is established and
        retain the returned generation in that link's death callback. Returns None
        if ``segment_id`` is not the current recording segment.
        """
        generation = secrets.token_urlsafe(32)
        value = _capture_link_value(segment_id, generation)
        with immediate_transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO meta (key, value) "
                "SELECT ?, ? WHERE EXISTS ("
                "SELECT 1 FROM sessions AS s JOIN segments AS g "
                "ON g.session_id=s.id "
                "WHERE s.status='open' AND s.live_state='capturing' "
                "AND g.id=? AND g.status='recording') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_CAPTURE_LINK_META_KEY, value, segment_id),
            )
            if cur.rowcount != 1:
                return None
        return generation

    def source_died(
        self,
        dead_segment_id: int,
        capture_generation: str,
        *,
        duration_s: Optional[float] = None,
        frame_count: Optional[int] = None,
    ) -> Optional[int]:
        """The identified capture link and its exact recording segment died.

        Stop it with ``source_failed``, enter ``waiting_source``, arm the grace
        deadline, and emit an offer. Duplicate or stale identities are no-ops.
        Returns the session id when an offer is made, otherwise None.

        ``duration_s`` / ``frame_count`` are the DECODER's authoritative measure of what
        actually landed, supplied by a caller that has one (the device path holds a
        segment writer; the mic path's source has a frame count). Omitting them keeps the
        original behaviour, a wall-clock duration, which OVER-REPORTS on a dead link: a
        BLE link stops delivering audio some seconds before the drop is noticed, so the
        elapsed time counts silence the recording does not contain. That inflation is not
        cosmetic -- ``stop_segment`` decides 'captured' against 'discarded' on this
        number, so a segment with half a second of real audio can be kept as though it
        held thirty.
        """
        with immediate_transaction(self.conn):
            if not isinstance(capture_generation, str) or not capture_generation:
                return None
            now = self._now()
            binding = _capture_link_value(dead_segment_id, capture_generation)
            row = self.conn.execute(
                "SELECT s.*, g.source AS recording_source "
                "FROM sessions AS s JOIN segments AS g ON g.session_id=s.id "
                "JOIN meta AS m ON m.key=? AND m.value=? "
                "WHERE s.status='open' AND s.live_state='capturing' "
                "AND g.id=? AND g.status='recording'",
                (_CAPTURE_LINK_META_KEY, binding, dead_segment_id),
            ).fetchone()
            if row is None:
                return None
            session_id = int(row["id"])
            segment_id = dead_segment_id
            source = str(row["recording_source"])
            segments.stop_segment(
                self.conn,
                segment_id,
                "source_failed",
                now,
                self.thresholds.min_viable_s,
                duration_s=duration_s,
                frame_count=frame_count,
            )
            grace_end = now + timedelta(seconds=self.grace_s)
            cur = self.conn.execute(
                "UPDATE sessions SET live_state='waiting_source', idle_close_at=?, "
                "mute_end_at=NULL, updated_at=? "
                "WHERE id=? AND status='open' AND live_state='capturing' "
                "AND NOT EXISTS (SELECT 1 FROM segments "
                "WHERE session_id=sessions.id AND status='recording') "
                + _OFFER_IDENTITY_PREDICATE
                + " AND EXISTS (SELECT 1 FROM meta WHERE key=? AND value=?)",
                (
                    _iso(grace_end),
                    _iso(now),
                    session_id,
                    segment_id,
                    _CAPTURE_LINK_META_KEY,
                    binding,
                ),
            )
            _require_one(cur, "source_died")
            cur = self.conn.execute(
                "DELETE FROM meta WHERE key=? AND value=?",
                (_CAPTURE_LINK_META_KEY, binding),
            )
            _require_one(cur, "source_died_generation")
            self._emit_offer(session_id, segment_id, source, grace_end, now)
            return session_id

    def accept_failover(
        self,
        dead_segment_id: int,
        source: str = "mic",
        media: Optional[segments.SegmentMedia] = None,
    ) -> Optional[Tuple[int, int]]:
        """Accept the identified offer and continue its session on ``source``.

        A late accept resolves as expiry and returns None. A repeated accept after
        that offer's resolution is also a no-op, even if a later offer is waiting.
        Successful acceptance returns the session and continuation segment ids.

        ``media`` names the continuation's audio and is written INSIDE this
        transaction, with the segment (spec FR-58). The caller used to UPDATE it
        afterwards in a separate autocommit statement, so a crash in that window left a
        'recording' continuation with media_path NULL; reattach finalizes that to
        'captured' and the worker then fails it with "no media_path on captured
        segment" while the continuation's audio sits on disk referenced by nothing.
        Reproduced 2026-07-28. Same seam as the capture-start defect, one layer down.
        """
        with immediate_transaction(self.conn):
            now = self._now()
            row = self._waiting_offer(dead_segment_id)
            if row is None:
                return None
            session_id = int(row["id"])

            deadline = row["idle_close_at"]
            if deadline is not None and now >= _parse(deadline):
                self._close_waiting(row, "accept_failover_late", dead_segment_id)
                return None

            segment_id = segments.start_segment(
                self.conn, session_id, source, "failover_accept", now, media=media
            )
            cur = self.conn.execute(
                "UPDATE sessions SET live_state='capturing', idle_close_at=NULL, "
                "mute_end_at=NULL, updated_at=? "
                "WHERE id=? AND status='open' AND live_state='waiting_source' "
                "AND idle_close_at IS ? "
                "AND EXISTS (SELECT 1 FROM segments WHERE id=? "
                "AND session_id=sessions.id AND status='recording' "
                "AND source=? AND start_reason='failover_accept') "
                + _OFFER_IDENTITY_PREDICATE,
                (
                    _iso(now),
                    session_id,
                    deadline,
                    segment_id,
                    source,
                    dead_segment_id,
                ),
            )
            _require_one(cur, "accept_failover")
            return session_id, segment_id

    def decline_failover(self, dead_segment_id: int) -> Optional[str]:
        """Decline only the identified offer, preserving captured segments."""
        with immediate_transaction(self.conn):
            row = self._waiting_offer(dead_segment_id)
            if row is None:
                return None
            return self._close_waiting(row, "decline_failover", dead_segment_id)

    def expire_offers(self) -> List[int]:
        """Close expired waiting-source offers without switching silently."""
        rows = self.conn.execute(
            "SELECT id FROM sessions "
            "WHERE status='open' AND live_state='waiting_source' "
            "AND idle_close_at IS NOT NULL"
        ).fetchall()
        closed: List[int] = []
        for r in rows:
            session_id = int(r["id"])
            with immediate_transaction(self.conn):
                now = self._now()
                row = self._waiting_session(session_id)
                if row is None:
                    continue
                deadline = row["idle_close_at"]
                if deadline is None or now < _parse(deadline):
                    continue
                self._close_waiting(row, "expire_offers")
                closed.append(session_id)
        return closed

    # -- voluntary path: deliberate source switch ------------------------------

    def deliberate_switch(self, new_source: str) -> Optional[Tuple[int, int]]:
        """Switch source in the same session with stop-then-start ordering.

        Switching to the active source is an idempotent no-op returning its live ids.
        Returns None when there is no capturing session.
        """
        with immediate_transaction(self.conn):
            now = self._now()
            row = self.conn.execute(
                "SELECT * FROM sessions WHERE status='open' "
                "AND live_state='capturing'"
            ).fetchone()
            if row is None:
                return None
            session_id = int(row["id"])
            rec = segments.recording_segment(self.conn, session_id)
            if rec is None:
                return None
            old_segment_id = int(rec["id"])
            if str(rec["source"]) == new_source:
                return session_id, old_segment_id
            segments.stop_segment(
                self.conn,
                old_segment_id,
                "user_switch",
                now,
                self.thresholds.min_viable_s,
            )
            # NO media here, and this one is a KNOWN GAP rather than a decision.
            # deliberate_switch has no wired command path yet (switch_source raises
            # NotImplementedError in both controllers; it lands with task 27), so nothing
            # can currently reach this holding a WAV to name. When task 27 wires it, this
            # call MUST take a `media` the way accept_failover above does. Adding a
            # follow-up `UPDATE segments SET media_path` in the caller instead would
            # recreate the exact crash window FR-58 closed: the INSERT commits, and a
            # crash before the UPDATE strands a 'recording' segment with NULL media whose
            # audio is on disk referenced by nothing.
            segment_id = segments.start_segment(
                self.conn, session_id, new_source, "user_switch", now
            )
            cur = self.conn.execute(
                "UPDATE sessions SET updated_at=? "
                "WHERE id=? AND status='open' AND live_state='capturing' "
                "AND EXISTS (SELECT 1 FROM segments WHERE id=? "
                "AND session_id=sessions.id AND status IN ('captured','discarded') "
                "AND end_reason='user_switch') "
                "AND EXISTS (SELECT 1 FROM segments WHERE id=? "
                "AND session_id=sessions.id AND status='recording' "
                "AND source=? AND start_reason='user_switch')",
                (_iso(now), session_id, old_segment_id, segment_id, new_source),
            )
            _require_one(cur, "deliberate_switch")
            return session_id, segment_id

    # -- helpers ---------------------------------------------------------------

    def _waiting_session(
        self, session_id: Optional[int] = None
    ) -> Optional[sqlite3.Row]:
        """The open session awaiting a failover decision, optionally by id."""
        if session_id is None:
            return self.conn.execute(
                "SELECT * FROM sessions WHERE status='open' "
                "AND live_state='waiting_source'"
            ).fetchone()
        return self.conn.execute(
            "SELECT * FROM sessions WHERE id=? AND status='open' "
            "AND live_state='waiting_source'",
            (session_id,),
        ).fetchone()

    def _waiting_offer(self, dead_segment_id: int) -> Optional[sqlite3.Row]:
        """The waiting session whose current offer has this dead segment id."""
        return self.conn.execute(
            "SELECT * FROM sessions WHERE status='open' "
            "AND live_state='waiting_source' " + _CURRENT_OFFER_PREDICATE,
            (dead_segment_id,),
        ).fetchone()

    def _close_waiting(
        self,
        row: sqlite3.Row,
        transition: str,
        dead_segment_id: Optional[int] = None,
    ) -> str:
        """Claim the exact waiting state, then delegate terminal disposition."""
        session_id = int(row["id"])
        now = self._now()
        sql = (
            "UPDATE sessions SET updated_at=? "
            "WHERE id=? AND status='open' AND live_state='waiting_source' "
            "AND idle_close_at IS ? "
            "AND NOT EXISTS (SELECT 1 FROM segments "
            "WHERE session_id=sessions.id AND status='recording')"
        )
        parameters = (_iso(now), session_id, row["idle_close_at"])
        if dead_segment_id is not None:
            sql += " " + _OFFER_IDENTITY_PREDICATE
            parameters += (dead_segment_id,)
        cur = self.conn.execute(sql, parameters)
        _require_one(cur, transition)
        status = self.sessions.close_session(session_id)
        self._require_terminal(session_id, status, transition)
        return status

    def _require_terminal(
        self, session_id: int, status: str, transition: str
    ) -> None:
        row = self.conn.execute(
            "SELECT status FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        if (
            row is None
            or status not in ("ended", "void")
            or str(row["status"]) != status
        ):
            raise RuntimeError(
                f"{transition}: SessionEngine.close_session did not finalize "
                f"session {session_id}"
            )

    def _emit_offer(
        self,
        session_id: int,
        dead_segment_id: int,
        dead_source: str,
        grace_end: datetime,
        now: datetime,
    ) -> None:
        _emit_event(
            self.conn,
            "failover_offer",
            {
                "session_id": session_id,
                "dead_segment_id": dead_segment_id,
                "dead_source": dead_source,
                "grace_s": self.grace_s,
                "grace_deadline": _iso(grace_end),
            },
            now,
        )

"""Segment state machine primitives (plan task 14).

A segment is one contiguous capture span within a session. These functions move a
segment through the frozen v1 ``segments`` lifecycle
(recording -> captured | discarded) and implement seamless rotation. They are
deliberately clock-agnostic: every entry point takes an explicit ``now``
(timezone-aware ``datetime``) so the caller (the session engine) owns time
injection and these stay pure over the connection plus the passed instant.

Invariants leaned on here (enforced by the schema, not re-checked in Python):
  - ``one_recording``: a GLOBAL partial unique index allows at most one segment
    with status='recording' across the whole table. Callers therefore MUST stop
    (or discard) the current recording segment before starting another; rotation
    and resume both do exactly that, stop-then-start, never start-then-stop.
  - ``UNIQUE(session_id, seq)``: seq is allocated per session by next_seq.

Micro-discard: a segment whose effective duration is below ``min_viable_s`` is a
blip (a stray tap, a moment of silence) and is marked 'discarded' rather than
'captured' when it stops, so it never reaches transcription or publish. Effective
duration is the decoder's ``duration_s`` when the caller has it (authoritative),
else the wall-clock elapsed between started_at and now (the state machine's best
estimate before the decoder has run). Micro-discard therefore keys on a KNOWN
duration; a segment whose duration is UNKNOWN (the crash path, see
``finalize_crashed``) is never micro-discarded on that basis.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from ._timeutil import iso as _iso, parse as _parse


@dataclass(frozen=True)
class SegmentMedia:
    """Where a segment's audio is, and in what container.

    One value rather than two optional parameters because the two columns are only
    ever meaningful together: a path with no format, or a format with no path, is a
    state nothing in the pipeline can act on, and threading them separately made that
    state representable at every layer it passed through and checked at none of them.
    """

    path: str
    format: str = "wav"


def next_seq(conn: sqlite3.Connection, session_id: int) -> int:
    """The next per-session segment sequence number (0-based, gap-free by
    allocation). Discarded segments still consume their seq, so seq is a stable
    creation order, not a viable-only count."""
    row = conn.execute(
        "SELECT COALESCE(MAX(seq) + 1, 0) FROM segments WHERE session_id=?",
        (session_id,),
    ).fetchone()
    return int(row[0])


def recording_segment(
    conn: sqlite3.Connection, session_id: Optional[int] = None
) -> Optional[sqlite3.Row]:
    """The single in-flight recording segment, or None. With ``session_id`` given,
    scoped to that session (still at most one, by the global one_recording index).
    Without it, the table-wide recording segment (the index guarantees uniqueness).
    """
    if session_id is None:
        return conn.execute(
            "SELECT * FROM segments WHERE status='recording'"
        ).fetchone()
    return conn.execute(
        "SELECT * FROM segments WHERE status='recording' AND session_id=?",
        (session_id,),
    ).fetchone()


def start_segment(
    conn: sqlite3.Connection,
    session_id: int,
    source: str,
    start_reason: str,
    now: datetime,
    source_detail: Optional[str] = None,
    *,
    media: Optional[SegmentMedia] = None,
) -> int:
    """Open a recording segment in ``session_id`` and return its id. The caller
    MUST have stopped any prior recording segment first (one_recording is global);
    if it has not, the INSERT raises sqlite3.IntegrityError, which is the intended
    fail-loud, never a silently dropped second recorder.

    ``media`` is written by this INSERT, never by a follow-up UPDATE (spec FR-58).
    Two separate defects live in that follow-up, and it is worth naming both because
    only one of them is about adoption:

    * It repointed OTHER PEOPLE'S segments. A caller that did not create the id it was
      handed pointed a live segment of another source at its own WAV. FR-58 removes
      the id-handling half of that; writing the columns here removes the write.
    * It was NOT ATOMIC with the row it describes. The INSERT committed, then a second
      statement set the media. A crash in that window left a 'recording' segment with
      media_path NULL, which reattach finalizes to 'captured' and the worker then fails
      with "no media_path on captured segment" -- while the audio sits on disk with
      nothing referencing it. That is captured-audio loss (NFR-2), and it is why every
      segment-creating path takes this parameter rather than only the two that had the
      adoption problem.

    ``media`` is keyword-only: it sits behind ``source_detail``, and a positional
    caller that gained a parameter in between would silently rebind."""
    seq = next_seq(conn, session_id)
    cur = conn.execute(
        "INSERT INTO segments "
        "(session_id, seq, source, source_detail, status, started_at, start_reason, "
        "media_path, media_format) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (
            session_id,
            seq,
            source,
            source_detail,
            "recording",
            _iso(now),
            start_reason,
            None if media is None else media.path,
            None if media is None else media.format,
        ),
    )
    return int(cur.lastrowid)


def stop_segment(
    conn: sqlite3.Connection,
    segment_id: int,
    end_reason: str,
    now: datetime,
    min_viable_s: float,
    duration_s: Optional[float] = None,
    frame_count: Optional[int] = None,
) -> str:
    """Close a recording segment. Returns its final status: 'captured' if its
    effective duration reaches ``min_viable_s``, else 'discarded' (micro-discard).

    Effective duration is ``duration_s`` when provided (the decoder's authoritative
    audio length), otherwise the wall-clock elapsed since started_at. Either way it
    is written to duration_s so downstream stages read one field.
    """
    row = conn.execute(
        "SELECT started_at FROM segments WHERE id=?", (segment_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"stop_segment: no segment id={segment_id!r}")
    elapsed = (now - _parse(row["started_at"])).total_seconds()
    effective = elapsed if duration_s is None else duration_s
    status = "discarded" if effective < min_viable_s else "captured"
    # FR-61: a withheld segment says WHY in its own column. `end_reason` cannot serve:
    # it is the STOP reason and is passed through unchanged whether the segment lands
    # captured or discarded, so a micro-discard would have read "session_end" as though
    # the session ending were the reason its audio was thrown away.
    withheld = (
        f"below the {min_viable_s:.0f}s minimum segment length ({effective:.1f}s)"
        if status == "discarded" else None
    )
    sets = "status=?, ended_at=?, end_reason=?, duration_s=?, withheld_reason=?"
    params: list = [status, _iso(now), end_reason, effective, withheld]
    if frame_count is not None:
        sets += ", frame_count=?"
        params.append(frame_count)
    params.append(segment_id)
    conn.execute(f"UPDATE segments SET {sets} WHERE id=?", params)
    return status


def discard_segment(
    conn: sqlite3.Connection,
    segment_id: int,
    now: datetime,
    end_reason: str = "user_stop",
) -> None:
    """Invalidate a segment outright (status='discarded'), regardless of length.
    Used when a session is explicitly voided: the in-flight capture is thrown away,
    not preserved."""
    conn.execute(
        "UPDATE segments SET status='discarded', ended_at=?, end_reason=?, "
        "withheld_reason=? WHERE id=?",
        (_iso(now), end_reason, f"session voided ({end_reason})", segment_id),
    )


def finalize_crashed(
    conn: sqlite3.Connection,
    segment_id: int,
    now: datetime,
) -> None:
    """Close a segment whose owning process crashed mid-recording (crash re-attach).

    Unlike ``stop_segment`` this does NOT derive an effective duration from the
    wall-clock elapsed. A crash means the true audio end was never observed, so a
    wall-clock figure would be a lie (it counts the dead time up to restart, not
    the recorded audio); ``duration_s`` is therefore left NULL for the decoder to
    set authoritatively later.

    The segment is retained as 'captured' (end_reason='crash'), NOT micro-discarded.
    Micro-discard keys on a KNOWN sub-viable duration; an UNKNOWN duration is not
    evidence of a blip, so we keep the audio pending decode. The decoder may still
    discard it downstream once it has measured the real length.
    """
    row = conn.execute(
        "SELECT id FROM segments WHERE id=?", (segment_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"finalize_crashed: no segment id={segment_id!r}")
    conn.execute(
        "UPDATE segments SET status='captured', ended_at=?, end_reason='crash', "
        "duration_s=NULL WHERE id=?",
        (_iso(now), segment_id),
    )


def rotate(
    conn: sqlite3.Connection,
    session_id: int,
    now: datetime,
    min_viable_s: float,
) -> int:
    """Seamless, SEGMENT-ONLY rotation: close the current recording segment
    (end_reason='rotation') and open its successor in the SAME session
    (start_reason='rotation'), inheriting source. Returns the new segment id.

    This function NEVER touches the sessions table. Rotation caps segment (hence
    audio-file) length for the pipeline; it renders no user-visible boundary and
    does not end the session. The stop-then-start order respects the global
    one_recording index. The rotated-out segment is full-length (>= the rotation
    interval), so micro-discard never fires on it in practice; stop_segment applies
    the rule uniformly regardless.

    DB-ONLY, so the successor is born with NO media: there is no audio side here to
    name a WAV. That is correct for the headless caller (``rotate_if_due``) and is why
    this takes no ``media``. The LIVE mic path does NOT use this function precisely
    because it must open the successor WAV in lockstep; it drives start_segment itself
    and passes the media there. A future caller that has audio must do the same rather
    than adding a follow-up UPDATE here.
    """
    current = recording_segment(conn, session_id)
    if current is None:
        raise ValueError(
            f"rotate: session {session_id} has no recording segment to rotate"
        )
    stop_segment(conn, current["id"], "rotation", now, min_viable_s)
    return start_segment(
        conn,
        session_id,
        current["source"],
        "rotation",
        now,
        source_detail=current["source_detail"],
    )

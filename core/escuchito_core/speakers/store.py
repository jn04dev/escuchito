"""The speaker step's reads and writes in the store (SPK-1, SPK-2, SPK-5; appendix A).

``sessions.speakers_status`` through the step:

* NULL: not decided yet (a new recording, or its audio not all kept yet);
* ``none``: the recording gets no speaker step (no transcribed segment, or under
  ``MIN_SPEECH_LINES_S`` of speech lines; spec section 2);
* ``no_audio``: its audio is not there to label (set by the migration for what 0.2.10
  transcribed, AUD-10; set here when kept audio expired first, SPK-13);
* ``pending`` (queued; it waits while a part retried since is transcribed but not kept
  yet), ``running`` (a job holds it), ``ready`` (labelled) or ``failed``
  ("Speakers unavailable" with a retry; lane L09 also sets it when audio could not be
  kept, AUD-2).

Every change of state moves the library's change mark, so the front end refreshes. Only a
published recording whose transcribed segments were all transcribed by 1.0.0 and all kept
is queued (spec section 2); a recording in Deleted or the Trash is passed over, as lane
L09 passes over it (``audio_store``: nothing new is done for it).
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .. import review
from ..asr import attempts
from ..audio_store import states as kept_audio
from ..db.tx import immediate_transaction
from ..library import change_mark
from ..pipeline.transcript_render import Seg, rebase
from . import constants, heard
from .diarize import SegmentAudio
from .embed import Voiceprint

log = logging.getLogger(__name__)


class AudioGone(Exception):
    """A segment of the recording is no longer kept (it expired meanwhile, SPK-13)."""


class NotKeptYet(Exception):
    """A segment of the recording is transcribed but its audio not kept yet (a part retried
    after the recording was queued): the job waits for the keep step."""


@dataclass(frozen=True)
class Labelled:
    """One speaker of a recording, ready to store: turns on the session clock."""

    label: int
    talk_s: float
    turns: list
    clip_path: str
    clip_at_s: float
    voice: Optional[Voiceprint] = None   # its own voiceprint, to be kept (``heard``)


def _set(conn, session_id: int, status: str, *, when: str) -> bool:
    """Move ``session_id`` to ``status`` if it is in state ``when`` (SQL); True if it moved."""
    with immediate_transaction(conn):
        moved = conn.execute(f"UPDATE sessions SET speakers_status = ? WHERE id = ? AND {when}",
                             (status, int(session_id))).rowcount
        if moved:
            change_mark.bump(conn)
    return bool(moved)


def _speech_s(asr_segments: Optional[str]) -> float:
    try:
        lines = json.loads(asr_segments) if asr_segments else []
        return sum(max(0.0, float(x[1]) - float(x[0])) for x in lines if str(x[2]).strip())
    except (ValueError, TypeError, IndexError):
        return 0.0


def decide(conn) -> int:
    """Settle every published recording still undecided; returns how many moved."""
    moved = 0
    for (sid,) in conn.execute("SELECT id FROM sessions WHERE status = 'published' "
                               "AND speakers_status IS NULL ORDER BY id").fetchall():
        rows = conn.execute("SELECT kept_audio_state, asr_segments FROM segments "
                            "WHERE session_id = ? AND +status = 'transcribed'", (sid,)).fetchall()
        states = {r[0] for r in rows}
        if not rows:
            status = "none"
        elif states & {None, kept_audio.FAILED, kept_audio.LEGACY}:
            continue   # still being kept; L09 marks a failed keep; 0.2.10's is no_audio
        elif states != {kept_audio.KEPT}:
            status = "no_audio"   # expired before the step ran (SPK-13)
        elif sum(_speech_s(r[1]) for r in rows) >= constants.MIN_SPEECH_LINES_S:
            status = "pending"
        else:
            status = "none"
        moved += _set(conn, sid, status, when="speakers_status IS NULL")
    return moved


def deleted(conn, session_id: int) -> bool:
    """In Deleted, planned for the Trash or in it. An unreadable record, or one that is not
    a JSON object, counts as deleted, so the step never writes for a recording whose state
    it cannot read."""
    try:
        data = review.metadata(conn, session_id)
    except ValueError:
        return True
    if not isinstance(data, dict):
        return True
    return bool(data.get("deleted")) or data.get("trash_plan") is not None or bool(data.get("trashed_at"))


def next_pending(conn) -> Optional[int]:
    """The oldest queued recording that is not deleted and has no transcribed segment
    waiting for its audio to be kept (``NotKeptYet``), or None."""
    for (sid,) in conn.execute(
            "SELECT id FROM sessions s WHERE speakers_status = 'pending' AND NOT EXISTS (SELECT 1 "
            "FROM segments g WHERE g.session_id = s.id AND +g.status = 'transcribed' AND "
            "g.kept_audio_state IS NULL) ORDER BY id"):
        if not deleted(conn, sid):
            return int(sid)
    return None


def claim(conn, session_id: int) -> bool:
    return _set(conn, session_id, "running", when="speakers_status = 'pending'")


def requeue(conn, session_id: int) -> bool:
    """A clean stop: back in the queue, not counted (plan 6.2)."""
    return _set(conn, session_id, "pending", when="speakers_status = 'running'")


def fail(conn, session_id: int) -> bool:
    return _set(conn, session_id, "failed", when="speakers_status = 'running'")


def no_audio(conn, session_id: int) -> bool:
    return _set(conn, session_id, "no_audio", when="speakers_status = 'running'")


def running(conn) -> list:
    """The recordings whose speaker job is ``running``, oldest first."""
    return [int(r[0]) for r in conn.execute(
        "SELECT id FROM sessions WHERE speakers_status = 'running' ORDER BY id").fetchall()]


def reclaim_running(conn, paths, marker_at_start: Optional[bool] = None) -> int:
    """At worker start: each job found ``running`` was cut short by a crash. Count it
    through ``asr.attempts`` (SPK-1, PD-4), against PD-4's marker as the worker found it
    at its start (``marker_at_start``; None reads it now), and queue it again, or fail it
    at the second count. Returns how many were reclaimed."""
    done = 0
    for sid in running(conn):
        with immediate_transaction(conn):
            if marker_at_start is None:
                outcome = attempts.count_reclaim(conn, "speakers", int(sid), paths)
            else:
                outcome = attempts.count_found(conn, "speakers", int(sid), marker_at_start)
            status = "failed" if outcome == "failed" else "pending"
            conn.execute("UPDATE sessions SET speakers_status = ? WHERE id = ?", (status, sid))
            change_mark.bump(conn)
        log.warning("speaker job for recording %s was cut short (%s): now %s", sid, outcome, status)
        done += 1
    return done


def segments(conn, session_id: int) -> list:
    """The recording's kept segments in order, each placed on the session clock as the
    transcript places its lines (``transcript_render.rebase``: transcribed and failed
    segments, by ``seq``). Raises ``NotKeptYet`` when a transcribed segment's audio is not
    kept yet, and ``AudioGone`` when it is no longer kept."""
    rows = conn.execute(
        "SELECT id, seq, source, status, started_at, ended_at, duration_s, asr_segments, "
        "kept_audio_state, kept_audio_path FROM segments WHERE session_id = ? "
        "AND status IN ('transcribed', 'failed') ORDER BY seq", (int(session_id),)).fetchall()
    segs = []
    for r in rows:
        try:
            asr = [(float(x[0]), float(x[1]), str(x[2])) for x in json.loads(r["asr_segments"] or "[]")]
        except (ValueError, TypeError, IndexError):
            asr = []
        segs.append(Seg(seq=int(r["seq"]), source=str(r["source"]), status=str(r["status"]),
                        started_at=str(r["started_at"]), ended_at=r["ended_at"],
                        duration_s=r["duration_s"], asr=asr))
    rebase(segs)
    out = []
    for r, seg in zip(rows, segs):
        if r["status"] != "transcribed":
            continue
        if r["kept_audio_state"] is None:
            raise NotKeptYet(f"segment {r['id']} is not kept yet")
        if r["kept_audio_state"] != kept_audio.KEPT or not r["kept_audio_path"]:
            raise AudioGone(f"segment {r['id']} is no longer kept")
        out.append(SegmentAudio(int(r["id"]), seg.base, seg.audio_len(), Path(r["kept_audio_path"])))
    return out


def has_speakers(conn, session_id: int) -> bool:
    return conn.execute("SELECT 1 FROM speakers WHERE session_id = ? LIMIT 1",
                        (int(session_id),)).fetchone() is not None


def save(conn, session_id: int, speakers: list, *, now: str, voices_on: Callable = lambda: False) -> bool:
    """Record the job's speakers and turns and mark the recording ``ready``, in one
    transaction. False, with nothing written, when the job no longer holds the recording
    or the recording went to Deleted or the Trash meanwhile (the Trash planned its files
    without these clips). Raises when the recording already has speakers: a job never
    replaces rows the user may have edited. The speakers' voiceprints are kept only if
    ``voices_on`` says so, asked with the write lock held (SPK-9)."""
    with immediate_transaction(conn):
        row = conn.execute("SELECT speakers_status FROM sessions WHERE id = ?", (int(session_id),)).fetchone()
        if row is None or row[0] != "running" or deleted(conn, session_id):
            return False
        if has_speakers(conn, session_id):
            raise RuntimeError(f"recording {session_id} already has speakers; they are not replaced")
        keep = any(sp.voice is not None for sp in speakers) and voices_on()
        for sp in speakers:
            speaker_id = conn.execute(
                "INSERT INTO speakers(session_id, label, talk_s, clip_path, clip_at_s, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (int(session_id), sp.label, round(sp.talk_s, 3), sp.clip_path, round(sp.clip_at_s, 3),
                 now)).lastrowid
            conn.executemany(
                "INSERT INTO speaker_turns(session_id, speaker_id, start_s, end_s, source) "
                "VALUES (?, ?, ?, ?, 'engine')", [(int(session_id), speaker_id, s, e) for s, e in sp.turns])
            if keep and sp.voice is not None:
                heard.keep(conn, speaker_id, sp.voice, now=now)
        conn.execute("UPDATE sessions SET speakers_status = 'ready' WHERE id = ?", (int(session_id),))
        attempts.reset(conn, "speakers", int(session_id))
        change_mark.bump(conn)
    return True

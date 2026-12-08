"""A speaker's clip after an edit takes speech from it (SPK-5, SPK-7, SPK-13, AUD-6; ruling
ADV1-R of the L12 gates, final round 2).

STALE. A clip is cut from the five seconds from ``clip_at_s``. An edit that takes from a
speaker part of those five seconds that lay in its turns leaves its clip stale
(``stale``): speech that is now, in part, another speaker's. The edit withdraws it: a
mark in ``meta`` (``WITHDRAWN + <speaker id>``), set in the edit's transaction. The
speaker's row keeps ``clip_path`` and ``clip_at_s``, so the Trash still takes the file
and Undo, which writes the marks back with the rest, restores both exactly. A withdrawn
clip is never served: the queue and the recording read give that speaker no clip
(``clip_path`` and ``clip_at_s`` null) until a fresh one is recorded. A merged speaker
keeps its clip and a speaker given turns keeps its own: neither lost its clip's speech.
A clip cut again is recorded only when its five seconds are wholly the speaker's own
(``owned``; ruling ADV3-R, in ``clip_job``).

THE UNDO'S FILES. A clip is cut again under a new name (``clip_job``), so the stale
file stays while Undo may restore it, and no clip file must be left that no speaker
row names once Undo is no longer possible. The app's one Undo is in its memory; the
worker removes the files. So each edit records that Undo in the store (``HELD``: its
token, its recording and the clip files its copy names), replacing the record before;
and Undo, the reader closing the recording, a ``people.*`` change, the worker finding
the recording deleted (Undo refuses it) or the next edit releases it. Undo runs only
while its record stands. A release, and each fresh cut, marks the recording (``CHECK``)
for the worker to remove its clip files that no row names and no standing record holds
(``clip_job.collect``). A file named by no row and no record can never be named again:
only an Undo restores an old name, and only from a copy its record holds. After a
restart lost the Undo, its record is released at the next edit, close or ``people.*``
change, or once its recording is deleted.
"""
from __future__ import annotations

import json
import secrets
from typing import Optional

from .constants import CLIP_S

WITHDRAWN = "speakers.clip.withdrawn."   # + speaker id: its clip is stale; not served
HELD = "speakers.clips.held"             # the app's one Undo and the clip files it can restore
CHECK = "speakers.clips.check."          # + recording id: its clip files to look at
_EPS = 1e-6


def _covered(turns, start_s: float, end_s: float) -> float:
    """Seconds of ``start_s`` to ``end_s`` that ``turns`` (sorted, merged or not) cover."""
    total, at = 0.0, start_s
    for s, e in sorted(turns):
        s, e = max(s, at), min(e, end_s)
        if e > s:
            total += e - s
            at = e
    return total


def stale(at_s, before: list, after: list) -> bool:
    """The clip cut at ``at_s`` is stale once an edit has taken from the speaker any of
    its five seconds that its turns held (``before`` and ``after``: its turns)."""
    if at_s is None:
        return False
    end = at_s + CLIP_S
    return _covered(after, at_s, end) < _covered(before, at_s, end) - _EPS


def owned(turns, lo: float, hi: float, at_s: float, seconds: float) -> bool:
    """Whether a clip of ``seconds`` from ``at_s`` is five seconds wholly inside ``turns``, a
    speaker's own, cut to the span ``lo`` to ``hi`` of the segment it is cut from (all on
    the session clock), with no gap: in one turn, or across turns of its own that touch
    (ruling ADV3-R; ADV1-R point 1)."""
    inside = [(max(s, lo), min(e, hi)) for s, e in turns if min(e, hi) > max(s, lo)]
    return seconds >= CLIP_S - _EPS and _covered(inside, at_s, at_s + CLIP_S) >= CLIP_S - _EPS


def room(turns, lo: float, hi: float) -> bool:
    """Whether any five seconds from ``lo`` to ``hi`` are ``owned``: told from the turns
    alone. The five seconds holding the most of them start where one starts or end where
    one ends, or at ``lo`` or ``hi``."""
    starts = [lo, hi - CLIP_S, *(s for s, _ in turns), *(e - CLIP_S for _, e in turns)]
    return any(owned(turns, lo, hi, t, CLIP_S) for t in starts if lo - _EPS <= t <= hi - CLIP_S + _EPS)


def withdrawn(conn, speaker_ids) -> set:
    """Those of ``speaker_ids`` whose clip is withdrawn."""
    ids = [int(k) for k in speaker_ids]
    if not ids:
        return set()
    rows = conn.execute(f"SELECT key FROM meta WHERE key IN ({','.join('?' * len(ids))})",
                        [WITHDRAWN + str(k) for k in ids]).fetchall()
    return {int(r[0][len(WITHDRAWN):]) for r in rows}


def set_withdrawn(conn, speaker_ids, which) -> None:
    """Make exactly ``which`` of ``speaker_ids`` withdrawn."""
    ids = [int(k) for k in speaker_ids]
    if ids:
        conn.execute(f"DELETE FROM meta WHERE key IN ({','.join('?' * len(ids))})", [WITHDRAWN + str(k) for k in ids])
    conn.executemany("INSERT INTO meta(key, value) VALUES (?, '1')", [(WITHDRAWN + str(k),) for k in which if k in ids])


def hold(conn, token: str, session_id: int, names) -> None:
    """Record the app's one Undo (``token``): its recording and the clip files its copy
    names. The record before is released."""
    release(conn)
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)",
                 (HELD, json.dumps({"token": token, "session_id": int(session_id), "names": sorted(names)})))


def held(conn) -> Optional[dict]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (HELD,)).fetchone()
    try:
        value = json.loads(row[0]) if row else None
        return {"token": str(value["token"]), "session_id": int(value["session_id"]),
                "names": {str(n) for n in value["names"]}} if value is not None else None
    except (ValueError, TypeError, KeyError):
        return {"token": None, "session_id": None, "names": set()}   # unreadable: released next


def release(conn, *, only: Optional[str] = None, keep: Optional[str] = None) -> None:
    """End the Undo record (only if its token is ``only``; not if it is ``keep``) and mark
    its recording's clip files for a look."""
    h = held(conn)
    if h is None or (only is not None and h["token"] != only) or (keep is not None and h["token"] == keep):
        return
    conn.execute("DELETE FROM meta WHERE key = ?", (HELD,))
    if h["session_id"] is not None:
        check(conn, h["session_id"])


def check(conn, session_id: int) -> None:
    """Mark ``session_id``'s clip files for a look; each mark is new, so a look that read
    an older one does not clear it (``unmark``)."""
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (CHECK + str(int(session_id)), secrets.token_hex(8)))


def checks(conn) -> dict:
    """``{recording id: mark}`` of the recordings marked for a look at their clip files."""
    return {int(k[len(CHECK):]): v for k, v in conn.execute(
        "SELECT key, value FROM meta WHERE key > ? AND key < ? ORDER BY key", (CHECK, CHECK + "~"))}


def unmark(conn, marks: dict) -> None:
    """Clear the marks a look read, not one set since."""
    conn.executemany("DELETE FROM meta WHERE key = ? AND value = ?", [(CHECK + str(int(s)), v) for s, v in marks.items()])

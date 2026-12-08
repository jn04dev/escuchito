"""Persisted capture heartbeat (plan task 18, Slice A unit 2).

THE PROBLEM THIS SOLVES. ``SessionEngine.reattach`` has to decide, after a crash,
whether the interrupted session is resumable or so stale it should have been
idle-closed already. Its only evidence was the in-flight segment's ``started_at`` --
the last instant capture was KNOWN alive -- so a crash 20 minutes into a perfectly
healthy 30-minute segment read as 20 minutes of staleness and finalized a meeting that
was alive one second earlier. ``sessions.py`` documented that as the HEARTBEAT-GATED
LIMITATION and named this module as the fix.

A heartbeat is the missing evidence: capture stamps "audio was still landing at T", so
reattach can distinguish DOWNTIME (crash at T, restarted at T+2min: resumable) from
HEALTHY-ELAPSED (segment started long ago but was streaming the whole time).

WHY IT IS BOUND TO A SEGMENT. A bare timestamp would be read as evidence about
whatever segment happens to be in flight at restart, including one it has nothing to do
with -- a heartbeat left by a PREVIOUS session would vouch for a later one. The record
therefore carries the segment id it was stamped for, and reattach ignores a heartbeat
that names a different segment. Same shape as ``failover.bind_capture_link``: identity
first, then the claim.

WHY IT IS THROTTLED. This is written from the audio callback path, which runs every
~21 ms. A SQLite write per block would be thousands of needless transactions a minute,
and the heartbeat only has to be finer-grained than the staleness ceiling it feeds
(15 minutes) to be useful. The default interval is five seconds, which bounds the worst
case at five seconds of misattributed downtime.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from typing import Callable, Optional

from ..pipeline._timeutil import iso as _iso

META_KEY = "capture.heartbeat"

# Seconds between persisted stamps. Well under the staleness ceiling it feeds, well
# above the audio callback's cadence.
DEFAULT_INTERVAL_S = 5.0


def read(conn: sqlite3.Connection) -> Optional[dict]:
    """The stored heartbeat, or None. Malformed content reads as absent.

    A corrupt heartbeat must never raise into crash recovery: the fallback (no
    heartbeat, use the segment's ``started_at``) is the conservative behaviour that
    predates this module, so degrading to it is strictly safe.
    """
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (META_KEY,)
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["value"])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if "segment_id" not in payload or "at" not in payload:
        return None
    return payload


def last_frame_at(conn: sqlite3.Connection, segment_id: int) -> Optional[str]:
    """The ISO instant audio last landed FOR ``segment_id``, or None.

    Returns None when the stored heartbeat belongs to another segment, which is the
    whole point of storing the identity: a stale heartbeat must not vouch for a
    segment it never observed.
    """
    payload = read(conn)
    if payload is None:
        return None
    try:
        if int(payload["segment_id"]) != int(segment_id):
            return None
    except (TypeError, ValueError):
        return None
    at = payload["at"]
    return str(at) if at else None


def stamp(
    conn: sqlite3.Connection, segment_id: int, now: Optional[datetime] = None
) -> str:
    """Record that audio was landing for ``segment_id`` at ``now``. Returns the ISO value.

    A single upsert on one row: the heartbeat is a fact about the present, so it is
    overwritten rather than appended, and it needs no transaction of its own.
    """
    when = _iso(now if now is not None else datetime.now().astimezone())
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (META_KEY, json.dumps({"segment_id": int(segment_id), "at": when},
                              separators=(",", ":"), sort_keys=True)),
    )
    return when


def clear(conn: sqlite3.Connection) -> None:
    """Drop the heartbeat, for a caller that wants the record gone at a clean stop.

    NOT a correctness requirement, and nothing calls it yet. Safety against a
    heartbeat outliving its capture comes from the segment binding in
    ``last_frame_at``, not from anyone remembering to clear: a record naming a
    previous segment is already ignored. This exists so the capture runner can keep
    the ``meta`` table tidy, and if it is never wired that costs one stale row.
    """
    conn.execute("DELETE FROM meta WHERE key=?", (META_KEY,))


class ThrottledHeartbeat:
    """Stamps at most once per ``interval_s``, for the audio-callback path.

    Construct one per segment and call :meth:`beat` as blocks land; it decides when a
    write is due. ``monotonic`` is injectable so tests drive the throttle without
    sleeping, and it is a MONOTONIC clock deliberately: the throttle asks "how long
    since the last write", which a wall clock answers wrongly across an NTP step or a
    DST change. The stamped VALUE is still wall-clock, because that is what reattach
    compares against ``started_at``.

    Failures to write are swallowed and counted, not raised. This runs on PortAudio's
    callback thread, where an exception kills the audio stream: losing the recording to
    protect a diagnostic timestamp would be a straight downgrade. ``write_failures``
    surfaces the problem instead.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        segment_id: int,
        interval_s: float = DEFAULT_INTERVAL_S,
        now: Optional[Callable[[], datetime]] = None,
        monotonic: Optional[Callable[[], float]] = None,
    ) -> None:
        self.conn = conn
        self.segment_id = int(segment_id)
        self.interval_s = float(interval_s)
        self._now = now
        self._monotonic = monotonic if monotonic is not None else time.monotonic
        self._last_write: Optional[float] = None
        self.writes = 0
        self.write_failures = 0

    def beat(self, force: bool = False) -> bool:
        """Stamp if the interval has elapsed. Returns True when a write happened.

        The FIRST call always writes: without it a segment that crashes inside the
        first interval has no heartbeat at all, which is exactly the short-crash case
        where resumability matters most.
        """
        elapsed = self._monotonic()
        due = (
            force
            or self._last_write is None
            or (elapsed - self._last_write) >= self.interval_s
        )
        if not due:
            return False
        when = self._now() if self._now is not None else None
        try:
            stamp(self.conn, self.segment_id, when)
        except sqlite3.Error:
            self.write_failures += 1
            return False
        self._last_write = elapsed
        self.writes += 1
        return True

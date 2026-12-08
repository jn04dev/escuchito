"""The logical day: the one rule for the list, the calendar, search ranges and totals (LIB-5).

Day parts are four start times kept in settings (``day_parts``; Morning, Afternoon,
Evening, Night; defaults 04:00, 12:00, 17:00, 22:00). A day runs from the start of
Morning to the next start of Morning, so a recording at 01:30 on a Wednesday belongs to
Tuesday, under Night, and still shows 01:30. ``place`` is that rule, and nothing else in
the core decides a recording's day.

A recording's day comes from its recorded time, or from its imported time when it has
none (``stamp_of``), READ AS THE WALL-CLOCK TIME STORED WITH IT. ``sessions.started_at``
holds the Mac's local time at the moment of recording, with that moment's offset; the
offset is dropped, never applied, so a change of the Mac's time zone moves no recording,
and a stored time is never repaired or shifted (lessons L16, L21: a pendant's clock can
be hours wrong, and no correction can be derived after the fact).

``sessions.logical_day`` stores the day so the library can page and total by it. It is
recomputed only when the day parts change: ``refresh`` keeps the parts it was computed
with in ``meta`` (``STAMP_KEY``) and recomputes every row when they differ, and fills a
row that has none (a recording newer than the last refresh). The readers call it before
they read, so a change of day parts regroups the library at the next read, without a
restart.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Iterable, Sequence

from ..settings import validate as _validate_settings
from . import change_mark

PARTS = ("morning", "afternoon", "evening", "night")
STAMP_KEY = "library.day_parts"


@dataclass(frozen=True)
class Placement:
    day: date
    part: str
    clock: str  # "HH:MM", the stored wall clock


def _starts(day_parts: Sequence[str]) -> tuple:
    """The four starts in minutes after midnight; settings' own check refuses bad ones."""
    return _checked_starts(tuple(day_parts))


@lru_cache(maxsize=16)
def _checked_starts(day_parts: tuple) -> tuple:
    parts = _validate_settings({"day_parts": list(day_parts)})["day_parts"]
    return tuple(int(p[:2]) * 60 + int(p[3:]) for p in parts)


def wall_clock(stamp: str) -> datetime:
    """The wall-clock time written in ``stamp``, its offset dropped (never applied)."""
    return datetime.fromisoformat(stamp).replace(tzinfo=None)


def _place(wall: datetime, starts: tuple) -> Placement:
    minute = wall.hour * 60 + wall.minute
    day = wall.date() if minute >= starts[0] else wall.date() - timedelta(days=1)
    offset = (minute - starts[0]) % 1440
    index = max(i for i, start in enumerate(starts) if (start - starts[0]) % 1440 <= offset)
    return Placement(day, PARTS[index], wall.strftime("%H:%M"))


def place(stamp: str, day_parts: Sequence[str]) -> Placement:
    """THE RULE: the logical day, the part of day and the clock of a stored time."""
    return _place(wall_clock(stamp), _starts(day_parts))


def today(now: datetime, day_parts: Sequence[str]) -> date:
    """The logical day of ``now``, a wall-clock time (its offset dropped like a stored one)."""
    return _place(now.replace(tzinfo=None), _starts(day_parts)).day


def stamp_of(row) -> str:
    """The time a recording's day comes from: recorded, else imported (an imported file has
    no recorded time; LIB-7's ``_session_times``)."""
    return row["created_at"] if row["kind"] == "ingest" else row["started_at"]


def _stamp(conn):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (STAMP_KEY,)).fetchone()
    return row[0] if row else None


def refresh(conn, day_parts: Sequence[str]) -> int:
    """Bring ``sessions.logical_day`` up to date with ``day_parts``; returns rows written.

    Every row when the parts differ from those the stored days were computed with, else
    only rows that have no day yet. Cheap when there is nothing to do (one read of
    ``meta`` and one scan for a missing day), so readers call it before every read; a row
    whose stored time cannot be read never gets a day, so it does not count as work and
    takes no write lock. A recompute moves the library's change mark, so the front end
    regroups what it shows."""
    starts = _starts(day_parts)
    wanted = json.dumps(list(day_parts))
    if _stamp(conn) == wanted and not any(_day_of(row, starts) for row in conn.execute(
            "SELECT id, kind, started_at, created_at FROM sessions WHERE logical_day IS NULL")):
        return 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        recompute = _stamp(conn) != wanted
        where = "" if recompute else " WHERE logical_day IS NULL"
        rows = conn.execute(f"SELECT id, kind, started_at, created_at, logical_day FROM sessions{where}").fetchall()
        changed = _write_days(conn, rows, starts)
        if recompute:
            conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                         "SET value = excluded.value", (STAMP_KEY, wanted))
            if changed:
                change_mark.bump(conn)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return changed


def refresh_session(conn, session_id: int, day_parts: Sequence[str]) -> None:
    """Recompute one recording's day, when the stored days were computed with ``day_parts``
    (a process holding older parts leaves it to the next ``refresh``). Inside the caller's
    transaction."""
    if _stamp(conn) != json.dumps(list(day_parts)):
        return
    rows = conn.execute("SELECT id, kind, started_at, created_at, logical_day FROM sessions "
                        "WHERE id = ?", (session_id,)).fetchall()
    _write_days(conn, rows, _starts(day_parts))


def _day_of(row, starts: tuple):
    """The logical day of ``row`` as ISO text, or None when its stored time cannot be read."""
    try:
        return _place(wall_clock(stamp_of(row)), starts).day.isoformat()
    except (TypeError, ValueError):
        return None


def _write_days(conn, rows: Iterable, starts: tuple) -> int:
    changed = 0
    for row in rows:
        day = _day_of(row, starts)
        if day is None:
            continue   # an unreadable stored time is left alone, never repaired
        if day != row["logical_day"]:
            conn.execute("UPDATE sessions SET logical_day = ? WHERE id = ?", (day, row["id"]))
            changed += 1
    return changed

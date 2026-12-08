"""Crash counters for work found unfinished at worker start (ENG-7, SPK-1, PD-4).

One helper for both kinds of work, so the transcription reclaim (lane L04) and the
speaker job's reclaim (lane L11) count the same way:

* ``"segment"`` counts in ``segments.asr_attempts``;
* ``"speakers"`` counts in ``sessions.speaker_attempts``.

``count_reclaim`` adds one and says what the caller does next: ``"requeued"`` (run it
again) or ``"failed"`` (the second count; mark it failed, its audio kept). The caller sets
the status.

THE MARKER (PD-4). A stop the app makes on purpose (shutdown, an update, consent turned
off, a settings restart) is not a crash. Before it, the app writes the marker
(``mark_deliberate_stop``); a reclaim with the marker present counts nothing and returns
``"not_counted"``. The transcription reclaim runs first at a worker start and reads the
marker itself (``count_reclaim``). Then the worker's reconciler notes whether the marker is
there (``stop_marker_present``) and clears it (``clear_stop_marker``) before any of its
steps runs (``reconciler.Reconciler.first_pass``); the steps' start-up reclaims count
against what it noted (``count_found``), on whichever pass they run. So at most one
attempt goes uncounted per deliberate stop, a crash during the first pass counts at the
next start, and a marker the app writes while the worker runs stays for the next start.

The marker is the empty file ``STOP_MARKER`` in the home's ``locks/`` folder, beside the
role locks, so PD-5's check of every entry there covers it, and its own write is checked
too. ``paths`` is the worker's ``config.Paths``; ``None`` finds the home from the store's
own file, as MIG-1's backup does (``db.backup.store_file``), because the frozen start-up
sequence hands ``reclaim_transcribing`` only its connection and lock. A store with no file
(``:memory:``) has no marker, and ``None`` there writes or clears nothing.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

from ..db.backup import store_file
from ..real_home_guard import refuse_real_home

# kind -> (table, counter column). The names are fixed, so building SQL from them is safe.
_COUNTERS = {
    "segment": ("segments", "asr_attempts"),
    "speakers": ("sessions", "speaker_attempts"),
}

# The second count fails the work: one retry after a crash, never a loop of them.
FAIL_AT = 2

STOP_MARKER = "worker.deliberate-stop"


def _counter(kind: str) -> tuple[str, str]:
    try:
        return _COUNTERS[kind]
    except KeyError:
        raise ValueError(f"unknown attempt kind: {kind!r}") from None


def count_reclaim(conn: sqlite3.Connection, kind: str, row_id: int, paths: Any) -> str:
    """Count one reclaim of ``row_id`` against the marker as it is now; return
    ``"requeued"``, ``"failed"`` or ``"not_counted"``. Raises ``LookupError`` when no such
    row exists."""
    _counter(kind)
    marker = _marker(paths, conn)
    return count_found(conn, kind, row_id, marker is not None and os.path.lexists(marker))


def count_found(conn: sqlite3.Connection, kind: str, row_id: int, marker_at_start: bool) -> str:
    """``count_reclaim`` for work a reconciler step finds unfinished after a worker start,
    against the marker as the worker found it then (``marker_at_start``, the reconciler's
    ``ReconcileContext.stop_marker_at_start``), not as it is now."""
    table, column = _counter(kind)
    if marker_at_start:
        return "not_counted"
    row = conn.execute(
        f"UPDATE {table} SET {column} = {column} + 1 WHERE id = ? RETURNING {column}",
        (row_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"no {table} row {row_id}")
    return "failed" if row[0] >= FAIL_AT else "requeued"


def reset(conn: sqlite3.Connection, kind: str, row_id: int) -> None:
    """Set the count of ``row_id`` back to 0 (reached ``transcribed``, or a retry)."""
    table, column = _counter(kind)
    conn.execute(f"UPDATE {table} SET {column} = 0 WHERE id = ?", (row_id,))


def mark_deliberate_stop(paths: Any) -> bool:
    """Write the marker: the app is about to stop the worker on purpose. True when this call
    wrote it, False when it was there already (or there is no home to write it in)."""
    marker = _marker(paths, None)
    if marker is None:
        return False
    refuse_real_home(marker, what="stop marker")   # PD-5, as the lock files are checked
    marker.parent.mkdir(exist_ok=True)
    try:
        os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
    except FileExistsError:
        return False
    return True


def stop_marker_present(paths: Any) -> bool:
    """Whether the marker is there now (read by the reconciler once per worker start)."""
    marker = _marker(paths, None)
    return marker is not None and os.path.lexists(marker)


def clear_stop_marker(paths: Any) -> None:
    """Remove the marker, at every worker start that found it, before the reconciler's
    steps run. An absent marker is not an error."""
    marker = _marker(paths, None)
    if marker is not None:
        try:
            os.unlink(marker)
        except FileNotFoundError:
            pass


def _marker(paths: Any, conn: Optional[sqlite3.Connection]) -> Optional[Path]:
    """The marker's path from ``paths``, else from the store's own file; None without either."""
    if paths is not None:
        return Path(paths.locks_dir) / STOP_MARKER
    store = store_file(conn) if conn is not None else None
    return None if store is None else store.parent / "locks" / STOP_MARKER

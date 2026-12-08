"""The library's change mark, behind the ``library_changed`` push (spec appendix B).

The app's monitor loop pushes ``library_changed`` when the mark moves, so the front end
refreshes what it shows. The mark has two parts:

* a counter in ``meta`` that new code bumps through ``bump``, in the same transaction as
  its change (``review.update`` does, so delete, restore and retry are seen);
* a digest of what other code writes: frozen code (publish, rename, the drain, a retry)
  changes ``sessions``, and the Trash writes ``review.<id>`` records without ``bump``, so
  the mark holds one digest over every session's id, status, title, transcript path and
  ``updated_at`` (each frozen writer stamps ``updated_at``) and every ``review.<id>``
  record's key and value. A digest of the contents, not counts, sizes or the newest
  ``updated_at``: a rewrite of the same length, or a rename beneath a session whose clock
  ran ahead, moves the mark too (C4). Each row is built in SQL and read as bytes: on a
  mini, 8.5 ms a look at 5,000 recordings (the counts and sizes took 2.9 ms).
"""
from __future__ import annotations

import hashlib

KEY = "library.change_mark"

_ROWS = (
    "SELECT CAST(quote(id) || ',' || quote(status) || ',' || quote(user_title) || ',' || "
    "quote(transcript_path) || ',' || quote(updated_at) AS BLOB) FROM sessions ORDER BY id",
    "SELECT CAST(key || char(0) || value AS BLOB) FROM meta WHERE key GLOB 'review.[0-9]*' ORDER BY key",
)


def bump(conn) -> None:
    """Move the mark. Call it inside the transaction that changes the library."""
    conn.execute("INSERT INTO meta(key, value) VALUES (?, '1') ON CONFLICT(key) "
                 "DO UPDATE SET value = CAST(value AS INTEGER) + 1", (KEY,))


def current(conn) -> tuple:
    """The mark now, ``(counter, digest)``; compare two with ``==``."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (KEY,)).fetchone()
    digest = hashlib.blake2b(digest_size=16)
    for query in _ROWS:
        for (data,) in conn.execute(query):
            digest.update(len(data).to_bytes(8, "little"))   # framed, so no two row sets read the same
            digest.update(data)
    return (row[0] if row else None, digest.digest())


class Watcher:
    """Remembers the last mark seen; ``changed`` is true when it has moved since."""

    def __init__(self) -> None:
        self._last = None

    def changed(self, conn) -> bool:
        mark = current(conn)
        moved = self._last is not None and mark != self._last
        self._last = mark
        return moved

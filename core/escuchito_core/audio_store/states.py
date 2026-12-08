"""A segment's kept-audio state: its values, its moves and the rules read from it (AUD-1, AUD-2, AUD-5, AUD-10).

The one owner of ``segments.kept_audio_state`` (spec appendix A). The conversion, expiry,
playback, guards and storage usage read and write it only through this module, so the
rules below cannot drift apart. The values:

* NULL, to keep: transcribed by 1.0.0, its audio not kept yet (AUD-1).
* ``kept``: its checked ``kept/<segment id>.m4a`` is recorded in ``kept_audio_path`` (AUD-2).
* ``failed``: its conversion failed for good; its source stays until expiry, and past it
  while another segment still needs the same file (AUD-2, AUD-5).
* ``expired``: expiry took its audio. ``kept_audio_path`` is cleared only once the kept
  file is gone and the row is done with its source (gone, or left to another segment
  that still needs it), so an expiry cut short stays readable to the next pass (AUD-5);
  an import's copy put back after it was cleared sets it again (``reopen_expired``).
* ``legacy``: kept by 0.2.10, marked by lane L02's migration; never converted, expired or
  played here (AUD-10).

The moves run inside the caller's transaction, and each changes only a row still in the
state it leaves: ``record_kept`` (to keep, then kept), ``record_failed`` (to keep, then
failed), ``mark_expired`` (kept or failed, then expired), ``reopen_expired`` and
``finish_expired``.
``record_kept`` and ``mark_expired`` say whether they matched the row, since a file is
removed after each only when it did. Nothing
here sets or leaves ``legacy``. ``release_import`` marks an import finished once its copy
in ``staging/`` is no longer needed: ``record_kept`` does it in the same transaction, and
the keep step and expiry do it again, committed, just before each removal of a copy.

The rules are named predicates: each is the SQL condition on one ``segments`` row, given
the name the caller's query uses for that table, so a caller selects by the rule and
never writes a state itself.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

KEPT = "kept"
FAILED = "failed"
EXPIRED = "expired"
LEGACY = "legacy"

# The store's columns this module reads; a store without them is refused before anything
# is touched (``guards.require_store``).
COLUMNS = (("segments", frozenset({"kept_audio_path", "kept_audio_format", "kept_audio_state"})),
           ("sessions", frozenset({"speakers_status"})))
# A recorded kept file's name, ``<segment id>.m4a``; a file in flight has another name.
KEPT_NAME = re.compile(r"([1-9][0-9]*)\.m4a")


def kept_file(paths, segment_id: int) -> Path:
    """Where segment ``segment_id``'s kept audio is: ``<home>/kept/<id>.m4a`` (AUD-2)."""
    return paths.kept_dir / f"{int(segment_id)}.m4a"


def has_kept_file(paths, segment_id: int) -> bool:
    """The kept file is there as a regular file (``lstat``: a link is not followed)."""
    return regular_file(kept_file(paths, segment_id))


def regular_file(path) -> bool:
    """A regular file is at ``path`` (``lstat``: a link is not followed): the one test of a
    kept file, here and in the library's read model."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


# -- the rules ---------------------------------------------------------------------------

def column(table: str = "segments") -> str:
    """The state itself, for a query's select list; compare it with the names above."""
    return f"{table}.kept_audio_state"


def to_keep(table: str = "segments") -> str:
    """The keep step's work: transcribed by 1.0.0, with a source, and not kept yet (AUD-1;
    never ``legacy``, AUD-10)."""
    return (f"{table}.status = 'transcribed' AND {table}.kept_audio_state IS NULL "
            f"AND {table}.media_path IS NOT NULL")


def removable(table: str = "segments") -> str:
    """The source may go: its checked copy is recorded (AUD-2). The keep step removes it
    only while ``has_kept_file`` also holds, so a source is never the copy it outlives."""
    return (f"{table}.status = 'transcribed' AND {table}.kept_audio_state = '{KEPT}' "
            f"AND {table}.media_path IS NOT NULL")


def needs_source(table: str = "segments") -> str:
    """The segment still needs its source: a file it shares with another stays, and the
    other's removal reports ``guards.SHARED``."""
    return f"COALESCE({table}.kept_audio_state, '') NOT IN ('{KEPT}', '{EXPIRED}')"


def expirable(table: str = "segments") -> str:
    """What an expiry pass reads (AUD-5): kept audio and the source of a conversion that
    failed for good, both of segments whose transcription succeeded, which go once due
    (a source another segment still needs is left to that segment, and the row still
    expires); an expiry not yet finished, which is finished whatever the retention; and
    an expired import whose ingest row reads ``copied`` again, because the watcher's
    start-up pass copied it back after expiry released it (AUD-9): the next pass releases
    it again, in the transaction that marks its expiry not finished (``reopen_expired``),
    and removes the copy, and once that removal has ended no longer reads it."""
    copied_back = (f"{table}.source = 'file' AND {table}.media_path IS NOT NULL AND EXISTS ("
                   f"SELECT 1 FROM ingest_files WHERE ingest_files.session_id = {table}.session_id "
                   "AND ingest_files.status = 'copied')")
    return (f"{table}.status = 'transcribed' AND ({table}.kept_audio_state IN ('{KEPT}', '{FAILED}') "
            f"OR ({table}.kept_audio_state = '{EXPIRED}' AND ({table}.kept_audio_path IS NOT NULL "
            f"OR ({copied_back}))))")


def playable(table: str = "segments") -> str:
    """What the reader may be offered (AUD-3), while ``has_kept_file`` also holds."""
    return f"{table}.kept_audio_state = '{KEPT}' AND {table}.kept_audio_path IS NOT NULL"


def legacy(table: str = "segments") -> str:
    """Audio 0.2.10 kept: counted apart, never touched (AUD-8, AUD-10)."""
    return f"{table}.kept_audio_state = '{LEGACY}'"


# -- the moves (inside the caller's transaction) ------------------------------------------

def record_kept(conn, segment_id: int, path: Path) -> bool:
    """To keep, then kept, with the checked copy's path (AUD-2); an import is finished.
    False, with nothing written, when the row was no longer to keep."""
    matched = conn.execute(f"UPDATE segments SET kept_audio_path = ?, kept_audio_format = 'm4a', "
                           f"kept_audio_state = '{KEPT}' WHERE id = ? AND kept_audio_state IS NULL",
                           (str(path), int(segment_id))).rowcount == 1
    if matched:
        release_import(conn, segment_id)
    return matched


def release_import(conn, segment_id: int) -> None:
    """An import's copy in ``staging/`` is about to go (AUD-9): its ingest rows move from
    ``copied`` to ``processed``, so the watcher's start-up reconcile no longer takes the
    import for one cut short, and neither copies it back nor marks it ``error`` (A4; the
    coordinator's ruling for A4 lets this lane write ``processed``)."""
    conn.execute("UPDATE ingest_files SET status = 'processed' WHERE status = 'copied' AND "
                 "session_id IN (SELECT session_id FROM segments WHERE id = ? AND source = 'file')",
                 (int(segment_id),))


def record_failed(conn, segment_id: int, session_id: int) -> None:
    """To keep, then failed: the recording's speakers are unavailable, "the audio could
    not be kept" (AUD-2)."""
    conn.execute(f"UPDATE segments SET kept_audio_state = '{FAILED}' "
                 "WHERE id = ? AND kept_audio_state IS NULL", (int(segment_id),))
    conn.execute("UPDATE sessions SET speakers_status = 'failed' WHERE id = ? AND "
                 "COALESCE(speakers_status, 'none') IN ('none', 'pending')", (int(session_id),))


def mark_expired(conn, segment_id: int, state: str) -> bool:
    """Kept or failed, then expired; ``state`` is the one the row was read in. False when
    the row was no longer in it."""
    if state not in (KEPT, FAILED):
        raise ValueError(f"only kept or failed audio expires, not {state!r}")
    return conn.execute(f"UPDATE segments SET kept_audio_state = '{EXPIRED}' WHERE id = ? "
                        "AND kept_audio_state = ?", (int(segment_id), state)).rowcount == 1


def reopen_expired(conn, paths, segment_id: int) -> None:
    """An expired row whose source is to go again (an import's copy the watcher put back,
    AUD-9) reads as an expiry not finished: its kept path is its kept name again, so
    ``expirable`` reads it, whatever the retention, until ``finish_expired``. Written in
    the transaction that releases the import, since the release ends the other reason the
    row is read: a removal refused, failed or cut short after it is taken up again."""
    conn.execute(f"UPDATE segments SET kept_audio_path = ? WHERE id = ? AND kept_audio_state = '{EXPIRED}' "
                 "AND kept_audio_path IS NULL", (str(kept_file(paths, segment_id)), int(segment_id)))


def finish_expired(conn, segment_id: int) -> None:
    """The end of an expiry: nothing is left at the kept name (a file, or a link there),
    and the source is gone or left to another segment that still needs it."""
    conn.execute(f"UPDATE segments SET kept_audio_path = NULL WHERE id = ? "
                 f"AND kept_audio_state = '{EXPIRED}'", (int(segment_id),))

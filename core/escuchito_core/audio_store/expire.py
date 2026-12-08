"""Daily expiry of kept audio (AUD-5).

Once a day the app deletes the kept audio of recordings older than
``audio_retention_days`` (``None`` is "forever"), counted from ``sessions.created_at``,
the time the app first stored the recording. It deletes exactly these files, all of
segments whose transcription succeeded:

* the ``<home>/kept/<segment id>.m4a`` a segment recorded as ``kept``;
* the source of a segment whose conversion failed for good (``failed``), through the
  same guard the keep step uses (``guards.remove_source``), and with it a
  ``kept/<segment id>.m4a`` that a crash renamed into place and never recorded (which may
  be the only copy, so it waits for the retention as the source does).

It never lists a folder, so nothing it was not pointed at by a row can go: not a failed
or quarantined segment's audio, not a stranded pull's ``.blocks``, not ``gated/``, not
legacy audio (AUD-10). A recording that a pending command needs, or that the Trash has
planned, is left. Rows, transcripts, speaker labels, names, clips and voiceprints are
never touched (SPK-16).

A kept file's state is marked ``expired`` and committed before the file is removed, so
a speaker step that checks the state never starts on a file about to go. Its
``kept_audio_path`` is cleared last, once the kept file is gone and the row is done with
its source (``states.expirable``), so an expiry cut short anywhere, or a source the guard
refuses for now (a file with a second link, say), is taken up again by the next pass,
whatever the retention. A failed segment's source, which no speaker step reads, is
removed before its mark, and the mark waits until the row is done with its source, for
the same reason.

A row is done with its source once the file is gone, or once the only thing keeping it
is another segment that still needs it, or a Trash plan not finished, of a recording that
shares it, that still has the file to move (``guards.SHARED``, a copy shared since a
re-transcribe). The file is then that segment's or that plan's: it goes with that
segment's own expiry, keep step or Trash, and stays while that segment needs it (for
good, when that segment's transcription failed), or it goes to the Mac Trash with that
plan's move. So two failed segments sharing one source both expire, and the last one
removes the file. While a pending command names the recording of any segment naming the
file, whatever its state, or that recording has a committed Trash plan whose move has not
completed and that does not move the file (it left the file out, moved it already, or
cannot be read), the guard refuses it for now: the row waits for a later pass, so it
never ends on a file that, once the command is done or the move complete, no row would
remove (A8).
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..db.tx import immediate_transaction
from ..library import change_mark
from . import guards, states

log = logging.getLogger(__name__)

INTERVAL_S = 24 * 60 * 60  # once a day


def _checkpoint(point: str) -> None:
    """``marked``: the state is committed and the file not yet removed. Tests stop here."""


def expire(conn, paths, settings, now: datetime) -> dict:
    """One expiry pass at ``now`` (timezone-aware). Returns the counts it removed."""
    if now.tzinfo is None:
        raise ValueError("the expiry clock must carry a timezone")
    guards.require_store(conn)
    guards.require_kept_dir(paths)
    busy = guards.pending_sessions(conn)
    rows = conn.execute(
        f"SELECT g.id, g.session_id, {states.column('g')} AS state, g.kept_audio_path, "
        "g.media_path, s.created_at FROM segments g JOIN sessions s ON s.id = g.session_id "
        f"WHERE {states.expirable('g')} ORDER BY g.id").fetchall()
    days = settings.audio_retention_days
    cutoff = None if days is None else now - timedelta(days=days)
    done = {"kept_files": 0, "sources": 0}
    for row in rows:
        if row["session_id"] in busy or guards.in_trash(conn, row["session_id"]):
            continue
        try:
            _expire_row(conn, paths, row, cutoff, done)
        except OSError as exc:   # one stuck file holds back no later row; the next pass retries
            log.warning("could not expire the audio of segment %s; it is tried again at the next "
                        "pass: %s", row["id"], exc)
    if any(done.values()):
        log.info("expired kept audio: %s", done)
    return done


def _expire_row(conn, paths, row, cutoff, done) -> None:
    """One row of a pass. A file that cannot be removed raises ``OSError`` with the row
    left as the next pass can take it up (marked rows keep their kept path)."""
    if row["kept_audio_path"] is not None and \
            Path(row["kept_audio_path"]) != states.kept_file(paths, row["id"]):
        log.warning("segment %s records a kept file outside %s; left", row["id"], paths.kept_dir)
        return
    if row["state"] != states.EXPIRED and not _due(row, cutoff):
        return
    if row["state"] == states.FAILED:
        # No kept file, and the speaker steps never read a failed segment's source, so
        # the source goes first and the mark after: until the row is done with it
        # (gone, or left to another segment that still needs it) the row stays failed
        # for the next pass, never an expired row with a source no segment owns.
        if _source_done(conn, paths, row, done):
            done["kept_files"] += _remove_kept_file(paths, row)   # one never recorded
            _mark(conn, row)
        return
    if row["state"] == states.KEPT:
        if not _mark(conn, row):   # it left its state since it was read: not this pass's
            log.warning("segment %s is no longer kept; its kept file is left", row["id"])
            return
        _checkpoint("marked")
    done["kept_files"] += _remove_kept_file(paths, row)
    if _source_done(conn, paths, row, done):
        with immediate_transaction(conn):
            states.finish_expired(conn, row["id"])


def loop(ctx) -> None:
    """The ``audio-expiry`` app task: a pass now, then one a day until the app stops. A
    pass that fails is logged; the next day's still runs."""
    while True:
        try:
            conn = ctx.conn()
            try:
                expire(conn, ctx.paths(), ctx.settings(), datetime.now(timezone.utc))
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - one failed pass must not end the task
            log.exception("kept-audio expiry failed; it runs again tomorrow")
        if ctx.stop.wait(INTERVAL_S):
            return


def _due(row, cutoff) -> bool:
    """Older than the retention. A time that cannot be read, or that carries no timezone,
    cannot be dated, so its audio stays."""
    if cutoff is None:
        return False
    try:
        created = datetime.fromisoformat(row["created_at"])
    except (TypeError, ValueError):
        created = None
    if created is None or created.tzinfo is None:
        log.warning("session %s has no usable created_at; its audio is kept", row["session_id"])
        return False
    return created < cutoff


def _mark(conn, row) -> bool:
    """Mark the row expired; False, with nothing written, when it left its state since it
    was read."""
    with immediate_transaction(conn):
        if not states.mark_expired(conn, row["id"], row["state"]):
            return False
        change_mark.bump(conn)
    return True


def _remove_kept_file(paths, row) -> int:
    """Remove ``kept/<segment id>.m4a``, checked as a regular file first: the recorded
    kept file, or for a failed segment one renamed into place and never recorded. 1 when
    a file went. A link at that name is removed without being followed (it is not the
    app's audio, so 0), so no name is left that the row, once cleared, no longer names."""
    if os.path.islink(states.kept_file(paths, row["id"])):
        states.kept_file(paths, row["id"]).unlink(missing_ok=True)
        return 0
    if not states.has_kept_file(paths, row["id"]):
        return 0
    try:
        os.unlink(states.kept_file(paths, row["id"]))
    except FileNotFoundError:
        return 0
    return 1


def _source_done(conn, paths, row, done) -> bool:
    """Remove the segment's source through the keep step's own guard; True once this row
    is done with it: gone (removed now, or already), left to another segment that still
    needs the file or to a sharer's Trash plan that still moves it (``SHARED``: that
    segment's own expiry, keep step or Trash takes it, or the plan's move does), or
    outside the folders source removal reaches (``OUTSIDE``: left for good, with the
    guard's one warning, so no daily pass reads the row again). False while the guard
    refuses it for now.

    An import is marked finished first, in its own committed transaction, so a worker
    start never finds an unfinished import whose copy is gone (A4), unless expiry runs
    inside the watcher's start-up pass, between the watcher's read of the row and its
    reaching it (deferred row 19): the watcher then copies the import back and sets its
    row ``copied`` again, and the next pass takes that copy again (``states.expirable``).
    This holds for a kept segment too, though the kept record released it: the watcher's
    start-up pass can copy a just-kept import back and set its row ``copied`` again (A7).
    The same transaction marks an expired row's expiry not finished
    (``states.reopen_expired``), as the release ends the other reason an expired import
    is read: the row stays expiry's work until the removal ends, whether the removal is
    refused, raises or is cut short."""
    with immediate_transaction(conn):   # one commit: the release, and the work it leaves
        states.reopen_expired(conn, paths, row["id"])
        states.release_import(conn, row["id"])
    if row["media_path"] is None:
        return True
    outcome = guards.remove_source(conn, paths, int(row["id"]), row["media_path"])
    done["sources"] += outcome == guards.REMOVED
    return outcome in (guards.REMOVED, guards.ABSENT, guards.SHARED, guards.OUTSIDE)

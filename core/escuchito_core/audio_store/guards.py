"""What the kept-audio code may touch, and what it must leave (AUD-2, AUD-5; card L09 "Do not")."""
from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path

from .. import home_files, review, trash
from . import states

log = logging.getLogger(__name__)

# What ``remove_source`` did: the source is gone (it removed it, or nothing was there); it
# is left to another segment that still needs the file, which is then that segment's to
# remove (its keep step, its expiry or the Trash), or to a sharer's Trash plan not finished
# that still has the file to move to the Mac Trash; or it refused and the source is still
# there, for a later call to try again (a pending command's hold too, ``held``: it ends
# with the command, and until then the caller's row waits; the keep step does not pick a
# held segment, so it keeps it, and removes the source, once the command is done; and a
# sharer's Trash plan not finished that does not move the file, which ends when the move
# completes).
REMOVED = "removed"
ABSENT = "absent"
SHARED = "shared"
REFUSED = "refused"
# Refused for good: the source is not directly in a folder source removal reaches
# (``home_files.OUTSIDE``), so no later call can remove it. It is left, with one warning,
# and the caller's row is done with it.
OUTSIDE = "outside"


class StoreNotReady(sqlite3.DatabaseError):
    """The store lacks the version 6 columns this code reads; nothing was touched."""


def require_store(conn) -> None:
    """Fail closed (agent lesson L16): every deleting path calls this before it reads what
    to delete. A store that cannot be read raises here too, before any file is touched."""
    for table, needed in states.COLUMNS:
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not needed <= have:
            raise StoreNotReady(f"the store has no {', '.join(sorted(needed - have))} in {table} "
                                "(version 6); nothing was removed")


class KeptFolderRefused(OSError):
    """``<home>/kept`` is a link, or not a folder directly in the home; nothing in it was
    touched."""


def require_kept_dir(paths) -> None:
    """Fail closed before anything is written, adopted or removed in ``<home>/kept``: it
    must not be a link, and, once it exists, must be a folder whose real parent is the
    home (``home_files``'s rule for the folders it names). Every file the keep step and
    expiry act on there is reached through it."""
    folder = Path(os.path.abspath(paths.kept_dir))
    if folder.is_symlink():
        raise KeptFolderRefused(f"{folder} is a link; nothing in it was touched")
    if folder.exists() and (not folder.is_dir() or folder.resolve().parent != Path(paths.home).resolve()):
        raise KeptFolderRefused(f"{folder} is not a folder directly in the home; nothing in it was touched")


def pending_sessions(conn) -> set:
    """The sessions a pending file command names, by the Trash's own rule: the step
    never touches a file a pending command needs (card L09, "Do not")."""
    return trash.pending_sessions(conn)


def in_trash(conn, session_id: int) -> bool:
    """Planned for the Trash or already there: the Trash owns its files now (AUD-6)."""
    data = review.metadata(conn, session_id)
    return data.get("trash_plan") is not None or bool(data.get("trashed_at"))


def trashed(conn, session_id: int) -> bool:
    """Its Trash move has completed (``trashed_at``): its plan holds no file any more.
    Before, a committed plan may still have to move the file (AUD-6)."""
    return bool(review.metadata(conn, session_id).get("trashed_at"))


def deleted(conn, session_id: int) -> bool:
    """In Deleted (or past it): nothing new is done for it."""
    return bool(review.metadata(conn, session_id).get("deleted")) or in_trash(conn, session_id)


def not_deleted(session_id: str) -> str:
    """SQL true for a recording that ``deleted`` passes, given the query's column of its
    id: its review record does not say Deleted (``deleted`` true), Trash-planned
    (``trash_plan``) or in the Trash (``trashed_at``). A query leaves those rows out with
    it, so they are not read again on every tick. A record that is not valid JSON passes
    here, so that ``deleted`` still reads it and fails closed, as before."""
    record = f"(SELECT value FROM meta WHERE key = 'review.' || {session_id})"
    said = (f"json_type({record}, '$.deleted') = 'true' "
            f"OR COALESCE(json_type({record}, '$.trash_plan'), 'null') <> 'null' "
            f"OR (json_type({record}, '$.trashed_at') = 'text' AND json_extract({record}, '$.trashed_at') <> '')")
    return f"NOT COALESCE(CASE WHEN json_valid({record}) THEN ({said}) END, 0)"   # CASE: read only valid JSON


def remove_source(conn, paths, segment_id: int, source) -> str:
    """Remove segment ``segment_id``'s own source file: ``REMOVED``; ``ABSENT`` when nothing
    is there; ``SHARED`` (logged) when nothing else holds the file back but another segment
    still needs it (``states.needs_source``, its recording in the Trash or not: ``_sharers``),
    or a recording that shares it has a Trash
    plan not finished that still has the file to move, so it is left to that segment or
    that plan; ``OUTSIDE`` (logged) when it is not in a folder source removal reaches, so it
    is left for good; or ``REFUSED`` (logged) with the file left in place for a later call.

    The caller has recorded what makes the source unneeded (a checked copy, or expiry).
    Refused: a path outside ``home_files.SOURCE_REMOVAL`` (directly in ``staging`` or
    ``audio`` under the home, a recording's suffix, no link), anything ``lstat`` does not
    show as a regular file with one link (a symlink is neither followed nor removed), an
    import's original, and, for now, a file another segment names, in any state, whose
    recording a pending command names (AUD-5: the command may need it, as a re-transcribe
    does; A8) or has a committed Trash plan whose move has not completed and that does not
    move the file (``_moves``: it left the file out, moved it already, or cannot be read).
    Once that move completes, a later call removes what the Trash left (AUD-6). One such
    plan is enough to refuse, whatever the others say. When every unfinished plan of the
    file's sharers still has it to move, the answer is ``SHARED``: the plans take it to the
    Mac Trash, so the caller's row may end. Every refusal is checked before ``SHARED``, so
    ``SHARED`` means the other segment, or the plan, is the only reason the file stays. A
    store error, or a review record that is not JSON, raises before anything is removed."""
    path = Path(os.path.abspath(source))
    if not os.path.lexists(path):
        return ABSENT
    reason = _refusal(conn, paths, path)
    if reason == home_files.OUTSIDE:
        log.warning("left the source of segment %s in place for good (%s): %s", segment_id, reason, path)
        return OUTSIDE
    if reason is not None:
        log.warning("left the source of segment %s in place (%s): %s", segment_id, reason, path)
        return REFUSED
    sharers = _sharers(conn, segment_id, path)
    if _holds(sharers, pending_sessions(conn)):
        log.info("left the source of segment %s in place for now (a pending command names a "
                 "recording that shares it): %s", segment_id, path)
        return REFUSED
    unfinished = {session for session, _ in sharers if in_trash(conn, session) and not trashed(conn, session)}
    if not all(_moves(conn, session, path) for session in unfinished):
        log.info("left the source of segment %s in place for now (a recording that shares it "
                 "has a Trash move not finished that does not move it): %s", segment_id, path)
        return REFUSED
    if unfinished:
        log.info("left the source of segment %s to the Trash (a recording that shares it has a "
                 "Trash move not finished that moves it): %s", segment_id, path)
        return SHARED
    if any(needs for _, needs in sharers):
        log.info("left the source of segment %s in place (another segment still needs it): %s",
                 segment_id, path)
        return SHARED
    try:
        os.unlink(path)
    except FileNotFoundError:
        return ABSENT
    return REMOVED


def held(conn, segment_id: int, source, busy=None) -> bool:
    """A8's hold: a pending command names the recording of another segment naming this
    source, whatever its state, so the source cannot go now. ``busy`` is
    ``pending_sessions`` when the caller has read it already."""
    if source is None:
        return False
    sharers = _sharers(conn, segment_id, Path(os.path.abspath(source)))
    return _holds(sharers, pending_sessions(conn) if busy is None else busy)


def _holds(sharers, busy) -> bool:
    return bool({session for session, _ in sharers} & busy)


def _refusal(conn, paths, path: Path):
    reason = home_files.refusal(path, paths.home, home_files.SOURCE_REMOVAL)
    if reason is not None:
        return reason
    try:
        home_files.plain_file(path)
    except home_files.NotPlainFile:
        return "not a regular file with one link"
    real = os.path.realpath(path)
    for (original,) in conn.execute("SELECT original_path FROM ingest_files"):
        if os.path.realpath(original) == real:
            return "it is an import's original"
    return None


def _sharers(conn, segment_id: int, path: Path) -> list:
    """The other segments naming this file as their source, whatever their state: each
    one's recording, and whether it still needs the file (``states.needs_source``), in the
    Trash or not. A recording whose Trash move has completed and whose plan left the file
    to this one still needs it: the file may be the last copy of its audio, which its
    deletion sends to the Mac Trash and never removes, so it is left (``SHARED``), not
    unlinked (ADV-F1). ``trash._shared`` passes over such a recording, as it moves the
    file to the Mac Trash and removes nothing."""
    return [(session_id, bool(needs))
            for other, session_id, needs in conn.execute(
                f"SELECT media_path, session_id, {states.needs_source()} FROM segments "
                "WHERE id != ? AND media_path IS NOT NULL", (segment_id,))
            if _names(other, path)]


def _moves(conn, session_id: int, path: Path) -> bool:
    """The recording's committed Trash plan still has this file to move to the Mac Trash:
    it lists it (``_names``) as an item not yet done. False when the plan left it out, has
    moved it already (what is there now is another file), or cannot be read: not the shape
    ``trash._plan`` writes, every item an object with its path, kind, identity and done."""
    plan = review.metadata(conn, session_id).get("trash_plan")
    files = plan.get("files") if isinstance(plan, dict) else None
    if not isinstance(files, list) or not all(_plan_item(entry) for entry in files):
        return False
    return any(entry["done"] is False and _names(entry["path"], path) for entry in files)


def _plan_item(entry) -> bool:
    """One item of a plan as ``trash._plan`` writes it."""
    return (isinstance(entry, dict) and isinstance(entry.get("path"), str) and isinstance(entry.get("kind"), str)
            and isinstance(entry.get("identity"), list) and isinstance(entry.get("done"), bool))


def _names(other, path: Path) -> bool:
    """``other`` names the file at ``path``: the same name, and the same real path, each in any
    spelling the disk takes for it. A link of another name is not the file: moving it moves
    only the link."""
    return home_files.same_name(other, path) and home_files.same_file(other, path)

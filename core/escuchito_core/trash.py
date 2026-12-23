"""User-directed macOS Trash lifecycle for the local review library.

Only database-owned files in explicit app directories are eligible. Vault exports,
original imported files, review history and capture/dedup identifiers are preserved.
A committed per-file plan makes partial moves retryable without reusing a replaced path.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import home_files, review

log = logging.getLogger(__name__)

# Every column naming a recording's own audio file: its sources, kept audio and clips.
_AUDIO_COLUMNS = (("segments", "media_path"), ("segments", "kept_audio_path"), ("speakers", "clip_path"))


def _now(value=None):
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ValueError("Trash time must include a timezone")
    return value.astimezone(timezone.utc)


def _date(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _save(conn, ident, data):
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (review.PREFIX + str(ident), json.dumps(data, ensure_ascii=False)))


def seed_deleted_dates(conn, now=None):
    """Give pre-feature Deleted entries a full grace period, never recording age."""
    at = _now(now).isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in conn.execute("SELECT id FROM sessions").fetchall():
            data = review.metadata(conn, row[0])
            if data.get("deleted") and not data.get("trashed_at") and not _date(data.get("deleted_at")):
                data["deleted_at"] = at
                _save(conn, row[0], data)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def move_to_trash(path):
    """Use macOS's native Trash API (no Finder automation or new dependency)."""
    from Foundation import NSFileManager, NSURL
    ok, destination, error = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(
        NSURL.fileURLWithPath_(str(path)), None, None)
    if not ok:
        raise OSError(str(error.localizedDescription()) if error else "macOS could not move this file to Trash")
    return str(destination.path())


# What the Trash says when a file in one of its folders is not one it may move.
_REFUSED = {home_files.LINKED: "Refusing a symbolic link in local Trash files",
            home_files.ESCAPES: "Local file directory escapes app storage",
            home_files.NOT_ELIGIBLE: "File is not an eligible transcript or recording"}


def _owned(path, paths, kind):
    """True when the Trash may move ``path``; False when it is not the app's (left and
    counted as preserved); ``ValueError`` when it sits in the app's folders but is not a
    file the Trash may move (``home_files``, the one classifier)."""
    scope = home_files.TRASH_TRANSCRIPT if kind == "transcript" else home_files.TRASH
    reason = home_files.refusal(path, paths.home, scope)
    if reason == home_files.OUTSIDE:
        return False
    if reason is not None:
        raise ValueError(_REFUSED[reason])
    return True


def _identity(path):
    try:
        info = home_files.plain_file(path)
    except home_files.NotPlainFile:
        raise ValueError("Trash requires a regular, unshared file") from None
    return None if info is None else [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _idle(conn, ident):
    session = conn.execute("SELECT status FROM sessions WHERE id=?", (ident,)).fetchone()
    if not session or session[0] not in ("published", "failed"):
        raise ValueError("Conversation is still active")
    if conn.execute("SELECT 1 FROM segments WHERE session_id=? AND status IN ('recording','captured','transcribing')", (ident,)).fetchone():
        raise ValueError("Conversation audio is still being processed")
    if ident in pending_sessions(conn):
        raise ValueError("Conversation has a pending operation")


require_idle = _idle


def pending_sessions(conn):
    """The conversations a pending file command names; the Trash and the kept-audio code
    (``audio_store``) leave their files alone. A payload that is not JSON raises; one that
    is JSON but not an object names no conversation, so it is passed over with a warning
    (dispatch cannot resolve it either), and keeping and expiry go on."""
    owners = set()
    for ident, kind, raw in conn.execute("SELECT id,kind,payload FROM commands WHERE done_at IS NULL AND kind IN ('retry_segment','retry_session','rename_session','set_title','reingest_file')"):
        payload = json.loads(raw or "{}")
        if not isinstance(payload, dict):
            log.warning("pending command %s has a payload that is not an object; it names no recording", ident)
            continue
        try:
            if kind == "retry_segment":
                owner = conn.execute("SELECT session_id FROM segments WHERE id=?",
                    (int(payload.get("segment_id") or payload.get("id")),)).fetchone()
                session_id = owner[0] if owner else None
            elif kind == "reingest_file":
                owner = conn.execute("SELECT session_id FROM ingest_files WHERE id=?",
                    (int(payload.get("ingest_file_id") or payload.get("id")),)).fetchone()
                session_id = owner[0] if owner else None
            else:
                session_id = int(payload.get("session_id") or payload.get("id"))
        except (TypeError, ValueError):
            continue  # malformed command cannot resolve an owner in dispatch either
        owners.add(session_id)
    return owners


def _shared(conn, ident, path):
    """True when another conversation, not in the Trash, still needs ``path``: it names it
    as its transcript, kept audio or a clip, or as a segment's source while that segment
    still needs it (``audio_store.states.needs_source``: no longer once kept or expired)
    or while a pending command names its recording (A8). The kept-audio guard counts the
    sharers of a source by the same rule, but for one case: a recording in the Trash that
    still needs the file holds it there (``audio_store.guards._sharers``), since the guard
    removes a file for good where this moves it to the Mac Trash (ADV-F1). A row names
    ``path`` in any spelling the disk takes for it (``home_files.same_file``)."""
    from .audio_store import states   # here: audio_store imports this module
    busy = None
    for table, id_field, path_field in (("sessions", "id", "transcript_path"),
                                        *((t, "session_id", c) for t, c in _AUDIO_COLUMNS)):
        needs = states.needs_source(table) if path_field == "media_path" else "1"
        for row in conn.execute(f"SELECT {path_field},{id_field},{needs} FROM {table} WHERE {id_field} != ? AND {path_field} IS NOT NULL", (ident,)):
            if not home_files.same_file(row[0], path) or review.metadata(conn, row[1]).get("trashed_at"):
                continue
            if not row[2]:
                busy = pending_sessions(conn) if busy is None else busy
                if row[1] not in busy:
                    continue
            return True
    return False


def _unrecorded(conn, paths, ident):
    """A kept file the keep step renamed into place and did not record (a crash, or the
    recording planned for the Trash meanwhile): the recording's audio too, maybe its last
    copy, so the plan moves it to the Mac Trash with the rest (ADV-F1). A regular file
    only (``lstat``); nothing else at that name is the app's."""
    from .audio_store import states   # here: audio_store imports this module
    return [(str(states.kept_file(paths, r[0])), "audio") for r in conn.execute(
        "SELECT id FROM segments WHERE session_id=? AND kept_audio_path IS NULL", (ident,))
        if states.regular_file(states.kept_file(paths, r[0]))]


def _plan(conn, paths, ident):
    files, external, seen = [], 0, set()
    row = conn.execute("SELECT transcript_path FROM sessions WHERE id=?", (ident,)).fetchone()
    candidates = [(row[0], "transcript")] if row and row[0] else []
    for table, column in _AUDIO_COLUMNS:
        candidates += [(r[0], "audio") for r in conn.execute(
            f"SELECT {column} FROM {table} WHERE session_id=? AND {column} IS NOT NULL", (ident,))]
    candidates += _unrecorded(conn, paths, ident)
    for raw, kind in candidates:
        path = Path(raw).expanduser()
        if str(path) in seen:
            continue
        seen.add(str(path))
        if not _owned(path, paths, kind):
            # Historical vault files and original file imports are not app-owned.
            external += int(path.exists())
            continue
        if _shared(conn, ident, path):
            continue  # other conversation retains ownership until its own cleanup
        identity = _identity(path)
        if identity is not None:
            files.append({"path": str(path), "kind": kind, "identity": identity, "done": False})
    return {"files": files, "preserved_external": external}


def _release_imports(conn, ident, plan):
    """An import's copy in ``staging/`` that the plan moves: the import's rows move from
    ``copied`` to ``processed``, committed with the plan and before any move, so the
    watcher's start-up pass neither copies the deleted import back nor marks it an error
    (as the kept-audio code releases it, ``audio_store.states.release_import``)."""
    planned = {item["path"] for item in plan["files"] if item["kind"] == "audio"}
    for (media,) in conn.execute("SELECT media_path FROM segments WHERE session_id=? AND source='file' "
                                 "AND media_path IS NOT NULL", (ident,)).fetchall():
        if str(Path(media).expanduser()) in planned:
            conn.execute("UPDATE ingest_files SET status='processed' WHERE status='copied' AND session_id=?", (ident,))
            return


def _trash_one(conn, paths, ident, now, mover):
    conn.execute("BEGIN IMMEDIATE")
    try:
        data = review.metadata(conn, ident)
        if not data.get("deleted") or data.get("trashed_at"):
            conn.commit()
            return None
        _idle(conn, ident)
        if "trash_plan" not in data:
            data["trash_plan"] = _plan(conn, paths, ident)
            _save(conn, ident, data)
        _release_imports(conn, ident, data["trash_plan"])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    # The plan commits before the first move. Normal edit/restore/export refuses a
    # planned conversation; retries can finish it after an interruption.
    conn.execute("BEGIN IMMEDIATE")
    try:
        data = review.metadata(conn, ident)
        _idle(conn, ident)
        for item in data["trash_plan"]["files"]:
            if item["done"]:
                continue
            path = Path(item["path"])
            if not _owned(path, paths, item["kind"]):
                raise ValueError("Planned file no longer belongs to the app")
            if _shared(conn, ident, path):
                raise ValueError("File is now referenced by another conversation; left untouched")
            current = _identity(path)
            if current is not None:
                if current != item["identity"]:
                    raise ValueError("File changed since Trash was requested; left untouched")
                destination = mover(path)
                if path.exists() or path.is_symlink():
                    raise OSError("macOS did not move the file to Trash")
                item["trash_path"] = str(destination)
            else:
                item["absent_on_retry"] = True
            item["done"] = True
            _save(conn, ident, data)
            # A crash before commit leaves an absent planned source, never a new
            # path candidate. Persist completed files even if a later move fails.
        from .speakers import heard
        heard.drop_recording(conn, ident)   # nothing is compared for a recording in the Trash
        data["trashed_at"] = now.isoformat()
        data.pop("trash_error", None)
        _save(conn, ident, data)
        conn.commit()
        return data["trash_plan"]["preserved_external"]
    except Exception as exc:
        data["trash_error"] = str(exc)
        _save(conn, ident, data)
        conn.commit()
        raise
    except BaseException:
        conn.rollback()
        raise


def empty_deleted(conn, paths, *, days=None, now=None, mover=None):
    now = _now(now)
    mover = mover or move_to_trash
    if days is not None and (type(days) is not int or not 0 <= days <= 3650):
        raise ValueError("Retention must be 0 to 3650 whole days")
    result = {"trashed": 0, "failed": 0, "errors": [], "preserved_external": 0}
    if days == 0:
        return result
    seed_deleted_dates(conn, now)
    for row in conn.execute("SELECT id FROM sessions ORDER BY id").fetchall():
        ident = row[0]
        data = review.metadata(conn, ident)
        if not data.get("deleted") or data.get("trashed_at"):
            continue
        deleted_at = _date(data.get("deleted_at"))
        if days is not None and (deleted_at is None or now - deleted_at < timedelta(days=days)):
            continue
        try:
            preserved = _trash_one(conn, paths, ident, now, mover)
            if preserved is not None:
                result["trashed"] += 1
                result["preserved_external"] += preserved
        except Exception as exc:
            conn.execute("BEGIN IMMEDIATE")
            try:
                data = review.metadata(conn, ident)
                data["trash_error"] = str(exc)
                _save(conn, ident, data)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            result["errors"].append({"id": ident, "error": str(exc)})
    result["failed"] = len(result["errors"])
    return result

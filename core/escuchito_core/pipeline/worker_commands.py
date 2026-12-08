"""Handlers for durable commands consumed by the worker role."""
from __future__ import annotations

from pathlib import Path

from .quarantine import reveal_failed
from .titling import rename_session, set_start_title

def dispatch(conn, paths, ingest, kind: str, payload: dict | None, *, now=None):
    payload = payload or {}
    if kind in ("set_title", "rename_session", "retry_session", "retry_segment", "reingest_file"):
        from .. import review
        ident = payload.get("session_id") or payload.get("id")
        if kind == "retry_segment":
            segment_id = payload.get("segment_id") or payload.get("id")
            row = conn.execute("SELECT session_id FROM segments WHERE id=?", (int(segment_id),)).fetchone()
            ident = row[0] if row else None
        elif kind == "reingest_file":
            ingest_id = payload.get("ingest_file_id") or payload.get("id")
            row = conn.execute("SELECT session_id FROM ingest_files WHERE id=?", (int(ingest_id),)).fetchone()
            ident = row[0] if row else None
        ident = int(ident) if ident is not None else None
        data = review.metadata(conn, ident)
        if data.get("trash_plan") is not None or data.get("trashed_at"):
            raise ValueError("Conversation moved to Trash or cleanup interrupted")
        if data.get("deleted"):
            raise ValueError("Restore this recording before changing it")
    if kind == "set_title":
        session_id = int(payload.get("session_id") or payload.get("id"))
        title = payload.get("title") or payload.get("t")
        if not title:
            raise ValueError("set_title requires title and session_id")
        status = conn.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
        if status is None:
            raise ValueError(f"unknown session {session_id}")
        if status["status"] in ("published", "failed"):
            return rename_session(conn, session_id, str(title), now=now)
        return set_start_title(conn, session_id, str(title), now=now)
    if kind == "rename_session":
        session_id = int(payload.get("session_id") or payload.get("id"))
        title = payload.get("title")
        if not title:
            raise ValueError("rename_session requires title and session_id")
        return rename_session(conn, session_id, str(title), now)
    if kind == "retry_segment":
        return _retry_segment(conn, int(payload.get("segment_id") or payload.get("id")), paths)
    if kind == "retry_session":
        session_id = int(payload.get("session_id") or payload.get("id"))
        rows = conn.execute(
            "SELECT id FROM segments WHERE session_id=? AND status='failed' ORDER BY seq",
            (session_id,),
        ).fetchall()
        return [_retry_segment(conn, int(row["id"]), paths) for row in rows]
    if kind == "ingest_paths":
        paths_in = payload.get("paths") or payload.get("files") or []
        results = []
        for item in paths_in:
            path = Path(item).expanduser().resolve()
            active = ingest
            if active is None or Path(getattr(active.source, "watch_dir", "")) != path.parent:
                from .decode import DecodingFolderSource
                from .ingest import PriorityWorkQueue, WatchIngest
                active = WatchIngest(
                    conn, PriorityWorkQueue(),
                    DecodingFolderSource(path.parent, paths.staging_dir),
                )
            results.append(ingest_path(active, path))
        return results
    if kind == "reingest_file":
        value = payload.get("ingest_file_id") or payload.get("id")
        if value is None:
            raise ValueError("reingest_file requires ingest_file_id")
        if ingest is None:
            row = conn.execute("SELECT original_path FROM ingest_files WHERE id=?", (int(value),)).fetchone()
            if row is None:
                raise ValueError(f"unknown ingest_file_id {value}")
            from .decode import DecodingFolderSource
            from .ingest import PriorityWorkQueue, WatchIngest
            ingest = WatchIngest(conn, PriorityWorkQueue(),
                                 DecodingFolderSource(Path(row["original_path"]).parent,
                                                      paths.staging_dir))
        return ingest.reingest(int(value))
    if kind == "shutdown_for_update":
        return {"shutdown": True}
    raise ValueError(f"unsupported worker command: {kind!r}")


def ingest_path(ingest, path: Path):
    """Explicitly ingest one path through the same copy/hash/dedupe plane."""
    source = ingest.source
    path = path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    if Path(getattr(source, "watch_dir", "")) != path.parent:
        raise ValueError("ingest source is outside its configured folder")
    return ingest.ingest_path(path.name, source_kind="dragdrop")


def _retry_segment(conn, segment_id: int, paths) -> str:
    row = conn.execute(
        "SELECT status, media_path, session_id FROM segments WHERE id=?", (segment_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown segment {segment_id}")
    parent = conn.execute(
        "SELECT status FROM sessions WHERE id=?", (row["session_id"],)
    ).fetchone()
    if parent is None:
        raise ValueError(f"segment {segment_id} has no parent session")
    if parent["status"] == "published":
        if row["status"] != "failed":
            raise ValueError(f"segment {segment_id} is not a failed published segment")
        return _recover_published(conn, segment_id, row, paths)
    if row["status"] != "failed":
        raise ValueError(f"segment {segment_id} is not retryable")
    path = reveal_failed(conn, segment_id) if row["media_path"] and Path(row["media_path"]).parent.name == "failed" else Path(row["media_path"])
    # The quarantine helper's filesystem transition is already complete by this
    # point. Keep the two database state changes together so a failed commit cannot
    # leave a captured segment under a terminal failed parent.
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute("UPDATE segments SET status='captured', error=NULL WHERE id=? AND status='failed'", (segment_id,))
        if cur.rowcount != 1:
            raise ValueError(f"segment {segment_id} changed while retry was requested")
        if parent["status"] == "failed":
            conn.execute(
                "UPDATE sessions SET status='ended', updated_at=datetime('now') "
                "WHERE id=? AND status='failed'",
                (row["session_id"],),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return str(path)


def _recover_published(conn, segment_id: int, row, paths) -> dict:
    """Create a fresh ingest attempt while preserving a published failure note."""
    from .decode import DecodingFolderSource
    from .ingest import PriorityWorkQueue, WatchIngest

    if not row["media_path"] or not Path(row["media_path"]).is_file():
        raise ValueError(f"segment {segment_id} has no retained audio")
    media = Path(row["media_path"]).resolve()
    # Always copy the exact failed segment's artifact. Looking up a parent-session
    # ingest row is wrong for native/mixed sessions because another segment may be
    # selected; the original published note must remain untouched.
    source = DecodingFolderSource(media.parent, paths.staging_dir)
    ing = WatchIngest(conn, PriorityWorkQueue(), source)
    new_session = ing.recover_path(media.name, source_kind="dragdrop")
    if new_session is None:
        raise ValueError(f"segment {segment_id} has no retained staged audio")
    fresh = conn.execute(
        "SELECT id FROM ingest_files WHERE session_id=?", (new_session,)
    ).fetchone()
    return {"session_id": int(new_session), "ingest_file_id": int(fresh["id"]) if fresh else None}

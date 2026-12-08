"""SQLite-backed crash-recovery journal for Limitless immutable page cache retirements and anchors."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .limitless_gap_spool import (
    _read_and_verify_file,
    gap_spool_device_dir,
    retire_committed_cached_pages,
)


_MAX_RECENT_COMMITTED = 4096


def _journal_key(address: Optional[str]) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", (address or "").strip().upper()) or "default"
    return f"device.limitless.{safe}.cache_journal"


def _read_journal(
    conn: Any, address: Optional[str]
) -> Tuple[List[List[Any]], Dict[str, str], List[List[Any]]]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_journal_key(address),)).fetchone()
    if not row or not row[0]:
        return [], {}, []
    try:
        data = json.loads(row[0])
    except (ValueError, TypeError):
        return [], {}, []
    if not isinstance(data, dict):
        return [], {}, []
    committed = [
        [int(item[0]), str(item[1])]
        for item in (data.get("committed") or [])
        if isinstance(item, list) and len(item) == 2 and isinstance(item[0], int) and isinstance(item[1], str)
    ]
    gen_anchors = {
        str(k): str(v)
        for k, v in (data.get("gen_anchors") or {}).items()
        if isinstance(k, str) and k and isinstance(v, str) and v
    }
    recent_fps = [
        [int(item[0]), str(item[1])]
        for item in (data.get("recent_fps") or [])
        if isinstance(item, list) and len(item) == 2 and isinstance(item[0], int) and isinstance(item[1], str)
    ]
    return committed, gen_anchors, recent_fps


def read_recent_committed_fps(conn: Any, address: Optional[str]) -> set[Tuple[int, str]]:
    """Return bounded set of recently committed ``(page_index, fp16)`` pairs for replay dedup."""
    if not address:
        return set()
    _c, _a, recent_fps = _read_journal(conn, address)
    return {(int(item[0]), str(item[1])) for item in recent_fps}


def record_cache_journal_in_txn(
    tx_conn: Any,
    address: Optional[str],
    *,
    committed_keys: Iterable[Tuple[int, str]],
    gen_anchors: Optional[Dict[str, str]] = None,
) -> None:
    """Journal committed retirement keys, recent fp16 ring, and generation->anchor links inside cursor txn."""
    if not address:
        return
    committed, anchors, recent_fps = _read_journal(tx_conn, address)
    seen = {(int(c[0]), str(c[1])) for c in committed}
    recent_seen = {(int(r[0]), str(r[1])) for r in recent_fps}
    for idx, fp in committed_keys:
        if fp:
            if (idx, fp) not in seen:
                seen.add((idx, fp))
                committed.append([int(idx), str(fp)])
            fp16 = str(fp)[:16]
            if (idx, fp16) not in recent_seen:
                recent_seen.add((idx, fp16))
                recent_fps.append([int(idx), fp16])
    if len(recent_fps) > _MAX_RECENT_COMMITTED:
        recent_fps = recent_fps[-_MAX_RECENT_COMMITTED:]
    if gen_anchors:
        for gen_id, afp in gen_anchors.items():
            if gen_id and afp:
                anchors[str(gen_id)] = str(afp)
    payload = json.dumps({"committed": committed, "gen_anchors": anchors, "recent_fps": recent_fps})
    tx_conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_journal_key(address), payload),
    )


def replay_cache_journal(
    conn: Any, staging_dir: Path, address: Optional[str]
) -> Dict[str, str]:
    """Idempotently retire any journaled committed files from disk and return active gen->anchor map."""
    if not address:
        return {}
    committed, anchors, recent_fps = _read_journal(conn, address)
    if not committed and not anchors:
        return {}
    committed_set = {(int(c[0]), str(c[1])) for c in committed}
    if committed_set:
        retire_committed_cached_pages(staging_dir, address, committed_keys=committed_set)
    # Prune gen_anchors entries whose generation no longer has any file in dev_dir,
    # and keep any committed keys whose files still exist on disk (e.g. transient unlink miss).
    dev_dir = gap_spool_device_dir(staging_dir, address)
    live_gens: set[str] = set()
    remaining_committed: List[List[Any]] = []
    if dev_dir.is_dir() and not dev_dir.is_symlink():
        for item in dev_dir.iterdir():
            if item.is_symlink() or not item.is_file() or not item.name.startswith("p") or not item.name.endswith(".bin"):
                continue
            try:
                entry = _read_and_verify_file(item)
                if entry is not None:
                    live_gens.add(entry.generation)
                    key = (entry.page.page_index, entry.page.fingerprint)
                    if key in committed_set:
                        remaining_committed.append([key[0], key[1]])
            except OSError:
                return anchors
    pruned_anchors = {g: a for g, a in anchors.items() if g in live_gens}
    if committed_set or pruned_anchors != anchors:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if remaining_committed or pruned_anchors or recent_fps:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (
                        _journal_key(address),
                        json.dumps({
                            "committed": remaining_committed,
                            "gen_anchors": pruned_anchors,
                            "recent_fps": recent_fps,
                        }),
                    ),
                )
            else:
                conn.execute("DELETE FROM meta WHERE key=?", (_journal_key(address),))
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return pruned_anchors

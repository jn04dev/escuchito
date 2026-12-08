"""Disk-backed page spool, per-address cursor, and contiguous prefix logic for Limitless drain."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import struct
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from .limitless_ranges import (
    RECORDING_GAP_MS,
    EmptyPageRanges,
    SpooledPage,
    batch_ready_to_finish,
    cleanup_abandoned_drain_dirs,
    duplicate_ingest_is_recoverable,
    group_contiguous_pages,
    hash_file_sha256,
    iter_spooled_frames,
    make_spool_room,
    merge_int_ranges as _merge_ranges,
    prune_ranges_above as _prune_ranges_above,
    record_flash_wrapped,
    safe_device_recorded_at,
    select_contiguous_prefix,
    write_spool_frames,
)
from .limitless_wire import LimitlessDeviceStatus, LimitlessFlashPage

log = logging.getLogger(__name__)

MAX_SPOOLED_PAGES = 4096
MAX_SPOOLED_BYTES = 128 * 1024 * 1024  # 128 MiB bounded disk spool cap per drain.
MAX_CORRUPT_PAGE_RETRIES = 3


def _cursor_key(address: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", address.strip().upper()) or "default"
    return f"device.limitless.{safe}.last_page"


def _cursor_fp_key(address: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", address.strip().upper()) or "default"
    return f"device.limitless.{safe}.last_page_fp"


def _bad_page_key(address: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", address.strip().upper()) or "default"
    return f"device.limitless.{safe}.bad_page"


def _quarantined_key(address: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", address.strip().upper()) or "default"
    return f"device.limitless.{safe}.quarantined"


def _read_quarantined_ranges(conn: Any, address: str) -> List[Tuple[int, int]]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_quarantined_key(address),)).fetchone()
    if not row or not row[0]:
        return []
    try:
        items = json.loads(row[0])
        if not isinstance(items, list):
            return []
        raw: List[Tuple[int, int]] = []
        for x in items:
            if isinstance(x, int) and x >= 0:
                raw.append((x, x))
            elif isinstance(x, list) and len(x) == 2 and isinstance(x[0], int) and isinstance(x[1], int) and x[1] >= x[0] >= 0:
                raw.append((x[0], x[1]))
        return [(a, b) for a, b in _merge_ranges(raw)]
    except (ValueError, TypeError):
        return []


def page_fingerprint(page: LimitlessFlashPage) -> str:
    """Stable content fingerprint of one flash page for reset/continuity verification."""
    h = hashlib.sha256()
    h.update(f"{page.page_index}:{page.timestamp_ms}:".encode("utf-8"))
    for frame in page.opus_frames:
        h.update(struct.pack("<I", len(frame)))
        h.update(frame)
    return h.hexdigest()


@contextmanager
def _atomic_write_txn(conn: Any) -> Iterator[None]:
    """Ensure multi-statement meta/event writes commit atomically even outside an active txn."""
    if getattr(conn, "in_transaction", False):
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def read_cursor_anchors(conn: Any, address: Optional[str]) -> Tuple[Optional[int], Optional[str], Dict[int, str]]:
    """Return ``(primary_page, primary_fp, all_anchors_map)`` including earlier backup anchors."""
    if not address:
        return None, None, {}
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_cursor_fp_key(address),)).fetchone()
    if row is None or not row[0]:
        return None, None, {}
    raw = str(row[0])
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            page = int(data["page"])
            fp = str(data["fp"])
            if page >= 0 and fp:
                anchors: Dict[int, str] = {page: fp}
                for item in data.get("history") or ():
                    if isinstance(item, list) and len(item) == 2 and isinstance(item[0], int) and item[0] >= 0 and item[1]:
                        anchors[item[0]] = str(item[1])
                return page, fp, anchors
        except (ValueError, TypeError, KeyError):
            return None, None, {}
        return None, None, {}
    lp = read_last_page(conn, address)
    return (lp, raw, {lp: raw}) if lp >= 0 else (None, None, {})


def read_cursor_anchor(conn: Any, address: Optional[str]) -> Tuple[Optional[int], Optional[str]]:
    """Return ``(anchor_page_index, anchor_fingerprint)`` for the last content-bearing page."""
    p, fp, _ = read_cursor_anchors(conn, address)
    return p, fp


def read_last_page_fp(conn: Any, address: Optional[str]) -> Optional[str]:
    """Saved content fingerprint of the last content-bearing anchor page, or None if unset."""
    return read_cursor_anchor(conn, address)[1]


def read_last_page(conn: Any, address: Optional[str]) -> int:
    """Last successfully ingested flash page index for ``address``, or -1 if none."""
    if not address:
        return -1
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_cursor_key(address),)).fetchone()
    if row is None:
        return -1
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return -1


def write_last_page(
    conn: Any,
    address: Optional[str],
    page_index: int,
    *,
    fingerprint: Optional[str] = None,
    anchor_page: Optional[int] = None,
    extra_anchors: Optional[Sequence[Tuple[int, str]]] = None,
) -> None:
    """Atomically persist ``last_page`` and (when content-bearing) the continuity anchors."""
    if not address:
        return
    with _atomic_write_txn(conn):
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_cursor_key(address), str(int(page_index))),
        )
        if page_index < 0:
            conn.execute(
                "DELETE FROM meta WHERE key IN (?, ?, ?)",
                (_cursor_fp_key(address), _bad_page_key(address), _quarantined_key(address)),
            )
        else:
            if fingerprint:
                eff_anchor = int(page_index if anchor_page is None else anchor_page)
                _, _, existing = read_cursor_anchors(conn, address)
                for p_idx, p_fp in (extra_anchors or ()):
                    if p_idx >= 0 and p_fp:
                        existing[int(p_idx)] = str(p_fp)
                existing[eff_anchor] = str(fingerprint)
                ordered = sorted(existing.items())
                # Retain earliest anchor plus most recent 7 anchors (8 total) for corrupt-anchor continuity.
                kept = ordered if len(ordered) <= 8 else [ordered[0]] + ordered[-7:]
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (_cursor_fp_key(address), json.dumps({"page": eff_anchor, "fp": fingerprint, "history": [[k, v] for k, v in kept]})),
                )
            remaining = _prune_ranges_above(_read_quarantined_ranges(conn, address), int(page_index))
            if remaining:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (_quarantined_key(address), json.dumps(remaining[-64:])),
                )
            else:
                conn.execute("DELETE FROM meta WHERE key=?", (_quarantined_key(address),))


def _read_bad_page_attempts(conn: Any, bad_key: str, page_index: int) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (bad_key,)).fetchone()
    if row and row[0]:
        try:
            data = json.loads(row[0])
            if int(data["page"]) == page_index:
                return int(data["attempts"]) + 1
        except (ValueError, TypeError, KeyError):
            pass
    return 1


def _record_bad_page_attempt(conn: Any, bad_key: str, page_index: int, attempts: int) -> None:
    with _atomic_write_txn(conn):
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (bad_key, json.dumps({"page": page_index, "attempts": attempts})),
        )


def apply_corrupt_page_quarantine(
    conn: Any,
    address: Optional[str],
    spooled: Dict[int, SpooledPage],
    bad_page_indices: Set[int],
    *,
    last_ingested: int,
    device_status: Optional[LimitlessDeviceStatus],
    now_iso: str,
    empty_ranges: Optional[EmptyPageRanges] = None,
    initial_oldest: Optional[int] = None,
) -> Set[int]:
    """Quarantine persistently corrupt flash pages after ``MAX_CORRUPT_PAGE_RETRIES`` tries.

    Persists consecutive quarantined pages as compressed ``[start, end]`` ranges so long
    corrupt leading runs (>64 pages) never lose page 0 before the first healthy audio page.
    """
    if not address:
        return set()
    bad_key = _bad_page_key(address)
    q_key = _quarantined_key(address)
    if not bad_page_indices:
        with _atomic_write_txn(conn):
            conn.execute("DELETE FROM meta WHERE key IN (?, ?)", (bad_key, q_key))
        return set()
    persisted_ranges = _read_quarantined_ranges(conn, address)
    quarantined_now: Set[int] = set()
    for q in sorted(bad_page_indices):
        if q > last_ingested and q not in spooled and any(a <= q <= b for a, b in persisted_ranges):
            if empty_ranges is not None:
                empty_ranges.add(q)
            else:
                spooled[q] = SpooledPage(q, None, 0, None, "")
            quarantined_now.add(q)
    _probe, highest, _gap, _wrap = select_contiguous_prefix(
        spooled,
        last_ingested=last_ingested,
        device_status=device_status,
        empty_ranges=empty_ranges,
        initial_oldest=initial_oldest,
    )
    oldest = device_status.oldest_flash_page if device_status is not None else None
    if highest > last_ingested:
        expected = highest + 1
    elif last_ingested >= 0:
        expected = max(last_ingested + 1, oldest) if oldest is not None else last_ingested + 1
    elif initial_oldest is not None:
        expected = initial_oldest
    elif oldest is not None:
        expected = oldest
    else:
        expected = 0
    if expected not in bad_page_indices or expected in spooled or (empty_ranges is not None and empty_ranges.contains(expected)):
        return quarantined_now
    attempts = _read_bad_page_attempts(conn, bad_key, expected)
    if attempts < MAX_CORRUPT_PAGE_RETRIES:
        _record_bad_page_attempt(conn, bad_key, expected, attempts)
        return quarantined_now
    updated_ranges = _merge_ranges(persisted_ranges, extra=expected)[-64:]
    with _atomic_write_txn(conn):
        conn.execute("DELETE FROM meta WHERE key=?", (bad_key,))
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (q_key, json.dumps(updated_ranges)),
        )
        conn.execute(
            "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
            ("limitless_page_skipped", json.dumps({"address": address, "page_index": expected, "attempts": attempts}), now_iso),
        )
    if empty_ranges is not None:
        empty_ranges.add(expected)
    else:
        spooled[expected] = SpooledPage(expected, None, 0, None, "")
    quarantined_now.add(expected)
    return quarantined_now


def resolve_cursor_continuity(
    conn: Any,
    address: Optional[str],
    *,
    last_ingested: int,
    original_last_ingested: int,
    anchor_page: Optional[int],
    anchor_fp: Optional[str],
    anchor_seen: bool,
    cursor_reset: bool,
    cursor_diverged: bool,
    spooled_empty: bool,
    complete: bool,
    parse_errors: int,
    pages_received: int,
    max_received_page: int,
    device_status: Optional[LimitlessDeviceStatus],
    bad_page_indices: Optional[Set[int]] = None,
    now_iso: Optional[str] = None,
    verified_backup_anchor: Optional[Tuple[int, str]] = None,
) -> Optional[int]:
    """Validate cursor continuity after BLE reception and apply any required cursor reset.

    Returns ``None`` when drain may proceed to ingest spooled pages, or an integer cursor
    value when the pass must abort early (``-1`` after resetting a diverged/reset cursor,
    or ``original_last_ingested`` when the continuity anchor was missing in range).
    """
    has_authoritative_newest = (
        device_status is not None and device_status.newest_flash_page is not None
    )
    if (
        spooled_empty
        and not cursor_reset
        and not has_authoritative_newest
        and complete
        and parse_errors == 0
        and last_ingested >= 0
        and pages_received > 0
        and 0 <= max_received_page < last_ingested
    ):
        log.warning(
            "limitless complete batch (%d pages, max %d) fell below cursor %d; resetting cursor for next sync",
            pages_received,
            max_received_page,
            last_ingested,
        )
        write_last_page(conn, address, -1)
        return -1

    if cursor_diverged:
        write_last_page(conn, address, -1)
        return -1

    if cursor_reset:
        write_last_page(conn, address, -1)
        return None

    if anchor_page is not None and anchor_fp is not None and last_ingested >= 0:
        oldest = device_status.oldest_flash_page if device_status is not None else None
        if oldest is None or oldest <= anchor_page:
            if not anchor_seen:
                if address and bad_page_indices and anchor_page in bad_page_indices:
                    bad_key = _bad_page_key(address)
                    attempts = _read_bad_page_attempts(conn, bad_key, anchor_page)
                    if attempts >= MAX_CORRUPT_PAGE_RETRIES:
                        if verified_backup_anchor is not None:
                            b_page, b_fp = verified_backup_anchor
                            log.warning(
                                "limitless anchor %d corrupt (%d tries); continuity verified via backup anchor %d, retaining cursor %d",
                                anchor_page, attempts, b_page, last_ingested,
                            )
                            with _atomic_write_txn(conn):
                                conn.execute("DELETE FROM meta WHERE key=?", (bad_key,))
                                if now_iso:
                                    conn.execute(
                                        "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
                                        ("limitless_anchor_corrupt", json.dumps({"address": address, "page_index": anchor_page, "attempts": attempts, "backup_anchor": b_page}), now_iso),
                                    )
                                write_last_page(conn, address, last_ingested, fingerprint=b_fp, anchor_page=b_page)
                            return None
                        log.warning(
                            "limitless saved anchor page %d failed decode %d times; resetting cursor for replay",
                            anchor_page, attempts,
                        )
                        with _atomic_write_txn(conn):
                            if now_iso:
                                conn.execute(
                                    "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
                                    ("limitless_anchor_corrupt", json.dumps({"address": address, "page_index": anchor_page, "attempts": attempts}), now_iso),
                                )
                            write_last_page(conn, address, -1)
                        return -1
                    _record_bad_page_attempt(conn, bad_key, anchor_page, attempts)
                log.warning(
                    "limitless anchor page %d was not observed in stream (oldest=%s); "
                    "refusing to advance cursor %d without continuity verification",
                    anchor_page,
                    oldest,
                    last_ingested,
                )
                return original_last_ingested
        elif oldest <= last_ingested:
            log.warning(
                "limitless anchor page %d rolled off flash while oldest=%d <= cursor=%d; "
                "resetting cursor to replay from oldest available page",
                anchor_page,
                oldest,
                last_ingested,
            )
            write_last_page(conn, address, -1)
            return -1

    return None

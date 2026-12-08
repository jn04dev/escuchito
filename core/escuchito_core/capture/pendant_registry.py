"""Multi-pendant pairing registry stored in ``meta`` (zero SQLite migrations).

Remembers multiple paired wearables (address, advertised name, adapter_id,
model/firmware metadata, timestamps) under ``device.paired.<canonical_address>``
so users can switch their active wearable cleanly without wiping another unit's
pairing or nickname.

Preserves Escuchito's single-active-capture invariant (``one_recording``): only
ONE wearable is active (written into ``device.claimed_*``) at a time.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, List, Optional

from .adapter import DEFAULT_ADAPTER_ID, M_CLAIMED_ADAPTER, read_claimed_adapter
from .device_address import InvalidAddress, canonical_address, claimed_address
from .device_names import get_display_name

PREFIX = "device.paired."
M_CLAIMED_ADDRESS = "device.claimed_address"
M_CLAIMED_NAME = "device.claimed_name"
M_CLAIMED_AT = "device.claimed_at"


def _key(address: str) -> str:
    return f"{PREFIX}{canonical_address(address)}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_record(raw: str) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("address"), str):
            return data
    except (TypeError, ValueError):
        pass
    return None


def remember_paired(
    conn,
    *,
    address: str,
    name: str,
    adapter_id: str = DEFAULT_ADAPTER_ID,
    model_number: Optional[str] = None,
    firmware_revision: Optional[str] = None,
) -> dict[str, Any]:
    """Insert or update one paired wearable in ``device.paired.<address>``."""
    canon = canonical_address(address)
    now = _now_iso()
    existing_row = conn.execute("SELECT value FROM meta WHERE key=?", (_key(canon),)).fetchone()
    existing = _parse_record(existing_row[0]) if existing_row else None
    record = {
        "address": canon,
        "name": (name or (existing.get("name") if existing else None) or "Omi").strip(),
        "adapter_id": (adapter_id or (existing.get("adapter_id") if existing else None) or DEFAULT_ADAPTER_ID).strip(),
        "paired_at": (existing.get("paired_at") if existing else None) or now,
        "last_used_at": now,
        "model_number": model_number if model_number is not None else (existing.get("model_number") if existing else None),
        "firmware_revision": firmware_revision if firmware_revision is not None else (existing.get("firmware_revision") if existing else None),
    }
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_key(canon), json.dumps(record)),
    )
    return record


def get_paired(conn, address: str) -> Optional[dict[str, Any]]:
    """Fetch one remembered paired wearable by canonical address, or None."""
    try:
        canon = canonical_address(address)
    except InvalidAddress:
        return None
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_key(canon),)).fetchone()
    if row is not None:
        return _parse_record(row[0])
    # Fall back to legacy 1.0.0 single-claim row if not yet backfilled.
    if claimed_address(conn) == canon:
        name_row = conn.execute("SELECT value FROM meta WHERE key=?", (M_CLAIMED_NAME,)).fetchone()
        return {
            "address": canon,
            "name": (str(name_row[0]) if name_row and name_row[0] else "Omi"),
            "adapter_id": read_claimed_adapter(conn),
            "paired_at": None,
            "last_used_at": None,
            "model_number": None,
            "firmware_revision": None,
        }
    return None


def list_paired(conn) -> List[dict[str, Any]]:
    """List every paired wearable (active first, then most recently used)."""
    active = claimed_address(conn)
    rows = conn.execute(
        "SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
        (len(PREFIX), PREFIX),
    ).fetchall()
    by_addr: dict[str, dict[str, Any]] = {}
    for _key_str, raw in rows:
        rec = _parse_record(raw)
        if rec is None:
            continue
        try:
            canon = canonical_address(rec["address"])
        except InvalidAddress:
            continue
        by_addr[canon] = {**rec, "address": canon}

    # Include legacy 1.0.0 active claim seamlessly if not yet in device.paired.*.
    if active and active not in by_addr:
        name_row = conn.execute("SELECT value FROM meta WHERE key=?", (M_CLAIMED_NAME,)).fetchone()
        by_addr[active] = {
            "address": active,
            "name": (str(name_row[0]) if name_row and name_row[0] else "Omi"),
            "adapter_id": read_claimed_adapter(conn),
            "paired_at": None,
            "last_used_at": None,
            "model_number": None,
            "firmware_revision": None,
        }

    out: List[dict[str, Any]] = []
    for canon, rec in by_addr.items():
        nickname = get_display_name(conn, canon)
        out.append({
            "address": canon,
            "name": rec.get("name") or "Omi",
            "nickname": nickname,
            "display_name": nickname or rec.get("name") or "Omi",
            "adapter_id": rec.get("adapter_id") or DEFAULT_ADAPTER_ID,
            "active": canon == active,
            "paired_at": rec.get("paired_at"),
            "last_used_at": rec.get("last_used_at"),
            "model_number": rec.get("model_number"),
            "firmware_revision": rec.get("firmware_revision"),
        })
    # Sort active first, then most recently used (ISO timestamps descending), then name.
    out.sort(key=lambda item: (item["display_name"].lower(), item["address"]))
    out.sort(key=lambda item: item["last_used_at"] or "", reverse=True)
    out.sort(key=lambda item: 0 if item["active"] else 1)
    return out


def switch_active_pendant(conn, address: str) -> dict[str, Any]:
    """Switch the active wearable to another already-paired unit without wiping others.

    Also ensures the previously active wearable is saved in ``device.paired.*``
    so switching back later never requires re-pairing.
    """
    own_txn = not getattr(conn, "in_transaction", False)
    if own_txn:
        conn.execute("BEGIN IMMEDIATE")
    try:
        target_canon = canonical_address(address)
        target = get_paired(conn, target_canon)
        if target is None:
            raise ValueError("That wearable is not paired yet")

        prev_addr = claimed_address(conn)
        if prev_addr and prev_addr != target_canon:
            prev_name_row = conn.execute("SELECT value FROM meta WHERE key=?", (M_CLAIMED_NAME,)).fetchone()
            prev_name = str(prev_name_row[0]) if prev_name_row and prev_name_row[0] else "Omi"
            remember_paired(
                conn,
                address=prev_addr,
                name=prev_name,
                adapter_id=read_claimed_adapter(conn),
            )

        updated = remember_paired(
            conn,
            address=target_canon,
            name=target.get("name") or "Omi",
            adapter_id=target.get("adapter_id") or DEFAULT_ADAPTER_ID,
            model_number=target.get("model_number"),
            firmware_revision=target.get("firmware_revision"),
        )
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [
                (M_CLAIMED_ADDRESS, target_canon),
                (M_CLAIMED_NAME, updated["name"]),
                (M_CLAIMED_ADAPTER, updated["adapter_id"]),
                (M_CLAIMED_AT, str(int(time.time()))),
            ],
        )
        if own_txn:
            conn.commit()
        return updated
    except BaseException:
        if own_txn and getattr(conn, "in_transaction", False):
            conn.rollback()
        raise


def forget_paired(conn, address: str) -> bool:
    """Remove one wearable from the paired registry (and clear active claim if it was active)."""
    own_txn = not getattr(conn, "in_transaction", False)
    if own_txn:
        conn.execute("BEGIN IMMEDIATE")
    try:
        canon = canonical_address(address)
        existed = get_paired(conn, canon) is not None
        conn.execute("DELETE FROM meta WHERE key=?", (_key(canon),))
        if claimed_address(conn) == canon:
            conn.execute(
                "DELETE FROM meta WHERE key IN (?, ?, ?, ?)",
                (M_CLAIMED_ADDRESS, M_CLAIMED_NAME, M_CLAIMED_AT, M_CLAIMED_ADAPTER),
            )
        if own_txn:
            conn.commit()
        return existed
    except BaseException:
        if own_txn and getattr(conn, "in_transaction", False):
            conn.rollback()
        raise

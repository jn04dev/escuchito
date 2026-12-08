"""Recognised devices: pendants the app knows about but does not collect from.

Each recognised pendant is stored under its own keys in ``meta``::

    device.registry.<address>.name        advertised name at recognition ("Omi")
    device.registry.<address>.added_at    ISO time it was first recognised
    device.registry.<address>.check       JSON of the last successful read-only check
    device.registry.<address>.last_error  JSON {"at", "message"} of a later failed check

``<address>`` is always the canonical form (``device_address.canonical_address``), so one
pendant has one set of keys however it was named, and an address that does not validate
is never a key.

These never share a key with the claimed device (``device.claimed_*``) or with the
unkeyed ``device.*`` keys the device runtime and storage guard read for the paired pendant, so
nothing here can change what the supervisor collects from. The claimed address is
refused on save and hidden on list, so a device that is later claimed through "Pair
another device" stops showing as merely recognised.

Like the claim, the address is CoreBluetooth's identifier for this Mac only; it is
local state and never leaves the store.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import List

from .device_address import InvalidAddress, canonical_address, claimed_address

PREFIX = "device.registry."
_FIELDS = ("name", "added_at", "check", "last_error")


def _key(address: str, field: str) -> str:
    return f"{PREFIX}{address}.{field}"


def _upsert(conn, rows) -> None:
    conn.executemany(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        rows,
    )


def save_recognition(conn, recognition) -> None:
    """Store a successful check. Clears any earlier failure; keeps the first ``added_at``."""
    address = canonical_address(recognition.address)
    if address == claimed_address(conn):
        raise ValueError("the paired device is not stored as a recognised device")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                 (_key(address, "added_at"), now))
    _upsert(conn, [
        (_key(address, "name"), recognition.name or "Omi"),
        (_key(address, "check"), json.dumps({**recognition.to_dict(), "address": address})),
    ])
    conn.execute("DELETE FROM meta WHERE key=?", (_key(address, "last_error"),))


def record_check_failure(conn, address: str, message: str) -> bool:
    """Note a failed re-check on a recognised device, keeping its last good reading.

    Returns False, and stores nothing, for an address that is not recognised: a device
    whose first check failed is not added.
    """
    address = canonical_address(address)
    if conn.execute("SELECT 1 FROM meta WHERE key=?", (_key(address, "check"),)).fetchone() is None:
        return False
    _upsert(conn, [(_key(address, "last_error"), json.dumps(
        {"at": datetime.now(timezone.utc).isoformat(), "message": str(message)}))])
    return True


def list_recognised(conn) -> List[dict]:
    """Every recognised device except the claimed one, oldest first."""
    rows = conn.execute(
        "SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?", (len(PREFIX), PREFIX)
    ).fetchall()
    devices: dict = {}
    for key, value in rows:
        address, _, field = key[len(PREFIX):].rpartition(".")
        if field not in _FIELDS:
            continue
        try:
            address = canonical_address(address)
        except InvalidAddress:
            continue
        devices.setdefault(address, {})[field] = value
    claimed = claimed_address(conn)
    out = []
    for address, fields in devices.items():
        if address == claimed or "check" not in fields:
            continue
        out.append({
            "address": address,
            "name": fields.get("name") or "Omi",
            "added_at": fields.get("added_at"),
            "check": _loads(fields.get("check")),
            "last_error": _loads(fields.get("last_error")),
        })
    out.sort(key=lambda d: (d["added_at"] or "", d["address"]))
    return out


def forget_device(conn, address: str) -> bool:
    """Remove one recognised device. Returns whether it was there. Touches nothing else."""
    address = canonical_address(address)
    keys = [_key(address, f) for f in _FIELDS]
    placeholders = ",".join("?" * len(keys))
    had = conn.execute(f"SELECT 1 FROM meta WHERE key IN ({placeholders})", keys).fetchone()
    conn.execute(f"DELETE FROM meta WHERE key IN ({placeholders})", keys)
    return had is not None


def _loads(value):
    if value is None:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None

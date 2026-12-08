"""User-assigned display names for claimed devices.

Nicknames are presentation metadata. They deliberately live separately from the
advertised/claimed device name so a re-pair of the same device keeps the user's
choice without changing device identity.
"""
from __future__ import annotations

import unicodedata

_PREFIX = "device.display_name."
_MAX_NAME_LENGTH = 64


def _key(device_id: str) -> str:
    if not isinstance(device_id, str) or not device_id or _has_control(device_id):
        raise ValueError("device_id must be a non-empty string without control characters")
    return _PREFIX + device_id


def _has_control(value: str) -> bool:
    for char in value:
        # ZWJ/ZWNJ are essential parts of many otherwise ordinary emoji and
        # scripts; other format controls (including bidi overrides) are not
        # suitable for a user-visible label.
        if char in "\u200c\u200d":
            continue
        if unicodedata.category(char) in {"Cc", "Cs", "Cf"}:
            return True
    return False


def _validate_name(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError("display name must be a string")
    if _has_control(name):
        raise ValueError("display name must not contain control characters")
    trimmed = name.strip()
    if len(trimmed) > _MAX_NAME_LENGTH:
        raise ValueError("display name must be at most 64 characters")
    return trimmed


def get_display_name(conn, device_id: str) -> str | None:
    """Return the nickname for ``device_id``, or ``None`` when unset."""
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_key(device_id),)).fetchone()
    return str(row[0]) if row is not None else None


def set_display_name(conn, device_id: str, name: str) -> str | None:
    """Set, trim, or clear a device nickname and return its stored value."""
    key = _key(device_id)
    trimmed = _validate_name(name)
    if not trimmed:
        conn.execute("DELETE FROM meta WHERE key=?", (key,))
        return None
    conn.execute(
        "INSERT INTO meta(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, trimmed),
    )
    return trimmed


__all__ = ["get_display_name", "set_display_name"]

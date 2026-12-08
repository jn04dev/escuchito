"""FR-57 conservative ambient classification for drained Omi files."""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Union

from ..capture import rtc_evidence
from .gated_transition import (
    _clear_gate_intent,
    _commit_gate_transition,
    _delete_original_after_commit,
    _new_gate_intent,
    _require_autocommit,
    _require_intent_store,
)
from .quarantine import QuarantineKind, copy_audio


STANDBY_AMBIENT = "standby_ambient"


@dataclass(frozen=True)
class AmbientResult:
    segment_id: int
    quarantined: bool
    reason: Optional[str]
    corrected_start: Optional[datetime]
    corrected_end: Optional[datetime]
    media_path: Optional[Path]


def _aware_iso(value: object) -> Optional[datetime]:
    try:
        instant = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if instant.tzinfo is None or instant.utcoffset() is None:
        return None
    return instant.astimezone(timezone.utc)


def _file_ts(session_uuid: object) -> Optional[int]:
    try:
        prefix, value = str(session_uuid).rsplit("-", 1)
        if not prefix.startswith("offline-"):
            return None
        timestamp = int(value)
    except (TypeError, ValueError):
        return None
    return timestamp if timestamp >= 0 else None


def _device_id(session_uuid: object) -> Optional[str]:
    """The device that produced this offline session, from ``offline-<id>-<file_ts>``."""
    text = str(session_uuid)
    if not text.startswith("offline-"):
        return None
    body, _, tail = text.rpartition("-")
    if not tail.isdigit():
        return None
    return body[len("offline-"):] or None


def _rtc_values(
    conn: sqlite3.Connection, session_uuid: object
) -> Optional[tuple[int, int]]:
    """This FILE's frozen RTC evidence, checked against this file's device.

    See ``capture.rtc_evidence`` for why the delta is frozen at drain time rather than
    read live, and for the limit that remains (a backlog spanning a reboot still gets one
    delta, per lesson L16).
    """
    device_id = _device_id(session_uuid)
    if device_id is None:
        return None
    return rtc_evidence.read_evidence(conn, str(session_uuid), device_id)


def _standby_windows(
    conn: sqlite3.Connection,
) -> list[tuple[datetime, datetime]]:
    """Return only explicitly closed, internally consistent standby intervals."""
    rows = conn.execute(
        "SELECT payload, created_at FROM events "
        "WHERE kind='presence_changed' ORDER BY created_at, id"
    ).fetchall()
    opened: Optional[datetime] = None
    windows: list[tuple[datetime, datetime]] = []
    for row in rows:
        at = _aware_iso(row["created_at"])
        try:
            payload = json.loads(row["payload"])
            old = payload["from"]
            new = payload["to"]
        except (KeyError, TypeError, json.JSONDecodeError):
            opened = None
            continue
        if at is None or not isinstance(old, str) or not isinstance(new, str):
            opened = None
            continue
        if new == "standby" and old != "standby":
            opened = at
            continue
        if old == "standby" and new != "standby":
            if opened is not None and opened <= at:
                windows.append((opened, at))
            opened = None
            continue
        if opened is not None:
            # An event that does not continue the replayed standby state makes this
            # candidate interval unprovable.
            opened = None
    return windows


def _classifiable_window(
    conn: sqlite3.Connection,
    session_uuid: object,
    duration_s: object,
) -> Optional[tuple[datetime, datetime]]:
    rtc = _rtc_values(conn, session_uuid)
    file_ts = _file_ts(session_uuid)
    try:
        duration = float(duration_s)
    except (TypeError, ValueError):
        return None
    if (
        rtc is None
        or file_ts is None
        or not math.isfinite(duration)
        or duration < 0
    ):
        return None
    delta, device_rtc = rtc
    device_end = file_ts + duration
    # A recording later than the RTC observed at this connect proves that the
    # device clock has rewound (or that these metadata do not describe this epoch).
    if file_ts > device_rtc or device_end > device_rtc:
        return None
    try:
        start = datetime.fromtimestamp(file_ts + delta, tz=timezone.utc)
        end = start + timedelta(seconds=duration)
    except (OverflowError, OSError, ValueError):
        return None
    return start, end


def classify_segment(
    conn: sqlite3.Connection,
    segment_id: int,
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
    duration_s: Optional[float] = None,
    now: Optional[datetime] = None,
) -> AmbientResult:
    """Quarantine only a file provably contained by one closed standby interval."""
    row = conn.execute(
        "SELECT s.source, s.status, s.media_path, s.duration_s, ss.uuid "
        "FROM segments s JOIN sessions ss ON ss.id=s.session_id WHERE s.id=?",
        (segment_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"no segment id={segment_id!r}")
    media = Path(row["media_path"]) if row["media_path"] else None
    if row["source"] != "omi_offline":
        return AmbientResult(segment_id, False, None, None, None, media)
    if row["status"] != "captured":
        raise ValueError(
            f"ambient classification requires captured status, got {row['status']!r}"
        )

    corrected = _classifiable_window(
        conn,
        row["uuid"],
        row["duration_s"] if duration_s is None else duration_s,
    )
    if corrected is None:
        return AmbientResult(segment_id, False, None, None, None, media)
    start, end = corrected
    contained = any(
        window_start <= start and end <= window_end
        for window_start, window_end in _standby_windows(conn)
    )
    if not contained:
        return AmbientResult(segment_id, False, None, start, end, media)
    if media is None:
        raise ValueError(f"ambient segment {segment_id} has no container media_path")

    _require_intent_store(conn)
    _require_autocommit(conn, "ambient classification")
    copied = copy_audio(
        media,
        app_support_root,
        QuarantineKind.GATED,
        vault_root=vault_root,
        now=now,
    )
    # This is a CONSTRUCTION-based gate, not a measured one: containment inside a closed
    # standby window is the whole decision, so there is no RMS score and the envelope
    # carries the routing reason instead. Carrying it IN the envelope is what makes it
    # survive a crash -- the reconciler forward-rolls from the envelope, so a reason
    # written in a second statement after the CAS is simply absent on replay, and a
    # gated segment missing STANDBY_AMBIENT is one the publish filter no longer excludes.
    # `error` stays STANDBY_AMBIENT because `worker._publish_ready` keys its
    # publish exclusion on exactly that value; `withheld_reason` is what a reader sees.
    intent = _new_gate_intent(
        segment_id,
        copied,
        withheld_reason="recorded in range with no capture command (standby ambient)",
        error=STANDBY_AMBIENT,
    )
    _commit_gate_transition(conn, intent)
    _delete_original_after_commit(
        intent,
        app_support_root,
        vault_root=vault_root,
    )
    _clear_gate_intent(conn, intent)
    return AmbientResult(
        segment_id,
        True,
        STANDBY_AMBIENT,
        start,
        end,
        copied.path,
    )


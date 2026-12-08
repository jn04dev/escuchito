"""Per-file RTC evidence: the contract between the drain that pulls a file and the
FR-57 classifier that later decides whether it was ambient.

Why this is its own module, and not in ``device_sync.pipeline`` where it was written:

* ``pipeline.ambient_classify`` needs ``rtc_evidence_key``. Reaching into
  ``capture.device_sync.pipeline`` for one f-string made a database-only classifier
  import a 1000-line async drain module, and added a ``pipeline -> capture`` edge to a
  codebase whose other new module in the same change exists to keep those layers apart.
* the three ``standby.*`` key names were declared here a THIRD time -- ``standby.py``
  writes them, and this reads them. That is the same silent-failure shape
  ``capture.device_meta`` was created to abolish: rename one side and the reader finds
  nothing, which for FR-57 means it silently stops classifying and every ambient
  recording publishes as a real conversation.

Stdlib only, deliberately, so either side can import it.

WHAT THE EVIDENCE IS FOR. FR-57 maps a device file timestamp to wall-clock through the
RTC delta, and the CV1 has no hardware RTC: its clock rewinds to the last sync on every
reboot. A delta is therefore only meaningful for files from the same device AND the same
clock epoch. Reading the live ``standby.*`` rows at classification time bound the delta
to whichever connect happened most recently, so the same file could classify differently
depending on when the worker reached it.

KNOWN LIMIT, do not read this as more than it is. Freezing at publication binds the
observation to the drain that pulled the file, which is one connection and one epoch --
but the FILES on flash are not all from that epoch. Project lesson L16 (2026-07-25)
records a drain whose set spanned a rewind: applying that session's correction to the
older files placed a 07-22 recording after the run that pulled it. One delta per drain is
therefore still wrong for a backlog that spans a reboot, and the ``file_ts > device_rtc``
guard only catches files stamped in the FUTURE of the connect, not ones stamped in a
stale past epoch. Per-file epoch proof is unsolved and is carried, not claimed.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Optional

# Written by capture.standby at each connect, read here. standby imports these rather
# than declaring its own copies, so this really is the single declaration -- an earlier
# version of this comment claimed that while standby still owned duplicates.
M_RTC_DELTA = "standby.rtc_delta_s"
M_DEVICE_RTC = "standby.device_rtc"
M_RTC_VALID = "standby.rtc_valid"

RTC_EVIDENCE_PREFIX = "standby.rtc_evidence."


def rtc_evidence_key(file_uuid: str) -> str:
    return f"{RTC_EVIDENCE_PREFIX}{file_uuid}"


def write_evidence(
    conn: sqlite3.Connection, file_uuid: str, device_id: str
) -> None:
    """Freeze this connect's RTC observation against this file.

    Call INSIDE the transaction that publishes the file, so evidence and file commit
    together. Writes nothing when the device RTC is untrusted, which leaves the file
    unclassifiable -- FR-57's conservative direction, since it never silently drops
    possibly-intended audio.
    """
    rows = conn.execute(
        "SELECT key, value FROM meta WHERE key IN (?,?,?)",
        (M_RTC_DELTA, M_DEVICE_RTC, M_RTC_VALID),
    ).fetchall()
    values = {str(r["key"]): str(r["value"]) for r in rows}
    if values.get(M_RTC_VALID) != "1":
        return
    try:
        payload = json.dumps(
            {
                "device_id": device_id,
                "delta_s": int(values[M_RTC_DELTA]),
                "device_rtc": int(values[M_DEVICE_RTC]),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    except (KeyError, ValueError):
        return
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (rtc_evidence_key(file_uuid), payload),
    )


def read_evidence(
    conn: sqlite3.Connection, file_uuid: str, device_id: str
) -> Optional[tuple[int, int]]:
    """This file's frozen ``(delta_s, device_rtc)``, or None if it cannot be trusted.

    ``device_id`` is CHECKED, not merely stored. Be honest about the reach: the
    production writer derives the meta key and the stored id from the SAME device_id, so
    a mismatch is not reachable through `publish_file` today. This is defence in depth
    against hand-edited, corrupted, or hand-migrated meta -- and against a future writer
    that keys evidence differently -- because evidence from another device describes an
    unrelated clock, and a wrong verdict here diverts a real recording into gated/. A
    mismatch reads as no evidence, which routes the file to ordinary away-capture.
    """
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (rtc_evidence_key(str(file_uuid)),)
    ).fetchone()
    if row is None:
        return None
    try:
        evidence = json.loads(row["value"])
        # Valid JSON is not necessarily an OBJECT: a stored `[]` would raise
        # AttributeError on .get() rather than reading as absent evidence, turning a
        # conservative publish into a failed segment.
        if not isinstance(evidence, dict):
            return None
        if str(evidence.get("device_id")) != str(device_id):
            return None
        return int(evidence["delta_s"]), int(evidence["device_rtc"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None

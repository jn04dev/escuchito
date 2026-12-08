"""The storage guard's decrease ledger: which falls in storage the drain explains.

The guard (``storage_guard``) must not take a fall in the pendant's storage for a drain,
because a reformat or a bad status read looks the same; only the drain layer knows which
files it removed.  This module is where the two meet.

How a decrease is matched against what the drain says, since 2026-10-14 (DRN-FU3):
every removed file adds its bytes to a CREDIT, every fall in the readings adds to an
UNEXPLAINED DROP, and the two cancel byte for byte and file for file in whichever order
they arrive.  A file's bytes are credit only while that file is: once a fall has paid
the file, the bytes it brought go with it (GRDTN-001).  Order matters because they come from different loops: the reading that
shows a removal is taken by the vitals loop up to 8 s after it, and a reading can also
land between the READ that deleted a file and the drain's report of it.  Until then
this guard compared each reading only with "was success reported since the last tick",
and spent that report on the very next tick, so a real drain warned whenever its reading
came a tick late (every drain on 0.2.6 and 0.2.8).  Now a drop waits
``decrease_grace_s`` for its credit and is a loss only then; credit left over once a
reading taken after it has been compared (the pendant recorded while draining) is
dropped, so it can never excuse a later fall.  Fewer files with the bytes unchanged
is the pendant's start-up clean-up of empty files and is logged as that; only a drained
file listed at 0 B can pay it, and bytes that fell by exactly what the drain paid count
as unchanged.  Fewer files while the bytes rose is a loss like any other.

Database-only and BLE-free, like the guard: it reads and writes ``meta`` rows and the
storage reading's own timestamp, never the device.  It logs under the guard's logger,
because its warning is the guard's alarm and is read and tested as that.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime, timezone
from typing import Callable, Optional

from ..db.tx import immediate_transaction

log = logging.getLogger(__name__.rsplit(".", 1)[0] + ".storage_guard")

# The ledger's two rows: bytes and files the drain removed that no reading has shown yet,
# and a fall in the readings that no removal has explained yet.
M_REMOVED_CREDIT = "device.storage_guard_removed_credit"
M_UNEXPLAINED_DROP = "device.storage_guard_unexplained_drop"

Clock = Callable[[], object]


def _epoch(value: object) -> float:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return float(value)


def _now_epoch(clock: Optional[Clock] = None) -> float:
    return _epoch(clock() if clock is not None else time.time())


def _get_meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row is not None else None


def _set_meta(conn: sqlite3.Connection, key: str, value: object) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def record_file_removed(
    conn: sqlite3.Connection,
    size_bytes: int,
    *,
    files: int = 1,
    clock: Optional[Clock] = None,
) -> None:
    """Credit files the drain's READ removed from the device, as LISTed (their bytes).

    Called as each file is confirmed gone, not when the run ends, so the credit exists
    however the run then ends (complete, stalled, not-ready, cancelled or raised). A file
    whose run never confirmed it is credited when reconcile publishes it from staging.
    """

    now = _now_epoch(clock)
    with immediate_transaction(conn):
        credit = _credit(conn)
        size_bytes = max(0, int(size_bytes))
        _store_credit(conn, credit["bytes"] + size_bytes,
                      credit["sizes"] + _split(size_bytes, max(0, int(files))), now)


def _split(bytes_: int, files: int) -> list[int]:
    """Each file's share of bytes listed for several files together (reconcile's credit)."""
    if files <= 0:
        return []
    share = bytes_ // files
    return [share] * (files - 1) + [bytes_ - share * (files - 1)]


def _credit(conn: sqlite3.Connection) -> dict:
    """The credit side: each unpaid file's listed size, and the bytes not yet paid."""
    credit = _ledger(conn, M_REMOVED_CREDIT)
    try:
        sizes = [max(0, int(size)) for size in credit["sizes"]]
    except (TypeError, ValueError):
        sizes = _split(credit["bytes"] or 0, credit["files"])   # a row with no sizes
    return {"bytes": min(credit["bytes"] or 0, sum(sizes)), "sizes": sizes, "at": credit["at"]}


def _store_credit(conn: sqlite3.Connection, bytes_: int, sizes: list[int], at: float) -> None:
    if sizes:
        _set_meta(conn, M_REMOVED_CREDIT, json.dumps(
            {"bytes": min(bytes_, sum(sizes)), "files": len(sizes), "sizes": sizes, "at": at},
            sort_keys=True))
    else:
        conn.execute("DELETE FROM meta WHERE key=?", (M_REMOVED_CREDIT,))


def _ledger(conn: sqlite3.Connection, key: str) -> dict:
    """One side of the decrease ledger; a missing or unreadable row is an empty one."""
    try:
        value = json.loads(_get_meta(conn, key) or "{}")
        bytes_ = value.get("bytes", 0)
        return {
            "bytes": None if bytes_ is None else max(0, int(bytes_)),
            "files": max(0, int(value.get("files", 0))),
            "at": float(value.get("at", 0.0)),
            "from": value.get("from"),
            "to": value.get("to"),
            "sizes": value.get("sizes"),
            "paid": max(0, int(value.get("paid", 0))),
        }
    except (TypeError, ValueError, AttributeError):
        return {"bytes": 0, "files": 0, "at": 0.0, "from": None, "to": None, "sizes": None,
                "paid": 0}


def observed_epoch(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    try:
        return _epoch(datetime.fromisoformat(raw))
    except (TypeError, ValueError):
        return None


def _drop(old: Optional[int], new: Optional[int]) -> Optional[int]:
    return None if old is None or new is None else max(0, old - new)


def judge_decrease(
    conn: sqlite3.Connection,
    *,
    now: float,
    prior: tuple[Optional[int], Optional[int]],
    current: tuple[Optional[int], Optional[int]],
    observed_at: Optional[float],
    grace_s: float,
) -> None:
    """Match falls in the readings against removed-file credit; log what stays unexplained.

    ``prior`` and ``current`` are (used bytes, files) at the last tick and now. A drop with
    unknown bytes (one side missing) can be explained by files alone but is never taken
    for the start-up clean-up, which needs the bytes to be known to have not moved.
    """
    drop_bytes, drop_files = _drop(prior[0], current[0]), _drop(prior[1], current[1])
    debt = _ledger(conn, M_UNEXPLAINED_DROP)
    del debt["sizes"]                  # the credit side's field
    if drop_bytes or drop_files:
        if not (debt["files"] or debt["bytes"] or debt["bytes"] is None):
            debt = {"bytes": 0, "files": 0, "at": now, "from": list(prior), "paid": 0}
        debt["bytes"] = (
            None if debt["bytes"] is None or drop_bytes is None
            else debt["bytes"] + drop_bytes
        )
        debt["files"] += drop_files or 0
        debt["to"] = list(current)
    credit = _credit(conn)
    payable = credit["sizes"]
    (from_used, from_files) = debt["from"] or (None, None)
    (to_used, to_files) = debt["to"] or (None, None)
    if debt["bytes"] == 0 and from_used is not None and from_used == to_used:
        # Fewer files with the bytes unchanged is the start-up clean-up (C23): only a file
        # the drain listed at 0 B can pay it. A drained file with bytes waits for the
        # reading that shows them, or the debt expires to the clean-up below.
        payable = [size for size in payable if size == 0]
    paid_files = min(debt["files"], len(payable))
    paid_bytes = 0 if debt["bytes"] is None else min(debt["bytes"], credit["bytes"])
    debt["files"] -= paid_files
    if debt["bytes"] is not None:
        debt["bytes"] -= paid_bytes
        debt["paid"] += paid_bytes     # the bytes the drain explained in this debt's window
    elif not debt["files"]:
        debt["bytes"] = 0          # every file accounted for: nothing left to explain
    # A paid file takes its bytes with it, so the bytes left can be no more than the files
    # left carry. Which file paid is unknown; keeping the largest is the choice that never
    # takes credit a real drain still needs.
    sizes = sorted(credit["sizes"])[paid_files:]     # 0 B sizes sort first

    if observed_at is not None and observed_at > credit["at"]:
        # A reading taken after the last removal has now been compared, so whatever credit
        # it did not use is not coming: the pendant recorded while it drained.
        sizes = []
    _store_credit(conn, credit["bytes"] - paid_bytes, sizes, credit["at"])

    unexplained = debt["files"] or debt["bytes"] or debt["bytes"] is None
    if unexplained and 0.0 <= now - debt["at"] < grace_s:
        _set_meta(conn, M_UNEXPLAINED_DROP, json.dumps(debt, sort_keys=True))
        return
    conn.execute("DELETE FROM meta WHERE key=?", (M_UNEXPLAINED_DROP,))
    if not unexplained:
        return
    if (debt["bytes"] == 0 and from_used is not None and to_used is not None
            and from_used - to_used == debt["paid"]):
        # Only bytes known to have moved by no more than the drain explained: a rise also
        # leaves no fall to explain, but can hide a lost file behind the active file's
        # growth or recording after a reformat.
        log.info(
            "on-device file count fell (files %s -> %s, used %s -> %s) with no bytes "
            "unexplained: the pendant's start-up clean-up of empty files; no audio lost",
            from_files, to_files, from_used, to_used,
        )
        return
    log.warning(
        "on-device storage DECREASED (used %s -> %s, files %s -> %s) with no drain "
        "reported for %s bytes and %s file(s) of it: audio may have been lost to a "
        "reformat or a bad status read. The staleness clock is deliberately NOT reset; "
        "note the pressure tier still follows the observations down",
        from_used, to_used, from_files, to_files,
        "unknown" if debt["bytes"] is None else debt["bytes"], debt["files"],
    )

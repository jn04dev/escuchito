"""Read a store copied into a scratch home, read only, for ``build/run_scratch.py``.

The launcher refuses a copied store that holds a device claim (plan 5.1, ruling R29-1)
or a ``sessions.transcript_path`` row outside the scratch folders (deferred L14 row 13).
This module only reads: ``read`` returns the claim keys and the transcript paths the
store holds, and the launcher decides. It opens the store read only (``mode=ro``), so a
copy is never changed by being checked.

Where the core keeps a claim: rows of the store's ``meta`` table under ``CLAIM_KEYS``
(``capture/claim.py``). ``device.claimed_address`` is the one the supervisor reads to
decide which pendant to connect to; the name and the time are written and removed with
it. They are matched with the core's own query (``key IN (...)``), so a key matches here
exactly when it matches there.
"""
from __future__ import annotations

import contextlib
import sqlite3
import sys
from pathlib import Path
from typing import Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from escuchito_core.capture.claim import M_CLAIMED_ADDRESS, M_CLAIMED_AT, M_CLAIMED_NAME  # noqa: E402

CLAIM_KEYS = (M_CLAIMED_ADDRESS, M_CLAIMED_NAME, M_CLAIMED_AT)


class Unreadable(Exception):
    """The store cannot be read, so what it holds would go unchecked."""


def _rows(conn: sqlite3.Connection, query: str, args: Sequence[str] = ()) -> list:
    """The first column of ``query``'s rows; none when its table or column is absent."""
    try:
        return [row[0] for row in conn.execute(query, args)]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc) or "no such column" in str(exc):
            return []
        raise


def read(store: Path) -> tuple[list, list]:
    """The claim keys ``store`` holds and its non-NULL ``sessions.transcript_path`` values,
    each empty when its table is absent; ``Unreadable`` when the store cannot be read."""
    try:
        with contextlib.closing(sqlite3.connect(f"{Path(store).as_uri()}?mode=ro", uri=True)) as conn:
            claim = _rows(conn, f"SELECT key FROM meta WHERE key IN ({', '.join('?' * len(CLAIM_KEYS))})", CLAIM_KEYS)
            paths = _rows(conn, "SELECT transcript_path FROM sessions WHERE transcript_path IS NOT NULL")
    except sqlite3.Error as exc:
        raise Unreadable(f"{store} cannot be read ({exc}), so its claim and transcript_path rows are unchecked") from None
    return claim, paths

"""THE VISIBILITY RULE (LIB-1): which view shows a listed recording, from its ``review.<id>``
record, in Python (``view_of``) and in SQL (``view_sql``).

Every reader that shows or finds a recording asks it: ``query`` (the list, the calendar,
search and the reader), ``index`` (the Trash, in its work query) and ``counts`` (the Deleted
count). It imports nothing of the library, so each of them imports it at the top.
"""
from __future__ import annotations

import json


def review_record(value) -> dict:
    """A ``review.<id>`` record; an unreadable one reads as empty (as ``library.counts``),
    one nested too deep to decode too, so it fails no SQL reader (``register_view``)."""
    try:
        record = json.loads(value) if value else {}
    except (TypeError, ValueError, RecursionError):
        return {}
    return record if isinstance(record, dict) else {}


def view_of(record: dict) -> str:
    """THE VISIBILITY RULE (LIB-1), the one place it is written: which view shows a listed
    recording, from its ``review.<id>`` record (``review_record``). ``trashed``: in the
    Trash, shown nowhere and found by nothing. ``deleted``: only in the Deleted view.
    ``library``: the list, the calendar, the day totals and search. Every reader asks it,
    so none shows what another hides: ``query``'s ``facts``, ``visible`` and ``recording_view``
    call it, and the SQL readers (the index's Trash, ``counts``) read it through ``view_sql``."""
    if record.get("trashed_at") not in (None, "", 0):
        return "trashed"
    return "deleted" if record.get("deleted") in (True, 1) else "library"


def view_sql(column: str) -> str:
    """``view_of`` of the record in ``column``, in SQL, on a connection given ``register_view``.
    SQL reads a strict-JSON record (the same comparisons, so a test sweeps records to keep
    the two equal); any other record, such as one holding ``NaN``, goes to ``view_of``."""
    return (f"CASE WHEN json_valid({column}) THEN CASE WHEN COALESCE(json_extract({column}, '$.trashed_at'), '') "
            f"NOT IN ('', 0) THEN 'trashed' WHEN json_extract({column}, '$.deleted') = 1 THEN 'deleted' "
            f"ELSE 'library' END ELSE escuchito_view({column}) END")


def register_view(conn) -> None:
    conn.create_function("escuchito_view", 1, lambda value: view_of(review_record(value)), deterministic=True)

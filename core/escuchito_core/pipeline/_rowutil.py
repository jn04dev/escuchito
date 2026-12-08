"""Shared sqlite row accessor for the pipeline modules.

Queries in this package are read back either as ``sqlite3.Row`` (the connections
``db.connect`` hands out set a row factory) or as plain tuples (a caller passing a
bare connection, and most hand-built test fixtures). Reading a column therefore
needs both a key and a positional fallback.

junk_gate.py and quarantine.py had copied this accessor verbatim, which is the same
drift ``_timeutil`` was created to end for the ISO date helpers: it lives here so
every caller resolves a column identically, and there is one place to change if the
row factory ever becomes uniform.
"""
from __future__ import annotations

import sqlite3


def value(row, key: str, index: int):
    """Read one column from a ``sqlite3.Row`` by key, or a tuple row by position."""
    return row[key] if isinstance(row, sqlite3.Row) else row[index]

"""Canonical SQLite transaction boundaries for the core."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator


def require_autocommit(conn: sqlite3.Connection, operation: str) -> None:
    """Refuse to run ``operation`` inside a caller's transaction.

    The canonical home for this check. It is a two-line pure predicate with no
    dependencies, but it used to live in ``pipeline.gated_transition``, which
    participates in an import cycle -- so callers smuggled it in with function-local
    imports and one of them (publish intent reconciliation) hand-rolled a fourth
    variant using ``getattr(conn, "in_transaction", False)``, which silently PASSES a
    connection object lacking the attribute instead of failing. Divergent copies of a
    guard are how a guard stops guarding, so it lives here, next to
    ``immediate_transaction``, which is already the declared home for transaction
    boundaries and already reads ``conn.in_transaction``.

    Operations that require this share a shape: they mutate the filesystem AND the
    database, and the filesystem half cannot participate in the caller's rollback.
    """
    if conn.in_transaction:
        raise RuntimeError(f"{operation} requires an autocommit connection")


@contextmanager
def immediate_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Run a unit of work atomically while holding SQLite's writer lock.

    Core connections use autocommit mode, so a plain ``with conn`` does not make a
    multi-statement transition atomic. ``BEGIN IMMEDIATE`` takes the writer lock at
    entry; normal exit commits, and every exceptional exit attempts a rollback
    before re-raising the original error.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass
        raise

"""The stores of the real-home sweep's route family (``tests._home_sweep_routes``) at each
version it draws, and the oracle's rule for which of them MIG-1 backs up (lane L37, fix
round 1). Written apart from ``db.backup``, the code it judges: the oracle reads a store's
version through SQLite, where the guard reads the store's header.
"""
import os
import shutil
import sqlite3
from pathlib import Path


def make(path, template, store):
    """A store in ``h``: the version 5 template, a zero-byte file (version 0), or the
    template stamped at 6 or 7 (its tables stay version 5's)."""
    if store == "v0":
        path.write_bytes(b"")
        return
    shutil.copyfile(template, path)
    if store != "v5":
        conn = sqlite3.connect(path)
        try:
            conn.execute(f"PRAGMA user_version = {int(store[1:])}")
        finally:
            conn.close()


def backed_up(store, real):
    """The oracle's MIG-1 rule, before the route runs. The store is decided first: a missing
    or zero-byte one is never backed up, whatever stands beside it (SQLite reads no side file
    of a store with no pages). Otherwise a store SQLite reads at version 1 to 5 (opened
    read-only and immutable, so the read writes nothing), or one whose ``-wal`` or
    ``-journal`` is a link or not empty, which may hold pages its header does not show."""
    if not os.path.isfile(real) or not os.path.getsize(real):
        return False
    for side in (s + suffix for s in (store, real) for suffix in ("-wal", "-journal")):
        if os.path.islink(side) or os.path.lexists(side) and (
                not os.path.isfile(side) or os.path.getsize(side)):
            return True
    try:
        conn = sqlite3.connect(Path(real).as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return True
    return 1 <= version <= 5

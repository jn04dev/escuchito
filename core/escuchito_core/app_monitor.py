"""The app's half-second look at the store: what the monitor loop pushes to the window.

One look pushes a changed ``status`` snapshot, new ``events``, finished commands and
``library_changed``. Building all of that reads the whole library (the change mark alone
digests every recording), and at 5,000 recordings it took 15% of a core around the clock,
nearly always to find that nothing had changed. So a look first asks what is cheap to know:

* ``PRAGMA data_version`` on a connection kept open for it, which SQLite moves whenever
  another connection commits: the worker, the supervisor, a client, and this app's own
  handlers, each of which opens its own connection;
* the state the snapshot takes from this process's memory (``AppService.memory_state``):
  the children, a claim under way, pairing, settings, the Trash's error, recognition and
  Empty pendant.

When neither has moved, nothing is read. The snapshot also depends on the clock (a battery
reading turns stale, a pendant not heard from for a minute turns unknown), so it is built at
least every ``CLOCK_S`` whatever has moved; the shortest such rule is 60 s.

The version is read before the snapshot is, so a commit that lands during a look is seen by
the next one. A look that raises notes nothing, so the next one starts over.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable, Optional

CLOCK_S = 5.0


class Monitor:
    """The looks of one monitor loop. ``app`` is the ``AppService``; used by one thread."""

    def __init__(self, app, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._app, self._clock = app, clock
        self._conn: Any = None
        self._file: Optional[tuple] = None
        self._version: Any = None     # the last look's data_version; None: look at everything
        self._memory: Any = None
        self._built_at = 0.0

    def close(self) -> None:
        conn, self._conn, self._version = self._conn, None, None
        if conn is not None:
            conn.close()

    def look(self) -> None:
        try:
            self._look()
        except Exception:
            self.close()   # a store that failed once is opened again, and read in full
            raise

    def _look(self) -> None:
        app, now = self._app, self._clock()
        version, memory = self._data_version(), app.memory_state()
        moved = version != self._version
        if moved or memory != self._memory or now - self._built_at >= CLOCK_S:
            snap = app._snapshot()
            if snap != app._last_snapshot and app.server:
                app._last_snapshot = snap
                app.server.push_event("status", snap)
            self._built_at = now
        if moved:
            self._push_rows()
        self._version, self._memory = version, memory

    def _data_version(self) -> tuple:
        """The store's data version, with the file it was read from: a store put back in
        its place (a restore) is another file, and is opened again."""
        if self._conn is None or self._store_file() != self._file:
            self.close()
            self._conn = self._app._conn()   # makes a store that is not there yet
            self._file = self._store_file()
        return self._file, self._conn.execute("PRAGMA data_version").fetchone()[0]

    def _store_file(self) -> Optional[tuple]:
        try:
            info = os.stat(self._app.paths.store)
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino

    def _push_rows(self) -> None:
        app, conn = self._app, self._conn
        for row in conn.execute("SELECT id,kind,payload,created_at FROM events WHERE id>? ORDER BY id",
                                (app._last_event_id,)).fetchall():
            app._last_event_id = row["id"]
            app.server.push_event("event", {
                "id": row["id"], "kind": row["kind"], "created_at": row["created_at"],
                "payload": json.loads(row["payload"]) if row["payload"] else None})
        for row in conn.execute("SELECT id,done_at,result FROM commands WHERE id>? AND done_at IS NOT NULL ORDER BY id",
                                (app._command_start_id,)).fetchall():
            if row["id"] in app._emitted_commands:
                continue
            app._emitted_commands.add(row["id"])
            app.server.push_event("command_result", {"id": row["id"], "done_at": row["done_at"], "result": row["result"]})
        if app._library_marks.changed(conn):
            app._push("library_changed", {})

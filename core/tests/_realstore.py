"""Real-store fixtures: rows built through ``open_db`` so tests meet the shipped schema.

Several pipeline test modules build their own ``segments`` table with
``CREATE TABLE segments (id, source, status, media_path, rms_score)``. That fixture
declares none of the shipped schema's constraints: no ``session_id`` FK, no NOT NULL
on ``seq`` / ``started_at`` / ``start_reason``, no CHECK on ``source`` or ``status``,
and no partial unique indexes. Wave 3's ship-blocker was exactly that gap --
``junk_gate`` wrote and hard-guarded ``segments.threshold``, a column the frozen v1
schema did not have, and the unit tests passed anyway because each one built a
bespoke table that happened to contain it.

A hand-rolled fixture can only test the code against the schema the test author
imagined. These fixtures go through ``open_db`` -- the same migrated store the
daemon opens, with ``PRAGMA foreign_keys = ON`` and every CHECK in force -- so a
write the shipped schema would reject fails in the test instead of in production.

Use ``RealStoreTestCase`` for the one integration test per module that pins the
production write path against the real store. The fast hand-rolled fixtures remain
appropriate for the pure classification and scoring tests that never touch a store.
"""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from escuchito_core.db import open_db


BASE = datetime(2026, 7, 21, 9, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


_SEGMENT_COLUMNS_CACHE: list = []


def segments_ddl(*, threshold_column: bool = True) -> str:
    """DDL for a fast in-memory ``segments`` fixture, with the REAL column set.

    The fast fixtures are still worth having -- they avoid an on-disk migrated store
    for tests that only need three columns -- but their column LIST must not be
    hand-written, which is what let the ``threshold`` ship-blocker through. This reads
    the columns from an actual migrated store, so a column the production code writes
    but the schema lacks fails in these fast tests too, instead of only in production.

    Constraints are deliberately NOT reproduced: use ``RealStoreTestCase`` when the
    test is about NOT NULL / CHECK / FK behaviour. This closes the column-drift half
    of the gap, which is the half that shipped a defect.

    ``threshold_column=False`` simulates the pre-v2-migration shape by REMOVING a
    column the real schema has, rather than by omitting one nobody was checking.
    """
    if not _SEGMENT_COLUMNS_CACHE:
        with tempfile.TemporaryDirectory() as tmp:
            probe = open_db(str(Path(tmp) / "schema-probe.db"))
            try:
                _SEGMENT_COLUMNS_CACHE.extend(
                    (row["name"], row["type"] or "")
                    for row in probe.execute("PRAGMA table_info(segments)")
                )
            finally:
                probe.close()
    columns = list(_SEGMENT_COLUMNS_CACHE)
    names = {name for name, _ in columns}
    missing = {"error", "threshold", "rms_score", "media_path"} - names
    assert not missing, (
        f"the migrated segments schema is missing {sorted(missing)}; this helper is "
        "reading the wrong source and would mask column drift again"
    )
    if not threshold_column:
        columns = [(n, t) for n, t in columns if n != "threshold"]
    rendered = ", ".join(
        f"{name} {sql_type}" + (" PRIMARY KEY" if name == "id" else "")
        for name, sql_type in columns
    )
    return f"CREATE TABLE segments ({rendered})"


class RealStoreTestCase(unittest.TestCase):
    """A migrated on-disk store plus row builders that satisfy the shipped schema.

    ``self.root`` is a scratch directory; ``self.conn`` is an ``open_db`` connection
    to ``state.db`` inside it. Subclasses that need extra directories should create
    them under ``self.root`` so ``tearDown`` reclaims everything.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = str(self.root / "state.db")
        self.conn = open_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    # -- row builders ---------------------------------------------------------

    def insert_session(self, **kw) -> int:
        """One ``sessions`` row. Defaults satisfy every NOT NULL and CHECK."""
        cols = dict(
            uuid=f"sess-{kw.pop('n', 1)}",
            kind="offline",
            status="ended",
            started_at=_iso(BASE),
            created_at=_iso(BASE),
            updated_at=_iso(BASE),
        )
        cols.update(kw)
        keys = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        cur = self.conn.execute(
            f"INSERT INTO sessions ({keys}) VALUES ({marks})", tuple(cols.values())
        )
        return int(cur.lastrowid)

    def insert_segment(self, session_id: int, **kw) -> int:
        """One ``segments`` row owned by ``session_id``.

        Defaults describe a drained offline segment -- the only shape ``junk_gate``
        will act on (``source='omi_offline'``, ``status='captured'``). Both are CHECK
        constrained in the shipped schema, so a typo fails here rather than silently
        writing a status the daemon can never read back.
        """
        cols = dict(
            session_id=session_id,
            seq=0,
            source="omi_offline",
            status="captured",
            started_at=_iso(BASE),
            start_reason="offline_drain",
        )
        cols.update(kw)
        keys = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        cur = self.conn.execute(
            f"INSERT INTO segments ({keys}) VALUES ({marks})", tuple(cols.values())
        )
        return int(cur.lastrowid)

    # -- readers --------------------------------------------------------------

    def segment_row(self, segment_id: int):
        return self.conn.execute(
            "SELECT * FROM segments WHERE id=?", (segment_id,)
        ).fetchone()

    def meta_keys(self) -> set:
        return {
            r[0] for r in self.conn.execute("SELECT key FROM meta").fetchall()
        }

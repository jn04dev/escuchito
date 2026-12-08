"""Schema + migration tests (plan task 11, acceptance incl. V16 race invariants).

Stdlib unittest, no third-party deps (pytest not installed overnight). Run from
the core/ directory: `python -m unittest discover -s tests`.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.db import migrations
from escuchito_core.db.migrations import (
    IncompatibleSchemaError,
    READ_FLOOR,
    SCHEMA_VERSION,
    connect,
    migrate,
    open_db,
)

NOW = "2026-07-14T00:00:00Z"


def _insert_session(conn, uuid="s1", kind="live", status="open"):
    conn.execute(
        "INSERT INTO sessions (uuid, kind, status, started_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (uuid, kind, status, NOW, NOW, NOW),
    )
    return conn.execute("SELECT id FROM sessions WHERE uuid=?", (uuid,)).fetchone()[0]


def _insert_segment(conn, session_id, seq=0, source="mic", status="recording",
                    start_reason="user_start"):
    conn.execute(
        "INSERT INTO segments (session_id, seq, source, status, started_at, start_reason) "
        "VALUES (?,?,?,?,?,?)",
        (session_id, seq, source, status, NOW, start_reason),
    )


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "state.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_fresh_db_creates_all_tables_at_version(self):
        conn = open_db(self.path)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue(
            {"sessions", "segments", "markers", "ingest_files", "commands",
             "events", "meta"} <= tables)
        # partial unique indexes present
        idx = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn("one_open_session", idx)
        self.assertIn("one_recording", idx)

    def test_fresh_db_segments_has_threshold_column_V2_FR9(self):
        # FR-9: the RMS junk gate persists BOTH rms_score and threshold on the
        # segment row. v1 shipped rms_score only; the v2 migration adds threshold.
        # A fresh store (which applies v1 then v2) MUST expose the column, or the
        # junk gate's _require_threshold_column guard refuses to gate any offline
        # segment. This is the regression the junk_gate unit test masked by using a
        # bespoke table; it is pinned here against the REAL migrated schema.
        conn = open_db(self.path)
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(segments)")}
        self.assertIn("threshold", cols)
        self.assertIn("rms_score", cols)

    def test_v1_store_migrates_to_v2_adding_threshold(self):
        # A store stamped at v1 (rms_score, no threshold) upgrades to v2 in place:
        # the ALTER adds threshold and the version stamps to 2 in one transaction.
        conn = connect(self.path)
        conn.executescript(migrations._base_schema_sql())
        conn.execute("PRAGMA user_version = 1")
        cols_before = {r[1] for r in conn.execute("PRAGMA table_info(segments)")}
        self.assertNotIn("threshold", cols_before)
        self.assertEqual(migrate(conn), SCHEMA_VERSION)
        cols_after = {r[1] for r in conn.execute("PRAGMA table_info(segments)")}
        self.assertIn("threshold", cols_after)
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        conn.close()

    def test_one_open_session_invariant_same_connection(self):
        conn = open_db(self.path)
        _insert_session(conn, uuid="a", status="open")
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_session(conn, uuid="b", status="open")
        # a non-open session is fine alongside the open one
        _insert_session(conn, uuid="c", status="ended")

    def test_one_recording_invariant_same_connection(self):
        conn = open_db(self.path)
        sid = _insert_session(conn)
        _insert_segment(conn, sid, seq=0, status="recording")
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_segment(conn, sid, seq=1, status="recording")
        # a captured segment coexists with... nothing recording now; make one recording ok
        _insert_segment(conn, sid, seq=2, status="captured")

    def test_one_recording_invariant_across_connections_V16(self):
        # V16: the partial unique index must hold across two separate connections
        # in WAL, not just within one transaction.
        c1 = open_db(self.path)
        sid = _insert_session(c1)
        _insert_segment(c1, sid, seq=0, status="recording")  # autocommits
        c2 = connect(self.path)
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_segment(c2, sid, seq=1, status="recording")
        c1.close()
        c2.close()

    def test_check_constraints_reject_bad_enums(self):
        conn = open_db(self.path)
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_session(conn, uuid="bad", kind="not_a_kind")
        with self.assertRaises(sqlite3.IntegrityError):
            _insert_session(conn, uuid="bad2", status="not_a_status")

    def test_marker_cross_session_rejected_by_composite_fk(self):
        # A marker's segment MUST belong to the marker's session. Independent FKs
        # would accept session_id=B + a segment owned by A; the composite FK rejects
        # it. (Codex adversarial finding 3.)
        conn = open_db(self.path)
        a = _insert_session(conn, uuid="A", status="ended")
        _insert_segment(conn, a, seq=0, status="captured")
        seg_a = conn.execute(
            "SELECT id FROM segments WHERE session_id=?", (a,)).fetchone()[0]
        b = _insert_session(conn, uuid="B", status="ended")
        # valid: marker in session A referencing A's own segment
        conn.execute(
            "INSERT INTO markers (session_id, segment_id, wall_clock, audio_offset_s, "
            "created_at) VALUES (?,?,?,?,?)", (a, seg_a, NOW, 1.0, NOW))
        # invalid: marker claims session B but references A's segment
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO markers (session_id, segment_id, wall_clock, audio_offset_s, "
                "created_at) VALUES (?,?,?,?,?)", (b, seg_a, NOW, 1.0, NOW))

    def test_ingest_dedupe_unique_sha_attempt(self):
        conn = open_db(self.path)
        conn.execute(
            "INSERT INTO ingest_files (sha256, attempt, size_bytes, original_path, "
            "original_name, source_kind, first_seen_at, status) VALUES "
            "(?,?,?,?,?,?,?,?)", ("abc", 1, 10, "/x", "x.m4a", "watch", NOW, "queued"))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO ingest_files (sha256, attempt, size_bytes, original_path, "
                "original_name, source_kind, first_seen_at, status) VALUES "
                "(?,?,?,?,?,?,?,?)", ("abc", 1, 10, "/x", "x.m4a", "watch", NOW, "queued"))
        # a re-transcribe (attempt=2) of the same sha is allowed
        conn.execute(
            "INSERT INTO ingest_files (sha256, attempt, size_bytes, original_path, "
            "original_name, source_kind, first_seen_at, status) VALUES "
            "(?,?,?,?,?,?,?,?)", ("abc", 2, 10, "/x", "x.m4a", "dragdrop", NOW, "queued"))


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "state.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_migrate_is_idempotent(self):
        conn = open_db(self.path)
        v1 = migrate(conn)
        v2 = migrate(conn)
        self.assertEqual(v1, SCHEMA_VERSION)
        self.assertEqual(v2, SCHEMA_VERSION)

    def test_tolerates_newer_store_R14(self):
        # A store written by a newer binary (higher user_version) must open
        # untouched, returning its own higher version.
        conn = open_db(self.path)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
        result = migrate(conn)
        self.assertEqual(result, SCHEMA_VERSION + 5)
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION + 5)

    def test_refuses_below_read_floor_R14(self):
        # Simulate a raised read floor (future MAJOR bump) and a store beneath it.
        conn = open_db(self.path)
        conn.execute(f"PRAGMA user_version = {READ_FLOOR}")
        with mock.patch.object(migrations, "READ_FLOOR", READ_FLOOR + 1), \
             mock.patch.object(migrations, "SCHEMA_VERSION", READ_FLOOR + 1):
            with self.assertRaises(IncompatibleSchemaError):
                migrate(conn)

    def test_interrupted_fresh_create_self_heals(self):
        # Crash-after-tables-before-stamp: the base schema is applied (tables exist)
        # but user_version was never stamped, so it reads 0 on the next open. A
        # re-run must NOT raise "table already exists" (which would brick the store)
        # and must finish stamping the version. Guards F1 (schema.sql IF NOT EXISTS).
        conn = open_db(self.path)
        # tables now exist; simulate the lost stamp
        conn.execute("PRAGMA user_version = 0")
        conn.close()

        conn2 = open_db(self.path)  # re-run must self-heal, not error
        self.assertEqual(
            conn2.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        tables = {r[0] for r in conn2.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"sessions", "segments", "commands", "meta"} <= tables)
        conn2.close()

    def test_connect_enables_wal(self):
        # Positive: a store on a normal filesystem must come up in WAL.
        conn = connect(self.path)
        self.assertEqual(
            str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
        conn.close()

    def test_connect_raises_if_wal_falls_back(self):
        # Negative: if SQLite silently keeps a rollback journal instead of WAL,
        # connect() must fail fast rather than let three processes serialize on a
        # reader-blocking lock and surface only as intermittent SQLITE_BUSY. F4.
        fake = mock.MagicMock()
        fake.execute.return_value.fetchone.return_value = ("delete",)
        with mock.patch.object(migrations.sqlite3, "connect", return_value=fake):
            with self.assertRaises(RuntimeError):
                connect(self.path)
        fake.close.assert_called_once()  # the doomed connection is closed


    def test_multi_version_upgrade_is_crash_safe_no_replay(self):
        # A future 1->3 upgrade must stamp each version transactionally: a crash
        # during v3 must leave the store at v2 (v2's effects committed, v3's rolled
        # back), and the re-run must reach v3 WITHOUT replaying the committed v2
        # (which, as a non-idempotent ALTER, would raise "duplicate column").
        # (Codex adversarial finding 2.)
        # Forced to v1 (base schema, stamped 1) rather than open_db: the real
        # SCHEMA_VERSION is now 2, so open_db would apply the real v2 and the
        # synthetic v2 below would be skipped as already-applied. This test needs a
        # v1 baseline so its synthetic 1->3 chain is the one under test.
        conn = connect(self.path)
        conn.executescript(migrations._base_schema_sql())
        conn.execute("PRAGMA user_version = 1")
        calls = {"v2": 0, "v3": 0}

        def mig2(c):
            calls["v2"] += 1
            c.execute("ALTER TABLE sessions ADD COLUMN probe2 TEXT")  # non-idempotent

        def mig3_fail(c):
            calls["v3"] += 1
            c.execute("ALTER TABLE sessions ADD COLUMN probe3 TEXT")
            raise RuntimeError("crash mid-v3")

        migs = {1: migrations.MIGRATIONS[1], 2: mig2, 3: mig3_fail}
        with mock.patch.object(migrations, "MIGRATIONS", migs), \
             mock.patch.object(migrations, "SCHEMA_VERSION", 3):
            with self.assertRaises(RuntimeError):
                migrate(conn)
            # v2 committed, v3 rolled back, version parked at 2
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(calls, {"v2": 1, "v3": 1})
            cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
            self.assertIn("probe2", cols)      # v2 landed
            self.assertNotIn("probe3", cols)   # v3 rolled back

            # Fix v3 and re-run: reaches 3 with NO replay of v2.
            def mig3_ok(c):
                calls["v3"] += 1
                c.execute("ALTER TABLE sessions ADD COLUMN probe3 TEXT")

            migs[3] = mig3_ok
            self.assertEqual(migrate(conn), 3)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(calls["v2"], 1)   # NOT replayed
            cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
            self.assertIn("probe3", cols)

    def test_v2_migration_using_executescript_is_rejected(self):
        # v>=2 migrations must use conn.execute, not executescript (whose implicit
        # commit would break the wrapping transaction and desync the version stamp).
        # Forced to v1 (not open_db) so the synthetic bad v2 below actually runs:
        # the real SCHEMA_VERSION is now 2, so open_db would leave the store already
        # at 2 and migrate() would apply nothing.
        conn = connect(self.path)
        conn.executescript(migrations._base_schema_sql())
        conn.execute("PRAGMA user_version = 1")

        def bad_mig2(c):
            c.executescript("CREATE TABLE IF NOT EXISTS oops (x TEXT);")  # commits mid-txn

        migs = {1: migrations.MIGRATIONS[1], 2: bad_mig2}
        with mock.patch.object(migrations, "MIGRATIONS", migs), \
             mock.patch.object(migrations, "SCHEMA_VERSION", 2):
            with self.assertRaises(RuntimeError):
                migrate(conn)


if __name__ == "__main__":
    unittest.main()

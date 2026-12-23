"""Schema version 6 (spec appendix A; MIG-1's schema step, MIG-2, MIG-4, AUD-10).

Every store here is synthetic and built by the test: ``build_v5_store`` runs this tree's
own migrations stopped at version 5, which is the schema 0.2.10 leaves, then adds rows
of every kind the migration must leave alone. No real store is opened.
"""
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import config
from escuchito_core.db import migrate_v6, migrations

NOW = "2026-11-01T09:00:00-07:00"
V5_TABLES = ("sessions", "segments", "markers", "ingest_files", "commands", "events", "meta")
SEGMENT_COLUMNS = {"asr_words": ("TEXT", 0, None), "asr_attempts": ("INTEGER", 1, "0"),
                   "kept_audio_path": ("TEXT", 0, None), "kept_audio_format": ("TEXT", 0, None),
                   "kept_audio_state": ("TEXT", 0, None)}
SESSION_COLUMNS = {"speakers_status": ("TEXT", 0, None), "speaker_attempts": ("INTEGER", 1, "0"),
                   "logical_day": ("TEXT", 0, None)}
NEW_TABLES = {"people": {"id", "name", "name_key", "created_at", "updated_at"},
              "speakers": {"id", "session_id", "label", "person_id", "merged_into", "talk_s",
                           "clip_path", "clip_at_s", "dismissed", "created_at"},
              "voiceprints": {"id", "person_id", "model", "vector", "source_session_id",
                              "source_speaker_id", "created_at"},
              "speaker_turns": {"id", "session_id", "speaker_id", "start_s", "end_s", "source"},
              "speaker_suggestions": {"speaker_id", "person_id", "score", "state", "created_at"},
              "lines_fts": {"text", "session_id", "segment_id", "start_s", "end_s"}}


def _session(conn, uuid, status, title=None):
    return conn.execute(
        "INSERT INTO sessions (uuid, kind, status, started_at, user_title, transcript_path, "
        "created_at, updated_at) VALUES (?, 'offline', ?, ?, ?, ?, ?, ?)",
        (uuid, status, NOW, title, f"library/{uuid}.md" if status == "published" else None,
         NOW, NOW)).lastrowid


def _segment(conn, session_id, seq, status):
    conn.execute(
        "INSERT INTO segments (session_id, seq, source, status, started_at, start_reason, "
        "asr_segments, media_path) VALUES (?, ?, 'omi_offline', ?, ?, 'offline_drain', ?, ?)",
        (session_id, seq, status, NOW, json.dumps([[0.0, 1.0, "synthetic words", "en"]]),
         f"staging/{session_id}-{seq}.opus"))


def build_v5_store(home):
    """A synthetic version 5 store in ``home``: published, ended, open and void sessions;
    segments in every status a migration meets; a title, a summary and a deleted state in
    ``review.<id>`` records; the device claim and registry; markers, ingests, commands and
    events. Returns the store path."""
    home.mkdir(parents=True, exist_ok=True)
    with mock.patch.object(migrations, "SCHEMA_VERSION", 5):
        conn = migrations.open_db(home / config.STORE_FILENAME)
    try:
        both = _session(conn, "both", "published", "Synthetic title one")
        for seq, status in enumerate(("transcribed", "transcribed", "failed")):
            _segment(conn, both, seq, status)
        gone = _session(conn, "deleted", "published", "Synthetic title two")
        _segment(conn, gone, 0, "transcribed")
        queued = _session(conn, "queued", "ended")
        for seq, status in enumerate(("captured", "transcribing", "gated", "discarded")):
            _segment(conn, queued, seq, status)
        _session(conn, "void", "void")
        live = _session(conn, "open", "open")
        _segment(conn, live, 0, "recording")
        seg = conn.execute("SELECT id FROM segments WHERE session_id = ?", (both,)).fetchone()[0]
        conn.execute("INSERT INTO markers (session_id, segment_id, wall_clock, audio_offset_s, "
                     "created_at) VALUES (?, ?, ?, 1.5, ?)", (both, seg, NOW, NOW))
        conn.execute("INSERT INTO ingest_files (sha256, size_bytes, original_path, original_name, "
                     "source_kind, first_seen_at, session_id, status) VALUES "
                     "('ab', 10, '/synthetic/in.m4a', 'in.m4a', 'dragdrop', ?, ?, 'processed')",
                     (NOW, gone))
        conn.execute("INSERT INTO commands (kind, payload, created_at, done_at, result) VALUES "
                     "('sync_now', '{}', ?, ?, 'ok')", (NOW, NOW))
        conn.execute("INSERT INTO events (kind, payload, created_at) VALUES ('publish_done', '{}', ?)",
                     (NOW,))
        for key, value in ((f"review.{both}", {"summary": "Synthetic summary.", "title": "T"}),
                           (f"review.{gone}", {"trashed_at": NOW, "summary": "Gone."}),
                           ("device.claimed_address", "AA:BB:CC:DD:EE:FF"),
                           ("device.claimed_name", "Synthetic pendant"),
                           ("device.registry.AA:BB:CC:DD:EE:FF", {"nickname": "Pendant"})):
            conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    finally:
        conn.close()
    return home / config.STORE_FILENAME


def dump(conn, tables=V5_TABLES):
    """Every row of ``tables``, restricted to the version 5 columns: what MIG-2 keeps."""
    out = {}
    for table in tables:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")
                if r[1] not in SEGMENT_COLUMNS and r[1] not in SESSION_COLUMNS]
        out[table] = [tuple(r) for r in conn.execute(
            f"SELECT {', '.join(cols)} FROM {table} ORDER BY rowid")]
    return out


def read_only(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    return conn


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.store = build_v5_store(self.home)

    def open(self):
        conn = migrations.open_db(self.store)
        self.addCleanup(conn.close)
        return conn


class SchemaV6Tests(StoreTestCase):
    def test_this_python_has_fts5_with_the_appendix_tokenizer(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize = 'unicode61 remove_diacritics 2')")
        conn.execute("INSERT INTO t (x) VALUES ('Mañana a las dos')")
        self.assertEqual(conn.execute("SELECT count(*) FROM t WHERE t MATCH 'manana'").fetchone()[0], 1)

    def test_versions(self):
        self.assertEqual((migrations.SCHEMA_VERSION, migrations.READ_FLOOR), (7, 1))

    def test_a_fresh_store_and_a_migrated_store_carry_appendix_a(self):
        fresh = migrations.open_db(self.root / "fresh.sqlite3")
        self.addCleanup(fresh.close)
        for conn in (fresh, self.open()):
            self.assertEqual(migrations._user_version(conn), migrations.SCHEMA_VERSION)
            for table, wanted in (("segments", SEGMENT_COLUMNS), ("sessions", SESSION_COLUMNS)):
                have = {r[1]: (r[2], r[3], r[4]) for r in conn.execute(f"PRAGMA table_info({table})")}
                for name, shape in wanted.items():
                    self.assertEqual(have.get(name), shape, (table, name))
            for table, columns in NEW_TABLES.items():
                have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                later = {"talk_s", "speech_s"} if table == "voiceprints" else set()   # version 7's
                self.assertEqual(have - later, columns, table)
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'lines_fts'").fetchone()[0]
            self.assertIn("fts5", sql)
            self.assertIn("remove_diacritics 2", sql)

    def test_the_new_tables_keep_their_constraints(self):
        conn = self.open()
        conn.execute("INSERT INTO people (name, name_key, created_at, updated_at) VALUES ('A', 'a', ?, ?)",
                     (NOW, NOW))
        for sql, params in (
                ("INSERT INTO people (name, name_key, created_at, updated_at) VALUES ('B', 'a', ?, ?)", (NOW, NOW)),
                ("INSERT INTO speakers (session_id, label, talk_s, created_at) VALUES (999, 1, 1.0, ?)", (NOW,)),
                ("INSERT INTO speaker_turns (session_id, speaker_id, start_s, end_s, source) "
                 "VALUES (1, 1, 0, 1, 'guess')", ()),
                ("INSERT INTO speaker_suggestions (speaker_id, person_id, score, state, created_at) "
                 "VALUES (1, 1, 0.5, 'maybe', ?)", (NOW,))):
            with self.subTest(sql=sql[:40]), self.assertRaises(sqlite3.IntegrityError):
                conn.execute(sql, params)


class MigrationTests(StoreTestCase):
    def test_aud10_transcribed_segments_are_legacy_and_their_sessions_have_no_audio(self):
        conn = self.open()
        states = dict(conn.execute(
            "SELECT status || ':' || id, kept_audio_state FROM segments").fetchall())
        for key, state in states.items():
            self.assertEqual(state, "legacy" if key.startswith("transcribed:") else None, key)
        speakers = dict(conn.execute("SELECT uuid, speakers_status FROM sessions"))
        self.assertEqual(speakers, {"both": "no_audio", "deleted": "no_audio", "queued": None,
                                    "void": None, "open": None})
        self.assertEqual(tuple(conn.execute("SELECT max(asr_attempts), max(speaker_attempts) FROM "
                                            "segments JOIN sessions ON sessions.id = session_id"
                                            ).fetchone()), (0, 0))
        self.assertEqual([tuple(r) for r in conn.execute(
            "SELECT count(*) FROM sessions WHERE logical_day IS NOT NULL "
            "UNION ALL SELECT count(*) FROM lines_fts")], [(0,), (0,)])

    def test_mig2_every_row_and_meta_key_is_unchanged(self):
        before = dump(read_only(self.store))
        self.assertEqual(dump(self.open()), before)

    def test_mig4_no_file_in_the_library_or_an_export_folder_is_rewritten(self):
        library, exported = self.home / "library", self.root / "exported"
        for folder in (library, exported):
            folder.mkdir()
            (folder / "one.md").write_text("synthetic transcript\n", encoding="utf-8")
        def state():
            return {str(p): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
                    for folder in (library, exported) for p in folder.rglob("*")}
        before, entries = state(), set(os.listdir(self.home))
        self.open()
        self.assertEqual(state(), before)
        self.assertLessEqual(set(os.listdir(self.home)) - entries,
                             {"backups", "escuchito.sqlite3-wal", "escuchito.sqlite3-shm"})

    def test_a_v5_store_opened_twice_migrates_once(self):
        conn = self.open()
        sid = conn.execute("SELECT id FROM sessions WHERE uuid = 'queued'").fetchone()[0]
        conn.execute("UPDATE segments SET status = 'transcribed' WHERE session_id = ? AND seq = 0", (sid,))
        conn.close()
        with mock.patch.object(migrate_v6, "apply", side_effect=AssertionError("ran twice")):
            again = self.open()
        self.assertIsNone(again.execute(
            "SELECT kept_audio_state FROM segments WHERE session_id = ? AND seq = 0", (sid,)).fetchone()[0])

    def test_a_step_another_process_already_applied_is_not_replayed(self):
        conn = self.open()
        with mock.patch.object(migrate_v6, "apply", side_effect=AssertionError("replayed")):
            migrations._apply_version(conn, 6)
        self.assertEqual(migrations._user_version(conn), migrations.SCHEMA_VERSION)

    def test_the_schema_step_is_one_transaction(self):
        conn = migrations.connect(self.store)
        self.addCleanup(conn.close)
        with mock.patch.object(migrate_v6, "mark_legacy", side_effect=RuntimeError("crash")):
            self.assertRaises(RuntimeError, migrations.migrate, conn)
        self.assertEqual(migrations._user_version(conn), 5)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(segments)")}
        self.assertFalse(cols & set(SEGMENT_COLUMNS))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        self.assertFalse(tables & set(NEW_TABLES))
        self.assertEqual(migrations.migrate(conn), migrations.SCHEMA_VERSION)

    def test_a_version_5_binary_tolerates_the_migrated_store(self):
        self.open().close()
        with mock.patch.object(migrations, "SCHEMA_VERSION", 5):
            conn = migrations.open_db(self.store)
        self.addCleanup(conn.close)
        self.assertEqual(migrations._user_version(conn), migrations.SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()

"""Schema version 7: what a voiceprint was made from, and one kept for every voice."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.db import migrate_v7, migrations

NOW = "2026-12-23T10:00:00+00:00"


def speaker(conn, session_id, label, talk_s, merged_into=None):
    return conn.execute("INSERT INTO speakers(session_id, label, talk_s, merged_into, created_at) "
                        "VALUES (?, ?, ?, ?, ?)", (session_id, label, talk_s, merged_into, NOW)).lastrowid


class SchemaV7Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "store.db"
        with mock.patch.object(migrations, "SCHEMA_VERSION", 6):
            conn = migrations.open_db(self.path)
        self.sid = conn.execute("INSERT INTO sessions(uuid, kind, status, started_at, created_at, updated_at) "
                                "VALUES ('a', 'live', 'published', ?, ?, ?)", (NOW, NOW, NOW)).lastrowid
        self.person = conn.execute("INSERT INTO people(name, name_key, created_at, updated_at) "
                                   "VALUES ('A', 'a', ?, ?)", (NOW, NOW)).lastrowid
        self.alone = speaker(conn, self.sid, 1, 90.0)
        self.whole = speaker(conn, self.sid, 2, 400.0)
        self.part = speaker(conn, self.sid, 3, 0.0, merged_into=self.whole)
        self.prints = [self.voiceprint(conn, k) for k in (self.alone, self.part, 999, None)]
        conn.commit()
        conn.close()

    def voiceprint(self, conn, speaker_id):
        return conn.execute("INSERT INTO voiceprints(person_id, model, vector, source_session_id, source_speaker_id, "
                            "created_at) VALUES (?, 'm', x'00', ?, ?, ?)",
                            (self.person, self.sid, speaker_id, NOW)).lastrowid

    def open(self):
        conn = migrations.open_db(self.path)
        self.addCleanup(conn.close)
        return conn

    def test_stored_voiceprints_get_the_talk_of_the_speaker_their_turns_are_under(self):
        conn = self.open()
        self.assertEqual(migrations._user_version(conn), 7)
        self.assertEqual([tuple(r) for r in conn.execute("SELECT id, talk_s, speech_s FROM voiceprints ORDER BY id")],
                         list(zip(self.prints, (90.0, 400.0, None, None), (None,) * 4)))

    def test_a_voice_keeps_one_voiceprint_which_goes_with_its_speaker(self):
        conn = self.open()
        add = "INSERT INTO speaker_prints VALUES (?, 'm', x'00', 40.0, '[]', ?)"
        conn.execute(add, (self.alone, NOW))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(add, (self.alone, NOW))
        conn.execute("DELETE FROM speakers WHERE id = ?", (self.alone,))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM speaker_prints").fetchone()[0], 0)

    def test_reading_turns_uses_an_index(self):
        conn = self.open()
        for column in ("session_id", "speaker_id"):
            plan = " ".join(r[3] for r in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT start_s, end_s FROM speaker_turns WHERE {column} = 1"))
            self.assertIn("USING INDEX", plan)

    def test_the_step_may_run_twice_and_a_crash_in_it_changes_nothing(self):
        conn = migrations.connect(self.path)
        self.addCleanup(conn.close)
        with mock.patch.object(migrate_v7, "STATEMENTS", (*migrate_v7.STATEMENTS, "not SQL")):
            self.assertRaises(sqlite3.OperationalError, migrations.migrate, conn)
        self.assertEqual(migrations._user_version(conn), 6)
        self.assertNotIn("talk_s", {r[1] for r in conn.execute("PRAGMA table_info(voiceprints)")})
        migrations.migrate(conn)
        migrate_v7.apply(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM voiceprints").fetchone()[0], 4)

    def test_a_version_6_binary_still_writes_to_the_store(self):
        self.open().close()
        with mock.patch.object(migrations, "SCHEMA_VERSION", 6):
            conn = migrations.open_db(self.path)
        self.addCleanup(conn.close)
        self.voiceprint(conn, self.alone)
        self.assertEqual(migrations._user_version(conn), 7)


if __name__ == "__main__":
    unittest.main()

"""MIG-1's backup before the version 6 step (``db/backup.py``), and the core-level
rehearsal of SAT-17's assertions on a synthetic version 5 store.

Crashes are real where it matters: a child process runs ``migrate`` and dies with
``os._exit`` at a chosen point, so no ``finally`` or ``except`` gets to tidy up.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from escuchito_core import config
from escuchito_core.db import backup, migrations
from escuchito_core.settings import SETTINGS_FILENAME, Settings, load_settings, save_settings
from tests.test_migrate_v6 import build_v5_store, dump, read_only

CORE = Path(__file__).resolve().parents[1]
# A child that migrates the store and dies hard at one point: argv is store, then the
# point ("rename": with the backup written but not yet renamed; "schema": with the backup
# in place and the schema step not yet run).
CRASH = """
import os, sys
from escuchito_core.db import backup, migrate_v6, migrations
store, point = sys.argv[1:3]
if point == "rename":
    real = os.rename
    def rename(src, dst):
        if str(dst).endswith(backup.BACKUP_NAME):
            os._exit(9)
        real(src, dst)
    os.rename = rename
else:
    migrate_v6.apply = lambda conn: os._exit(9)
migrations.open_db(store)
"""


class BackupTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.store = build_v5_store(self.home)
        save_settings(self.home, Settings(language="es", transcripts_dir=str(self.root / "tx")))
        self.settings_bytes = (self.home / SETTINGS_FILENAME).read_bytes()
        with closing(read_only(self.store)) as conn:
            self.before = dump(conn)
        self.final = self.home / backup.BACKUPS_DIRNAME / backup.BACKUP_NAME

    def migrate(self):
        with closing(migrations.open_db(self.store)) as conn:
            return migrations._user_version(conn)

    def crash_at(self, point):
        done = subprocess.run([sys.executable, "-c", CRASH, str(self.store), point], cwd=CORE,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 9, done.stderr)

    def assertBackupIsTheVersion5Store(self, folder):
        with closing(read_only(folder / config.STORE_FILENAME)) as conn:
            self.assertEqual(migrations._user_version(conn), 5)
            self.assertEqual(dump(conn), self.before)
        self.assertEqual((folder / SETTINGS_FILENAME).read_bytes(), self.settings_bytes)
        self.assertEqual(sorted(os.listdir(folder)), [config.STORE_FILENAME, SETTINGS_FILENAME])
        with open(folder / config.STORE_FILENAME, "rb") as copy:
            self.assertEqual(copy.read(20)[18:20], b"\x01\x01")  # a rollback journal, not WAL


class BackupTests(BackupTestCase):
    def test_the_backup_is_the_store_and_settings_before_the_migration(self):
        self.assertEqual(self.migrate(), migrations.SCHEMA_VERSION)
        self.assertBackupIsTheVersion5Store(self.final)
        self.assertEqual(os.listdir(self.final.parent), [backup.BACKUP_NAME])

    def test_a_restored_backup_is_the_version_5_store(self):
        self.migrate()
        restored = self.root / "restored"
        shutil.copytree(self.final, restored)
        self.assertBackupIsTheVersion5Store(restored)
        with mock.patch.object(migrations, "SCHEMA_VERSION", 5):
            conn = migrations.open_db(restored / config.STORE_FILENAME)
        with closing(conn):
            self.assertEqual(migrations._user_version(conn), 5)
            self.assertEqual(dump(conn), self.before)
        self.assertEqual(load_settings(restored).language, "es")

    def test_it_is_skipped_when_the_folder_holds_a_restorable_store(self):
        self.final.mkdir(parents=True)
        backup._copy_store(self.store, self.final / config.STORE_FILENAME)
        (self.final / "kept.txt").write_text("an earlier backup\n", encoding="utf-8")
        self.assertEqual(self.migrate(), migrations.SCHEMA_VERSION)
        self.assertEqual(sorted(os.listdir(self.final)), [config.STORE_FILENAME, "kept.txt"])

    def test_without_settings_it_copies_the_store_alone(self):
        (self.home / SETTINGS_FILENAME).unlink()
        self.migrate()
        self.assertEqual(os.listdir(self.final), [config.STORE_FILENAME])

    def test_no_backup_for_a_fresh_store_a_memory_store_or_a_store_at_6(self):
        fresh = self.root / "fresh"
        fresh.mkdir()
        migrations.open_db(fresh / config.STORE_FILENAME).close()
        migrations.open_db(":memory:").close()
        self.migrate()
        shutil.rmtree(self.final)
        self.migrate()
        self.assertFalse((fresh / backup.BACKUPS_DIRNAME).exists())
        self.assertFalse(self.final.exists())

    def test_no_other_writer_gets_in_between_the_backup_and_the_schema_step(self):
        blocked = []
        real = backup._copy_store

        def copy_then_try_to_write(store, dest):
            real(store, dest)
            with closing(sqlite3.connect(store, timeout=0)) as other:
                try:
                    other.execute("INSERT INTO meta (key, value) VALUES ('race', '1')")
                except sqlite3.OperationalError as exc:
                    blocked.append(str(exc))

        with mock.patch.object(backup, "_copy_store", copy_then_try_to_write):
            self.migrate()
        self.assertEqual(len(blocked), 1, blocked)
        self.assertIn("locked", blocked[0])

    def test_an_error_while_writing_leaves_no_folder_and_no_migration(self):
        with mock.patch.object(backup.shutil, "copyfileobj", side_effect=OSError("disk full")):
            self.assertRaises(OSError, self.migrate)
        self.assertEqual(os.listdir(self.final.parent), [])
        with closing(read_only(self.store)) as conn:
            self.assertEqual(migrations._user_version(conn), 5)


class CrashTests(BackupTestCase):
    def test_a_crash_while_writing_leaves_only_the_partial_folder_which_the_next_run_removes(self):
        self.crash_at("rename")
        self.assertEqual(os.listdir(self.final.parent), [backup.PARTIAL_NAME])
        with closing(read_only(self.store)) as conn:
            self.assertEqual(migrations._user_version(conn), 5)
        self.assertEqual(self.migrate(), migrations.SCHEMA_VERSION)
        self.assertEqual(os.listdir(self.final.parent), [backup.BACKUP_NAME])
        self.assertBackupIsTheVersion5Store(self.final)


class Sat17RehearsalTest(BackupTestCase):
    """SAT-17's assertions, core level, on the synthetic store: a crash between the backup
    and the migration, a second run, and a restore. The index fill and the word search
    belong to L10 and are not rehearsed here."""

    def test_crash_between_backup_and_migration_then_a_second_run_then_a_restore(self):
        self.crash_at("schema")
        self.assertBackupIsTheVersion5Store(self.final)
        backup_state = {p.name: p.stat().st_mtime_ns for p in self.final.iterdir()}
        with closing(read_only(self.store)) as conn:
            self.assertEqual(migrations._user_version(conn), 5)
        self.assertEqual(self.migrate(), migrations.SCHEMA_VERSION)
        self.assertEqual(self.migrate(), migrations.SCHEMA_VERSION)
        self.assertEqual({p.name: p.stat().st_mtime_ns for p in self.final.iterdir()}, backup_state)
        with closing(read_only(self.store)) as conn:
            after = dump(conn)
            counts = conn.execute("SELECT (SELECT count(*) FROM sessions), "
                                  "(SELECT count(*) FROM segments)").fetchone()
        self.assertEqual(after, self.before)
        self.assertEqual(counts, (len(self.before["sessions"]), len(self.before["segments"])))
        meta = dict(after["meta"])
        self.assertEqual(json.loads(meta["device.claimed_address"]), "AA:BB:CC:DD:EE:FF")
        self.assertTrue(any(k.startswith("device.registry.") for k in meta))
        self.assertEqual(load_settings(self.home).language, "es")
        restored = self.root / "restored"
        shutil.copytree(self.final, restored)
        self.assertBackupIsTheVersion5Store(restored)


if __name__ == "__main__":
    unittest.main()

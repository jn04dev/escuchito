"""The inputs the round-1 gates of lane L02 found against MIG-1's backup, kept as a fixed
list beside the sweep: rows B3 (ADV-3 and thermo T1) and B4 (ADV-4) of the coordinator's
ratings of round 1. Each test failed at ``ca40ec5`` for the reason its gate gave.

B3: the final name appeared before the folder syncs, and a retry took a visible name for a
durable backup. B4: a regular file or a dangling link at the final name passed for the
backup. Either way the store moved to version 6 with no durable, restorable backup.
"""
import errno
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing, contextmanager
from unittest import mock

from escuchito_core import config
from escuchito_core.db import backup, migrations
from tests.test_backup import CORE, BackupTestCase
from tests.test_migrate_v6 import read_only

# A child that migrates the store and dies hard at the first sync after the rename.
CRASH_AFTER_RENAME = """
import os, sys
from escuchito_core.db import backup, migrations
store = sys.argv[1]
real = backup.fsync_directory
def sync(directory, **kwargs):
    if os.path.basename(str(directory)) == backup.BACKUPS_DIRNAME:
        os._exit(9)
    return real(directory, **kwargs)
backup.fsync_directory = sync
migrations.open_db(store)
"""


def entry_state(path):
    """What lies at ``path``, links never followed: kind, link target, bytes, and the same
    for everything below a folder."""
    if os.path.islink(path):
        return ("link", os.readlink(path))
    if os.path.isfile(path):
        return ("file", hashlib.sha256(path.read_bytes()).hexdigest())
    return ("folder", sorted((p.name, entry_state(p)) for p in path.iterdir()))


class BackupGateCase(BackupTestCase):
    def version(self):
        with closing(read_only(self.store)) as conn:
            return migrations._user_version(conn)

    @contextmanager
    def sync_failing_at(self, folder):
        real = backup.fsync_directory
        target = os.path.realpath(folder)

        def sync(directory, **kwargs):
            if os.path.realpath(directory) == target:
                raise OSError(errno.EIO, "injected sync failure", str(directory))
            return real(directory, **kwargs)

        with mock.patch.object(backup, "fsync_directory", sync):
            yield

    def valid_backup(self, folder):
        folder.mkdir(parents=True)
        backup._copy_store(self.store, folder / config.STORE_FILENAME)
        return folder


class B3SyncTests(BackupGateCase):
    def check_a_failed_sync_is_not_accepted_on_a_retry(self, folder):
        with self.sync_failing_at(folder):
            self.assertRaises(OSError, self.migrate)
            self.assertTrue(self.final.is_dir(), "the name appeared before the sync")
            self.assertRaises(OSError, self.migrate)
            self.assertEqual(self.version(), 5)
        self.assertEqual(self.migrate(), migrations.SCHEMA_VERSION)
        self.assertBackupIsTheVersion5Store(self.final)

    def test_b3_a_failed_sync_of_the_backups_folder_is_not_accepted_on_a_retry(self):
        self.check_a_failed_sync_is_not_accepted_on_a_retry(self.final.parent)

    def test_b3_a_failed_sync_of_the_home_is_not_accepted_on_a_retry(self):
        self.check_a_failed_sync_is_not_accepted_on_a_retry(self.home)

    def test_b3_a_crash_between_the_rename_and_the_syncs_then_a_retry_whose_sync_fails(self):
        done = subprocess.run([sys.executable, "-c", CRASH_AFTER_RENAME, str(self.store)],
                              cwd=CORE, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 9, done.stderr)
        self.assertTrue(self.final.is_dir())
        with self.sync_failing_at(self.home):
            self.assertRaises(OSError, self.migrate)
        self.assertEqual(self.version(), 5)
        self.assertEqual(self.migrate(), migrations.SCHEMA_VERSION)

    def test_b3_an_existing_folder_is_synced_before_it_is_accepted(self):
        self.valid_backup(self.final)
        kept = entry_state(self.final)
        with self.sync_failing_at(self.final.parent):
            self.assertRaises(OSError, self.migrate)
        self.assertEqual(self.version(), 5)
        self.assertEqual(self.migrate(), migrations.SCHEMA_VERSION)
        self.assertEqual(entry_state(self.final), kept)


class B4ExistingEntryTests(BackupGateCase):
    def check_refused_and_kept(self, entry=None):
        entry = entry or self.final
        kept = entry_state(entry)
        for _ in range(2):
            with self.assertRaises(RuntimeError) as caught:
                self.migrate()
            self.assertIn(backup.BACKUP_NAME, str(caught.exception))
            self.assertEqual(self.version(), 5)
            self.assertEqual(entry_state(entry), kept, "kept for inspection")

    def test_b4_a_regular_file_at_the_final_name_is_not_a_backup(self):
        self.final.parent.mkdir()
        self.final.write_bytes(b"not a backup\n")
        self.check_refused_and_kept()

    def test_b4_a_dangling_link_at_the_final_name_is_not_a_backup(self):
        self.final.parent.mkdir()
        self.final.symlink_to(self.root / "gone")
        self.check_refused_and_kept()

    def test_b4_a_link_to_a_good_backup_elsewhere_is_not_a_folder_here(self):
        self.final.parent.mkdir()
        self.final.symlink_to(self.valid_backup(self.root / "elsewhere"))
        self.check_refused_and_kept()

    def check_a_folder_holding(self, data):
        self.final.mkdir(parents=True)
        if data is not None:
            (self.final / config.STORE_FILENAME).write_bytes(data)
        self.check_refused_and_kept()

    def test_b4_an_empty_folder_is_not_a_backup(self):
        self.check_a_folder_holding(None)

    def test_b4_a_folder_whose_store_copy_is_not_a_database_is_not_a_backup(self):
        self.check_a_folder_holding(b"not a database\n")

    def test_b4_a_folder_whose_store_copy_is_empty_is_not_a_backup(self):
        self.check_a_folder_holding(b"")

    def test_b4_a_store_copy_that_is_a_link_or_at_version_6_is_not_a_backup(self):
        elsewhere = self.valid_backup(self.root / "elsewhere") / config.STORE_FILENAME
        self.final.mkdir(parents=True)
        (self.final / config.STORE_FILENAME).symlink_to(elsewhere)
        self.check_refused_and_kept()
        shutil.rmtree(self.final)
        self.valid_backup(self.final)
        with closing(sqlite3.connect(self.final / config.STORE_FILENAME)) as conn:
            conn.execute("PRAGMA user_version = 6")
        self.check_refused_and_kept()


if __name__ == "__main__":
    unittest.main()

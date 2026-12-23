"""Two defensive branches of MIG-1's check of an existing backup (``db/backup.py``
``_unusable``) that no test reached (lane L02's deferred row 12): a store copy SQLite opens
but finds damaged, and a copy in WAL mode, which a read-only open without ``immutable``
would write ``-wal`` and ``-shm`` files beside.
"""
import os
import sqlite3
import unittest
from contextlib import closing

from escuchito_core import config
from escuchito_core.db import backup, migrations
from tests.test_backup_gate_inputs import BackupGateCase, entry_state

PAGE = 4096


def damage_a_leaf_page(store):
    """Report 200 fragmented bytes on the first table leaf page: SQLite still opens the
    file, and ``quick_check`` names the fault."""
    data = bytearray(store.read_bytes())
    for start in range(PAGE, len(data), PAGE):
        if data[start] == 0x0D:
            data[start + 7] = 200
            store.write_bytes(bytes(data))
            return
    raise AssertionError("the fixture holds no table leaf page")


class ExistingBackupCheckTests(BackupGateCase):
    def test_a_copy_that_fails_sqlites_check_is_not_a_backup_and_is_kept(self):
        copy = self.valid_backup(self.final) / config.STORE_FILENAME
        damage_a_leaf_page(copy)
        kept = entry_state(self.final)
        with self.assertRaises(backup.UnusableBackup) as caught:
            self.migrate()
        self.assertIn("fails SQLite's check", str(caught.exception))
        self.assertEqual((self.version(), entry_state(self.final)), (5, kept))

    def test_checking_a_copy_in_wal_mode_writes_nothing_beside_it(self):
        copy = self.valid_backup(self.final) / config.STORE_FILENAME
        with closing(sqlite3.connect(copy)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
        kept = entry_state(self.final)
        self.assertEqual(sorted(os.listdir(self.final)), [config.STORE_FILENAME])
        self.assertEqual(self.migrate(), migrations.SCHEMA_VERSION)   # the copy is a sound version 5 store: kept
        self.assertEqual(entry_state(self.final), kept)


if __name__ == "__main__":
    unittest.main()

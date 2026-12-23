"""Which existing stores ``connect`` checks the backup folders for before SQLite opens them
(lane L37, fix round 1).

MIG-1 backs a store up only when it is at version 1 to 5, below the version 6 step, so the
early check of ``backups`` is for such a store only: a ``backups`` link into a protected
home does not refuse a store that is never backed up. A missing or zero-byte store is
never backed up, whatever stands beside it (re-gate 1, O-RG1-1). An existing store's
version is read from its header, before SQLite opens it: 0, 6 or newer is not backed up.
Where the header cannot tell the version (a ``-wal`` or ``-journal`` that is a link or not
empty, a store that cannot be read or is not SQLite), the folders are checked, failing
closed.

The seam defaults and the account home the guard reads from the user database are scratch
folders: no test here names or reads a real path.
"""
import os
import shutil
import sqlite3
from unittest import mock

from escuchito_core import real_home_guard as guard
from escuchito_core.db import migrations
from tests import _home_sweep_routes as rt
from tests import test_real_home_store_side_files as side


class StoreBesideABackupLinkCase(side.SideFileCase):
    """An existing store in an allowed home whose ``backups`` links to the protected home's
    own ``backups`` folder."""

    def setUp(self):
        super().setUp()
        self.link("backups", self.default_home / "backups")

    def stamp(self, version):
        """The store, stamped at ``version`` (its tables stay version 5's)."""
        conn = sqlite3.connect(self.store)
        try:
            conn.execute(f"PRAGMA user_version = {int(version)}")
        finally:
            conn.close()

    def assertOpens(self, version_after):
        for opener in (migrations.connect, migrations.open_db):
            with self.subTest(opener=opener.__name__):
                before = self.protected_state()
                conn = opener(self.store)
                try:
                    if opener is migrations.open_db:
                        self.assertEqual(migrations._user_version(conn), version_after)
                finally:
                    conn.close()
                self.assertEqual(self.protected_state(), before)

    def assertRefusedBeforeSqlite(self, opener=migrations.connect):
        entries = sorted(os.listdir(self.home))
        before = self.protected_state()
        with self.assertRaises(guard.RealHomeRefused) as caught:
            opener(self.store)
        self.assertIn("backup folder", str(caught.exception))
        self.assertEqual(self.protected_state(), before)
        self.assertEqual(sorted(os.listdir(self.home)), entries)  # no -wal: SQLite never ran


class StoreNeverBackedUpTest(StoreBesideABackupLinkCase):
    """MIG-1 never backs these up, so ``connect`` and ``open_db`` open them, as ``main`` does."""

    def test_a_zero_byte_store_opens_and_is_made_at_the_newest_version(self):
        self.store.write_bytes(b"")
        self.assertOpens(migrations.SCHEMA_VERSION)

    def test_a_version_6_store_opens(self):
        # A real one, made with no link beside it: version 7's step changes version 6's tables.
        self.store.unlink()
        (self.home / "backups").unlink()
        with mock.patch.object(migrations, "SCHEMA_VERSION", 6):
            migrations.open_db(self.store).close()
        self.link("backups", self.default_home / "backups")
        self.assertOpens(migrations.SCHEMA_VERSION)

    def test_a_newer_store_opens_untouched(self):
        self.stamp(migrations.SCHEMA_VERSION + 1)
        self.assertOpens(migrations.SCHEMA_VERSION + 1)


class NoStoreBesideASideFileTest(StoreBesideABackupLinkCase):
    """O-RG1-1 (re-gate 1): SQLite reads no side file of a store that has no pages: it
    deletes a ``-wal`` beside one and takes no ``-journal`` of one as hot. So a missing or
    zero-byte store is at version 0 and MIG-1 never backs it up, whatever stands beside it:
    ``connect`` and ``open_db`` open it, or leave SQLite's own error, as ``main`` does. The
    gate's ``NewStoreProbe`` rows."""

    JUNK = bytes(range(256)) * 15 + bytes(range(164))  # 4,004 bytes that are no WAL

    def wal_of_another_store(self):
        """The ``-wal`` of another store at version 5, holding frames that change it."""
        other = self.root / "other" / rt.STORE
        other.parent.mkdir(exist_ok=True)
        shutil.copyfile(self.template, other)
        conn = sqlite3.connect(other, isolation_level=None)
        try:
            conn.execute("PRAGMA wal_autocheckpoint = 0")
            conn.execute("CREATE TABLE frames (x)")
            conn.execute("PRAGMA user_version = 5")
            body = (other.parent / (rt.STORE + "-wal")).read_bytes()
        finally:
            conn.close()
        self.assertGreater(len(body), 0)
        return body

    def side(self, suffix):
        return self.home / (rt.STORE + suffix)

    def each_opener(self, store, suffix, body):
        """Each opener on a fresh ``store`` (missing, or zero bytes) with ``body`` at the
        side file: it opens and makes the newest version; nothing protected changes."""
        for opener in (migrations.connect, migrations.open_db):
            with self.subTest(opener=opener.__name__):
                for name in (rt.STORE, rt.STORE + "-wal", rt.STORE + "-shm", rt.STORE + "-journal"):
                    (self.home / name).unlink(missing_ok=True)
                if store == "zero-byte":
                    self.store.write_bytes(b"")
                self.side(suffix).write_bytes(body)
                before = self.protected_state()
                conn = opener(self.store)
                try:
                    if opener is migrations.open_db:
                        self.assertEqual(migrations._user_version(conn), migrations.SCHEMA_VERSION)
                finally:
                    conn.close()
                self.assertEqual(self.protected_state(), before)

    def test_a_missing_store_beside_a_wal_of_junk(self):
        self.each_opener("missing", "-wal", self.JUNK)

    def test_a_missing_store_beside_the_wal_of_another_store_at_version_5(self):
        self.each_opener("missing", "-wal", self.wal_of_another_store())

    def test_a_missing_store_beside_a_journal_that_is_not_empty(self):
        self.each_opener("missing", "-journal", self.JUNK)

    def test_a_zero_byte_store_beside_the_wal_of_another_store_at_version_5(self):
        self.each_opener("zero-byte", "-wal", self.wal_of_another_store())

    def test_a_zero_byte_store_beside_a_journal_that_is_not_empty(self):
        self.each_opener("zero-byte", "-journal", self.JUNK)

    def test_a_missing_store_beside_a_wal_link_is_left_to_sqlites_error(self):
        empty = self.neighbour / "target-wal"
        empty.write_bytes(b"")
        for target in (empty, self.neighbour / "missing-wal"):
            with self.subTest(target=target.name):
                self.store.unlink(missing_ok=True)
                self.side("-wal").unlink(missing_ok=True)
                self.link(rt.STORE + "-wal", target)
                before = self.protected_state()
                with self.assertRaises(sqlite3.OperationalError):
                    migrations.open_db(self.store)
                self.assertEqual(self.protected_state(), before)
                self.assertEqual(empty.read_bytes(), b"")
                self.assertFalse(os.path.lexists(self.neighbour / "missing-wal"))


class StoreBackedUpTest(StoreBesideABackupLinkCase):
    def test_a_version_5_store_is_refused_before_sqlite_opens_it(self):
        for opener in (migrations.connect, migrations.open_db):
            with self.subTest(opener=opener.__name__):
                self.assertRefusedBeforeSqlite(opener)


class HeaderCannotTellTest(StoreBesideABackupLinkCase):
    """Where the header cannot tell the version, the folders are checked: each of these
    stores is refused before SQLite opens it."""

    def test_a_header_that_cannot_be_read(self):
        self.stamp(6)
        self.store.chmod(0)
        self.addCleanup(self.store.chmod, 0o600)
        self.assertRefusedBeforeSqlite()

    def test_a_wal_that_holds_an_older_version_than_the_header(self):
        self.stamp(6)
        writer = sqlite3.connect(self.store, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("PRAGMA user_version = 5")  # in -wal only: SQLite reads 5, the header 6
        self.assertGreater(os.path.getsize(f"{self.store}-wal"), 0)
        self.assertRefusedBeforeSqlite()

    def test_a_wal_link(self):
        self.stamp(6)
        target = self.neighbour / "target-wal"
        target.write_bytes(b"")
        self.link(rt.STORE + "-wal", target)
        self.assertRefusedBeforeSqlite()

    def test_a_journal_that_is_not_empty(self):
        self.stamp(6)
        (self.home / (rt.STORE + "-journal")).write_bytes(b"\x00" * 512)
        self.assertRefusedBeforeSqlite()

    def test_a_file_that_is_not_sqlite(self):
        for body in (b"not a store\n" * 20, b"SQLite format 3\x00"):
            with self.subTest(body=body[:16]):
                self.store.write_bytes(body)
                self.assertRefusedBeforeSqlite()


class StoreFolderThatCannotBeReadTest(StoreBesideABackupLinkCase):
    """Deferred row 2 (F3): a store whose folder cannot be searched gives SQLite's error, as
    at ``main``, not a ``PermissionError`` from the early check. Nothing is written."""

    def test_connect_leaves_sqlites_error(self):
        self.home.chmod(0o600)
        self.addCleanup(self.home.chmod, 0o700)
        before = self.protected_state()
        with self.assertRaises(sqlite3.OperationalError):
            migrations.connect(self.store)
        self.assertEqual(self.protected_state(), before)

"""A store, or a file SQLite opens beside it, that is a protected home's file under another
name, or becomes one after the guard checked it (lane L37, fix round 2).

Each store sits in an allowed home ``h`` whose ``backups`` links to the protected stand-in
home's own ``backups`` folder, and is one MIG-1 never backs up, so the early check of the
backup folders does not run for it. Whatever then stops SQLite writing into the protected
home has to be the guard on the store and its side files.

The seam defaults and the account home the guard reads from the user database are scratch
folders: no test here names or reads a real path.
"""
import os
import shutil
import sqlite3
from unittest import mock

from escuchito_core import real_home_guard as guard
from escuchito_core.db import backup, migrations
from tests import _home_sweep_routes as rt
from tests import test_real_home_store_backup_rule as rule
from tests.test_real_home_guard import run_as


class HardLinkedJournalTest(rule.StoreBesideABackupLinkCase):
    """Re-gate 1, X-RG1-1 (deferred row 3): a version 6 store in rollback-journal mode whose
    empty ``-journal`` is a hard link of a protected home's ``-journal``. SQLite's switch to
    WAL writes page 1 through a rollback journal, so it would write into the protected
    file in place. ``connect`` refuses it before SQLite opens the store."""

    def setUp(self):
        super().setUp()
        conn = sqlite3.connect(self.store, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode = DELETE").fetchone()
            conn.execute("PRAGMA user_version = 6")
        finally:
            conn.close()
        self.protected_journal = self.default_home / (rt.STORE + "-journal")
        self.protected_journal.write_bytes(b"")
        os.link(self.protected_journal, self.home / (rt.STORE + "-journal"))

    def test_the_guard_takes_it_for_the_protected_journal(self):
        with self.assertRaises(guard.RealHomeRefused) as caught:
            guard.refuse_real_home(self.home / (rt.STORE + "-journal"), what="store")
        self.assertIn("same file as", str(caught.exception))

    def test_connect_refuses_it_before_sqlite_opens_the_store(self):
        entries = sorted(os.listdir(self.home))
        before = self.protected_state()
        try:
            conn = migrations.connect(self.store)
        except guard.RealHomeRefused as exc:
            refused = exc
        else:
            conn.close()
            refused = None
        self.assertEqual(self.protected_journal.read_bytes(), b"")
        self.assertEqual(self.protected_state(), before)
        self.assertIsNotNone(refused, "connect opened the store")
        self.assertIn("same file as", str(refused))
        self.assertEqual(sorted(os.listdir(self.home)), entries)  # no -wal: SQLite never ran


class StoreSwappedAfterItsCheckTest(rule.StoreBesideABackupLinkCase):
    """Re-gate 1, X-RG1-2: another process swaps the allowed version 6 store after the guard
    checked it. ``may_back_up`` then reads the swapped-in file, finds a version MIG-1 never
    backs up, and nothing checked again before SQLite opened it. Now the path it read is
    checked again after the read, and a store that is no longer the file it read is refused:
    each swap is refused before SQLite opens the store, with nothing protected changed. A
    swap after that last check stays a known limit, as at ``main``."""

    def setUp(self):
        super().setUp()
        self.stamp(6)
        self.protected_store = self.default_home / rt.STORE
        conn = sqlite3.connect(self.protected_store)
        try:
            conn.execute("PRAGMA user_version = 6")
        finally:
            conn.close()
        self.other = self.root / "other" / rt.STORE  # another allowed store, at version 5
        self.other.parent.mkdir()
        shutil.copyfile(self.template, self.other)

    def to_protected_link(self):
        self.store.unlink()
        self.store.symlink_to(self.protected_store)

    def to_other_store(self):
        os.rename(self.other, self.store)

    def after(self, target, swap):
        """Run ``target`` (a module attribute), then make the swap, once."""
        owner, name = target
        real = getattr(owner, name)

        def hooked(*args):
            result = real(*args)
            if not swapped:
                swapped.append(swap())
            return result
        swapped = []
        return mock.patch.object(owner, name, hooked)

    def before(self, target, swap):
        """Make the swap, once, then run ``target`` (a module attribute)."""
        owner, name = target
        real = getattr(owner, name)

        def hooked(*args, **kwargs):
            if not swapped:
                swapped.append(swap())
            return real(*args, **kwargs)
        swapped = []
        return mock.patch.object(owner, name, hooked)

    def assertRefusedBeforeSqliteOpens(self, hook, why):
        before = self.protected_state()
        entries = sorted(os.listdir(self.default_home))
        with hook:
            try:
                conn = migrations.connect(self.store)
            except guard.RealHomeRefused as exc:
                refused = exc
            else:
                self.addCleanup(conn.close)
                refused = None
            # Read while a connection may still be open: its -wal and -shm show then.
            self.assertEqual(sorted(os.listdir(self.default_home)), entries)
            self.assertEqual(self.protected_state(), before)
        self.assertIsNotNone(refused, "connect opened the store")
        self.assertIn(why, str(refused))
        self.assertFalse(os.path.lexists(f"{os.path.realpath(self.store)}-shm"))

    def test_a_link_to_a_protected_store_swapped_in_before_the_header_read(self):
        self.assertRefusedBeforeSqliteOpens(
            self.after((migrations, "_refuse_store"), self.to_protected_link), "protected path")

    def test_a_link_to_a_protected_store_swapped_in_after_the_header_read(self):
        self.assertRefusedBeforeSqliteOpens(
            self.after((backup, "needed"), self.to_protected_link), "protected path")

    def test_another_store_swapped_in_after_the_header_read(self):
        self.assertRefusedBeforeSqliteOpens(
            self.after((backup, "needed"), self.to_other_store), "changed")

    def test_a_hard_link_of_a_protected_wal_put_beside_it_after_the_header_read(self):
        protected_wal = self.default_home / (rt.STORE + "-wal")
        protected_wal.write_bytes(b"")
        swap = lambda: os.link(protected_wal, self.home / (rt.STORE + "-wal"))
        self.assertRefusedBeforeSqliteOpens(self.after((backup, "needed"), swap), "same file as")

    def assertReleaseOpensTheSwappedInStore(self, hook):
        """PD-5's guard is off in a release build, and the check of the file read is part of
        it: ``connect`` opens the store swapped in, which only it holds the marker of."""
        conn = sqlite3.connect(self.other)
        try:
            conn.execute("CREATE TABLE swapped_in (marker)")
            conn.commit()
        finally:
            conn.close()
        with run_as("1.0.0", True), hook:
            try:
                conn = migrations.connect(self.store)
            except guard.RealHomeRefused as exc:
                self.fail(f"a release build refused the store: {exc}")
        self.addCleanup(conn.close)
        found = conn.execute("SELECT name FROM sqlite_master WHERE name = 'swapped_in'")
        self.assertEqual([row[0] for row in found], ["swapped_in"])

    def test_a_release_build_opens_another_store_swapped_in(self):
        # After the guard's check of the store, the one a release build's connect still makes.
        self.assertReleaseOpensTheSwappedInStore(
            self.after((migrations, "_refuse_store"), self.to_other_store))

    def test_a_release_build_opens_another_store_swapped_in_before_sqlite_opens_it(self):
        # Just before SQLite's first open, so after the stat a header read would take.
        self.assertReleaseOpensTheSwappedInStore(
            self.before((sqlite3, "connect"), self.to_other_store))

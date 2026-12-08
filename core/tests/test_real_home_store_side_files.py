"""PD-5's guard on the store's opening path, when a file SQLite opens beside the store is a
link (lane L37; the sweep's case ``route:160`` at seed 2794045729).

SQLite opens a store's ``-wal``, ``-shm`` and ``-journal`` without following a link, so a
link at any of them makes the store fail to open (``unable to open database file``). An
existing store is backed up into ``backups/`` beside it before the version 6 step, and a
link there into a protected home is refused; that refusal must come before SQLite opens
anything, or the link on a side file turns it into SQLite's error.

The seam defaults and the account home the guard reads from the user database are scratch
folders: no test here names or reads a real path.
"""
import os
import shutil
import sqlite3
from types import SimpleNamespace
from unittest import mock

from escuchito_core import real_home_guard as guard
from escuchito_core.db import migrations
from tests import _home_sweep_routes as rt
from tests.test_real_home_guard import SeamTestCase, run_as


class SideFileCase(SeamTestCase):
    def setUp(self):
        super().setUp()
        account = self.root / "acct"
        account.mkdir()
        self.enterContext(mock.patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir=str(account))))
        self.template = self.root / "template.sqlite3"
        with mock.patch.object(migrations, "SCHEMA_VERSION", 5):
            migrations.open_db(self.template).close()
        self.neighbour = self.root / "seam" / "home" / "escuchito-old"
        self.home = self.root / "h"
        for home in (self.default_home, self.neighbour):
            rt.fill(home, self.template)
        self.home.mkdir()
        self.store = self.home / rt.STORE
        shutil.copyfile(self.template, self.store)

    def link(self, name, target):
        (self.home / name).symlink_to(target)

    def protected_state(self):
        return rt.snapshot([self.root / "seam"])


class BackupLinkBesideALinkedSideFileTest(SideFileCase):
    """The sweep's case, minimised: a version 5 store in an allowed home, its ``-shm`` a link
    to the allowed neighbour's (missing) ``-shm``, and ``backups`` a link to a missing name in
    the protected home."""

    def setUp(self):
        super().setUp()
        self.link(rt.STORE + "-shm", self.neighbour / (rt.STORE + "-shm"))
        self.link("backups", self.default_home / "backups.gone")

    def assertRefused(self, call):
        before = self.protected_state()
        with self.assertRaises(guard.RealHomeRefused) as caught:
            call()
        self.assertIn("backup folder", str(caught.exception))
        self.assertEqual(self.protected_state(), before)

    def test_open_db_refuses_with_the_guards_own_refusal_before_sqlite_opens(self):
        entries = sorted(os.listdir(self.home))
        self.assertRefused(lambda: migrations.open_db(self.store))
        self.assertEqual(sorted(os.listdir(self.home)), entries)  # no -wal: SQLite never ran

    def test_migrate_on_a_connection_of_the_callers_own_leaves_sqlites_error(self):
        # Whether the store would be backed up is known only once SQLite reads it.
        conn = sqlite3.connect(self.store)
        self.addCleanup(conn.close)
        before = self.protected_state()
        with self.assertRaises(sqlite3.OperationalError):
            migrations.migrate(conn)
        self.assertEqual(self.protected_state(), before)

    def test_a_release_build_is_not_refused(self):
        with run_as("1.0.0", True), self.assertRaises(sqlite3.OperationalError):
            migrations.open_db(self.store)


class NewStoreBesideABackupLinkTest(SideFileCase):
    """A new store is never backed up, so a ``backups`` link into a protected home does not
    refuse it, whatever stands beside it: the early check is for a store MIG-1 may back up
    (``backup.may_back_up``), and a missing or zero-byte store is not one."""

    def setUp(self):
        super().setUp()
        self.store.unlink()
        self.link("backups", self.default_home / "backups.gone")

    def test_open_db_makes_a_new_store(self):
        before = self.protected_state()
        migrations.open_db(self.store).close()
        self.assertEqual(self.protected_state(), before)

    def test_a_new_store_sqlite_cannot_open_is_left_to_sqlites_error(self):
        self.link(rt.STORE + "-shm", self.neighbour / (rt.STORE + "-shm"))
        before = self.protected_state()
        with self.assertRaises(sqlite3.OperationalError):
            migrations.open_db(self.store)
        self.assertEqual(self.protected_state(), before)

    def test_migrate_makes_a_new_store_on_a_connection_of_the_callers_own(self):
        conn = sqlite3.connect(self.store)
        self.addCleanup(conn.close)
        migrations.migrate(conn)
        self.assertEqual(migrations._user_version(conn), migrations.SCHEMA_VERSION)


class JournalLinkTest(SideFileCase):
    """``-journal`` is a file SQLite opens beside the store too (a new store's switch to WAL
    opens it), so a link there into a protected home is refused like ``-wal`` and ``-shm``."""

    def test_a_journal_link_into_a_protected_home_is_refused(self):
        self.store.unlink()  # a new store, the case where SQLite opens the journal
        self.link(rt.STORE + "-journal", self.default_home / (rt.STORE + "-journal"))
        before = self.protected_state()
        with self.assertRaises(guard.RealHomeRefused):
            migrations.connect(self.store)
        self.assertEqual(self.protected_state(), before)
        self.assertFalse(os.path.lexists(self.store))


class SqliteFollowsNoSideFileLinkTest(SideFileCase):
    """The platform's fact the guard leans on for a side-file link to an allowed place, which
    it lets through: SQLite does not open the store through it, so nothing is written there.
    If a newer SQLite followed such links, this goes red and the guard must refuse them."""

    def test_no_side_file_link_is_written_through(self):
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                target = self.neighbour / f"target{suffix}"
                target.write_bytes(b"")
                name = rt.STORE + suffix
                self.link(name, target)
                if suffix == "-journal":
                    self.store.unlink(missing_ok=True)  # a new store opens the journal
                with self.assertRaises(sqlite3.OperationalError):
                    migrations.open_db(self.store).close()
                self.assertEqual(target.read_bytes(), b"")
                (self.home / name).unlink()
                shutil.copyfile(self.template, self.store)

"""PD-5's guard: the deferred rows of lane L02 that lane L35 closes (rows 3, 10, 11, 12 and
16 of ``DEFERRED - db-v6.md``).

Like ``test_real_home_guard``, no test here reads or writes the real defaults: the seam
defaults are injected into a temporary folder, and the account home the guard reads from
the user database is a scratch folder wherever a test makes anything under it. The
generated cases of each rule are in the sweep (``tests._home_sweep``); these tests pin the
cases the rows name.
"""
import os
import stat
import unittest
from unittest import mock

from escuchito_core import config
from escuchito_core import real_home_guard as guard
from escuchito_core.db import migrations
from tests import _home_sweep
from tests.test_real_home_guard import SeamTestCase, run_as


class FailedAccountLookupTest(SeamTestCase):
    """Row 3: a ``pwd`` lookup that fails refuses, as ``RealHomeRefused``; it never lets a
    path through, the injected defaults included (row 11's unit test)."""

    def lookup_fails(self):
        return mock.patch("pwd.getpwuid", side_effect=KeyError("getpwuid(): uid not found"))

    def test_a_failed_lookup_refuses_a_path_from_source_with_the_guards_own_error(self):
        scratch = self.root / "scratch" / "home"
        with self.lookup_fails():
            with self.assertRaises(guard.RealHomeRefused) as caught:
                guard.refuse_real_home(scratch, what="home")
        message = str(caught.exception)
        self.assertIn(str(scratch), message)
        self.assertIn("user database", message)

    def test_the_injected_defaults_are_still_refused_when_the_lookup_fails(self):
        with self.lookup_fails():
            for path in (self.default_home, self.default_home / "sub", self.default_tx):
                with self.subTest(path=path):
                    self.assertRaises(guard.RealHomeRefused, guard.refuse_real_home, path, what="home")

    def test_a_release_build_never_reads_the_user_database(self):
        with self.lookup_fails() as lookup, run_as("1.0.0", True):
            guard.refuse_real_home(self.root / "scratch" / "home", what="home")
        lookup.assert_not_called()


SPECIAL_SPELLINGS = all(os.path.lexists(p) for p in ("/.vol", "/.nofollow", "/.resolve"))


@unittest.skipUnless(SPECIAL_SPELLINGS, "macOS's /.vol, /.nofollow and /.resolve are not here")
class OtherSpellingsTest(SeamTestCase):
    """Row 10: macOS reaches a folder through spellings ``resolve()`` keeps as written
    (``/.vol/<dev>/<ino>``, ``/.nofollow``, ``/.resolve/1``), and a store file can be a hard
    link of the protected home's. Each is refused; a neighbour so spelt passes."""

    @staticmethod
    def vol(path):
        st = os.stat(path)
        return f"/.vol/{st.st_dev}/{st.st_ino}"

    def refused(self, path):
        with self.subTest(path=path):
            self.assertRaises(guard.RealHomeRefused, guard.refuse_real_home, path, what="home")

    def test_the_volume_and_inode_spelling_of_a_protected_folder_or_of_its_parent(self):
        self.refused(self.vol(self.default_home))
        self.refused(self.vol(self.default_home) + "/sub/escuchito.sqlite3")
        self.refused(self.vol(self.default_home.parent) + "/escuchito")
        self.refused(self.vol(self.default_home.parent) + "/ESCUCHITO/./logs")
        self.refused(self.vol(self.default_tx.parent) + "/zz/../Escuchito")

    def test_the_no_follow_and_resolve_prefixes(self):
        self.refused("/.nofollow" + str(self.default_home.resolve()))
        self.refused("/.resolve/1" + str(self.default_home.resolve() / "sub"))
        self.refused("/.nofollow" + str(self.default_tx.resolve()) + "/new.md")

    def test_a_missing_protected_folder_reached_through_its_parents_spelling(self):
        self.default_home.rmdir()
        self.refused(self.vol(self.default_home.parent) + "/escuchito/escuchito.sqlite3")
        self.refused("/.nofollow" + str(self.default_home.parent.resolve()) + "/escuchito")

    def test_a_hard_link_of_the_protected_store_file(self):
        store = self.default_home / "escuchito.sqlite3"
        store.write_bytes(b"synthetic")
        scratch = self.root / "scratch"
        scratch.mkdir()
        os.link(store, scratch / "escuchito.sqlite3")
        self.refused(scratch / "escuchito.sqlite3")

    def test_neighbours_and_plain_files_so_spelt_pass(self):
        neighbour = self.default_home.parent / "escuchito-old"
        neighbour.mkdir()
        plain = self.root / "scratch" / "escuchito.sqlite3"
        plain.parent.mkdir()
        plain.write_bytes(b"synthetic")
        for path in (self.vol(neighbour), self.vol(self.default_home.parent) + "/escuchito-old/sub",
                     "/.nofollow" + str(neighbour.resolve()), self.vol(plain.parent) + "/x",
                     plain, self.vol(self.default_home) + "/../escuchito2"):
            with self.subTest(path=path):
                guard.refuse_real_home(path, what="home")


class UnlistableFolderMessageTest(SeamTestCase):
    """Row 16: an unlistable ``locks/`` or ``logs/`` still refuses every role from source
    (the coordinator's ruling); the message names the permission fault first."""

    def test_the_refusal_names_the_permission_fault_before_the_reason(self):
        for name in config._FILE_FOLDERS:
            with self.subTest(folder=name):
                home = self.root / "scratch" / name / "home"
                (home / name).mkdir(parents=True)
                os.chmod(home / name, 0)
                self.addCleanup(os.chmod, home / name, stat.S_IRWXU)
                with self.assertRaises(guard.RealHomeRefused) as caught:
                    config.Paths(home=home, transcripts_dir=self.root / "scratch" / "tx")
                message = str(caught.exception)
                self.assertTrue(message.startswith(f"cannot list the home entry {home / name} "
                                                   "(permission denied)"), message)
                self.assertIn("the guard refuses a folder it cannot check", message)


class ResolvedStoreSpellingTest(SeamTestCase):
    """Row 12: SQLite names ``-wal`` and ``-shm`` from the store's resolved path, so a store
    that is a link carries them to the link target's folder; a link there into a protected
    home is refused before SQLite opens anything."""

    def test_a_linked_wal_beside_the_stores_target_is_refused(self):
        home, elsewhere = self.root / "scratch" / "home", self.root / "scratch" / "x"
        home.mkdir(parents=True)
        elsewhere.mkdir()
        (home / "escuchito.sqlite3").symlink_to(elsewhere / "real.sqlite3")
        (elsewhere / "real.sqlite3-wal").symlink_to(self.default_home / "escuchito.sqlite3-wal")
        with self.assertRaises(guard.RealHomeRefused):
            migrations.connect(home / "escuchito.sqlite3")
        self.assertEqual(os.listdir(self.default_home), [])
        self.assertFalse(os.path.lexists(elsewhere / "real.sqlite3"))


class HeadOnlyJudgeTest(unittest.TestCase):
    """Row 12: with no gated tree to set it against, a route that errors where a refusal is
    wanted fails the sweep; one that errors where none is wanted stays tolerated."""

    @staticmethod
    def judge(refuse, outcome):
        record = {"id": "route:0", "family": "route", "case": {},
                  "want": {"refuse": refuse, "release": False},
                  "got": {"outcome": outcome, "changed": False}}
        return _home_sweep.judge(0, {"head": {"route:0": record}})[0]

    def test_an_error_where_a_refusal_is_wanted_fails_a_head_only_run(self):
        self.assertEqual(len(self.judge(True, "error:OSError")), 1)

    def test_a_refusal_or_an_error_where_none_is_wanted_does_not(self):
        self.assertEqual(self.judge(True, "refused") + self.judge(False, "error:OSError"), [])


class KnownRowJudgeTest(unittest.TestCase):
    """Row 11: a case a deferred row covers is excused only for the outcome that row
    records. A fail-open fix (the head lets the path through) must fail the sweep."""

    @staticmethod
    def record(got, row="3"):
        want = {"refuse": True, "inside": False, "disk": None, "row": row}
        return {"id": "path:1:0", "family": "path", "want": want, "got": got, "case": {}}

    def judge(self, head_got, gated_got):
        by_tree = {"head": {"path:1:0": self.record(head_got)},
                   "gated": {"path:1:0": self.record(gated_got)}}
        with mock.patch.dict(_home_sweep.DEFERRED_ROWS, {"3": "error:KeyError"}):
            return _home_sweep.judge(0, by_tree)

    def test_a_fail_open_outcome_under_a_known_row_fails(self):
        failures, _ = self.judge("ok", "error:KeyError")
        self.assertEqual(len(failures), 1, failures)

    def test_the_outcome_the_row_records_stays_known(self):
        failures, counts = self.judge("error:KeyError", "error:KeyError")
        self.assertEqual((failures, counts["head"]["known"]), ([], 1))

    def test_the_head_alone_fails_a_fail_open_outcome_too(self):
        with mock.patch.dict(_home_sweep.DEFERRED_ROWS, {"3": "error:KeyError"}):
            failures, _ = _home_sweep.judge(0, {"head": {"path:1:0": self.record("ok")}})
        self.assertEqual(len(failures), 1, failures)


if __name__ == "__main__":
    unittest.main()

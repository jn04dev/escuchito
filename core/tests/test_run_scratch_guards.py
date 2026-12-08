"""build/run_scratch.py: each refusal fails its own test when it is removed (PD-5's outer layer).

The account's home is read from the user database, not ``$HOME``, so with ``$HOME`` moved
the account home's shared model cache and V1 home are still refused; a folder the walk
cannot list is refused, since its links would go unchecked (deferred L14 row 17).

The refusal lines re-gate 2 found unpinned (row 22): a ``~`` cache and a ``~`` saved
export folder are expanded before they are walked; a link to a folder that holds the
shared cache is refused; a place a tool writes that cannot be checked, or that lies in
the shared cache, is refused. The defaults are injected through the guard's seam, as in
``test_run_scratch``; the account home is a stand-in in the test's folder.
"""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import supervisor
from tests.test_run_scratch import LauncherCase, run_scratch


class MovedHomeCase(LauncherCase):
    """``$HOME`` names one folder, the user database's account home another."""

    def setUp(self):
        super().setUp()
        self.moved, self.account = self.tmp / "moved-home", self.tmp / "account"
        for patch in (mock.patch.dict(os.environ, {"HOME": str(self.moved)}),
                      mock.patch.object(run_scratch, "_account", lambda: self.account)):
            patch.start()
            self.addCleanup(patch.stop)


class AccountHomeTest(MovedHomeCase):
    def test_the_account_homes_shared_cache_is_refused_with_home_moved(self):
        cache = self.account / ".cache" / "huggingface" / "hub"
        self.assertRefused(self.env(HF_HUB_CACHE=str(cache)), "HF_HUB_CACHE", "shared model cache")

    def test_the_account_homes_v1_home_is_refused_with_home_moved(self):
        with mock.patch.object(supervisor, "_V1_HOME", self.moved / "Library" / "V1"):
            self.assertRefused(self.env(ESCUCHITO_HOME=str(self.account / "Library" / "V1" / "x")), "ESCUCHITO_HOME", "V1")


class UnlistableFolderTest(LauncherCase):
    def test_a_folder_in_the_home_that_cannot_be_listed_is_refused(self):
        locked = self.home / "locked"
        locked.mkdir(parents=True)
        (locked / "logs").symlink_to(self.default_home / "logs")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        if os.access(locked, os.R_OK):
            self.skipTest("this account can list a folder of mode 000")
        self.assertRefused(self.env(), "cannot be listed")


class TildeFoldersTest(LauncherCase):
    def setUp(self):
        super().setUp()
        (self.default_home / "logs").mkdir(parents=True)
        patch = mock.patch.dict(os.environ, {"HOME": str(self.tmp)})
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_tilde_cache_holding_a_link_into_a_protected_home_is_refused(self):
        self.hf_copy.mkdir(parents=True)
        (self.hf_copy / "logs").symlink_to(self.default_home / "logs")
        self.assertRefused(self.env(HF_HUB_CACHE="~/scratch/hf-copy"), "HF_HUB_CACHE", "logs")

    def test_a_tilde_saved_export_folder_holding_a_link_into_a_protected_home_is_refused(self):
        saved = self.tmp / "scratch" / "saved"
        saved.mkdir(parents=True)
        (saved / "logs").symlink_to(self.default_home / "logs")
        self.home.mkdir(parents=True)
        (self.home / "settings.json").write_text(json.dumps({"transcripts_dir": "~/scratch/saved"}))
        self.assertRefused(self.env(), "transcripts_dir", "logs")


class SharedCacheLinkTest(LauncherCase):
    def test_a_link_in_the_home_to_a_folder_that_holds_the_shared_cache_is_refused(self):
        account = self.tmp / "account"
        (account / ".cache" / "huggingface" / "hub").mkdir(parents=True)
        for patch in (mock.patch.dict(os.environ, {"HOME": str(account)}),
                      mock.patch.object(run_scratch, "_account", lambda: account)):
            patch.start()
            self.addCleanup(patch.stop)
        self.home.mkdir(parents=True)
        (self.home / "up").symlink_to(account / ".cache" / "huggingface")
        self.assertRefused(self.env(), "ESCUCHITO_HOME", "up", "shared model cache")


class CheckedOutputTest(MovedHomeCase):
    def test_a_place_that_cannot_be_checked_is_refused(self):
        a_file = self.tmp / "scratch" / "a-file"
        a_file.parent.mkdir(parents=True)
        a_file.write_text("not a folder")
        with self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.checked_output("--out", str(a_file / "evidence"))
        self.assertIn("cannot be checked", str(caught.exception))

    def test_a_place_in_the_shared_cache_is_refused(self):
        with self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.checked_output("--out", str(self.account / ".cache" / "huggingface" / "hub" / "evidence"))
        self.assertIn("shared model cache", str(caught.exception))


if __name__ == "__main__":
    unittest.main()

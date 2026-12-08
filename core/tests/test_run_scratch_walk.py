"""build/run_scratch.py: the walk below the roots (PD-5's outer layer).

``run_scratch`` refuses a link anywhere inside the home, the export folder or the cache
that resolves to or under a protected path or into the real shared model cache, a
``settings.json`` that is itself a link, and a file in the home with a second name (a hard
link); a link that stays inside the scratch copy passes. The defaults are injected through
the guard's seam, as in ``test_run_scratch``, whose ``LauncherCase`` this module shares.
"""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.models import store
from tests.test_run_scratch import LauncherCase, run_scratch


class LinksBelowTheRootsTest(LauncherCase):
    def test_a_link_in_the_home_to_a_protected_homes_logs_is_refused(self):
        (self.default_home / "logs").mkdir(parents=True)
        self.home.mkdir(parents=True)
        (self.home / "logs").symlink_to(self.default_home / "logs")
        self.assertRefused(self.env(), "ESCUCHITO_HOME", "logs")

    def test_a_link_deep_in_the_export_folder_to_the_default_transcripts_folder_is_refused(self):
        (self.transcripts / "2026" / "11").mkdir(parents=True)
        (self.transcripts / "2026" / "11" / "out").symlink_to(self.default_transcripts / "inbox")
        self.assertRefused(self.env(), "ESCUCHITO_TRANSCRIPTS_DIR", "out")

    def test_a_linked_settings_file_is_refused_before_it_is_read(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "settings.json").write_text(json.dumps({"transcripts_dir": str(self.transcripts)}))
        self.home.mkdir(parents=True)
        (self.home / "settings.json").symlink_to(elsewhere / "settings.json")
        self.assertRefused(self.env(), "settings.json", "link")

    def test_a_cache_entry_linked_into_the_real_cache_is_refused(self):
        with mock.patch.dict(os.environ, clear=True):
            real = store.shared_cache()  # only named as a link's target; nothing reads it
        self.hf_copy.mkdir(parents=True)
        (self.hf_copy / "models--handy-computer--parakeet-ultra-gguf").symlink_to(
            real / "models--handy-computer--parakeet-ultra-gguf")
        self.assertRefused(self.env(), "HF_HUB_CACHE", "models--handy-computer--parakeet-ultra-gguf")

    def test_a_permitted_folder_link_whose_target_holds_a_link_into_a_protected_home_is_refused(self):
        (self.default_home / "logs").mkdir(parents=True)
        elsewhere = self.tmp / "elsewhere" / "logs"
        elsewhere.mkdir(parents=True)
        (elsewhere / "app.log").symlink_to(self.default_home / "logs" / "app.log")
        self.home.mkdir(parents=True)
        (self.home / "logs").symlink_to(elsewhere)
        self.assertRefused(self.env(), "ESCUCHITO_HOME", "app.log")

    def test_a_folder_link_to_a_folder_holding_a_protected_home_is_refused(self):
        self.default_home.mkdir(parents=True)
        self.home.mkdir(parents=True)
        (self.home / "up").symlink_to(self.default_home.parent)
        self.assertRefused(self.env(), "ESCUCHITO_HOME", "up", str(self.default_home))

    def test_a_cycle_of_folder_links_inside_the_scratch_copy_passes(self):
        (self.home / "logs").mkdir(parents=True)
        (self.home / "logs" / "home-again").symlink_to(self.home)
        (self.home / "latest").symlink_to(self.home / "logs")
        self.transcripts.mkdir(parents=True)
        (self.transcripts / "loop").symlink_to(".")
        out = run_scratch.scratch_env(self.env())
        self.assertEqual(out["ESCUCHITO_HOME"], str(self.home))

    def test_links_inside_the_scratch_copy_or_to_an_unprotected_file_pass(self):
        snapshot = self.hf_copy / "models--x" / "snapshots" / "rev"
        snapshot.mkdir(parents=True)
        (self.hf_copy / "models--x" / "blobs").mkdir()
        (self.hf_copy / "models--x" / "blobs" / "abc").write_bytes(b"weights")
        (snapshot / "model.gguf").symlink_to(Path("..", "..", "blobs", "abc"))
        (self.tmp / "models").mkdir()
        (self.tmp / "models" / "kept.gguf").write_bytes(b"weights")
        (snapshot / "kept.gguf").symlink_to(self.tmp / "models" / "kept.gguf")
        (self.home / "logs").mkdir(parents=True)
        (self.home / "latest-log").symlink_to(self.home / "logs")
        out = run_scratch.scratch_env(self.env())
        self.assertEqual(out["HF_HUB_CACHE"], str(self.hf_copy))


class HardLinkTest(LauncherCase):
    """A file in the home with another name shares its inode, perhaps with the real store's,
    and the core would change it in place (Q6)."""

    def test_a_hard_linked_file_in_the_home_is_refused(self):
        (self.default_home).mkdir(parents=True)
        (self.default_home / "escuchito.sqlite3").write_bytes(b"the real store, a stand-in")
        self.home.mkdir(parents=True)
        os.link(self.default_home / "escuchito.sqlite3", self.home / "escuchito.sqlite3")
        self.assertRefused(self.env(), "ESCUCHITO_HOME", "escuchito.sqlite3", "cp -c")

    def test_a_link_in_the_home_to_a_file_with_two_names_is_refused(self):
        free = self.tmp / "free"
        free.mkdir()
        (free / "store").write_bytes(b"x")
        os.link(free / "store", free / "store-again")
        self.home.mkdir(parents=True)
        (self.home / "escuchito.sqlite3").symlink_to(free / "store")
        self.assertRefused(self.env(), "ESCUCHITO_HOME", "escuchito.sqlite3", "cp -c")


class SharedCacheTest(LauncherCase):
    """A link in the home or the export folder into the real shared model cache is refused,
    as one in the cache is: a model download into ``<home>/models/`` would write through
    it, and no SAT may change that cache (Q7). The account's home is a fake folder (``HOME``
    and the account record both), so the shared cache is one too, and the real one is never
    named or read."""

    def setUp(self):
        super().setUp()
        account = self.tmp / "account"
        self.entry = account / ".cache" / "huggingface" / "hub" / "models--handy-computer--parakeet-ultra-gguf"
        self.entry.mkdir(parents=True)
        for patch in (mock.patch.dict(os.environ, {"HOME": str(account)}),
                      mock.patch.object(run_scratch, "_account", lambda: account)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_models_link_in_the_home_into_the_shared_cache_is_refused(self):
        self.home.mkdir(parents=True)
        (self.home / "models").symlink_to(self.entry)
        self.assertRefused(self.env(), "ESCUCHITO_HOME", "models", "shared model cache")

    def test_a_link_in_the_export_folder_into_the_shared_cache_is_refused(self):
        self.transcripts.mkdir(parents=True)
        (self.transcripts / "models").symlink_to(self.entry)
        self.assertRefused(self.env(), "ESCUCHITO_TRANSCRIPTS_DIR", "models", "shared model cache")

    def test_a_link_in_the_saved_export_folder_into_the_shared_cache_is_refused(self):
        saved = self.tmp / "scratch" / "saved-exports"
        saved.mkdir(parents=True)
        (saved / "models").symlink_to(self.entry)
        self.home.mkdir(parents=True)
        (self.home / "settings.json").write_text(json.dumps({"transcripts_dir": str(saved)}))
        self.assertRefused(self.env(), "transcripts_dir", "models", "shared model cache")

    def test_links_that_stay_inside_the_scratch_copy_pass(self):
        (self.hf_copy / "models--x").mkdir(parents=True)
        (self.home / "logs").mkdir(parents=True)
        (self.home / "models").symlink_to(self.hf_copy / "models--x")
        (self.home / "latest-log").symlink_to(self.home / "logs")
        (self.transcripts / "2026").mkdir(parents=True)
        (self.transcripts / "latest").symlink_to(self.transcripts / "2026")
        out = run_scratch.scratch_env(self.env())
        self.assertEqual((out["ESCUCHITO_HOME"], out["ESCUCHITO_TRANSCRIPTS_DIR"]), (str(self.home), str(self.transcripts)))


class OutputPlaceTest(LauncherCase):
    """``checked_output``: a place a scratch tool writes. A file there with a second name (a
    hard link) may share a protected file's inode, and the tool would overwrite both: one in
    an existing output folder, or a file target itself (RG2C-1)."""

    def setUp(self):
        super().setUp()
        self.default_home.mkdir(parents=True)
        self.real = self.default_home / "settings.json"
        self.real.write_text("a protected file, a stand-in")
        self.out = self.tmp / "scratch" / "evidence"
        (self.out / "logs").mkdir(parents=True)

    def assertOutputRefused(self, place, *words):
        with self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.checked_output("--out", str(place))
        for word in ("--out", "2 names", "Remove it", "cp -c", *words):
            self.assertIn(word, str(caught.exception))

    def test_a_file_with_a_second_name_in_an_existing_output_folder_is_refused(self):
        os.link(self.real, self.out / "logs" / "app.log")
        self.assertOutputRefused(self.out, "app.log")

    def test_a_file_target_with_a_second_name_is_refused(self):
        os.link(self.real, self.out / "f.wav.partial")
        self.assertOutputRefused(self.out / "f.wav.partial", "f.wav.partial")

    def test_a_new_place_or_files_of_one_name_pass(self):
        (self.out / "logs" / "app.log").write_text("an earlier run's log")
        for place in (self.out, self.out / "logs" / "app.log", self.tmp / "scratch" / "new" / "evidence"):
            with self.subTest(str(place)):
                self.assertEqual(run_scratch.checked_output("--out", str(place)), str(place))
        self.assertEqual(self.real.read_text(), "a protected file, a stand-in")


if __name__ == "__main__":
    unittest.main()

"""Two checks of ``home_files`` that guard a deletion, each pinned on its own (lane L31, L09
deferred row 16): each test fails when its check is removed, whatever the other checks do.

Everything is made by the test in a temporary folder or a scratch home.
"""
import os
import shutil
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from tests._audio_home import NOW, AudioHome
from escuchito_core import home_files
from escuchito_core.audio_store import expire, states
from escuchito_core.settings import Settings


class PinnedChecksTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="l31-home-files-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "home"
        for folder in ("staging", "audio", "other"):
            (self.home / folder).mkdir(parents=True)

    def test_a_folder_that_is_a_link_is_refused_even_when_it_leads_into_the_home(self):
        # The link's target is a folder of the home itself, so its real parent is the home
        # and only the link check refuses it.
        shutil.rmtree(self.home / "audio")
        (self.home / "audio").symlink_to(self.home / "other", target_is_directory=True)
        for scope in (home_files.SOURCE_REMOVAL, home_files.TRASH):
            with self.subTest(scope=scope.name):
                self.assertEqual(home_files.refusal(self.home / "audio" / "offline-1.omiopus", self.home, scope),
                                 home_files.LINKED)

    def test_a_named_pipe_with_one_link_is_not_a_plain_file(self):
        # One link, so only the regular-file check refuses it.
        pipe = self.home / "staging" / "mic-1.wav"
        os.mkfifo(pipe)
        self.assertEqual(os.lstat(pipe).st_nlink, 1)
        self.assertIsNone(home_files.refusal(pipe, self.home, home_files.SOURCE_REMOVAL))
        with self.assertRaises(home_files.NotPlainFile):
            home_files.plain_file(pipe)

    def test_a_regular_file_with_one_link_is_plain(self):
        path = self.home / "staging" / "mic-2.wav"
        path.write_bytes(b"synthetic")
        self.assertEqual(home_files.plain_file(path).st_ino, os.lstat(path).st_ino)
        self.assertIsNone(home_files.plain_file(self.home / "staging" / "absent.wav"))


class KeptNameChecksTests(unittest.TestCase):
    """The kept name ``kept/<id>.m4a`` counts only as a regular file, read with ``lstat``."""

    def setUp(self):
        self.home = AudioHome(self)
        self.home.paths.kept_dir.mkdir(exist_ok=True)
        self.seg = self.home.segment(self.home.session(), state="kept",
                                     kept_path=self.home.paths.kept_dir / "1.m4a")
        self.name = self.home.paths.kept_dir / f"{self.seg}.m4a"

    def test_a_link_to_a_regular_file_is_no_kept_file(self):
        target = self.home.root / "elsewhere.m4a"
        target.write_bytes(b"synthetic")
        self.name.symlink_to(target)
        self.assertFalse(states.has_kept_file(self.home.paths, self.seg))

    def test_a_folder_at_the_kept_name_is_no_kept_file_and_stops_no_expiry(self):
        self.name.mkdir()
        self.assertFalse(states.has_kept_file(self.home.paths, self.seg))
        with self.assertNoLogs("escuchito_core.audio_store", "WARNING"):
            done = expire.expire(self.home.conn, self.home.paths, Settings(),
                                 NOW + timedelta(days=31))
        self.assertEqual(done["kept_files"], 0)
        self.assertTrue(self.name.is_dir())
        self.assertIsNone(self.home.row(self.seg)["kept_audio_path"])


if __name__ == "__main__":
    unittest.main()

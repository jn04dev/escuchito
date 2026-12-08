"""Path/config resolution tests (plan task 18, Slice A unit 1).

Stdlib unittest, no third-party deps.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import config, runtime


class LoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_explicit_arguments_win(self):
        paths = config.load(
            home=self.root / "state", transcripts_dir=self.root / "out"
        )
        self.assertEqual(paths.home, self.root / "state")
        self.assertEqual(paths.transcripts_dir, self.root / "out")

    def test_environment_overrides_defaults(self):
        env = {
            config.ENV_HOME: str(self.root / "envstate"),
            config.ENV_TRANSCRIPTS: str(self.root / "envout"),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            paths = config.load()
        self.assertEqual(paths.home, self.root / "envstate")
        self.assertEqual(paths.transcripts_dir, self.root / "envout")

    def test_config_file_supplies_transcripts_dir(self):
        home = self.root / "state"
        home.mkdir(parents=True)
        (home / config.CONFIG_FILENAME).write_text(
            f'[paths]\ntranscripts_dir = "{self.root / "fileout"}"\n', encoding="utf-8"
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            paths = config.load(home=home)
        self.assertEqual(paths.transcripts_dir, self.root / "fileout")

    def test_environment_beats_the_config_file(self):
        home = self.root / "state"
        home.mkdir(parents=True)
        (home / config.CONFIG_FILENAME).write_text(
            f'[paths]\ntranscripts_dir = "{self.root / "fileout"}"\n', encoding="utf-8"
        )
        env = {config.ENV_TRANSCRIPTS: str(self.root / "envout")}
        with mock.patch.dict(os.environ, env, clear=False):
            paths = config.load(home=home)
        self.assertEqual(paths.transcripts_dir, self.root / "envout")

    def test_malformed_config_file_is_a_hard_error(self):
        # Falling back to defaults on a typo would silently redirect transcripts away
        # from where the operator believes they are going.
        home = self.root / "state"
        home.mkdir(parents=True)
        (home / config.CONFIG_FILENAME).write_text("[paths\n", encoding="utf-8")
        with self.assertRaises(config.ConfigError):
            config.load(home=home)

    def test_missing_config_file_is_fine(self):
        with mock.patch.dict(os.environ, {}, clear=True):  # explicit scratch paths: PD-5, D2
            paths = config.load(home=self.root / "nothing-here", transcripts_dir=self.root / "o")
        self.assertEqual(paths.transcripts_dir, self.root / "o")

    def test_default_home_is_not_the_v1_directory(self):
        # V1 is still a live production tool sharing this machine. A V2 daemon
        # reclaiming commands or scavenging quarantine files inside V1's state
        # directory is plan risk 7 realised in its most destructive form.
        self.assertNotIn("omi-scribe", str(config.default_home()))

    def test_default_transcripts_dir_is_not_the_vault(self):
        # If V2 defaulted to the vault inbox, every dev run would drop files into a
        # live, human-processed inbox.
        default = str(config.default_transcripts())
        self.assertNotIn("OneDrive", default)
        self.assertNotIn("Meetings", default)


class DisjointnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_state_inside_transcripts_is_refused(self):
        # This is the configuration that would put the store, the staging audio and
        # both quarantines inside a cloud-synced folder.
        with self.assertRaises(config.ConfigError):
            config.load(
                home=self.root / "vault" / "state", transcripts_dir=self.root / "vault"
            )

    def test_transcripts_inside_state_is_refused(self):
        with self.assertRaises(config.ConfigError):
            config.load(
                home=self.root / "state", transcripts_dir=self.root / "state" / "out"
            )

    def test_identical_paths_are_refused(self):
        with self.assertRaises(config.ConfigError):
            config.load(home=self.root / "same", transcripts_dir=self.root / "same")

    def test_siblings_are_allowed(self):
        paths = config.load(
            home=self.root / "state", transcripts_dir=self.root / "out"
        )
        self.assertEqual(paths.home, self.root / "state")


class PathsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = config.Paths(
            home=self.root / "state", transcripts_dir=self.root / "out"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_lock_file_per_role(self):
        # The two roles run concurrently by design; a shared lock would deadlock the
        # product rather than protect it.
        supervisor_lock = self.paths.lock_file(runtime.SUPERVISOR)
        worker_lock = self.paths.lock_file(runtime.WORKER)
        self.assertNotEqual(supervisor_lock, worker_lock)

    def test_ensure_dirs_creates_state_but_not_transcripts(self):
        # Pre-creating the output folder would silently manufacture a mistyped
        # directory before anyone noticed the typo.
        self.paths.ensure_dirs()
        self.assertTrue(self.paths.home.is_dir())
        self.assertTrue(self.paths.staging_dir.is_dir())
        self.assertTrue(self.paths.locks_dir.is_dir())
        self.assertFalse(self.paths.transcripts_dir.exists())

    def test_state_lives_under_home(self):
        for path in (self.paths.store, self.paths.staging_dir, self.paths.locks_dir):
            self.assertIn(self.paths.home, path.parents)


if __name__ == "__main__":
    unittest.main()

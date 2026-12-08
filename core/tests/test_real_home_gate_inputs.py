"""The inputs the round-1 gates of lane L02 found against PD-5's guard, kept as a fixed
list beside the sweep (``tests._home_sweep``), never in its place: rows B1, B2, B5 and B6
of the coordinator's ratings of round 1. Each test failed at ``ca40ec5`` for the reason
its gate gave. B3 and B4 (the backup folder) are in ``test_backup_gate_inputs``.

Every test injects the defaults (``RouteTestCase``) and fills the injected default home
as a real one is filled, with every folder the core writes into, then asserts the whole
injected tree unchanged.
"""
import contextlib
import io
import logging
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import cli, config, logsetup
from escuchito_core import real_home_guard as guard
from escuchito_core.db import migrations
from escuchito_core.settings import SETTINGS_FILENAME, Settings, save_settings
from tests import test_real_home_roles as roles
from tests.test_migrate_v6 import build_v5_store, read_only
from tests.test_real_home_guard import fixed_defaults, run_as

DATA = "/System/Volumes/Data"
STORE = config.STORE_FILENAME
# Every entry of a home the core writes through, as config names them (B1 names the first
# eight), and the folders among them: a new entry needs no edit here (L02's deferred row 13).
FILES = (STORE, STORE + "-wal", STORE + "-shm", SETTINGS_FILENAME)
ENTRIES = config._HOME_ENTRIES
FOLDERS = tuple(name for name in ENTRIES if name not in FILES)
# The home folders no ``Paths`` property names: the recovered audio (``cli``, ``supervisor``),
# the two quarantines (``pipeline.quarantine``) and the decision exports of 0.2.10.
NOT_IN_PATHS = ("audio", "gated", "failed", "decision-exports")


class GateInputCase(roles.RouteTestCase):
    """The injected default home filled with every folder; a scratch home and scratch
    transcripts folder named by both variables, so only the link under test points in."""

    def setUp(self):
        super().setUp()
        for name in FOLDERS:
            (self.default_home / name).mkdir(exist_ok=True)
        (self.default_home / "logs" / "app.log").write_text("synthetic\n", encoding="utf-8")
        self.before = roles.snapshot(self.root / "seam")
        self.scratch_home.mkdir(parents=True)
        self.environment({config.ENV_HOME: str(self.scratch_home),
                          config.ENV_TRANSCRIPTS: str(self.scratch_tx)})

    def fresh_home(self, i):
        """A new scratch home, named by ``ESCUCHITO_HOME``, so one case leaves nothing for
        the next."""
        home = self.root / "scratch" / f"home{i}"
        home.mkdir(parents=True)
        os.environ[config.ENV_HOME] = str(home)
        return home

    def link(self, name, target=None):
        entry = self.scratch_home / name
        entry.symlink_to(target or self.default_home / name)
        self.addCleanup(lambda: entry.unlink() if os.path.lexists(entry) else None)
        return entry

    def assertNoFileLogging(self, role="record"):
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                cli._install_logging(role)
                handlers = logging.getLogger(logsetup.PACKAGE_LOGGER).handlers
                self.assertFalse(any(isinstance(h, logging.FileHandler) for h in handlers))
            finally:
                logsetup.uninstall()


class B1ChildLinkTests(GateInputCase):
    """ADV-1: a link inside an allowed home into the protected one carried log and backup
    writes past a check made on the home alone."""

    def test_b1_a_logs_link_is_refused_before_logging_opens_a_file(self):
        self.link("logs")
        self.assertRaises(guard.RealHomeRefused, config.load)
        self.assertNoFileLogging()
        self.assertUntouched()

    def test_b1_a_backups_link_is_refused_before_the_backup(self):
        store = build_v5_store(self.scratch_home)
        self.link("backups")
        self.assertRaises(guard.RealHomeRefused, migrations.open_db, store)
        self.assertUntouched()
        conn = read_only(store)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_b1_a_link_at_any_home_entry_is_refused_by_load_paths_and_the_role(self):
        for i, name in enumerate(ENTRIES):
            with self.subTest(entry=name):
                home = self.fresh_home(i)
                (home / name).symlink_to(self.default_home / name)
                self.assertRaises(guard.RealHomeRefused, config.load)
                self.assertRaises(guard.RealHomeRefused, config.Paths,
                                  home=home, transcripts_dir=self.scratch_tx)
                code, err = self.run_role("record", "--seconds", "0")
                self.assertEqual(code, 2, err)
                self.assertIn(name, err)
                self.assertUntouched()

    def test_b1_every_home_folder_the_core_names_is_an_entry_the_guard_checks(self):
        from escuchito_core.db import backup
        from escuchito_core.pipeline.quarantine import QuarantineKind
        paths = config.Paths(home=self.scratch_home, transcripts_dir=self.scratch_tx)
        named = set()
        for name in dir(config.Paths):
            value = getattr(paths, name)
            if isinstance(value, Path) and value.parent == paths.home:
                self.assertIn(value.name, config._HOME_ENTRIES, name)
                named.add(value.name)
        self.assertIn(backup.BACKUPS_DIRNAME, config._HOME_ENTRIES)
        self.assertIn(SETTINGS_FILENAME, config._HOME_ENTRIES)
        self.assertLessEqual({kind.value for kind in QuarantineKind}, set(NOT_IN_PATHS))
        # Every entry is accounted for: a Paths folder, a file the core opens, or one of the
        # folders no Paths property names, each named above.
        self.assertEqual(set(config._HOME_ENTRIES), named | set(FILES) | set(NOT_IN_PATHS))

    def test_b1_the_layers_check_the_entries_again_at_the_write(self):
        writes = {"staging": config.Paths.ensure_dirs, "locks": config.Paths.ensure_dirs,
                  STORE: lambda paths: migrations.connect(paths.store),
                  STORE + "-wal": lambda paths: migrations.connect(paths.store),
                  STORE + "-shm": lambda paths: migrations.connect(paths.store),
                  "logs": lambda paths: logsetup.install("record", paths, stream=io.StringIO())}
        for i, (name, write) in enumerate(writes.items()):
            with self.subTest(entry=name):
                home = self.fresh_home(i)
                with run_as("1.0.0", True):
                    paths = config.Paths(home=home, transcripts_dir=self.scratch_tx)
                (home / name).symlink_to(self.default_home / name)
                try:
                    if name == "logs":
                        handlers = write(paths).handlers
                        self.assertFalse(any(isinstance(h, logging.FileHandler) for h in handlers))
                    else:
                        self.assertRaises(guard.RealHomeRefused, write, paths)
                finally:
                    logsetup.uninstall()
                self.assertUntouched()

class B2OutwardSettingsLinkTest(GateInputCase):
    """ADV-2: ``save_settings`` on a protected home whose ``settings.json`` links out passed
    the leaf check, then made its temporary file and replaced the link inside the home."""

    def test_b2_an_outward_settings_link_in_a_protected_home_is_refused(self):
        outside = self.root / "outside" / SETTINGS_FILENAME
        outside.parent.mkdir()
        outside.write_text("{}\n", encoding="utf-8")
        settings = self.default_home / SETTINGS_FILENAME
        settings.unlink()
        settings.symlink_to(outside)
        before = roles.snapshot(self.root / "seam")
        for home in (self.default_home, str(self.default_home) + "/"):
            with self.subTest(home=home):
                self.assertRaises(guard.RealHomeRefused, save_settings, home, Settings())
                self.assertEqual(roles.snapshot(self.root / "seam"), before)
        self.assertEqual(outside.read_text(encoding="utf-8"), "{}\n")


class B6DataVolumeTests(GateInputCase):
    """F2 of the code-review gate: ``Path.resolve()`` keeps the ``/System/Volumes/Data``
    spelling of a folder (a firmlink, not a symlink), so the guard passed it."""

    def setUp(self):
        super().setUp()
        spelled = DATA + os.path.realpath(self.default_home)
        if not (os.path.isdir(spelled) and os.path.samefile(spelled, self.default_home)):
            self.skipTest("no /System/Volumes/Data firmlink to this folder")

    def test_b6_the_data_volume_spelling_of_each_protected_path_is_refused(self):
        for base in (self.default_home, self.default_tx) + fixed_defaults():
            spelled = DATA + os.path.realpath(base)
            for path in (spelled, spelled + "/logs", spelled.swapcase()):
                with self.subTest(path=path), self.assertRaises(guard.RealHomeRefused):
                    guard.refuse_real_home(path, what="test path")
        spelled_home = DATA + os.path.realpath(self.default_home)
        self.assertRaises(guard.RealHomeRefused, config.load, home=spelled_home)
        self.environment({config.ENV_HOME: spelled_home, config.ENV_TRANSCRIPTS: str(self.scratch_tx)})
        code, err = self.run_role("record", "--seconds", "0")
        self.assertEqual(code, 2, err)
        self.assertUntouched()

    def test_b6_a_default_injected_in_that_spelling_still_refuses_the_plain_path(self):
        spelled = Path(DATA + os.path.realpath(self.default_home))
        with mock.patch.object(config, "_DEFAULT_HOME", spelled):
            for path in (self.default_home, self.default_home / "logs"):
                with self.subTest(path=path), self.assertRaises(guard.RealHomeRefused):
                    guard.refuse_real_home(path, what="test path")


# Prepended to the source-process test's child: the guard broken (every check passes), the
# home's settings read with consent given (as a real home's are, so the app would start its
# children), and any process the child starts ends it at once with 98: nothing here starts
# a daemon.
BROKEN_GUARD = ("import dataclasses, os, subprocess; import escuchito_core.real_home_guard as _guard; "
                "import escuchito_core.settings as _settings; _guard.release_build = lambda: True; "
                "_load = _settings.load_settings; _settings.load_settings = lambda *a, **k: "
                "dataclasses.replace(_load(*a, **k), consent_accepted=True); "
                "subprocess.Popen.__init__ = lambda self, *a, **k: os._exit(98); ")


class B5SourceProcessStubTest(unittest.TestCase):
    """F1 of the code-review gate: the R15/R16 test ran the real ``app`` role with no stub,
    so a broken guard would have started a supervisor and a worker inside the suite."""

    def test_b5_a_broken_guard_fails_the_source_process_test_before_any_spawn(self):
        real_run, children = subprocess.run, []

        def run(argv, **kwargs):
            at = argv.index("-c") + 1
            done = real_run(argv[:at] + [BROKEN_GUARD + argv[at]] + argv[at + 1:], **kwargs)
            children.append(done)
            return done

        result = unittest.TestResult()
        test = roles.EntryRouteTests("test_r15_and_r16_a_source_process_is_refused_at_1_0_0")
        with mock.patch.object(roles.subprocess, "run", run):
            test.run(result)
        self.assertEqual(len(children), 2)
        self.assertFalse(result.wasSuccessful(), "a broken guard must fail that test")
        self.assertNotIn(98, [c.returncode for c in children],
                         "with the guard broken the child reached a spawn (supervisor, worker)")


if __name__ == "__main__":
    unittest.main()

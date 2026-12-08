"""build/smoke_engine.py: SAT-4's run starts only in folders ``build/run_scratch.py`` passes (PD-5).

The script's ``--home`` and ``--transcripts`` replace what the caller's environment
holds, so a release core (whose own guard is off) would publish into whatever they name.
The final environment therefore goes through ``run_scratch``'s checks, and the work
folder beside the home through its check of a place a tool writes, before the script
writes the fixture, the home or ``settings.json`` (ruling Q5-R). The defaults are
injected through the guard's seam, as in ``test_run_scratch``; the core's start is
recorded, not run, and the fixture is recorded instead of made with ``say``.
"""
import contextlib
import importlib.util
import io
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import config, supervisor

REPO = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("smoke_engine", REPO / "build" / "smoke_engine.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke_engine = _load()


class Launched(Exception):
    """The script reached the point of starting the core."""


class StartTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.default_home, self.default_transcripts = self.tmp / "Real" / "AppHome", self.tmp / "Real" / "Exports"
        for patch in (mock.patch.object(config, "_DEFAULT_HOME", self.default_home),
                      mock.patch.object(config, "_DEFAULT_TRANSCRIPTS", self.default_transcripts),
                      mock.patch.object(supervisor, "_V1_HOME", self.tmp / "Real" / "V1Home"),
                      mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(self.tmp / "scratch" / "hf-copy")})):
            patch.start()
            self.addCleanup(patch.stop)
        self.home, self.transcripts = self.tmp / "scratch" / "home", self.tmp / "scratch" / "transcripts"
        self.work = self.tmp / "scratch" / "home-smoke-engine"

    def start(self, home=None, transcripts=None):
        """The exit code, or "launched" when the script started the core (recorded, not run)."""
        self.launched_env, self.fixtures_made = None, []

        def popen(argv, *_args, **kwargs):
            self.launched_env = kwargs.get("env")
            raise Launched

        commands = types.ModuleType("subprocess")
        commands.__dict__.update(vars(subprocess))
        commands.Popen = popen
        made = mock.patch.object(smoke_engine, "make_fixture", lambda path: self.fixtures_made.append(path) or {})
        argv = ["--home", str(home or self.home), "--transcripts", str(transcripts or self.transcripts),
                "--core", str(self.tmp / "escuchito-core")]
        with mock.patch.object(smoke_engine, "subprocess", commands), made, contextlib.redirect_stdout(io.StringIO()):
            try:
                return smoke_engine.main(argv)
            except Launched:
                return "launched"

    def assertNothingWritten(self, *places):
        self.assertEqual(self.fixtures_made, [])
        self.assertIsNone(self.launched_env)
        for place in places:
            self.assertFalse(place.exists(), f"the script wrote {place}")

    def test_two_scratch_folders_start_with_the_folders_that_were_checked(self):
        self.assertEqual(self.start(), "launched")
        self.assertEqual((self.launched_env["ESCUCHITO_HOME"], self.launched_env["ESCUCHITO_TRANSCRIPTS_DIR"]),
                         (str(self.home), str(self.transcripts)))

    def test_transcripts_at_the_default_folder_are_refused_before_any_write(self):
        self.assertEqual(self.start(transcripts=self.default_transcripts), 2)
        self.assertNothingWritten(self.home, self.work, self.default_transcripts)

    def test_a_home_under_the_default_home_is_refused_before_any_write(self):
        home = self.default_home / "b1"
        self.assertEqual(self.start(home=home), 2)
        self.assertNothingWritten(self.default_home)

    def test_a_work_folder_that_is_a_link_into_a_protected_home_is_refused_before_any_write(self):
        (self.default_home / "logs").mkdir(parents=True)
        self.work.parent.mkdir(parents=True)
        self.work.symlink_to(self.default_home / "logs")
        self.assertEqual(self.start(), 2)
        self.assertNothingWritten(self.home)
        self.assertEqual(list((self.default_home / "logs").iterdir()), [])

    def test_a_core_log_in_the_work_folder_hard_linked_to_a_protected_file_is_refused_before_it_is_opened(self):
        (self.default_home / "logs").mkdir(parents=True)
        real = self.default_home / "logs" / "core.log"
        real.write_text("a protected file, a stand-in")
        self.work.mkdir(parents=True)
        os.link(real, self.work / "core.log")
        code = self.start()
        self.assertEqual(real.read_text(), "a protected file, a stand-in")
        self.assertEqual(code, 2)
        self.assertNothingWritten(self.home)

    def test_a_work_folder_holding_files_of_one_name_starts(self):
        self.work.mkdir(parents=True)
        (self.work / "core.log").write_text("an earlier run's log")
        self.assertEqual(self.start(), "launched")


if __name__ == "__main__":
    unittest.main()

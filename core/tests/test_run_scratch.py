"""build/run_scratch.py: the launcher that keeps a build off the real home (PD-5's outer layer).

A frozen build at a plain version passes the core's own guard by design (A7), so for the
release build of A2 this launcher is the only layer. It refuses an unset or empty
``ESCUCHITO_HOME`` or ``ESCUCHITO_TRANSCRIPTS_DIR``, either one at or under a protected
path (compared as the core's guard compares, by calling it), either one at or under V1's
home, and a ``transcripts_dir`` saved in the scratch home's ``settings.json`` that names a
protected path (the saved value beats the variable, plan 5.1). It sets ``HF_HUB_CACHE`` to
a scratch copy unless it is set, and refuses the real shared cache (no SAT may change it).
The walk below the roots (links, files with a second name) is in ``test_run_scratch_walk``.

The defaults are injected through the guard's seam, ``config._DEFAULT_HOME`` and
``config._DEFAULT_TRANSCRIPTS`` (plan PD-5, "No override"), so no test names a real path.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import config, supervisor
from escuchito_core.models import store

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "build" / "run_scratch.py"


def _load():
    spec = importlib.util.spec_from_file_location("run_scratch", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


run_scratch = _load()


class LauncherCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.default_home = self.tmp / "Real" / "AppHome"
        self.default_transcripts = self.tmp / "Real" / "Exports"
        self.v1_home = self.tmp / "Real" / "V1Home"
        for patch in (mock.patch.object(config, "_DEFAULT_HOME", self.default_home),
                      mock.patch.object(config, "_DEFAULT_TRANSCRIPTS", self.default_transcripts),
                      mock.patch.object(supervisor, "_V1_HOME", self.v1_home)):
            patch.start()
            self.addCleanup(patch.stop)
        self.home = self.tmp / "scratch" / "home"
        self.transcripts = self.tmp / "scratch" / "transcripts"
        self.hf_copy = self.tmp / "scratch" / "hf-copy"

    def env(self, **changes):
        base = {"ESCUCHITO_HOME": str(self.home), "ESCUCHITO_TRANSCRIPTS_DIR": str(self.transcripts),
                "HF_HUB_CACHE": str(self.hf_copy), "PATH": os.environ.get("PATH", ""),
                "PYTHONDONTWRITEBYTECODE": "1"}  # a launched Python writes no __pycache__/ into the checkout
        base.update(changes)
        return {k: v for k, v in base.items() if v is not None}

    def assertRefused(self, environ, *words, hf_cache=None):
        with self.assertRaises(run_scratch.Refused) as caught:
            run_scratch.scratch_env(environ, hf_cache=hf_cache)
        for word in words:
            self.assertIn(word, str(caught.exception))
        return caught.exception


class VariablesMustBeSetTest(LauncherCase):
    def test_an_unset_home_is_refused(self):
        self.assertRefused(self.env(ESCUCHITO_HOME=None), "ESCUCHITO_HOME")

    def test_an_empty_home_is_refused(self):
        self.assertRefused(self.env(ESCUCHITO_HOME=""), "ESCUCHITO_HOME")

    def test_an_unset_transcripts_folder_is_refused(self):
        self.assertRefused(self.env(ESCUCHITO_TRANSCRIPTS_DIR=None), "ESCUCHITO_TRANSCRIPTS_DIR")

    def test_two_scratch_folders_pass_unchanged(self):
        out = run_scratch.scratch_env(self.env())
        self.assertEqual((out["ESCUCHITO_HOME"], out["ESCUCHITO_TRANSCRIPTS_DIR"], out["HF_HUB_CACHE"]),
                         (str(self.home), str(self.transcripts), str(self.hf_copy)))


class DefaultsAreRefusedTest(LauncherCase):
    def test_the_default_home_is_refused(self):
        self.assertRefused(self.env(ESCUCHITO_HOME=str(self.default_home)), "ESCUCHITO_HOME")

    def test_a_folder_under_the_default_home_is_refused(self):
        self.assertRefused(self.env(ESCUCHITO_HOME=str(self.default_home / "profile")), "ESCUCHITO_HOME")

    def test_the_default_home_in_other_case_is_refused(self):
        self.assertRefused(self.env(ESCUCHITO_HOME=str(self.tmp / "real" / "APPHOME")), "ESCUCHITO_HOME")

    def test_the_default_home_through_a_symlink_or_dots_is_refused(self):
        (self.tmp / "Real").mkdir()
        link = self.tmp / "link-to-real"
        link.symlink_to(self.tmp / "Real")
        self.assertRefused(self.env(ESCUCHITO_HOME=str(link / "AppHome")), "ESCUCHITO_HOME")
        self.assertRefused(self.env(ESCUCHITO_HOME=str(self.tmp / "scratch" / ".." / "Real" / "AppHome")),
                           "ESCUCHITO_HOME")

    def test_the_default_transcripts_folder_is_refused(self):
        self.assertRefused(self.env(ESCUCHITO_TRANSCRIPTS_DIR=str(self.default_transcripts)),
                           "ESCUCHITO_TRANSCRIPTS_DIR")

    def test_a_folder_under_the_default_transcripts_folder_in_other_case_is_refused(self):
        self.assertRefused(self.env(ESCUCHITO_TRANSCRIPTS_DIR=str(self.tmp / "REAL" / "exports" / "b1")),
                           "ESCUCHITO_TRANSCRIPTS_DIR")

    def test_a_neighbouring_folder_passes(self):
        out = run_scratch.scratch_env(self.env(ESCUCHITO_HOME=str(self.tmp / "Real" / "AppHome-scratch"),
                                               ESCUCHITO_TRANSCRIPTS_DIR=str(self.tmp / "Real" / "Exports-b1")))
        self.assertEqual(out["ESCUCHITO_HOME"], str(self.tmp / "Real" / "AppHome-scratch"))


class OldHomeIsRefusedTest(LauncherCase):
    def test_v1s_home_is_refused_for_the_home(self):
        self.assertRefused(self.env(ESCUCHITO_HOME=str(self.v1_home / "x")), "ESCUCHITO_HOME", "V1")

    def test_v1s_home_is_refused_for_the_transcripts_folder(self):
        self.assertRefused(self.env(ESCUCHITO_TRANSCRIPTS_DIR=str(self.tmp / "real" / "v1home")),
                           "ESCUCHITO_TRANSCRIPTS_DIR", "V1")


class SavedExportFolderTest(LauncherCase):
    def save(self, transcripts_dir):
        self.home.mkdir(parents=True)
        (self.home / "settings.json").write_text(json.dumps({"transcripts_dir": transcripts_dir}))

    def test_a_saved_export_folder_at_the_default_is_refused(self):
        self.save(str(self.default_transcripts / "inbox"))
        self.assertRefused(self.env(), "settings.json", "transcripts_dir")

    def test_a_saved_scratch_export_folder_passes(self):
        self.save(str(self.transcripts))
        run_scratch.scratch_env(self.env())

    def test_a_saved_export_folder_holding_a_link_into_the_default_transcripts_folder_is_refused(self):
        saved = self.tmp / "scratch" / "saved-exports"
        saved.mkdir(parents=True)
        (saved / "inbox").symlink_to(self.default_transcripts / "inbox")
        self.save(str(saved))
        self.assertRefused(self.env(), "transcripts_dir", "inbox")

    def test_an_unreadable_settings_file_is_refused(self):
        self.home.mkdir(parents=True)
        (self.home / "settings.json").write_text("{")
        self.assertRefused(self.env(), "settings.json")


class ModelCacheTest(LauncherCase):
    def test_an_unset_cache_becomes_the_named_scratch_copy(self):
        out = run_scratch.scratch_env(self.env(HF_HUB_CACHE=None), hf_cache=str(self.hf_copy))
        self.assertEqual(out["HF_HUB_CACHE"], str(self.hf_copy))

    def test_an_unset_cache_with_no_copy_named_is_a_folder_beside_the_home(self):
        out = run_scratch.scratch_env(self.env(HF_HUB_CACHE=None))
        self.assertEqual(out["HF_HUB_CACHE"], str(self.home.parent / "hf-cache"))

    def test_a_cache_already_set_is_kept(self):
        out = run_scratch.scratch_env(self.env(HF_HUB_CACHE=str(self.tmp / "other")), hf_cache=str(self.hf_copy))
        self.assertEqual(out["HF_HUB_CACHE"], str(self.tmp / "other"))

    def test_a_cache_at_a_protected_home_is_refused(self):
        (self.default_home / "logs").mkdir(parents=True)
        self.assertRefused(self.env(HF_HUB_CACHE=str(self.default_home)), "HF_HUB_CACHE", str(self.default_home))
        self.assertRefused(self.env(HF_HUB_CACHE=str(self.v1_home / "hub")), "HF_HUB_CACHE", "V1")

    def test_the_real_shared_cache_is_refused(self):
        with mock.patch.dict(os.environ, clear=True):
            real = store.shared_cache()  # the core's default when HF_HUB_CACHE is unset (MOD-3)
        self.assertRefused(self.env(HF_HUB_CACHE=str(real)), "HF_HUB_CACHE")
        self.assertRefused(self.env(HF_HUB_CACHE=None), "HF_HUB_CACHE", hf_cache=str(real / "models--x"))


class OneSpellingTest(LauncherCase):
    """Each folder is read once (``~`` expanded, made absolute, resolved), and that one form
    is checked, walked and returned (Q1)."""

    def test_a_literal_tilde_home_holding_a_link_into_a_protected_home_is_refused(self):
        (self.default_home / "logs").mkdir(parents=True)
        self.home.mkdir(parents=True)
        (self.home / "logs").symlink_to(self.default_home / "logs")
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            self.assertRefused(self.env(ESCUCHITO_HOME="~/scratch/home"), "ESCUCHITO_HOME", "logs")

    def test_a_relative_home_gives_absolute_folders(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        out = run_scratch.scratch_env(self.env(ESCUCHITO_HOME="scratch/home", ESCUCHITO_TRANSCRIPTS_DIR="scratch/transcripts",
                                               HF_HUB_CACHE=None))
        self.assertEqual((out["ESCUCHITO_HOME"], out["ESCUCHITO_TRANSCRIPTS_DIR"], out["HF_HUB_CACHE"]),
                         (str(self.home), str(self.transcripts), str(self.tmp / "scratch" / "hf-cache")))


class CommandLineTest(LauncherCase):
    def launch(self, env, *command):
        return subprocess.run([sys.executable, str(SCRIPT), "--", *command], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_a_refusal_exits_2_and_runs_nothing(self):
        marker = self.tmp / "ran"
        done = self.launch(self.env(ESCUCHITO_HOME=None), sys.executable, "-c",
                           f"open({str(marker)!r}, 'w').close()")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("ESCUCHITO_HOME", done.stderr)
        self.assertFalse(marker.exists())

    def test_a_pass_runs_the_command_with_the_checked_environment(self):
        done = self.launch(self.env(HF_HUB_CACHE=None), sys.executable, "-c",
                           "import json, os; print(json.dumps({k: os.environ.get(k) for k in "
                           "('ESCUCHITO_HOME', 'ESCUCHITO_TRANSCRIPTS_DIR', 'HF_HUB_CACHE')}))")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"ESCUCHITO_HOME": str(self.home),
                                                   "ESCUCHITO_TRANSCRIPTS_DIR": str(self.transcripts),
                                                   "HF_HUB_CACHE": str(self.home.parent / "hf-cache")})

    def test_the_launched_python_writes_no_bytecode_into_the_checkout(self):
        """The launcher imports this checkout's core; its environment keeps Python from
        writing ``__pycache__/`` there (deferred L14 row 9)."""
        done = self.launch(self.env(), sys.executable, "-c", "import sys; print(sys.flags.dont_write_bytecode)")
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "1"), done.stderr)

    def test_no_command_is_a_usage_error(self):
        done = self.launch(self.env())
        self.assertEqual(done.returncode, 2)


if __name__ == "__main__":
    unittest.main()

"""build/smoke_app.py and build/smoke_trash.py start the core only in a checked scratch environment.

Both build the core's environment with ``run_scratch.scratch_env``, as ``smoke_engine``
does: an ``HF_HUB_CACHE`` at the real shared model cache is refused before the core
starts, and an unset one becomes a scratch folder beside the home, so a direct run never
reads the real cache (deferred L14 row 29). The shared cache is read under a stand-in
account home in the test's folder; the core's start is recorded, never run.
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.models import store
from tests.test_run_scratch import LauncherCase, run_scratch

REPO = Path(__file__).resolve().parents[2]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, REPO / "build" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke_app, smoke_trash = _load("smoke_app"), _load("smoke_trash")
sys.path.insert(0, str(REPO / "build"))
scripts_run_scratch = importlib.import_module("run_scratch")  # the one both scripts import


class Launched(Exception):
    """The script reached the point of starting the core."""


class SmokeCase(LauncherCase):
    def setUp(self):
        super().setUp()
        account = self.tmp / "account"
        for patch in (mock.patch.dict(os.environ, {"HOME": str(account)}),
                      mock.patch.object(run_scratch, "_account", lambda: account),
                      mock.patch.object(scripts_run_scratch, "_account", lambda: account)):
            patch.start()
            self.addCleanup(patch.stop)
        with mock.patch.dict(os.environ, {"HOME": str(account)}, clear=True):
            self.real_cache = store.shared_cache()
        self.started = []

    def commands(self):
        def run(argv, *args, **kwargs):  # say -o <file> and afconvert ... <file>: the audio file appears
            Path(argv[argv.index("-o") + 1] if "-o" in argv else argv[-1]).write_bytes(b"synthetic")
            return subprocess.CompletedProcess(argv, 0)

        def popen(argv, *args, **kwargs):
            self.started.append(kwargs.get("env"))
            raise Launched
        fake = types.ModuleType("subprocess")
        fake.__dict__.update(vars(subprocess))
        fake.run, fake.Popen = run, popen
        return fake


class SmokeAppTest(SmokeCase):
    def main(self, environ):
        made = self.tmp / "smoke-root"
        with mock.patch.dict(os.environ, environ), mock.patch.object(smoke_app, "subprocess", self.commands()), \
                mock.patch.object(smoke_app.tempfile, "mkdtemp", lambda **kwargs: (made.mkdir(), str(made))[1]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                return smoke_app.main([]), out.getvalue()
            except Launched:
                return "launched", out.getvalue()

    def test_the_real_shared_cache_is_refused_before_the_core_starts(self):
        code, out = self.main({"HF_HUB_CACHE": str(self.real_cache)})
        self.assertEqual((code, len(self.started)), (2, 0), out)  # the count only: an environment is not printed
        self.assertIn("HF_HUB_CACHE", json.loads(out.splitlines()[-1])["error"])

    def test_an_unset_cache_becomes_a_scratch_folder_beside_the_home(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("HF_HUB_CACHE", None)
            code, out = self.main({})
        self.assertEqual(code, "launched", out)
        self.assertEqual(self.started[0]["HF_HUB_CACHE"], str(self.tmp / "smoke-root" / "hf-cache"))


class SmokeTrashTest(SmokeCase):
    def run_trash(self, environ):
        root = self.tmp / "trash-root"
        root.mkdir()
        with mock.patch.dict(os.environ, environ), mock.patch.object(smoke_trash, "subprocess", self.commands()):
            return smoke_trash.run(self.tmp / "escuchito-core", root)

    def test_the_real_shared_cache_is_refused_before_the_core_starts(self):
        with self.assertRaises(scripts_run_scratch.Refused):
            self.run_trash({"HF_HUB_CACHE": str(self.real_cache)})
        self.assertEqual(len(self.started), 0)

    def test_an_unset_cache_becomes_a_scratch_folder_beside_the_home(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("HF_HUB_CACHE", None)
            with self.assertRaises(Launched):
                self.run_trash({})
        self.assertEqual(self.started[0]["HF_HUB_CACHE"], str(self.tmp / "trash-root" / "hf-cache"))


if __name__ == "__main__":
    unittest.main()

"""build/run_scratch.py: a NUL in a folder or a row is refused, exit 2, never a traceback (final 1, D).

No path holds a NUL: ``lstat`` raises ``ValueError`` on one. Where a value can carry one (a
saved setting, a store row, a value handed to ``scratch_env`` or ``checked_output`` by a
tool's option) the launcher refuses it as a value it cannot resolve, as it refuses a link
loop, so a smoke tool prints its JSON line and exits 2. Stand-ins as in ``test_run_scratch``.
"""
import contextlib
import io
import json
import os
import sqlite3
import unittest
from unittest import mock

from tests.test_run_scratch import LauncherCase, run_scratch


class NulCase(LauncherCase):
    def setUp(self):
        super().setUp()
        self.home.mkdir(parents=True)
        self.nul = f"{self.tmp}/scratch/tran\0scripts"

    def save(self, settings):
        (self.home / "settings.json").write_text(json.dumps(settings))


class NulIsRefusedTest(NulCase):
    def test_a_nul_from_each_source_is_refused(self):
        sources = {
            "ESCUCHITO_HOME": lambda: run_scratch.scratch_env(self.env(ESCUCHITO_HOME=self.nul)),
            "ESCUCHITO_TRANSCRIPTS_DIR": lambda: run_scratch.scratch_env(self.env(ESCUCHITO_TRANSCRIPTS_DIR=self.nul)),
            "HF_HUB_CACHE": lambda: run_scratch.scratch_env(self.env(HF_HUB_CACHE=self.nul)),
            "--hf-cache": lambda: run_scratch.scratch_env(self.env(HF_HUB_CACHE=None), hf_cache=self.nul),
            "checked_output": lambda: run_scratch.checked_output("--out", self.nul),
        }
        for name, call in sources.items():
            with self.subTest(name), self.assertRaises(run_scratch.Refused):
                call()

    def test_a_nul_in_a_saved_folder_is_refused(self):
        for settings in ({"transcripts_dir": self.nul}, {"watch_folders": [self.nul]}):
            with self.subTest(settings):
                self.save(settings)
                self.assertRefused(self.env(), "cannot be resolved")

    def test_a_nul_in_a_store_row_is_refused(self):
        with contextlib.closing(sqlite3.connect(self.home / "escuchito.sqlite3")) as conn, conn:
            conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, transcript_path TEXT)")
            conn.execute("INSERT INTO sessions (transcript_path) VALUES (?)", (f"{self.home}/t\0.md",))
        self.assertRefused(self.env(), "outside the scratch home")  # it names no place, so none in the home

    def test_the_launcher_exits_2_with_a_refusal(self):
        self.save({"watch_folders": [self.nul]})
        ran, err = [], io.StringIO()
        with mock.patch.dict(os.environ, self.env(), clear=True), contextlib.redirect_stderr(err), \
                mock.patch.object(run_scratch.os, "execvpe", lambda *call: ran.append(call) or 0):
            code = run_scratch.main(["--", "/usr/bin/true"])
        self.assertEqual((code, ran), (2, []))
        self.assertIn("run_scratch: refused:", err.getvalue())


if __name__ == "__main__":
    unittest.main()

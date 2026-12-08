"""build/run_scratch.py: a saved ``transcripts_dir`` must be the scratch export folder (ruling R29-7).

Plan 5.1 (X2): a copied ``settings.json`` has its ``transcripts_dir`` rewritten to the scratch
folder and read back before launch ("``transcripts_dir`` equal to the scratch folder"),
because the saved value beats ``ESCUCHITO_TRANSCRIPTS_DIR``. The launcher refuses a saved
value that the kernel, taking it as given, does not take to the variable's folder, naming
both (RG4-1: no other spelling counts for this allow), and a store's
``transcript_path`` rows are judged against the home and the variable's folder only. Any
spelling that reaches the scratch export folder passes. Stand-ins as in ``test_run_scratch``.
"""
import contextlib
import io
import json
import os
import sqlite3
import unittest
from unittest import mock

from tests.test_run_scratch import LauncherCase, run_scratch


class SavedExportFolderCase(LauncherCase):
    def setUp(self):
        super().setUp()
        for folder in (self.home, self.transcripts, self.tmp / "scratch" / "other"):
            folder.mkdir(parents=True)

    def save(self, transcripts_dir):
        (self.home / "settings.json").write_text(json.dumps({"transcripts_dir": transcripts_dir}))


class AnotherFolderIsRefusedTest(SavedExportFolderCase):
    def test_a_saved_folder_naming_another_stand_in_folder_is_refused_naming_both(self):
        other = self.tmp / "scratch" / "other"
        self.save(str(other))
        refusal = self.assertRefused(self.env(), "transcripts_dir", str(other), str(self.transcripts))
        self.assertIn("ESCUCHITO_TRANSCRIPTS_DIR", str(refusal))

    def test_a_saved_folder_under_or_above_the_scratch_export_folder_is_refused(self):
        for saved in (self.transcripts / "inner", self.transcripts.parent, self.tmp / "scratch" / "missing"):
            with self.subTest(str(saved)):
                self.save(str(saved))
                self.assertRefused(self.env(), "transcripts_dir", str(self.transcripts))

    def test_the_launcher_exits_2_and_runs_nothing(self):
        self.save(str(self.tmp / "scratch" / "other"))
        ran, err = [], io.StringIO()
        with mock.patch.dict(os.environ, self.env(), clear=True), contextlib.redirect_stderr(err), \
                mock.patch.object(run_scratch.os, "execvpe", lambda *call: ran.append(call) or 0):
            code = run_scratch.main(["--", "/usr/bin/true"])
        self.assertEqual((code, ran), (2, []))
        self.assertIn("transcripts_dir", err.getvalue())

    def test_the_store_is_judged_against_the_variables_folder_only(self):
        """The saved value no longer widens the store's allowed folders: it must be the
        export folder, so it adds nothing (here it is that folder by another spelling)."""
        given, real = [], run_scratch._check_store
        self.save(f"/.nofollow{self.transcripts}")
        def spy(home, folders):
            given.append(folders)
            return real(home, folders)
        with mock.patch.object(run_scratch, "_check_store", spy):
            run_scratch.scratch_env(self.env())
        self.assertEqual(given, [[str(self.transcripts)]])


class TheScratchFolderPassesTest(SavedExportFolderCase):
    def spellings(self):
        link = self.tmp / "scratch" / "link-to-transcripts"
        link.symlink_to(self.transcripts)
        info = os.stat(self.transcripts)
        upper = str(self.transcripts.parent / self.transcripts.name.upper())
        return {"plain": str(self.transcripts), "other case": upper, "trailing separator": f"{self.transcripts}/",
                "doubled separator": str(self.transcripts).replace("/scratch/", "/scratch//"),
                "dots": str(self.transcripts.parent / "." / "home" / ".." / "transcripts"),
                "a link to it": str(link), "/.vol": f"/.vol/{info.st_dev}/{info.st_ino}",
                "/.nofollow": f"/.nofollow{self.transcripts}", "/.resolve/1": f"/.resolve/1{self.transcripts}"}

    def test_the_scratch_export_folder_by_any_spelling_passes(self):
        for name, spelling in self.spellings().items():
            with self.subTest(name):
                self.save(spelling)
                run_scratch.scratch_env(self.env())

    def test_a_link_to_another_spelling_of_it_is_refused(self):
        """RG4-1: the kernel follows no link whose target starts with ``/.vol``, ``/.nofollow``
        or ``/.resolve`` (``stat`` gives ENOENT), so the core could not use such a value: as
        given it reaches no folder, though its target's text names the export folder."""
        info = os.stat(self.transcripts)
        for form, target in (("/.vol", f"/.vol/{info.st_dev}/{info.st_ino}"),
                             ("/.nofollow", f"/.nofollow{self.transcripts}"),
                             ("/.resolve/1", f"/.resolve/1{self.transcripts}")):
            link = self.tmp / "scratch" / f"link{form.replace('/', '-')}"
            link.symlink_to(target)
            with self.subTest(form):
                self.assertFalse(os.path.exists(link))
                self.save(str(link))
                self.assertRefused(self.env(), "transcripts_dir", str(self.transcripts))

    def test_the_variable_by_another_spelling_and_the_saved_plain_path_pass(self):
        info = os.stat(self.transcripts)
        self.save(str(self.transcripts))
        run_scratch.scratch_env(self.env(ESCUCHITO_TRANSCRIPTS_DIR=f"/.vol/{info.st_dev}/{info.st_ino}"))

    def test_rows_in_the_export_folder_pass_by_the_saved_spelling(self):
        with contextlib.closing(sqlite3.connect(self.home / "escuchito.sqlite3")) as conn, conn:
            conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, transcript_path TEXT)")
            conn.execute("INSERT INTO sessions (transcript_path) VALUES (?)", (str(self.transcripts / "t.md"),))
        self.save(f"/.nofollow{self.transcripts}")
        run_scratch.scratch_env(self.env())


if __name__ == "__main__":
    unittest.main()

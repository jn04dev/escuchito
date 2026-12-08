"""build/run_scratch.py: an allow check places a value as the kernel takes it (RG4-1, ruling R29-7).

A saved ``transcripts_dir`` passes only when the kernel, taking it as given (the core uses it
so: ``config`` only expands ``~``), reaches ``ESCUCHITO_TRANSCRIPTS_DIR``'s folder; a store's
``transcript_path`` row only when, as given, it lies in the home or that folder. No other
spelling counts for an allow: ``resolve()`` takes a ``..`` after ``/.vol/<dev>/<ino>``, and a
link's ``..``, as text, so its text can name the export folder while the kernel goes
elsewhere. A saved ``transcripts_dir`` with a ``..`` the kernel cannot take (after a missing
name) is refused too, since the core's ``mkdir(parents=True)`` would make that name, in a
protected home if it lies there; a row is only renamed, so a missing name in it makes nothing.
The three forms the re-gate found are here, each on stand-ins. Refusals (protected folders)
still match by any spelling (``test_run_scratch_disk``).
"""
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.pipeline import publish
from tests.test_run_scratch import run_scratch
from tests.test_run_scratch_disk import DiskCase, vol


class AllowCase(DiskCase):
    def climb_from(self, folder: Path) -> Path:
        """A folder three levels inside ``folder`` (made here), so ``/../../..`` from it is ``folder``."""
        inner = folder / "qa" / "qb" / "qc"
        inner.mkdir(parents=True, exist_ok=True)
        return inner

    @contextlib.contextmanager
    def linked_meanwhile(self, protected: Path, export: Path):
        """Another process giving ``protected`` the second name ``export``, looking it up there and
        removing it, over and over until its own deadline, so it cannot outlive a killed runner."""
        code = ("import os, sys, time\nend = time.monotonic() + 300\nprint(flush=True)\n"
                "while time.monotonic() < end:\n"
                "    try:\n        os.link(sys.argv[1], sys.argv[2])\n    except FileExistsError:\n        pass\n"
                "    try:\n        os.stat(sys.argv[2])\n        os.unlink(sys.argv[2])\n"
                "    except FileNotFoundError:\n        pass\n")
        child = subprocess.Popen([sys.executable, "-I", "-c", code, str(protected), str(export)], stdout=subprocess.PIPE)
        try:
            self.assertEqual(child.stdout.readline(), b"\n")  # it started
            yield child
        finally:
            child.kill()
            child.wait()
            child.stdout.close()
            export.unlink(missing_ok=True)

    def save(self, transcripts_dir):
        (self.home / "settings.json").write_text(json.dumps({"transcripts_dir": transcripts_dir}))

    def rows(self, *paths):
        with contextlib.closing(sqlite3.connect(self.home / "escuchito.sqlite3")) as conn, conn:
            conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, transcript_path TEXT)")
            conn.executemany("INSERT INTO sessions (transcript_path) VALUES (?)", [(p,) for p in paths])


class SavedExportFolderAsGivenTest(AllowCase):
    def test_form_1_a_climb_after_an_inode_whose_text_is_the_export_folder_is_refused(self):
        """The kernel climbs from ``qc`` to ``fresh`` and makes ``fresh/<the export folder's path>``;
        ``resolve()`` gives the export folder itself."""
        self.save(vol(self.climb_from(self.scratch / "fresh")) + "/../../.." + str(self.transcripts))
        self.assertRefused(self.env(), "transcripts_dir", str(self.transcripts))

    def test_form_2_a_relative_link_after_an_inode_whose_text_is_the_export_folder_is_refused(self):
        inner = self.climb_from(self.scratch / "fresh")
        (inner / "lnk").symlink_to("../../.." + str(self.transcripts))
        self.save(vol(inner) + "/lnk")
        self.assertRefused(self.env(), "transcripts_dir", str(self.transcripts))

    def test_form_3_a_climb_out_of_a_missing_name_in_the_app_home_is_refused_and_makes_nothing(self):
        """``<app home>/zz/../../../scratch/transcripts``: its text and its landing are the export
        folder, but the core's ``mkdir(parents=True)`` makes ``zz`` in the app home. The launcher
        refuses it and runs nothing, so the app home's listing stays as it was."""
        saved = f"{self.default_home}/zz/../../../scratch/transcripts"
        self.assertEqual(Path(os.path.normpath(saved)), self.transcripts)
        self.save(saved)
        before, ran, err = sorted(os.listdir(self.default_home)), [], io.StringIO()

        def core(*_call):  # what the core does with the saved value (export_service.py:328)
            ran.append(saved)
            Path(saved).mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, self.env(), clear=True), contextlib.redirect_stderr(err), \
                mock.patch.object(run_scratch.os, "execvpe", core):
            code = run_scratch.main(["--", "/usr/bin/true"])
        self.assertEqual(sorted(os.listdir(self.default_home)), before)
        self.assertEqual((code, ran), (2, []))
        self.assertIn("transcripts_dir", err.getvalue())

    def test_a_climb_after_a_missing_name_beside_the_export_folder_is_refused(self):
        self.save(f"{self.scratch}/zz/../transcripts")
        self.assertRefused(self.env(), "transcripts_dir")


class StoreRowsAsGivenTest(AllowCase):
    def test_form_1_rows_whose_text_lies_in_the_export_folder_are_refused(self):
        """Into a plain folder, and into V1's home: the kernel names a file there, not in the
        export folder."""
        for folder in (self.scratch / "fresh", self.v1_home):
            with self.subTest(str(folder)):
                (self.home / "escuchito.sqlite3").unlink(missing_ok=True)
                self.rows(vol(self.climb_from(folder)) + "/../../.." + str(self.transcripts / "t.md"))
                self.assertRefused(self.env(), "transcript_path")

    def test_a_row_that_is_a_link_in_v1s_home_is_refused_and_makes_nothing_there(self):
        """RG5-1: ``<V1 home>/x.md`` links to a file in the scratch home. The kernel follows the
        link into the home, but the core's rename (``titling.py:344-362``) puts the new name
        beside the link, through ``atomic_publish``'s ``os.link``: a file made in V1's home. The
        launcher refuses the row and runs nothing, so V1's home's listing stays as it was."""
        (self.home / "t.md").write_text("t")
        row = self.v1_home / "x.md"
        row.symlink_to(self.home / "t.md")
        self.rows(str(row))
        before, ran, err = sorted(os.listdir(self.v1_home)), [], io.StringIO()

        def core(*_call):  # what the core's rename does with the row
            ran.append(row)
            publish.atomic_publish(row, row.with_name("renamed.md"), overwrite=False)
        with mock.patch.dict(os.environ, self.env(), clear=True), contextlib.redirect_stderr(err), \
                mock.patch.object(run_scratch.os, "execvpe", core):
            code = run_scratch.main(["--", "/usr/bin/true"])
        self.assertEqual(sorted(os.listdir(self.v1_home)), before)
        self.assertEqual((code, ran), (2, []))
        self.assertIn("transcript_path", err.getvalue())

    def test_the_link_spelt_as_the_core_drops_its_trailing_part_is_refused(self):
        """``x.md/``, ``x.md/.`` and ``x.md//``: ``os.path.islink`` of the text is False (the kernel
        follows the link before the ``/``), but the core's ``Path(row)`` is ``x.md``, the link."""
        (self.home / "t.md").write_text("t")
        (self.v1_home / "x.md").symlink_to(self.home / "t.md")
        for tail in ("/", "/.", "//"):
            with self.subTest(tail):
                (self.home / "escuchito.sqlite3").unlink(missing_ok=True)
                self.rows(str(self.v1_home / "x.md") + tail)
                self.assertRefused(self.env(), "transcript_path")

    def linked_into_the_export_folder(self, folder: Path):
        """``<folder>/x.md`` and its second name in the export folder (one file, a hard link):
        what a scratch export made by hard links (``ln``, ``pax -rwl``) gives, rows not rewritten."""
        protected, export = folder / "x.md", self.transcripts / f"t-{folder.name}.md"
        protected.write_text("x")
        os.link(protected, export)
        return protected, export

    @contextlib.contextmanager
    def looked_up(self, path: Path):
        """Another process looking ``path`` up over and over, as an indexer does a fresh copy."""
        child = subprocess.Popen([sys.executable, "-c", "import os, sys\nprint(flush=True)\nwhile True: os.stat(sys.argv[1])",
                                  str(path)], stdout=subprocess.PIPE)
        try:
            child.stdout.readline()
            yield
        finally:
            child.kill()
            child.wait()
            child.stdout.close()

    def launch(self, row: Path):
        """``run_scratch.main`` with the core's rename of ``row`` (``titling.py:344-362``) as the command."""
        ran = []

        def core(*_call):
            ran.append(row)
            publish.atomic_publish(row, row.with_name("renamed.md"), overwrite=False)
        with mock.patch.dict(os.environ, self.env(), clear=True), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(run_scratch.os, "execvpe", core):
            return run_scratch.main(["--", "/usr/bin/true"]), ran

    def test_a_row_with_a_second_name_in_the_export_folder_is_refused_and_so_is_that_name(self):
        """RG6-1: ``<V1 home>/x.md`` has a second name in the export folder (a hard link). Either
        name as a row is refused: ``lies_in`` places a file by the folder ``F_GETPATH`` names,
        which for a file with two names is the one last looked up, by any process. The export's
        own name is refused too (it fails closed: its rename would stay in the export folder)."""
        protected, export = self.linked_into_the_export_folder(self.v1_home)
        for row in (protected, export):
            with self.subTest(str(row)):
                (self.home / "escuchito.sqlite3").unlink(missing_ok=True)
                self.rows(str(row))
                self.assertRefused(self.env(), "transcript_path")

    def test_a_hard_linked_row_is_refused_while_another_process_looks_up_its_export_name(self):
        """RG6-1, the race: while another process looks the file up by its export name, the
        protected name's row must still be refused, in every one of 3,000 checks, and the core's
        rename through the launcher must leave the protected folder's listing as it was."""
        bounds = [self.home, self.transcripts]
        for folder in (self.v1_home, self.default_transcripts):
            with self.subTest(str(folder)):
                protected, export = self.linked_into_the_export_folder(folder)
                (self.home / "escuchito.sqlite3").unlink(missing_ok=True)
                self.rows(str(protected))
                before = sorted(os.listdir(folder))
                with self.looked_up(export):
                    accepted = sum(run_scratch.disk_bounds.row_in(str(protected), bounds) for _ in range(3000))
                    runs = [self.launch(protected) for _ in range(20) if protected.exists()]
                self.assertEqual((accepted, sorted(os.listdir(folder)), runs), (0, before, [(2, [])] * 20))

    def test_a_second_name_made_during_the_check_is_refused(self):
        """RG7-1, step by step: the protected file has one name when its link count is read, then
        gets a second in the export folder, and the kernel names it by that one (``_named``), as a
        lookup by another process makes it. The folder the rename writes in still places it."""
        real = run_scratch.disk_bounds._named
        for folder in (self.v1_home, self.default_transcripts):
            with self.subTest(str(folder)):
                protected, export = folder / "x.md", self.transcripts / f"t-{folder.name}.md"
                protected.write_text("x")

                def named(path, protected=protected, export=export):
                    if not os.path.samefile(path, protected):
                        return real(path)
                    if not export.exists():
                        os.link(protected, export)
                    return str(export)
                with mock.patch.object(run_scratch.disk_bounds, "_named", named):
                    accepted = run_scratch.disk_bounds.row_in(str(protected), [self.home, self.transcripts])
                export.unlink(missing_ok=True)
                self.assertFalse(accepted)

    def test_a_row_is_refused_while_another_process_makes_and_removes_its_second_name(self):
        """RG7-1, the race: a second name made in the export folder between ``row_in``'s link count
        and its placement, and looked up there. Of 3,000 checks none may pass, and the core's
        rename through the launcher must leave the protected folder's listing as it was."""
        bounds = [self.home, self.transcripts]
        for folder in (self.v1_home, self.default_transcripts):
            with self.subTest(str(folder)):
                protected, export = folder / "x.md", self.transcripts / f"t-{folder.name}.md"
                protected.write_text("x")
                (self.home / "escuchito.sqlite3").unlink(missing_ok=True)
                self.rows(str(protected))
                before = sorted(os.listdir(folder))
                with self.linked_meanwhile(protected, export) as child:
                    accepted = sum(run_scratch.disk_bounds.row_in(str(protected), bounds) for _ in range(3000))
                    runs = [self.launch(protected) for _ in range(20) if protected.exists()]
                    alive = child.poll() is None  # the second name was made throughout
                self.assertEqual((accepted, sorted(os.listdir(folder)), runs, alive), (0, before, [(2, [])] * 20, True))

    def test_a_plain_home_file_and_a_missing_file_in_a_missing_home_folder_pass(self):
        (self.home / "t.md").write_text("t")
        self.rows(str(self.home / "t.md"), str(self.home / "gone" / "t.md"))
        run_scratch.scratch_env(self.env())


class WatchFolderSpeltByAClimbTest(AllowCase):
    """RG4-2: a saved watch folder spelt with a climbing ``..`` has its links walked: the
    walk lists the folder as given, not ``resolve()``'s text (``/.vol/<dev>``, nothing)."""

    def test_a_climbing_watch_folder_holding_a_link_to_v1s_home_is_refused(self):
        watch = self.scratch / "watch"
        (watch / "sub").mkdir(parents=True)
        (watch / "to-v1").symlink_to(self.v1_home)
        (self.home / "settings.json").write_text(json.dumps({"watch_folders": [vol(watch / "sub") + "/.."]}))
        self.assertRefused(self.env(), "to-v1")


if __name__ == "__main__":
    unittest.main()

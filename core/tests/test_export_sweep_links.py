"""The staged-export sweep stays inside the home (lane L31, fix round 1, A4-R).

The sweep does nothing, with one warning, when ``<home>/staging`` is a link, when a folder
above it inside the home is one, or when the folder lies outside the home: the rule the
audio store holds its ``kept`` folder to. Once checked, the folder is listed and emptied
through a descriptor, so swapping it for a link after the check redirects nothing. The
ordinary sweep is ``test_export_fixes.StagedLeftoverTests``.

Every folder here is a temporary one made by the test, on disk; the files are synthetic.
"""
import logging
import os
import time
from unittest import mock

from escuchito_core.config import Paths

from tests._export_case import ExportCase

OLD = time.time() - 2 * 24 * 3600   # older than a day: a staged export a crash left


class Collected(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def staging_at(paths, staging):
    """``paths`` naming ``staging`` as its staging folder. The app's own ``Paths`` always
    names ``<home>/staging``; this stands in for a staging folder placed elsewhere."""
    class Placed(Paths):
        staging_dir = property(lambda self: staging)
    return Placed(paths.home, paths.transcripts_dir)


class LinkedStagingTests(ExportCase):
    def setUp(self):
        super().setUp()
        self.ident = self.recording()   # published through the real staging folder first
        self.outside = self.root / "outside"
        self.outside.mkdir()

    def old_file(self, folder, name="export-old.tmp"):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_bytes(b"not the app's")
        os.utime(path, (OLD, OLD))
        return path

    def export(self) -> list:
        """Export the recording; the warnings the export logged, as text."""
        warnings = Collected()
        logger = logging.getLogger("escuchito_core")
        logger.addHandler(warnings)
        try:
            self.write({"ids": [self.ident], "format": "text"})
        finally:
            logger.removeHandler(warnings)
        return warnings.messages

    def test_a_linked_staging_folder_is_not_swept(self):
        target = self.old_file(self.outside)
        staging = self.paths.staging_dir
        for leftover in staging.iterdir():
            leftover.unlink()
        staging.rmdir()
        staging.symlink_to(self.outside, target_is_directory=True)
        warnings = self.export()
        self.assertTrue(target.exists(), "the sweep followed the linked staging folder out of the home")
        self.assertEqual(target.read_bytes(), b"not the app's")
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn(str(staging), warnings[0])

    def test_a_linked_folder_above_staging_or_one_outside_the_home_is_not_swept(self):
        linked = self.paths.home / "linked"
        linked.symlink_to(self.outside, target_is_directory=True)
        for staging in (linked / "staging", self.root / "elsewhere" / "staging"):
            with self.subTest(staging=staging):
                target = self.old_file(self.outside / "staging" if staging.parent == linked else staging)
                self.paths = staging_at(self.paths, staging)
                warnings = self.export()
                self.assertTrue(target.exists(), "the sweep reached a folder outside the home")
                self.assertEqual(len(warnings), 1, warnings)

    def test_staging_swapped_for_a_link_after_the_check_is_still_swept_in_place(self):
        # The folder is swapped as the sweep lists it: moved aside within the home, and a
        # link to a folder outside the home put at its name.
        target = self.old_file(self.outside)
        staging = self.paths.staging_dir
        ours = self.old_file(staging, "export-ours.tmp")
        moved = self.paths.home / "staging-moved"
        real_scandir = os.scandir
        swapped = []

        def swap_then_list(folder):
            if not swapped:
                swapped.append(folder)
                staging.rename(moved)
                staging.symlink_to(self.outside, target_is_directory=True)
            return real_scandir(folder)

        with mock.patch.object(os, "scandir", swap_then_list):
            self.write({"ids": [self.ident], "format": "text"})
        self.assertTrue(swapped)
        self.assertTrue(target.exists(), "a swap of the folder carried the sweep outside the home")
        self.assertFalse((moved / ours.name).exists())   # the checked folder was swept

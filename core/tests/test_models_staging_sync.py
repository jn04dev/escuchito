"""An archive's staging folder is synced before it is renamed into the model's place (lane
L33, L06 row 10), so a power cut after the old folder, archive and all, is removed cannot
bring the model folder back without its files."""
import os
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import fs_durability

from tests.models_fixtures import ModelWorld, extract_list, make_archive
from tests.test_models_download import LISTED, MEMBERS


class StagingSyncTest(unittest.TestCase):
    def test_the_staging_folder_is_synced_before_it_is_renamed_into_place(self):
        events = []
        real_sync, real_rename = fs_durability.fsync_directory, os.rename

        def sync(path, *args, **kwargs):
            events.append(("sync", Path(path).name))
            return real_sync(path, *args, **kwargs)

        def rename(src, dst, *args, **kwargs):
            events.append(("rename", Path(src).name, Path(dst).name))
            return real_rename(src, dst, *args, **kwargs)

        with ModelWorld() as world:
            world.offer("seg-1", make_archive(MEMBERS), kind="segmentation", file="seg-1.tar.bz2", archive=True,
                        extract=extract_list("model.onnx", LISTED))
            with mock.patch.object(fs_durability, "fsync_directory", side_effect=sync), \
                    mock.patch("os.rename", side_effect=rename):
                self.assertEqual(world.download("seg-1")["state"], "done")
        into_place = next(i for i, e in enumerate(events) if e[0] == "rename" and e[2] == "seg-1")
        staging = events[into_place][1]
        self.assertTrue(staging.endswith(".staging"), events)
        self.assertIn(("sync", staging), events[:into_place], events)


if __name__ == "__main__":
    unittest.main()

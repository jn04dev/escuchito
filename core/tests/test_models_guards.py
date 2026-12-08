"""Four guards the model fixes rely on, each pinned so a later edit cannot drop it with the
suite green (lane L33, L06 row 12)."""
import os
import time
import unittest

from escuchito_core.models import installer, store

from tests.models_fixtures import ModelWorld, extract_list, make_archive
from tests.test_models_download import LISTED, MEMBERS

MODEL = b"the speech model, a stand-in"


def seg_entry(world):
    return world.offer("seg-1", make_archive(MEMBERS), kind="segmentation", file="seg-1.tar.bz2", archive=True,
                       extract=extract_list("model.onnx", LISTED))


class GuardTest(unittest.TestCase):
    def test_reclaim_leaves_a_held_models_staging_and_set_aside_folders(self):
        """(a) A leftover install folder is removed only while its model's lock is free: a
        listing during a live install must not remove that install's folders."""
        with ModelWorld() as world:
            item = seg_entry(world)
            world.paths.models_dir.mkdir(parents=True)
            old = time.time() - 2 * installer.LEFTOVER_AFTER
            left = [world.paths.models_dir / f".seg-1~live{suffix}" for suffix in (installer.STAGING, installer.ASIDE)]
            for folder in left:
                folder.mkdir()
                os.utime(folder, (old, old))
            with installer.hold(item, world.paths):
                installer.reclaim(world.paths)
            self.assertEqual([f.exists() for f in left], [True, True])

    def test_an_install_from_an_archive_leaves_no_staging_or_set_aside_folder(self):
        """(b) The set-aside folder, which holds the archive, is removed once the new
        folder is in place."""
        with ModelWorld() as world:
            seg_entry(world)
            self.assertEqual(world.download("seg-1")["state"], "done")
            self.assertEqual([n for n in os.listdir(world.paths.models_dir) if n.startswith(".seg-1~")], [])

    def test_no_record_is_written_through_a_linked_model_folder(self):
        """(c) The speech model is found in the shared cache; its record would go in
        ``<home>/models/<id>/``, here a link to a folder outside the home."""
        with ModelWorld() as world:
            world.offer("speech-1", MODEL, shared_cache=True)
            world.put_in_cache("speech-1", MODEL)
            outside = world.root / "outside"
            outside.mkdir()
            world.paths.models_dir.mkdir(parents=True)
            (world.paths.models_dir / "speech-1").symlink_to(outside, target_is_directory=True)
            self.assertIsNotNone(store.resolve("speech-1", world.paths))
            self.assertEqual(os.listdir(outside), [])

    def test_a_linked_lock_file_is_not_followed_by_a_listing(self):
        """(d) ``reclaim`` opens a model's lock without following a link, so a lock linked
        to a path outside the home creates nothing there."""
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            (world.paths.models_dir / "speech-1").mkdir(parents=True)
            target = world.root / "outside-lock"
            installer.lock_path("speech-1", world.paths).symlink_to(target)
            world.call("models.list")
            self.assertFalse(os.path.lexists(target))


if __name__ == "__main__":
    unittest.main()

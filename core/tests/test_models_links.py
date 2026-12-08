"""Links and unreadable files around the model files (MOD-3, MOD-6; fix round 1 of L06).

A candidate model file that cannot be read answers as that candidate's state, never as an
exception (M1); nothing the core writes for a download leaves ``<home>/models/`` through a
link, and a model file of the app's own that is a link is not used (M2), nor when
``<home>/models`` itself is a link (M8, fix round 2). Stand-in files are served from
loopback; no real model and no other network.
"""
import os
import time
import unittest

from escuchito_core.models import store

from tests.models_fixtures import ModelWorld, extract_list, make_archive

MODEL = bytes(range(256)) * 200  # 51,200 bytes
SETTINGS = type("Settings", (), {"model": "speech-1"})()


class UnreadableCandidateTests(unittest.TestCase):
    """M1: one bad candidate file does not take down ``resolve``, ``health``,
    ``models.list`` or the download that would replace it."""

    def test_a_link_loop_in_the_shared_cache_counts_as_absent(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL, shared_cache=True)
            revision = world.cache / "models--test--stand-ins" / "snapshots" / "rev1"
            revision.mkdir(parents=True)
            (revision / "speech-1.bin").symlink_to("other.bin")
            (revision / "other.bin").symlink_to("speech-1.bin")
            self.assertIsNone(store.resolve("speech-1", world.paths))
            self.assertEqual(store.status("speech-1", world.paths),
                             {"id": "speech-1", "installed": False, "where": None, "path": None,
                              "problem": None})
            self.assertEqual(store.health_check(world.paths, SETTINGS)["status"], "warning")
            listed = world.call("models.list")["models"][0]
            self.assertEqual((listed["installed"], listed["problem"]), (False, None))
            final = world.download("speech-1")
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(final["result"]["where"], "app")

    def test_an_app_copy_that_cannot_be_read_is_that_candidates_problem(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            own = world.install("speech-1", MODEL)
            os.chmod(own, 0)
            self.addCleanup(lambda: own.exists() and os.chmod(own, 0o600))
            problem = f"{own} could not be read: Permission denied"
            self.assertIsNone(store.resolve("speech-1", world.paths))
            self.assertEqual(store.status("speech-1", world.paths)["problem"], problem)
            self.assertEqual(store.health_check(world.paths, SETTINGS), {
                "id": "model", "status": "error",
                "detail": f"{problem}; recordings wait until the model is downloaded again"})
            self.assertEqual(world.call("models.list")["models"][0]["problem"], problem)
            final = world.download("speech-1")  # the download replaces it
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(store.resolve("speech-1", world.paths).read_bytes(), MODEL)


def outside_folder(world, files):
    """A folder outside the home holding ``files`` (a path in it to bytes); returns it and a
    record of its tree to compare with afterwards."""
    folder = world.root / "outside"
    folder.mkdir()
    for name, data in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    return folder, world.tree(folder)


class LinkTests(unittest.TestCase):
    """M2: a link planted under ``<home>/models/`` never carries a write outside it, and a
    model file of the app's own that is a link is not used."""

    def test_a_linked_model_folder_is_refused_and_nothing_is_written_outside(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            outside, before = outside_folder(world, {"speech-1.bin": MODEL})
            world.paths.models_dir.mkdir(parents=True)
            folder = world.paths.models_dir / "speech-1"
            folder.symlink_to(outside)
            self.assertIsNone(store.resolve("speech-1", world.paths))
            self.assertIn("is a link", store.status("speech-1", world.paths)["problem"])
            final = world.download("speech-1")
            self.assertEqual(final["state"], "failed")
            self.assertIn(f"{folder} is a link", final["error"])
            self.assertEqual(world.tree(outside), before)

    def test_a_linked_partial_file_is_refused_and_nothing_is_written_outside(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            outside, before = outside_folder(world, {"notes.txt": b"someone else's file"})
            partial = world.paths.models_dir / "speech-1" / "speech-1.bin.partial"
            partial.parent.mkdir(parents=True)
            partial.symlink_to(outside / "notes.txt")
            final = world.download("speech-1")
            self.assertEqual(final["state"], "failed")
            self.assertIn(f"{partial} is a link", final["error"])
            self.assertEqual(world.tree(outside), before)
            self.assertIsNone(store.resolve("speech-1", world.paths))

    def test_an_archive_in_a_linked_folder_is_not_extracted_outside(self):
        members = {"pack/model.onnx": MODEL[:30_000], "pack/LICENSE": b"MIT License\n"}
        archive = make_archive(members)
        with ModelWorld() as world:
            world.offer("seg-1", archive, kind="segmentation", file="seg-1.tar.bz2", archive=True,
                        extract=extract_list("model.onnx", members))
            outside, before = outside_folder(world, {"seg-1.tar.bz2": archive})
            world.paths.models_dir.mkdir(parents=True)
            folder = world.paths.models_dir / "seg-1"
            folder.symlink_to(outside)
            final = world.download("seg-1")
            self.assertEqual(final["state"], "failed")
            self.assertIn(f"{folder} is a link", final["error"])
            self.assertEqual(world.tree(outside), before)
            self.assertEqual(world.server.requests, [])

    def test_an_app_model_file_that_links_outside_is_not_used_and_a_download_replaces_it(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            outside, before = outside_folder(world, {"model.bin": MODEL})
            own = world.paths.models_dir / "speech-1" / "speech-1.bin"
            own.parent.mkdir(parents=True)
            own.symlink_to(outside / "model.bin")
            self.assertIsNone(store.resolve("speech-1", world.paths))
            self.assertEqual(store.status("speech-1", world.paths)["problem"],
                             f"{own} failed its check: it is a link, which the app does not follow")
            self.assertEqual(store.health_check(world.paths, SETTINGS)["status"], "error")
            final = world.download("speech-1")
            self.assertEqual(final["state"], "done", final)
            self.assertFalse(own.is_symlink())
            self.assertEqual(store.resolve("speech-1", world.paths), own)
            self.assertEqual(world.tree(outside), before)


class LinkedModelsFolderTests(unittest.TestCase):
    """M8: when ``<home>/models`` is itself a link, nothing is written or removed at the
    folder it leads to; the link is refused, and a real folder in its place works."""

    def link_models(self, world, files):
        """``<home>/models`` made a link to a folder outside the home holding ``files``;
        returns that folder and a record of its tree."""
        target, before = outside_folder(world, files)
        world.paths.home.mkdir(parents=True, exist_ok=True)
        world.paths.models_dir.symlink_to(target, target_is_directory=True)
        return target, before

    def test_a_download_is_refused_and_works_once_the_link_is_gone(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            target, before = self.link_models(world, {"notes.txt": b"someone else's file"})
            final = world.download("speech-1")
            self.assertEqual(final["state"], "failed", final)
            self.assertIn(f"{world.paths.models_dir} is a link", final["error"])
            self.assertEqual(world.tree(target), before)
            self.assertEqual(world.server.requests, [])
            world.paths.models_dir.unlink()  # the download makes a real folder in its place
            final = world.download("speech-1")
            self.assertEqual(final["state"], "done", final)
            self.assertFalse(world.paths.models_dir.is_symlink())
            self.assertEqual(store.resolve("speech-1", world.paths),
                             world.paths.models_dir / "speech-1" / "speech-1.bin")
            self.assertEqual(world.tree(target), before)

    def test_an_archive_install_is_refused(self):
        # The link leads to a folder holding the model's checked archive, which a download
        # would extract with no request; nothing of it is extracted there.
        members = {"pack/model.onnx": MODEL[:30_000], "pack/LICENSE": b"MIT License\n"}
        archive = make_archive(members)
        with ModelWorld() as world:
            world.offer("seg-1", archive, kind="segmentation", file="seg-1.tar.bz2", archive=True,
                        extract=extract_list("model.onnx", members))
            target, before = self.link_models(world, {"seg-1/seg-1.tar.bz2": archive})
            final = world.download("seg-1")
            self.assertEqual(final["state"], "failed", final)
            self.assertIn(f"{world.paths.models_dir} is a link", final["error"])
            self.assertEqual(world.tree(target), before)
            self.assertEqual(world.server.requests, [])

    def test_reclaim_removes_nothing_and_makes_no_lock(self):
        # What reclaim removes from a real folder: an abandoned partial, the partial of a
        # model no longer listed, and an install's hour-old staging folder.
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            target, _ = self.link_models(world, {"speech-1/speech-1.bin.partial": MODEL[:50_000],
                                                 "old-model/old-model.bin.partial": b"x",
                                                 ".speech-1~abc123.staging/speech-1.bin": b"x"})
            old = time.time() - 8 * 24 * 3600
            for path in sorted(target.rglob("*"), reverse=True):
                os.utime(path, (old, old))
            before = world.tree(target)
            listed = world.call("models.list")["models"][0]
            self.assertEqual(world.tree(target), before)
            self.assertFalse(listed["installed"])
            self.assertIn(f"{world.paths.models_dir} is a link", listed["problem"])

    def test_a_shared_cache_model_is_used_and_no_check_record_is_written(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL, shared_cache=True)
            link = world.put_in_cache("speech-1", MODEL)
            target, before = self.link_models(world, {})
            self.assertEqual(store.resolve("speech-1", world.paths), link)
            self.assertEqual(world.tree(target), before)


if __name__ == "__main__":
    unittest.main()

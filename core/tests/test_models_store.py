"""``models.store``: the catalogue seam, ``resolve``, ``status`` and ``health_check``
(MOD-2, MOD-3, MOD-5, MOD-6; plan 6.2). Every test uses its own scratch home, a test
catalogue of small stand-in files, and its own ``HF_HUB_CACHE``.
"""
import contextlib
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.config import Paths
from escuchito_core.models import check_record, store
from escuchito_core.real_home_guard import RealHomeRefused

from tests.models_fixtures import ModelWorld, sha256, stand_in


class CatalogueSeamTests(unittest.TestCase):
    def test_a_catalogue_that_breaks_mod_2_is_refused(self):
        good = stand_in("m1", b"one")
        archive = stand_in("m2", b"two", file="m2.tar.bz2", archive=True, extract={
            "use": "model.onnx", "files": [{"member": "m2/model.onnx", "size": 3, "sha256": sha256(b"abc")}]})
        broken = {
            "a field of MOD-2 missing": [{k: v for k, v in good.items() if k != "notice"}],
            "no delivery host": [dict(good, delivery_hosts=[])],
            "a size that is not a whole number": [dict(good, size="3")],
            "a sha256 that is not 64 hex digits": [dict(good, sha256="ABC")],
            "plain http to a host that is not loopback": [dict(good, host="example.com",
                                                               url="http://example.com/files/m1.bin")],
            "a url on another host than the entry's": [dict(good, url="http://localhost:9/files/m1.bin")],
            "a url that does not end in the file": [dict(good, url="http://127.0.0.1:9/files/other.bin")],
            "a file name with a folder in it": [dict(good, file="../m1.bin", url="http://127.0.0.1:9/m1.bin")],
            "the same id twice": [good, dict(good)],
            "an archive with nothing to extract": [dict(archive, extract={"use": "model.onnx", "files": []})],
            "an archive member outside its folder": [dict(archive, extract={"use": "model.onnx", "files": [
                {"member": "../model.onnx", "size": 3, "sha256": sha256(b"abc")}]})],
            "an archive whose use is not one of its files": [dict(archive, extract=dict(archive["extract"], use="x"))],
            "extract on a file that is not an archive": [dict(good, extract=archive["extract"])],
        }
        with ModelWorld(models=[good, archive]) as world:
            self.assertEqual([e["id"] for e in store.catalogue()["models"]], ["m1", "m2"])
            for why, models in broken.items():
                with self.subTest(why):
                    world.models = models
                    world.write_catalogue()
                    with self.assertRaises(store.CatalogueError):
                        store.catalogue()

    def test_obsolete_repos_comes_from_the_catalogue(self):
        with ModelWorld(obsolete=["org-a/model-1", "org-b/model-2"]) as world:
            self.assertEqual(store.obsolete_repos(), ["org-a/model-1", "org-b/model-2"])
            store.obsolete_repos().append("org-c/x")  # a copy: a caller cannot widen the list
            self.assertEqual(store.obsolete_repos(), ["org-a/model-1", "org-b/model-2"])
            world.catalogue_file.write_text("{ not json", encoding="utf-8")
            # L09's removal aborts, deleting nothing, when the catalogue cannot be read.
            with self.assertRaises(store.CatalogueError):
                store.obsolete_repos()


MODEL = b"stand-in speech model " * 512


class ResolveTests(unittest.TestCase):
    def test_a_downloaded_model_whose_sha256_matches_is_resolved(self):
        with ModelWorld(models=[stand_in("speech-1", MODEL)]) as world:
            path = world.install("speech-1", MODEL)
            self.assertEqual(store.resolve("speech-1", world.paths), path)
            self.assertEqual(store.status("speech-1", world.paths),
                             {"id": "speech-1", "installed": True, "where": "app", "path": str(path),
                              "problem": None})

    def test_altered_bytes_are_refused_and_status_says_why(self):
        # SAT-7: a catalogue model file replaced by altered bytes of the same size.
        altered = b"X" + MODEL[1:]
        with ModelWorld(models=[stand_in("speech-1", MODEL)]) as world:
            path = world.install("speech-1", altered)
            self.assertIsNone(store.resolve("speech-1", world.paths))
            status = store.status("speech-1", world.paths)
            self.assertEqual((status["installed"], status["where"], status["path"]), (False, None, None))
            self.assertEqual(status["problem"], f"{path} failed its check: its sha256 differs from the catalogue's")

    def test_a_file_of_the_wrong_size_is_refused_without_reading_it(self):
        with ModelWorld(models=[stand_in("speech-1", MODEL)]) as world:
            path = world.install("speech-1", MODEL + b"extra")
            with mock.patch.object(check_record, "sha256_of", side_effect=AssertionError("hashed")):
                self.assertIsNone(store.resolve("speech-1", world.paths))
                self.assertEqual(store.status("speech-1", world.paths)["problem"],
                                 f"{path} failed its check: its size differs from the catalogue's")

    def test_the_sha256_is_checked_again_only_when_size_or_mtime_changes(self):
        # MOD-5: checked after download and again whenever its size or modification time
        # changes; not hashed on every load. The record lives in the home, so a new
        # process (the worker after the app) does not hash again either.
        with ModelWorld(models=[stand_in("speech-1", MODEL)]) as world:
            path = world.install("speech-1", MODEL)
            with mock.patch.object(check_record, "sha256_of", wraps=check_record.sha256_of) as hashed:
                self.assertEqual(store.resolve("speech-1", world.paths), path)
                with mock.patch.dict(check_record._KEPT, clear=True):  # as a new process: the record on disk
                    for _ in range(2):
                        self.assertEqual(store.resolve("speech-1", world.paths), path)
                    store.status("speech-1", world.paths)
                self.assertEqual(hashed.call_count, 1)
                info = path.stat()
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
                self.assertEqual(store.resolve("speech-1", world.paths), path)
                self.assertEqual(hashed.call_count, 2)
                path.write_bytes(b"Y" + MODEL[1:])  # altered: a new mtime, so checked again
                self.assertIsNone(store.resolve("speech-1", world.paths))
                self.assertEqual(hashed.call_count, 3)

    def test_a_refused_file_is_not_hashed_again_on_every_call(self):
        # The worker asks before every claim (MOD-6); a refused 740 MB file must not be
        # read each time.
        with ModelWorld(models=[stand_in("speech-1", MODEL)]) as world:
            world.install("speech-1", b"Z" + MODEL[1:])
            with mock.patch.object(check_record, "sha256_of", wraps=check_record.sha256_of) as hashed:
                for _ in range(3):
                    self.assertIsNone(store.resolve("speech-1", world.paths))
                self.assertIn("sha256 differs", store.status("speech-1", world.paths)["problem"])
                self.assertEqual(hashed.call_count, 1)

    def test_a_model_never_downloaded_is_not_installed_and_has_no_problem(self):
        with ModelWorld(models=[stand_in("speech-1", MODEL)]) as world:
            self.assertEqual(store.status("speech-1", world.paths),
                             {"id": "speech-1", "installed": False, "where": None, "path": None, "problem": None})


def hashes():
    """A spy on the one hash every installed model file goes through."""
    return mock.patch.object(check_record, "sha256_of", wraps=check_record.sha256_of)


def refusals(world):
    """How many warnings said the check record was not written."""
    return sum("check record" in r.getMessage() for r in world.logged if r.levelno == logging.WARNING)


def link_models(world):
    """``<home>/models`` made a link to a folder outside the home: the record is refused."""
    outside = world.root / "outside"
    outside.mkdir()
    world.paths.home.mkdir(parents=True)
    world.paths.models_dir.symlink_to(outside, target_is_directory=True)


@contextlib.contextmanager
def unwritable(folder):
    """``folder`` (the model's own, where its record goes) made and left read only."""
    folder.mkdir(parents=True)
    folder.chmod(0o500)
    try:
        yield
    finally:
        folder.chmod(0o700)


class UnwrittenRecordTests(unittest.TestCase):
    """Models row 14 (F1 of the engine's final gate): the worker asks ``resolve`` every tick,
    so a check record that cannot be written must not cost a hash of the model, nor a
    warning, on every call. The speech model is only in the shared cache."""

    def world(self):
        return ModelWorld(models=[stand_in("speech-1", MODEL, shared_cache=True)])

    def test_with_a_linked_models_folder_an_unchanged_model_is_hashed_once(self):
        with self.world() as world:
            link = world.put_in_cache("speech-1", MODEL)
            link_models(world)
            with hashes() as hashed:
                for _ in range(2):
                    self.assertEqual(store.resolve("speech-1", world.paths), link)
            self.assertEqual((hashed.call_count, refusals(world)), (1, 1))

    def test_with_an_unwritable_record_folder_an_unchanged_model_is_hashed_once(self):
        with self.world() as world:
            link = world.put_in_cache("speech-1", MODEL)
            with unwritable(world.paths.models_dir / "speech-1"), hashes() as hashed:
                for _ in range(2):
                    self.assertEqual(store.resolve("speech-1", world.paths), link)
            self.assertEqual((hashed.call_count, refusals(world)), (1, 1))
            self.assertEqual(os.listdir(world.paths.models_dir / "speech-1"), [])

    def test_a_changed_model_is_hashed_again_and_an_altered_one_refused(self):
        # MOD-5 and SAT-7 still hold: a digest kept in the process counts only while the
        # file's fingerprint holds. The calls: twice unchanged, then with a new mtime,
        # then with altered bytes of the same size, twice.
        for refused in ("linked models folder", "unwritable record folder"):
            with self.subTest(refused), self.world() as world:
                link = world.put_in_cache("speech-1", MODEL)
                if refused == "linked models folder":
                    link_models(world)
                    hold = contextlib.nullcontext()
                else:
                    hold = unwritable(world.paths.models_dir / "speech-1")
                found, counts = [], []
                with hold, hashes() as hashed:
                    for change in (None, None, "touch", "alter", None):
                        if change == "touch":
                            info = link.stat()
                            os.utime(link, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
                        elif change == "alter":
                            link.write_bytes(b"Y" + MODEL[1:])
                        found.append(store.resolve("speech-1", world.paths))
                        counts.append(hashed.call_count)
                self.assertEqual(found, [link, link, link, None, None])
                self.assertEqual(counts, [1, 1, 2, 3, 3])
                self.assertEqual(refusals(world), 1)

    def test_pd5s_guard_still_refuses_every_call_that_would_write(self):
        # A digest is kept in the process only once PD-5's guard has let its record by, so
        # a run from source that reaches the real home is refused each time it would write
        # the record, not once.
        with self.world() as world:
            world.put_in_cache("speech-1", MODEL)
            with mock.patch("escuchito_core.config._DEFAULT_HOME", world.paths.home):
                for _ in range(2):
                    with self.assertRaises(RealHomeRefused):
                        store.resolve("speech-1", world.paths)
            self.assertFalse(world.paths.models_dir.exists())


class HealthCheckTests(unittest.TestCase):
    """The model half of ``health`` (appendix B: checked against the catalogue; W18)."""

    class Settings:
        model = "speech-1"

    def test_ok_warning_and_error(self):
        with ModelWorld(models=[stand_in("speech-1", MODEL, shared_cache=True)]) as world:
            self.assertEqual(store.health_check(world.paths, self.Settings()), {
                "id": "model", "status": "warning",
                "detail": "The speech model is not installed; recordings wait until it is"})
            link = world.put_in_cache("speech-1", MODEL)
            self.assertEqual(store.health_check(world.paths, self.Settings()), {
                "id": "model", "status": "ok", "detail": f"{link} (shared cache)"})
            own = world.install("speech-1", b"W" + MODEL[1:])
            self.assertEqual(store.health_check(world.paths, self.Settings()), {
                "id": "model", "status": "ok", "detail": f"{link} (shared cache)"})
            link.unlink()
            self.assertEqual(store.health_check(world.paths, self.Settings()), {
                "id": "model", "status": "error",
                "detail": f"{own} failed its check: its sha256 differs from the catalogue's; "
                          f"recordings wait until the model is downloaded again"})


    def test_an_unreadable_catalogue_keeps_recordings_queued_and_health_says_why(self):
        # MOD-6: no usable model, so the worker claims nothing; health still answers.
        with ModelWorld(models=[stand_in("speech-1", MODEL)]) as world:
            world.install("speech-1", MODEL)
            world.catalogue_file.write_text("[]", encoding="utf-8")
            self.assertIsNone(store.resolve("speech-1", world.paths))
            row = store.health_check(world.paths, self.Settings())
            self.assertEqual((row["id"], row["status"]), ("model", "error"))
            self.assertIn("the catalogue needs a list of models", row["detail"])


class SharedCacheTests(unittest.TestCase):
    """MOD-3 and SAT-6 at the core: the speech model in the shared Hugging Face cache."""

    def world(self):
        return ModelWorld(models=[stand_in("speech-1", MODEL, shared_cache=True),
                                  stand_in("voice-1", MODEL, kind="voiceprint")])

    def test_a_model_only_in_the_shared_cache_is_installed_and_the_cache_is_not_written(self):
        with self.world() as world:
            link = world.put_in_cache("speech-1", MODEL)
            before = world.tree(world.cache)
            self.assertEqual(store.resolve("speech-1", world.paths), link)
            self.assertEqual(store.status("speech-1", world.paths),
                             {"id": "speech-1", "installed": True, "where": "shared cache",
                              "path": str(link), "problem": None})
            self.assertEqual(world.tree(world.cache), before)  # read only (MOD-3)

    def test_a_broken_link_in_the_cache_is_not_installed(self):
        with self.world() as world:
            link = world.put_in_cache("speech-1", MODEL)
            (link.parent.parent.parent / "blobs" / sha256(MODEL)).unlink()
            self.assertIsNone(store.resolve("speech-1", world.paths))
            self.assertEqual(store.status("speech-1", world.paths)["installed"], False)

    def test_an_altered_copy_in_the_cache_is_refused(self):
        with self.world() as world:
            link = world.put_in_cache("speech-1", b"Q" + MODEL[1:])
            self.assertIsNone(store.resolve("speech-1", world.paths))
            self.assertEqual(store.status("speech-1", world.paths)["problem"],
                             f"{link} failed its check: its sha256 differs from the catalogue's")

    def test_the_apps_own_copy_comes_first(self):
        with self.world() as world:
            world.put_in_cache("speech-1", MODEL)
            own = world.install("speech-1", MODEL)
            self.assertEqual(store.status("speech-1", world.paths)["where"], "app")
            self.assertEqual(store.resolve("speech-1", world.paths), own)

    def test_a_model_that_disappears_is_no_longer_installed(self):
        # MOD-6: a deleted file, or an unmounted volume holding the shared cache.
        with self.world() as world:
            own = world.install("speech-1", MODEL)
            link = world.put_in_cache("speech-1", MODEL)
            self.assertEqual(store.resolve("speech-1", world.paths), own)
            own.unlink()
            self.assertEqual(store.resolve("speech-1", world.paths), link)
            with mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(world.root / "Volumes" / "gone" / "hub")}):
                self.assertIsNone(store.resolve("speech-1", world.paths))
                self.assertEqual(store.status("speech-1", world.paths),
                                 {"id": "speech-1", "installed": False, "where": None, "path": None,
                                  "problem": None})

    def test_a_model_not_marked_for_the_shared_cache_is_not_looked_for_there(self):
        with self.world() as world:
            world.put_in_cache("voice-1", MODEL)
            self.assertIsNone(store.resolve("voice-1", world.paths))

    def test_the_cache_is_hf_hub_cache_else_the_default_under_home(self):
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if k != "HF_HUB_CACHE"}
            with mock.patch.dict(os.environ, dict(env, HOME=home), clear=True):
                self.assertEqual(store.shared_cache(), Path(home) / ".cache" / "huggingface" / "hub")
            with mock.patch.dict(os.environ, {"HF_HUB_CACHE": "/somewhere/hub"}):
                self.assertEqual(store.shared_cache(), Path("/somewhere/hub"))


if __name__ == "__main__":
    unittest.main()

"""The shared Hugging Face cache and the removal of 0.2.10's models from it (MOD-3, AUD-8;
lane L31, L09 deferred rows 25 and 26): one resolver, ``models.store.shared_cache``, where
the model store looks for a model and ``models.remove_obsolete`` removes, so both name the
same folder; and no removal of a repository the catalogue still uses.

Every value here is made up; ``HOME`` and ``HF_HUB_CACHE`` are given per call or patched
to temporary folders, so no test reads a real cache.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests.test_remove_obsolete as base
from escuchito_core import storage_service
from escuchito_core.models import store


class OneResolverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "fake-home"

    def test_the_store_and_the_removal_agree_on_every_value(self):
        for value in ("~/synthetic-hub", "~", "/synthetic/hub", "", None):
            environ = {} if value is None else {"HF_HUB_CACHE": value}
            with self.subTest(value=value), mock.patch.dict(os.environ, {"HOME": str(self.home)}):
                if value is None:
                    os.environ.pop("HF_HUB_CACHE", None)
                else:
                    os.environ["HF_HUB_CACHE"] = value
                self.assertEqual(store.shared_cache(), storage_service.cache_root(environ, self.home))

    def test_a_tilde_is_the_users_home_for_both(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "HF_HUB_CACHE": "~/synthetic-hub"}):
            self.assertEqual(store.shared_cache(), self.home / "synthetic-hub")

    def test_a_relative_value_is_refused_by_the_removal_only(self):
        # Reading a model from it is the store's own rule; removing from it never happens.
        with mock.patch.dict(os.environ, {"HF_HUB_CACHE": "relative/hub"}):
            self.assertEqual(store.shared_cache(), Path("relative/hub"))
            with self.assertRaises(storage_service.ObsoleteRefused):
                storage_service.cache_root()



class CatalogueInUseTests(unittest.TestCase):
    """Row 26: an obsolete list that names a repository the catalogue still uses (the
    speech model's, in the shared cache) is refused whole, with nothing removed."""

    setUp = base.RemoveObsoleteTests.setUp
    call = base.RemoveObsoleteTests.call
    preview = base.RemoveObsoleteTests.preview
    assertNothingRemoved = base.RemoveObsoleteTests.assertNothingRemoved

    def test_a_list_naming_the_speech_models_repository_is_refused(self):
        listed = store.obsolete_repos() + [base.SPEECH_REPO]
        with mock.patch.object(store, "obsolete_repos", return_value=listed):
            with self.assertRaisesRegex(storage_service.ObsoleteRefused, "still uses"):
                self.preview()
            with self.assertRaises(storage_service.ObsoleteRefused):
                self.call({"confirm": True, "targets": [str(self.root / base.WHISPER), str(self.root / base.QWEN),
                                                        str(self.root / base.PARAKEET)]})
        self.assertNothingRemoved()
        self.assertTrue((self.root / base.PARAKEET / "blobs" / "model").exists())

    def test_todays_list_names_no_repository_the_catalogue_uses(self):
        used = {item["repository"] for item in store.catalogue()["models"] if item.get("shared_cache")}
        self.assertIn(base.SPEECH_REPO, used)
        self.assertEqual(set(store.obsolete_repos()) & used, set())


if __name__ == "__main__":
    unittest.main()

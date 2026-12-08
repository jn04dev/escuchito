"""build/bundle_check.py: each refusal fails its own test when it is removed (MOD-1; deferred L14 row 17).

A catalogue file by its name alone (the archived model's download, whose suffix is no
model's); a bundled ``.egg`` or ``.whl`` that cannot be read as the ZIP it must be; a
weights file of a kind no catalogue file has (``.safetensors``). ``FrozenTree``'s
synthetic core, with the catalogue's archived entry.
"""
import unittest

from tests.test_bundle_check import FrozenTree, archived_entry


class ByNameTest(FrozenTree):
    def test_the_archived_models_download_is_refused_by_its_name_alone(self):
        name = archived_entry()["file"]
        self.assertTrue(name.endswith(".tar.bz2"))
        self.put(f"_internal/data/{name}", b"other bytes, not an archive")
        self.assertOneProblem(name, "the catalogue's file")


class UnreadableBundledZipTest(FrozenTree):
    def test_an_egg_or_a_wheel_that_is_not_a_zip_is_a_problem(self):
        for name in ("_internal/extra.egg", "_internal/extra.whl"):
            with self.subTest(name):
                path = self.put(name, b"not a zip at all")
                self.assertOneProblem(name, "cannot read the ZIP")
                path.unlink()


class WeightsKindTest(FrozenTree):
    def test_a_safetensors_file_of_any_name_is_refused(self):
        self.put("_internal/data/weights.safetensors", b"code")
        self.assertOneProblem("weights.safetensors", "a model file")


if __name__ == "__main__":
    unittest.main()

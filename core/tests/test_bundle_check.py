"""build/bundle_check.py: what must not be inside the app (MOD-1, REM-4, SAT-19, SAT-22).

The check reads a built ``Escuchito.app`` or a frozen core folder: no model file (by kind,
by the catalogue's file names, or as a catalogue file renamed, by size and sha256, the
files an archived model extracts included), no
package REM-4 removes, no name holding "mlx" (SAT-22's ``find -iname "*mlx*"``), and in
the frozen archive no ``escuchito_core.jev`` (SAT-19) and no module of a removed package.
The archive is read through an injected reader here; the real one is PyInstaller's. The
members of a bundled ZIP (``base_library.zip``) get the same module and model checks.
"""
import copy
import hashlib
import importlib.util
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("bundle_check", REPO / "build" / "bundle_check.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["bundle_check"] = module
    spec.loader.exec_module(module)
    return module


bundle_check = _load()
CLEAN_MODULES = ["escuchito_core", "escuchito_core.asr.transcribe_cpp_backend", "numpy", "sherpa_onnx",
                 "transcribe_cpp", "bleak"]
EXTRACTED = b"the segmentation model's extracted weights, a stand-in"


def archived_entry():
    """The catalogue's archived model (pyannote segmentation), its extracted model's size and
    sha256 replaced by a stand-in's, so a test holds those bytes without the real weights."""
    entry = copy.deepcopy(next(m for m in bundle_check.catalogue_models() if m.get("archive")))
    use = next(f for f in entry["extract"]["files"] if f["member"].endswith("/" + entry["extract"]["use"]))
    use.update(size=len(EXTRACTED), sha256=hashlib.sha256(EXTRACTED).hexdigest())
    return entry


class FrozenTree(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.core = Path(tmp.name) / "core"
        for rel in ("escuchito-core", "_internal/libpython3.12.dylib", "_internal/numpy/__init__.py",
                    "_internal/numpy-2.4.6.dist-info/METADATA", "_internal/numpy/_core/tests/data/a.npy",
                    "_internal/sherpa_onnx/lib/libonnxruntime.dylib", "_internal/licenses/index.json",
                    "_internal/transcribe_cpp_native/_native/libggml-metal.dylib", "_internal/bin/ffmpeg",
                    "_internal/licenses/sherpa-onnx/LICENSE"):
            self.put(rel, b"code")
        self.catalogue = [{"id": "speech", "file": "speech-Q8_0.gguf", "size": 11,
                           "sha256": hashlib.sha256(b"model bytes").hexdigest()}, archived_entry()]
        self.zip("_internal/base_library.zip", "encodings/__init__.pyc", "collections/abc.pyc")

    def zip(self, rel, *members, data=b"code"):
        path = self.core / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            for member in members:
                archive.writestr(member, data)

    def put(self, rel, data=b"x"):
        path = self.core / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def problems(self, modules=CLEAN_MODULES):
        return bundle_check.problems(self.core, models=self.catalogue, modules=modules)

    def assertOneProblem(self, *words):
        found = self.problems()
        self.assertEqual(len(found), 1, found)
        for word in words:
            self.assertIn(word, found[0])


class CleanTest(FrozenTree):
    def test_a_core_with_only_what_ships_passes(self):
        self.assertEqual(self.problems(), [])


class ModelFilesTest(FrozenTree):
    def test_a_speech_model_is_refused(self):
        self.put("_internal/models/parakeet.GGUF")
        self.assertOneProblem("parakeet.GGUF", "MOD-1")

    def test_a_speaker_model_is_refused(self):
        self.put("_internal/sherpa_onnx/model.onnx")
        self.assertOneProblem("sherpa_onnx/model.onnx", "MOD-1")

    def test_a_catalogue_file_by_name_is_refused(self):
        self.put("_internal/speech-Q8_0.gguf.partial")
        self.put("_internal/x/speech-Q8_0.gguf", b"other")
        found = self.problems()
        self.assertTrue(any("x/speech-Q8_0.gguf" in p for p in found), found)

    def test_a_catalogue_model_renamed_is_refused_by_its_size_and_hash(self):
        self.put("_internal/data/blob.dat", b"model bytes")
        self.assertOneProblem("data/blob.dat", "speech")

    def test_an_archived_models_extracted_file_renamed_is_refused_by_its_size_and_hash(self):
        self.put("_internal/data/blob.dat", EXTRACTED)
        self.assertOneProblem("data/blob.dat", "sherpa-onnx-pyannote-segmentation-3-0", "MOD-1")

    def test_a_file_of_a_models_size_with_other_bytes_passes(self):
        self.put("_internal/data/blob.dat", b"other bytes")
        self.assertEqual(self.problems(), [])


class OldEngineTest(FrozenTree):
    def test_a_name_holding_mlx_is_refused(self):
        self.put("_internal/libMLX.dylib")
        self.assertOneProblem("libMLX.dylib", "mlx")

    def test_a_removed_package_is_refused(self):
        self.put("_internal/scipy/__init__.py")
        self.assertOneProblem("_internal/scipy", "REM-4")

    def test_a_removed_packages_metadata_is_refused(self):
        self.put("_internal/huggingface_hub-1.21.0.dist-info/METADATA")
        self.assertOneProblem("huggingface_hub-1.21.0.dist-info", "REM-4")

    def test_protobuf_under_its_namespace_is_refused(self):
        self.put("_internal/google/protobuf/__init__.py")
        self.assertOneProblem("google/protobuf", "REM-4")

    def test_a_folder_inside_a_package_that_only_shares_a_name_passes(self):
        # numpy ships examples for numba and test arrays in its own .npz format.
        self.put("_internal/numpy/random/_examples/numba/extending.py")
        self.put("_internal/numpy/lib/tests/data/py3-objarr.npz")
        self.assertEqual(self.problems(), [])


class ArchiveTest(FrozenTree):
    def test_jev_in_the_frozen_archive_is_refused(self):
        found = self.problems(CLEAN_MODULES + ["escuchito_core.jev"])
        self.assertEqual(len(found), 1, found)
        self.assertIn("escuchito_core.jev", found[0])
        self.assertIn("SAT-19", found[0])

    def test_a_removed_package_in_the_frozen_archive_is_refused(self):
        found = self.problems(CLEAN_MODULES + ["tokenizers.models"])
        self.assertEqual(len(found), 1, found)
        self.assertIn("tokenizers.models", found[0])

    def test_the_old_engine_in_the_frozen_archive_is_refused(self):
        found = self.problems(CLEAN_MODULES + ["escuchito_core.asr.MLX_backend"])
        self.assertEqual(len(found), 1, found)
        self.assertIn("MLX_backend", found[0])

    def test_a_module_that_only_starts_like_jev_passes(self):
        self.assertEqual(self.problems(CLEAN_MODULES + ["escuchito_core.jevons"]), [])

    def test_an_archive_that_cannot_be_read_is_a_problem(self):
        def unreadable(_exe):
            raise ValueError("not an archive")
        found = bundle_check.check(self.core, models=self.catalogue, archive=unreadable)
        self.assertEqual(len(found), 1, found)
        self.assertIn("cannot read", found[0])


class LooseModuleTest(FrozenTree):
    """A loose source, bytecode or extension module under the import root (``_internal``,
    or its ``lib-dynload``) is checked by the module it holds, as an archive module is:
    the frozen core can import it from there (Q3)."""

    def test_a_loose_module_of_jev_or_of_a_removed_package_is_refused(self):
        for rel, words in (("_internal/escuchito_core/jev.py", ("escuchito_core.jev", "SAT-19")),
                           ("_internal/escuchito_core/jev.pyc", ("escuchito_core.jev", "SAT-19")),
                           ("_internal/tqdm.py", ("tqdm", "REM-4")),
                           ("_internal/scipy.pyc", ("scipy", "REM-4")),
                           ("_internal/tokenizers.cpython-312-darwin.so", ("tokenizers", "REM-4")),
                           ("_internal/python3.12/lib-dynload/scipy.cpython-312-darwin.so", ("scipy", "REM-4")),
                           ("_internal/google/protobuf.py", ("google.protobuf", "REM-4"))):
            with self.subTest(rel):
                path = self.put(rel, b"code")
                try:
                    self.assertOneProblem(rel, *words)
                finally:
                    path.unlink()

    def test_a_module_inside_another_package_that_only_shares_a_name_passes(self):
        for rel in ("_internal/numpy/random/_examples/numba/extending.pyc", "_internal/sherpa_onnx/tqdm/__init__.py",
                    "_internal/numpy/escuchito_core/jev.py", "_internal/transcribe_cpp/google/protobuf.py",
                    "_internal/numpy/_core/scipy.cpython-312-darwin.so", "_internal/python3.12/lib-dynload/_struct.cpython-312-darwin.so"):
            self.put(rel, b"code")
        self.assertEqual(self.problems(), [])


class BundledZipTest(FrozenTree):
    def test_a_removed_module_inside_a_bundled_zip_is_refused(self):
        self.zip("_internal/base_library.zip", "encodings/__init__.pyc", "tqdm/__init__.pyc", "tqdm/std.pyc")
        found = self.problems()
        self.assertEqual(len(found), 2, found)
        self.assertTrue(all("base_library.zip" in p and "tqdm" in p and "REM-4" in p for p in found), found)

    def test_jev_inside_a_bundled_zip_is_refused(self):
        self.zip("_internal/base_library.zip", "encodings/__init__.pyc", "escuchito_core/jev.pyc")
        self.assertOneProblem("base_library.zip", "escuchito_core.jev", "SAT-19")

    def test_a_model_inside_a_bundled_zip_is_refused(self):
        self.zip("_internal/base_library.zip", "encodings/__init__.pyc", "weights/model.onnx")
        self.assertOneProblem("base_library.zip", "weights/model.onnx", "MOD-1")

    def test_a_catalogue_model_renamed_inside_a_bundled_zip_is_refused(self):
        self.zip("_internal/extra.zip", "data/blob.bin", data=EXTRACTED)
        self.assertOneProblem("extra.zip", "data/blob.bin", "sherpa-onnx-pyannote-segmentation-3-0", "MOD-1")

    def test_an_unreadable_zip_is_a_problem(self):
        self.put("_internal/base_library.zip", b"not a zip at all")
        self.assertOneProblem("base_library.zip", "cannot read")


class AppTargetTest(FrozenTree):
    def test_an_app_is_checked_whole_and_its_core_archive_read(self):
        app = self.core.parent / "Escuchito.app"
        resources = app / "Contents" / "Resources"
        resources.mkdir(parents=True)
        self.core.rename(resources / "core")
        (app / "Contents" / "MacOS").mkdir()
        (app / "Contents" / "MacOS" / "mlx-helper").write_bytes(b"x")
        read = []

        def archive(exe):
            read.append(exe)
            return CLEAN_MODULES
        found = bundle_check.check(app, models=self.catalogue, archive=archive)
        self.assertEqual(read, [resources / "core" / "escuchito-core"])
        self.assertEqual(len(found), 1, found)
        self.assertIn("MacOS/mlx-helper", found[0])


if __name__ == "__main__":
    unittest.main()

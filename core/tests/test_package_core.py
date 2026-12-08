"""build/package_core.py's checks before it freezes anything (PKG-1; deferred base row 1).

The packager reads the pins of the three files the app is built from (the engine file,
``requirements.txt`` and the build file) and refuses an environment whose installed
version of any pinned package differs or is missing. It also refuses a numpy that is not
the one Apple Silicon build the engine file's hash allows (its ``WHEEL`` tag): pip keeps
an installed numpy that ``--require-hashes`` then takes as satisfied (DEFERRED base, row 1).
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load():
    sys.path.insert(0, str(REPO / "build"))
    spec = importlib.util.spec_from_file_location("package_core", REPO / "build" / "package_core.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package_core = _load()

# Exact-pinned engine, runtime, build, and transitive packages (bleak and sounddevice
# sub-packages): written out here, not read from the files, so the test fails if a pin
# moves without this test moving with it.
EXPECTED_PINS = {
    "transcribe-cpp": "0.4.2", "transcribe-cpp-native": "0.4.2", "sherpa-onnx": "2.0.1",
    "sherpa-onnx-core": "2.0.1", "numpy": "2.4.6", "bleak": "3.0.2", "sounddevice": "0.5.5",
    "pyobjc-core": "12.2.1", "pyobjc-framework-cocoa": "12.2.1", "pyobjc-framework-corebluetooth": "12.2.1",
    "pyobjc-framework-libdispatch": "12.2.1", "cffi": "2.1.0", "pycparser": "3.0",
    "pyinstaller": "6.21.0", "altgraph": "0.17.5", "macholib": "1.16.4",
    "pyinstaller-hooks-contrib": "2026.6",
    # DR-2 (2026-11-23): the two packages pyinstaller pulls in, at B1's environment's versions.
    "packaging": "26.3", "setuptools": "84.2.1",
}
NUMPY_WHEEL = "Wheel-Version: 1.0\nGenerator: meson\nRoot-Is-Purelib: false\nTag: {tag}\n"


class PinsTest(unittest.TestCase):
    def test_the_app_is_built_from_exactly_these_pins(self):
        self.assertEqual(package_core.read_pins(package_core.PIN_FILES), EXPECTED_PINS)

    def test_a_hashed_and_continued_line_reads_as_its_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.txt"
            path.write_text("# a comment\nSherpa_Onnx==2.0.1 \\\n    --hash=sha256:00\n\nbleak==3.0.2  # BLE\n")
            self.assertEqual(package_core.read_pins([path]), {"sherpa-onnx": "2.0.1", "bleak": "3.0.2"})

    def test_a_line_that_is_not_an_exact_pin_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.txt"
            path.write_text("bleak>=3.0\n")
            with self.assertRaises(ValueError):
                package_core.read_pins([path])


class InstalledVersionsTest(unittest.TestCase):
    def check(self, installed, tag="cp312-cp312-macosx_14_0_arm64", pins=EXPECTED_PINS):
        def version_of(name):
            if name not in installed:
                raise package_core.PackageNotFoundError(name)
            return installed[name]
        return package_core.environment_problems(pins, version_of=version_of,
                                                 numpy_wheel=lambda: NUMPY_WHEEL.format(tag=tag))

    def test_an_environment_at_the_pins_passes(self):
        self.assertEqual(self.check(dict(EXPECTED_PINS)), [])

    def test_a_different_version_is_refused(self):
        found = self.check({**EXPECTED_PINS, "sherpa-onnx-core": "2.0.2"})
        self.assertEqual(len(found), 1, found)
        self.assertIn("sherpa-onnx-core", found[0])
        self.assertIn("2.0.2", found[0])
        self.assertIn("2.0.1", found[0])

    def test_a_missing_package_is_refused(self):
        installed = dict(EXPECTED_PINS)
        del installed["transcribe-cpp-native"]
        found = self.check(installed)
        self.assertEqual(len(found), 1, found)
        self.assertIn("transcribe-cpp-native", found[0])

    def test_a_shipped_sub_package_at_another_version_is_refused(self):
        pins = package_core.read_pins(package_core.PIN_FILES)
        found = self.check({**pins, "pyobjc-core": "13.0"}, pins=pins)
        self.assertEqual(len(found), 1, found)
        self.assertIn("pyobjc-core: installed 13.0, pinned 12.2.1", found[0])

    def test_the_larger_numpy_build_is_refused(self):
        found = self.check(dict(EXPECTED_PINS), tag="cp312-cp312-macosx_11_0_arm64")
        self.assertEqual(len(found), 1, found)
        self.assertIn("numpy", found[0])
        self.assertIn("macosx_11_0", found[0])


if __name__ == "__main__":
    unittest.main()

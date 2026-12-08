"""The Licences list names every component that ships (PKG-3; deferred L14 row 2, ruled yes).

Every distribution the app is built from (the engine file and ``core/requirements.txt``,
read through ``build/package_core.py``'s own pin reader) is listed by some component's
``packages``, and so is each part that ships with no wheel of its own: Python and
PyInstaller's bootloader in the frozen core, the vendored ffmpeg and opus, PortAudio in
sounddevice's wheel and ONNX Runtime in sherpa-onnx-core's. The ffmpeg and opus notices
are the vendored files themselves, byte for byte. The build file's packages (PyInstaller's
build tools) do not ship, so they need no entry; the bootloader does.
"""
import json
import unittest

from tests.test_licence_notices import LICENCES, REPO
from tests.test_package_core import package_core

WITHOUT_A_WHEEL = {"python", "pyinstaller", "ffmpeg", "opus", "portaudio", "onnxruntime"}
VENDORED = {"ffmpeg/COPYING.LGPLv2.1": "build/vendor/ffmpeg/COPYING.LGPLv2.1",
            "ffmpeg/LICENSE.md": "build/vendor/ffmpeg/LICENSE.md", "ffmpeg/ffmpeg.md": "build/ffmpeg.md",
            "opus/LICENSE.txt": "build/vendor/opus/LICENSE.txt"}


def components():
    return {c["id"]: c for c in json.loads((LICENCES / "index.json").read_text(encoding="utf-8"))["components"]}


class EveryShippedComponentTest(unittest.TestCase):
    def test_every_distribution_the_app_ships_is_listed(self):
        shipped = package_core.read_pins([REPO / "core" / "requirements-engine.txt", REPO / "core" / "requirements.txt"])
        listed = {package for c in components().values() for package in c.get("packages", [])}
        self.assertEqual(sorted(set(shipped) - listed), [])

    def test_every_part_that_ships_without_a_wheel_is_listed(self):
        self.assertLessEqual(WITHOUT_A_WHEEL, set(components()))

    def test_each_listed_component_ships_and_has_a_notice_file(self):
        for ident, component in components().items():
            with self.subTest(ident):
                self.assertTrue(component["files"])
                if component["kind"] == "library":
                    self.assertTrue(component["bundled"])

    def test_the_ffmpeg_and_opus_notices_are_the_vendored_files(self):
        for shipped, vendored in VENDORED.items():
            with self.subTest(shipped):
                self.assertEqual((LICENCES / shipped).read_bytes(), (REPO / vendored).read_bytes())


if __name__ == "__main__":
    unittest.main()

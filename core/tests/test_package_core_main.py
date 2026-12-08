"""build/package_core.py's ``main()``: what it refuses, and where a refused core ends up.

``main()`` runs here on a stand-in checkout with PyInstaller, the pin check, the notices
check and ``bundle_check`` answered by stand-ins, so no environment is read and nothing
is frozen. A frozen core that ``bundle_check`` refuses never reaches ``build/out/core``,
where Tauri bundles the core from: it is checked where PyInstaller left it, before it is
moved (deferred L14 row 7). An environment off its pins, or notices that do not match
their index or their wheels, stop the build before anything is frozen (row 17).
"""
import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]


def _load():
    sys.path.insert(0, str(REPO / "build"))
    spec = importlib.util.spec_from_file_location("package_core_main", REPO / "build" / "package_core.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package_core = _load()
VENDORED = ("build/vendor/opus/libopus.dylib", "build/vendor/ffmpeg/bin/ffmpeg", "build/vendor/ffmpeg/COPYING.LGPLv2.1",
            "build/vendor/ffmpeg/LICENSE.md", "build/vendor/opus/LICENSE.txt", "build/vendor/opus/VERSION.txt",
            "build/ffmpeg.md")


class PackagerCase(unittest.TestCase):
    """``main()`` with every outside step a stand-in: ``refusals`` maps a check (``pins``,
    ``notices``, ``wheels``, ``bundle``) to the problems it reports."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for rel in VENDORED:
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text("stand-in\n")
        self.out = self.root / "build" / "out"
        self.ran, self.checked = [], []

    def freeze(self, argv, **_kwargs):
        """PyInstaller's stand-in: it leaves a frozen core at ``--distpath``."""
        self.ran.append([str(a) for a in argv])
        if "PyInstaller" in argv:
            frozen = Path(argv[argv.index("--distpath") + 1]) / "escuchito-core"
            (frozen / "_internal").mkdir(parents=True)
            (frozen / "escuchito-core").write_text("the new frozen core\n")
        return subprocess.CompletedProcess(argv, 0)

    def main(self, refusals=None):
        refusals = refusals or {}

        def bundle(target):
            self.checked.append(Path(target))
            return list(refusals.get("bundle", []))
        commands = types.ModuleType("subprocess")
        commands.__dict__.update(vars(subprocess))
        commands.run = self.freeze
        patches = (mock.patch.object(package_core, "ROOT", self.root),
                   mock.patch.object(package_core, "subprocess", commands),
                   mock.patch.object(package_core, "platform",
                                     types.SimpleNamespace(system=lambda: "Darwin", machine=lambda: "arm64")),
                   mock.patch.object(package_core, "read_pins", lambda files: {}),
                   mock.patch.object(package_core, "environment_problems", lambda pins: list(refusals.get("pins", []))),
                   mock.patch.object(package_core.notices, "problems", lambda: list(refusals.get("notices", []))),
                   mock.patch.object(package_core.notices, "wheel_problems", lambda: list(refusals.get("wheels", []))),
                   mock.patch.object(package_core.bundle_check, "check", bundle),
                   mock.patch.object(sys, "argv", ["package_core.py", "--without-summary-helper"]))
        with contextlib.ExitStack() as stack, contextlib.redirect_stdout(io.StringIO()):
            for patch in patches:
                stack.enter_context(patch)
            try:
                package_core.main()
                return 0
            except SystemExit as stop:
                return stop.code

    def froze(self):
        return any("PyInstaller" in argv for argv in self.ran)


class RefusedCoreTest(PackagerCase):
    def test_a_refused_frozen_core_never_reaches_the_folder_tauri_bundles_from(self):
        code = self.main({"bundle": ["_internal/scipy: a package REM-4 removes"]})
        self.assertNotIn(code, (0, None))
        self.assertFalse((self.out / "core").exists(), "the refused core was moved where Tauri bundles from")
        self.assertEqual(self.checked, [self.out / "frozen" / "escuchito-core"])

    def test_with_an_earlier_core_there_a_refused_one_leaves_it_as_it_was(self):
        (self.out / "core").mkdir(parents=True)
        (self.out / "core" / "escuchito-core").write_text("an earlier, checked core\n")
        self.main({"bundle": ["_internal/scipy: a package REM-4 removes"]})
        self.assertEqual((self.out / "core" / "escuchito-core").read_text(), "an earlier, checked core\n")

    def test_a_clean_frozen_core_is_moved_into_place(self):
        self.assertEqual(self.main(), 0)
        self.assertEqual((self.out / "core" / "escuchito-core").read_text(), "the new frozen core\n")


class StopsBeforeFreezingTest(PackagerCase):
    def test_each_refused_check_stops_before_pyinstaller_runs(self):
        for check, problem in (("pins", "sherpa-onnx-core: installed 2.0.2, pinned 2.0.1"),
                               ("notices", "onnxruntime/LICENSE: sha256 differs"),
                               ("wheels", "sherpa-onnx/LICENSE: differs from its wheel's RECORD")):
            with self.subTest(check):
                self.ran.clear()
                code = self.main({check: [problem]})
                self.assertIn(problem, str(code))
                self.assertFalse(self.froze(), f"PyInstaller ran after a refused {check} check")
                self.assertFalse((self.out / "frozen").exists())


if __name__ == "__main__":
    unittest.main()

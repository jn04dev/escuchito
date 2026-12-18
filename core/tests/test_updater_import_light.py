"""The updater package imports with the standard library alone (REL-2).

``scripts/stage-release.sh`` and ``scripts/publish-release.sh`` sign and check the release
manifest by importing ``escuchito_core.updater.manifest`` with whatever ``python3`` the
release Mac has, outside the build venv. Importing a submodule runs the package's
``__init__`` first, so nothing the package imports at load may need a third-party package
(numpy, the speech and speaker engines). Each import runs in a fresh interpreter started with
``-S`` (no site-packages: the standard library and the core alone), with numpy and the two
engines also blocked by name.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]

PRELUDE = ("import sys; sys.path.insert(0, {core!r}); "
           "sys.modules['numpy'] = None; sys.modules['sherpa_onnx'] = None; sys.modules['transcribe_cpp'] = None\n")


def run(code: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    return subprocess.run([sys.executable, "-S", "-c", PRELUDE.format(core=str(CORE)) + code], env=env,
                          capture_output=True, text=True, timeout=60)


class UpdaterImportTest(unittest.TestCase):
    def test_the_manifest_imports_without_numpy(self):
        done = run("from escuchito_core.updater.manifest import TRUSTED_PUBLIC_KEYS, parse_and_verify_manifest, "
                   "canonical_payload, is_loopback_url, EXPECTED_BUNDLE_ID, UpdateManifest\nprint('ok')")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "ok")

    def test_the_updaters_https_opener_builds_with_the_standard_library_alone(self):
        done = run("from escuchito_core.updater.manifest import build_opener\n"
                   "import escuchito_core.tls\n"
                   "build_opener()\nprint('ok')")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "ok")

    def test_the_package_does_not_load_the_speaker_store(self):
        done = run("import escuchito_core.updater\n"
                   "print('escuchito_core.speakers.store' in sys.modules, 'escuchito_core.speakers.diarize' in sys.modules)")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "False False")

    def test_no_third_party_package_can_be_imported(self):
        for module in ("numpy", "cryptography", "bleak", "sounddevice"):
            with self.subTest(module=module):
                done = run(f"import {module}")
                self.assertNotEqual(done.returncode, 0, f"{module} imported, so the tests above prove less than they say")


if __name__ == "__main__":
    unittest.main()

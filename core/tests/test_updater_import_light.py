"""The updater package imports with the standard library alone (REL-2).

``scripts/stage-release.sh`` and ``scripts/publish-release.sh`` sign and check the release
manifest by importing ``escuchito_core.updater.manifest`` with whatever ``python3`` the
release Mac has, outside the build venv. Importing a submodule runs the package's
``__init__`` first, so nothing the package imports at load may need numpy or the speech and
speaker engines. Each import runs in a fresh interpreter in which numpy cannot be imported.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]

NO_NUMPY = "import sys; sys.modules['numpy'] = None; sys.modules['sherpa_onnx'] = None; sys.modules['transcribe_cpp'] = None\n"


def run(code: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(CORE))
    return subprocess.run([sys.executable, "-c", NO_NUMPY + code], env=env, capture_output=True, text=True,
                          timeout=60)


class UpdaterImportTest(unittest.TestCase):
    def test_the_manifest_imports_without_numpy(self):
        done = run("from escuchito_core.updater.manifest import TRUSTED_PUBLIC_KEYS, parse_and_verify_manifest, "
                   "canonical_payload, is_loopback_url, EXPECTED_BUNDLE_ID, UpdateManifest\nprint('ok')")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "ok")

    def test_the_package_does_not_load_the_speaker_store(self):
        done = run("import escuchito_core.updater\n"
                   "print('escuchito_core.speakers.store' in sys.modules, 'escuchito_core.speakers.diarize' in sys.modules)")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "False False")

    def test_the_check_numpy_blocker_works(self):
        done = run("import numpy")
        self.assertNotEqual(done.returncode, 0, "the blocker let numpy import, so the tests above prove nothing")


if __name__ == "__main__":
    unittest.main()

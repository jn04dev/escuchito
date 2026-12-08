"""The lists of home entries the real-home tests and the sweep walk follow ``config``
(lane L02's deferred row 13): a lane that adds an entry to ``config._HOME_ENTRIES`` edits
neither ``test_real_home_gate_inputs`` nor ``_home_sweep_routes``, and both then walk it.

The test copies this checkout's package and tests into a temporary folder, adds an entry
to the copy's ``config``, and reads the lists in a child process there.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
READ = """
from tests import _home_sweep_routes as routes, test_real_home_gate_inputs as gate
for name, value in (("gate entries", gate.ENTRIES), ("gate folders", gate.FOLDERS),
                    ("sweep entries", routes.ENTRIES), ("sweep folders", routes.FOLDERS)):
    print(name, "zz-new" in value)
"""


class HomeEntryListsFollowConfigTest(unittest.TestCase):
    def test_a_new_entry_in_config_reaches_every_list_with_no_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "core"
            ignore = shutil.ignore_patterns("__pycache__")
            for name in ("escuchito_core", "tests"):
                shutil.copytree(CORE / name, copy / name, ignore=ignore)
            config = copy / "escuchito_core" / "config.py"
            text = config.read_text(encoding="utf-8")
            anchor = '"kept", "clips", "models")'
            self.assertEqual(text.count(anchor), 1, "the fixture expects _HOME_ENTRIES to end so")
            config.write_text(text.replace(anchor, '"kept", "clips", "models", "zz-new")'),
                              encoding="utf-8")
            done = subprocess.run([sys.executable, "-c", READ], cwd=copy, capture_output=True,
                                  text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines(), ["gate entries True", "gate folders True",
                                                    "sweep entries True", "sweep folders True"])


if __name__ == "__main__":
    unittest.main()

"""A record that cannot be written is logged once while it stays unwritable, and again
when it fails after a write succeeded (lane L33, L05 row 25)."""
import logging
import os
import tempfile
import unittest
from pathlib import Path

from escuchito_core.models import check_record


class RefusedWriteLogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "home" / "models" / "speech-1"
        self.folder.mkdir(parents=True)
        self.addCleanup(os.chmod, self.folder, 0o700)
        self.addCleanup(check_record._UNWRITTEN.discard, str(self.folder))
        self.model = Path(tmp.name) / "speech-1.bin"
        self.model.write_bytes(b"model")
        self.addCleanup(check_record._KEPT.pop, str(self.model), None)

    def write(self, writable):
        os.chmod(self.folder, 0o700 if writable else 0o500)
        check_record.remember(self.model, "0" * 64, self.folder)

    def test_a_refusal_after_a_successful_write_is_logged_again(self):
        with self.assertLogs(check_record.log, logging.WARNING) as logs:
            self.write(False)
            self.write(False)
            self.write(True)
            self.write(False)
        self.assertEqual(sum("could not be written" in r.getMessage() for r in logs.records), 2)


if __name__ == "__main__":
    unittest.main()

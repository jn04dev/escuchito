"""``test_speakers_embed`` leaves nothing behind in the temporary folder
(``DEFERRED - speakers-engine`` row 12: each run left a 1.9 MB WAV in ``TMPDIR``)."""
import os
import tempfile
import unittest
from unittest import mock

from tests import test_speakers_embed


class LeavesNothingTests(unittest.TestCase):
    def test_the_embed_tests_leave_nothing_in_the_temporary_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = unittest.TestResult()
            with mock.patch.object(tempfile, "tempdir", tmp):
                unittest.defaultTestLoader.loadTestsFromModule(test_speakers_embed).run(result)
            self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
            self.assertEqual(os.listdir(tmp), [])


if __name__ == "__main__":
    unittest.main()

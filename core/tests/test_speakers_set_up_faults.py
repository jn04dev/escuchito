"""A fault of the install, not of a recording, leaves the speaker queue waiting (SPK-1).

A ``sherpa_onnx`` that is not installed, or a link in place of the step's temporary folder
(AUD-7), would fail whichever recording the step claims, one per tick. The step checks
both before its claim and waits, logged once, as it does for missing models
(``DEFERRED - speakers-engine`` row 5). A ``sherpa_onnx`` that is installed but raises as
it is imported is found here and imported only inside the claimed job; its guard is
``tests/test_speakers_runtime_in_job.py``.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.speakers import diarize, job

from tests._speakers_fakes import SpeakerJobTestCase
from tests.test_speakers_models import fake_sherpa


class RuntimeTests(SpeakerJobTestCase):
    def setUp(self):
        super().setUp()
        holder = diarize.SpeakerModels()
        self.addCleanup(holder.release)
        self.enterContext(mock.patch.object(job, "MODELS", holder))
        self.enterContext(mock.patch.object(diarize.SpeakerModels, "_resolve",
                                            return_value=(Path("segmentation.onnx"), Path("voiceprint.onnx"))))

    def test_a_runtime_that_is_not_installed_leaves_the_queue_waiting(self):
        first = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        second = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        with mock.patch.dict(sys.modules, {"sherpa_onnx": None}):   # read as not installed: no claim
            with self.assertLogs("escuchito_core.speakers", "WARNING"):
                self.step()
            with self.assertNoLogs("escuchito_core.speakers", "WARNING"):
                self.step()   # logged once
        self.assertEqual((self.store.status(first), self.store.status(second)), (("pending", 0), ("pending", 0)))
        with mock.patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa()}):
            self.step()
        self.assertEqual(self.store.status(first), ("ready", 0))


class TemporaryFolderTests(SpeakerJobTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(job, "_folder_fault", False, create=True))

    def test_a_link_in_place_of_the_temporary_folder_leaves_the_queue_waiting(self):
        first = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        second = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        target = self.paths.home.parent / "elsewhere"
        target.mkdir()
        link = self.paths.home / job.TEMP_DIR
        link.symlink_to(target, target_is_directory=True)
        with self.assertLogs("escuchito_core.speakers", "WARNING"):
            self.step()
        with self.assertNoLogs("escuchito_core.speakers", "WARNING"):
            self.step()   # logged once
        self.assertEqual((self.store.status(first), self.store.status(second)), (("pending", 0), ("pending", 0)))
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(self.models.loads, 0)
        link.unlink()   # mended
        self.step()
        self.assertEqual(self.store.status(first), ("ready", 0))


if __name__ == "__main__":
    unittest.main()

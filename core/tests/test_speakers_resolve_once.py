"""A speaker job finds its three models once (SPK-14; plan 6.2, W15).

The step checks that its models are installed before it claims, and loads them right
after: one ``models.store.resolve`` of each per job, not one for the check and another
for the load (``DEFERRED - speakers-engine`` row 7).
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.speakers import diarize, job

from tests._speakers_fakes import SpeakerJobTestCase
from tests.test_speakers_models import fake_sherpa


class ResolveOnceTests(SpeakerJobTestCase):
    def setUp(self):
        super().setUp()
        holder = diarize.SpeakerModels()
        self.addCleanup(holder.release)
        self.enterContext(mock.patch.object(job, "MODELS", holder))
        self.enterContext(mock.patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa()}))
        # Its file is a stand-in, so the pipeline labels in its place.
        self.enterContext(mock.patch.object(diarize.SpeakerModels, "_load_labeller", return_value=None))
        self.asked = []

        def resolve(model_id, paths):
            self.asked.append(model_id)
            return Path(f"{model_id}.onnx")
        self.enterContext(mock.patch("escuchito_core.models.store.resolve", side_effect=resolve))

    def test_one_job_resolves_each_model_once(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual(sorted(self.asked), sorted([diarize.constants.DIARIZATION_MODEL_ID,
                                                     diarize.constants.SEGMENTATION_MODEL_ID,
                                                     diarize.constants.VOICEPRINT_MODEL_ID]))

    def test_a_check_not_followed_by_a_claim_is_not_reused_later(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        with mock.patch.object(job, "_threshold", return_value=None):
            self.step()   # checked, then no claim: the settings file does not read
        self.asked.clear()
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual(len(self.asked), 3)   # checked again, once, for the job that ran


if __name__ == "__main__":
    unittest.main()

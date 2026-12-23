"""Nemotron 3 labels each piece; the sherpa-onnx pipeline is its backup (SPK-14 step 1).

The real job and the real ``diarize.SpeakerModels`` over stand-ins for both runtimes: the
``sherpa_onnx`` of ``test_speakers_models`` and a ``transcribe_cpp`` whose diarization
session tells voices apart by pitch, as the other stand-ins do.
"""
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from escuchito_core.asr import transcribe_cpp_backend
from escuchito_core.speakers import constants, diarize, job, labeller

from tests._speakers_fakes import SpeakerJobTestCase, ToneModels
from tests.test_speakers_models import fake_sherpa

TWO_VOICES = [(60.0, [(0, 20, 0), (21, 38, 1)])]


class _Segment:
    def __init__(self, start, end, speaker):
        self.t0_ms, self.t1_ms, self.speaker_id = round(start * 1000), round(end * 1000), speaker


def fake_transcribe_cpp():
    """``module.open`` holds the models and sessions not closed; ``module.broken`` makes a
    model raise as it loads; ``module.turns``, when set, is what every piece gives."""
    module = types.ModuleType("transcribe_cpp")
    module.open, module.broken, module.turns, module.loads = [], False, None, 0
    tones = ToneModels()
    tones.loaded = True

    class Model:
        def __init__(self, path):
            module.loads += 1
            if module.broken:
                raise RuntimeError("synthetic: the model did not load")
            module.open.append(self)

        def close(self):
            module.open.remove(self)

    class DiarizeSession(Model):
        def __init__(self, model, *, n_threads=0):
            module.open.append(self)

        def run(self, pcm):
            turns = tones.diarize(pcm) if module.turns is None else module.turns
            return [_Segment(*t) for t in turns]

    module.Model, module.DiarizeSession = Model, DiarizeSession
    module.set_log_callback = lambda callback: None
    return module


class CleanTests(unittest.TestCase):
    def test_short_pauses_are_joined_and_then_short_turns_left_out(self):
        self.assertEqual(labeller.clean([(5.0, 5.3, 1), (0.0, 1.0, 0), (1.5, 2.0, 0), (2.6, 3.0, 0),
                                         (0.5, 0.6, 1), (0.9, 1.1, 1)]),
                         [(0.0, 2.0, 0), (0.5, 1.1, 1), (2.6, 3.0, 0)])

    def test_nothing_said_gives_nothing(self):
        self.assertEqual(labeller.clean([]), [])


class LabellerCase(SpeakerJobTestCase):
    files = (Path("segmentation.onnx"), Path("voiceprint.onnx"))

    def setUp(self):
        super().setUp()
        self.sherpa, self.tcpp = fake_sherpa(), fake_transcribe_cpp()
        self.built = []
        built, base = self.built, self.sherpa.OfflineSpeakerDiarization

        class Recorded(base):
            def __init__(self, config):
                built.append(config)
                super().__init__(config)

        self.sherpa.OfflineSpeakerDiarization = Recorded
        self.holder = diarize.SpeakerModels()
        self.addCleanup(self.holder.release)
        self.enterContext(mock.patch.dict(sys.modules, {"sherpa_onnx": self.sherpa, "transcribe_cpp": self.tcpp}))
        self.enterContext(mock.patch.object(transcribe_cpp_backend, "_log_routed_for", None))
        self.enterContext(mock.patch.object(job, "MODELS", self.holder))
        self.enterContext(mock.patch.object(diarize.SpeakerModels, "_resolve", return_value=self.files))
        self.enterContext(mock.patch.object(diarize.SpeakerModels, "_resolve_labeller",
                                            return_value=Path("nemotron.gguf")))

    def label(self, recording=TWO_VOICES):
        sid = self.store.recording(recording)
        self.step()
        return sid


class MainLabellerTests(LabellerCase):
    def test_it_labels_the_recording_alone_and_everything_is_given_back(self):
        sid = self.label()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual(len(self.store.speakers(sid)), 2)
        self.assertEqual((self.tcpp.loads, self.built), (1, []))   # no pipeline was built
        self.assertEqual(self.tcpp.open, [])                       # nor anything kept (NFR-2)

    def test_the_pipelines_model_is_not_needed(self):
        with mock.patch.object(diarize.SpeakerModels, "_resolve", return_value=(None, self.files[1])):
            sid = self.label()
        self.assertEqual(self.store.status(sid), ("ready", 0))

    def test_without_the_voiceprint_model_the_queue_waits(self):
        with mock.patch.object(diarize.SpeakerModels, "_resolve", return_value=(self.files[0], None)):
            sid = self.label()
        self.assertEqual(self.store.status(sid), ("pending", 0))

    def test_not_installed_the_pipeline_labels_as_before(self):
        with mock.patch.object(diarize.SpeakerModels, "_resolve_labeller", return_value=None):
            sid = self.label()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        self.assertEqual((self.tcpp.loads, len(self.built)), (0, 1))


class BackupTests(LabellerCase):
    def test_one_that_does_not_load_is_logged_once_and_the_pipeline_labels(self):
        self.tcpp.broken = True
        with self.assertLogs("escuchito_core.speakers", "WARNING") as logs:
            first, second = self.label(), self.label()
        self.assertEqual([self.store.status(s) for s in (first, second)], [("ready", 0)] * 2)
        self.assertEqual((self.tcpp.loads, len(self.built)), (1, 2))   # not tried again
        self.assertEqual(len(logs.records), 1)

    def test_with_no_backup_the_recording_fails_and_nothing_stays_loaded(self):
        self.tcpp.broken = True
        with mock.patch.object(diarize.SpeakerModels, "_resolve", return_value=(None, self.files[1])), \
                self.assertLogs("escuchito_core.speakers", "ERROR"):
            sid = self.label()
        self.assertEqual(self.store.status(sid), ("failed", 0))
        self.assertFalse(self.holder.loaded)

    def test_an_embedder_that_fails_gives_the_labeller_back_too(self):
        self.sherpa.embedder_fails = 1
        with self.assertLogs("escuchito_core.speakers", "ERROR"):
            self.label()
        self.assertEqual(self.tcpp.open, [])


class CrowdTests(LabellerCase):
    """The labeller has eight speaker numbers; the pipeline has no limit."""

    def full(self):
        return [(6.0 * k, 6.0 * k + 5.5, k) for k in range(constants.LABELLER_MAX_SPEAKERS)]

    def test_a_piece_that_uses_every_number_is_labelled_by_the_pipeline_when_it_finds_more(self):
        self.tcpp.turns = self.full()
        people = [(7.0 * k, 7.0 * k + 6.0, k) for k in range(9)]
        with mock.patch.object(diarize.SpeakerModels, "_cluster", return_value=people), \
                mock.patch.object(job.embed, "piece_voiceprints", return_value={}):
            sid = self.label([(80.0, [(0, 70, 0)])])
        self.assertEqual(len(self.store.speakers(sid)), 9)
        self.assertEqual(len(self.built), 1)

    def test_it_keeps_its_own_labels_when_the_pipeline_finds_no_more(self):
        self.tcpp.turns = self.full()
        with mock.patch.object(diarize.SpeakerModels, "_cluster", return_value=[(0.0, 30.0, 0)]), \
                mock.patch.object(job.embed, "piece_voiceprints", return_value={}):
            sid = self.label([(80.0, [(0, 70, 0)])])
        self.assertEqual(len(self.store.speakers(sid)), 8)

    def test_without_the_pipelines_model_it_keeps_its_own_labels(self):
        self.tcpp.turns = self.full()
        with mock.patch.object(diarize.SpeakerModels, "_resolve", return_value=(None, self.files[1])), \
                mock.patch.object(job.embed, "piece_voiceprints", return_value={}):
            sid = self.label([(80.0, [(0, 70, 0)])])
        self.assertEqual(len(self.store.speakers(sid)), 8)



class PieceTests(unittest.TestCase):
    """``job._label_piece``: which model's labels a piece gets, and the repair limits with them."""

    def piece(self, *, main, turns, more=None):
        class Models:
            def diarize(self, pcm):
                return turns

            def crowd(self, pcm, found):
                return more

            def vec(self, samples):   # every speaker its own voice, 0.7 alike
                k = int(samples[0])
                v = np.zeros(16, np.float32)
                v[0], v[k + 1] = 0.7 ** 0.5, 0.3 ** 0.5
                return v
        models = Models()
        models.main = main
        pcm = np.zeros(160 * 16000, np.float32)
        for s, e, k in (more or turns):
            pcm[int(s * 16000):int(e * 16000)] = k
        with mock.patch.object(job, "MODELS", models):
            return job._label_piece(0, pcm, 0.0)

    @staticmethod
    def spoke(n):
        return [(10.0 * k, 10.0 * k + 9.0, k) for k in range(n)]

    def test_the_main_labellers_people_stay_apart_and_the_pipelines_are_joined(self):
        alone = self.piece(main=True, turns=self.spoke(3))
        self.assertEqual({p.main for p in alone}, {True})
        self.assertEqual(job._people(alone), 3)
        backup = self.piece(main=False, turns=self.spoke(3))
        self.assertEqual({p.main for p in backup}, {False})
        self.assertEqual(job._people(backup), 1)

    def test_a_crowds_pipeline_labels_are_used_only_when_they_hold_more_people(self):
        eight = self.piece(main=True, turns=self.spoke(8), more=self.spoke(10))
        self.assertEqual((len(eight), {p.main for p in eight}), (8, {True}))   # joined, the ten are one


if __name__ == "__main__":
    unittest.main()

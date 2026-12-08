"""The two speaker models load whole or not at all (SPK-14: loaded and released together).

The real ``diarize.SpeakerModels`` holder, driven by the real job, over a stand-in
``sherpa_onnx`` module: its pipeline and embedder are the pitch models of
``_speakers_fakes``, so a recording is labelled end to end, and a constructor can be
made to raise. The models are reached through ``SpeakerModels._resolve``, patched to two
paths, as ``models.store.resolve`` would give them.
"""
import gc
import sys
import types
import unittest
import weakref
from pathlib import Path
from unittest import mock

from escuchito_core.speakers import diarize, job

from tests._speakers_fakes import SpeakerJobTestCase, ToneModels


class _Config:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

    def validate(self):
        return True


class _Turn:
    def __init__(self, start, end, speaker):
        self.start, self.end, self.speaker = start, end, speaker


class _Result(list):
    def sort_by_start_time(self):
        return self


class _Stream:
    def accept_waveform(self, rate, samples):
        self.samples = samples

    def input_finished(self):
        pass


def fake_sherpa():
    """A stand-in ``sherpa_onnx``. ``module.embedder_fails`` is how many embedder
    constructions raise; ``module.pipelines`` holds each pipeline built while it lives."""
    module = types.ModuleType("sherpa_onnx")
    module.embedder_fails = 0
    module.pipelines = weakref.WeakSet()
    tones = ToneModels()
    tones.loaded = True
    for name in ("SpeakerEmbeddingExtractorConfig", "OfflineSpeakerDiarizationConfig",
                 "OfflineSpeakerSegmentationModelConfig", "OfflineSpeakerSegmentationPyannoteModelConfig",
                 "FastClusteringConfig"):
        setattr(module, name, _Config)

    class OfflineSpeakerDiarization:
        def __init__(self, config):
            module.pipelines.add(self)

        def process(self, pcm):
            return _Result(_Turn(s, e, k) for s, e, k in tones.diarize(pcm))

    class SpeakerEmbeddingExtractor:
        def __init__(self, config):
            if module.embedder_fails:
                module.embedder_fails -= 1
                raise RuntimeError("synthetic: the voiceprint model did not load")

        def create_stream(self):
            return _Stream()

        def compute(self, stream):
            return list(tones.vec(stream.samples))

    module.OfflineSpeakerDiarization = OfflineSpeakerDiarization
    module.SpeakerEmbeddingExtractor = SpeakerEmbeddingExtractor
    return module


class LoadedWholeOrNotAtAllTests(SpeakerJobTestCase):
    def setUp(self):
        super().setUp()
        self.sherpa = fake_sherpa()
        self.holder = diarize.SpeakerModels()
        self.addCleanup(self.holder.release)
        self.enterContext(mock.patch.dict(sys.modules, {"sherpa_onnx": self.sherpa}))
        self.enterContext(mock.patch.object(job, "MODELS", self.holder))
        self.enterContext(mock.patch.object(diarize.SpeakerModels, "_resolve",
                                            return_value=(Path("segmentation.onnx"), Path("voiceprint.onnx"))))

    def test_an_embedder_that_fails_to_build_leaves_nothing_loaded_and_the_next_job_loads(self):
        self.sherpa.embedder_fails = 1
        first = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        second = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])   # waits meanwhile
        with self.assertLogs("escuchito_core.speakers", "INFO") as logs:
            self.step()
        self.assertEqual(self.store.status(first), ("failed", 0))
        self.assertFalse(self.holder.loaded)
        gc.collect()
        # Released even while the error is still held (its log record keeps the traceback).
        self.assertEqual(len(self.sherpa.pipelines), 0)
        self.assertTrue(any(r.exc_info for r in logs.records))
        self.step()
        self.assertEqual(self.store.status(second), ("ready", 0))
        self.assertEqual(len(self.store.speakers(second)), 2)


if __name__ == "__main__":
    unittest.main()

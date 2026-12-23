"""SPK-14 step 2 (piece voiceprints) and ``embed.voiceprint``, the call lane L12 makes.

The model is a stand-in that records the audio it is given: each test WAV holds, in every
sample, the number of the second it belongs to, so the test can see which seconds of
the file reached the model, in what order and in what windows.
"""
import inspect
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from escuchito_core.speakers import embed

RATE = 16000
FLOOR = 1.0   # the piece floor, as a test of the windows passes it


def second_wav(path, seconds):
    """A 16 kHz mono WAV whose samples in second ``n`` all read ``n * 100``."""
    pcm = (np.repeat(np.arange(int(seconds)), RATE) * 100).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    return pcm.astype(np.float32) / 32768.0


def seconds_in(samples):
    """The second numbers a run of samples came from, one per whole second."""
    values = np.round(np.asarray(samples) * 32768.0 / 100).astype(int)
    return [int(v) for v in values[::RATE]]


class RecordingModel:
    """Returns a fixed unit vector per call, in turn, and records what it was given."""

    model_id = "test-model"

    def __init__(self, vectors=None):
        self.calls = []
        self._vectors = list(vectors or [])

    def vec(self, samples):
        self.calls.append(np.array(samples))
        if self._vectors:
            v = np.asarray(self._vectors[(len(self.calls) - 1) % len(self._vectors)], np.float32)
        else:
            v = np.array([1.0, 0.0], np.float32)
        return v / np.linalg.norm(v)


class SoloSpanTests(unittest.TestCase):
    def test_only_stretches_where_nobody_else_speaks(self):
        turns = [(0.0, 10.0, "a"), (8.0, 12.0, "b"), (12.0, 13.0, "a"), (13.2, 13.5, "b")]
        self.assertEqual(embed.solo_spans(turns), {"a": [[0.0, 8.0], [12.0, 13.0]],
                                                   "b": [[10.0, 12.0], [13.2, 13.5]]})

    def test_short_stretches_are_dropped(self):
        turns = [(0.0, 10.0, "a"), (8.0, 12.0, "b"), (13.2, 13.5, "b")]
        self.assertEqual(embed.solo_spans(turns, min_s=0.5), {"a": [[0.0, 8.0]], "b": [[10.0, 12.0]]})


class VoiceprintTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wav = Path(tmp.name) / "a.wav"
        second_wav(self.wav, 100)

    def test_a_window_unlike_the_rest_is_left_out(self):
        me, them = [1.0, 0.0], [0.0, 1.0]
        vp = embed.voiceprint(self.wav, [(0, 60)], RecordingModel([me, me, them, me, me, me]), min_s=FLOOR)
        np.testing.assert_allclose(vp.vector, me, atol=1e-6)
        self.assertEqual(vp.seconds, 60)

    def test_no_window_is_left_out_when_half_of_them_disagree_or_there_are_two(self):
        me, them = [1.0, 0.0], [0.0, 1.0]
        for seconds, vectors in ((40, [me, them, me, them]), (20, [me, them])):
            with self.subTest(seconds=seconds):
                vp = embed.voiceprint(self.wav, [(0, seconds)], RecordingModel(vectors), min_s=FLOOR)
                np.testing.assert_allclose(vp.vector, np.array([1, 1]) / np.sqrt(2), atol=1e-6)

    def test_longest_spans_first_up_to_sixty_seconds_in_ten_second_windows(self):
        model = RecordingModel()
        vp = embed.voiceprint(self.wav, [(0, 10), (20, 50), (60, 100)], model, min_s=FLOOR)
        self.assertEqual(vp.seconds, 60.0)
        heard = [s for call in model.calls for s in seconds_in(call)]
        self.assertEqual(heard, list(range(60, 100)) + list(range(20, 40)))
        self.assertEqual([len(c) for c in model.calls], [10 * RATE] * 6)

    def test_a_last_window_under_two_seconds_is_dropped_unless_alone(self):
        model = RecordingModel()
        embed.voiceprint(self.wav, [(0, 21.5)], model, min_s=FLOOR)
        self.assertEqual([len(c) / RATE for c in model.calls], [10.0, 10.0])
        model = RecordingModel()
        embed.voiceprint(self.wav, [(0, 1.5)], model, min_s=FLOOR)
        self.assertEqual([len(c) / RATE for c in model.calls], [1.5])

    def test_the_print_is_the_unit_mean_of_the_window_embeddings(self):
        model = RecordingModel(vectors=[[1, 0], [0, 1]])
        vp = embed.voiceprint(self.wav, [(0, 20)], model, min_s=FLOOR)
        np.testing.assert_allclose(vp.vector, [2 ** -0.5, 2 ** -0.5], rtol=1e-5)
        self.assertEqual(vp.model, "test-model")

    def test_too_little_speech_gives_none(self):
        self.assertIsNone(embed.voiceprint(self.wav, [(0, 0.5), (3, 3.4)], RecordingModel(), min_s=FLOOR))
        self.assertIsNone(embed.voiceprint(self.wav, [(0, 25)], RecordingModel(), min_s=30))
        self.assertEqual(embed.voiceprint(self.wav, [(0, 35)], RecordingModel(), min_s=30).seconds, 35)

    def test_the_floor_is_always_the_callers(self):
        # A stored voiceprint's floor (30 s) is not the piece floor (1 s): no default.
        self.assertIs(inspect.signature(embed.voiceprint).parameters["min_s"].default,
                      inspect.Parameter.empty)

    def test_the_seconds_are_those_read_not_those_asked_for(self):
        # The file holds 100 s: a span asked past its end reads only what is there.
        self.assertIsNone(embed.voiceprint(self.wav, [(80, 120)], RecordingModel(), min_s=30))
        self.assertEqual(embed.voiceprint(self.wav, [(80, 120)], RecordingModel(), min_s=10).seconds, 20)


class PieceVoiceprintTests(unittest.TestCase):
    def test_each_speaker_from_its_solo_speech_in_the_piece(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pcm = second_wav(Path(tmp.name) / "p.wav", 60)
        # The piece starts at 600 s of the recording; turns are in recording time.
        turns = [(600.0, 620.0, 0), (615.0, 640.0, 1), (640.0, 640.8, 0), (645.0, 645.3, 2)]
        model = RecordingModel()
        prints = embed.piece_voiceprints(pcm, 600.0, turns, model)
        self.assertEqual(sorted(prints), [0, 1])          # speaker 2: 0.3 s, dropped
        self.assertAlmostEqual(prints[0].seconds, 15.8)  # 600-615 and 640-640.8
        self.assertEqual(prints[1].seconds, 20.0)        # 620-640
        heard = [s for call in model.calls for s in seconds_in(call)]
        self.assertEqual(heard, list(range(0, 15)) + [40] + list(range(20, 40)))

    def test_the_seconds_are_those_in_the_piece_not_those_asked_for(self):
        pcm = np.zeros(60 * RATE, np.float32)   # 600-660 s of the recording
        turns = [(650.0, 659.0, 0), (659.5, 661.5, 1), (662.0, 680.0, 0)]
        prints = embed.piece_voiceprints(pcm, 600.0, turns, RecordingModel())
        self.assertEqual(sorted(prints), [0])   # speaker 1: 0.5 s in the piece, under the floor
        self.assertEqual(prints[0].seconds, 9.0)

    def test_a_speaker_needs_one_second_of_solo_speech(self):
        pcm = np.zeros(60 * RATE, np.float32)
        prints = embed.piece_voiceprints(pcm, 0.0, [(0.0, 0.9, 0), (2.0, 3.0, 1)], RecordingModel())
        self.assertEqual(sorted(prints), [1])


if __name__ == "__main__":
    unittest.main()

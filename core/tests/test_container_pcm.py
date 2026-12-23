"""The pendant decoder the app uses gives the frozen reference's bytes and figures (A-7)."""
from __future__ import annotations

import random
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.audio_store import convert
from escuchito_core.capture import container_pcm, opus_decoder
from escuchito_core.pipeline import offline_media

FIXTURE = Path(__file__).parent / "fixtures" / "synthetic-fs320.omiopus"


class Pcm:
    """A stand-in frame decoder: seeded PCM, a bad frame now and then, both extremes."""

    sample_rate = 16000

    def __init__(self):
        self.random = random.Random(7)

    def decode(self, frame):
        if self.random.random() < 0.1:
            return None
        n = self.random.choice([0, 1, 160, 320])
        return struct.pack(f"<{n}h", *[self.random.choice([-32768, 32767, 0, self.random.randint(-3000, 3000)])
                                       for _ in range(n)])


class SameAsTheReferenceTests(unittest.TestCase):
    def assertSame(self, path, make=lambda: None):
        pcm, stats = container_pcm.decode_container(path, make())
        want_pcm, want = opus_decoder.decode_container(path, make())
        self.assertEqual(pcm, want_pcm)
        self.assertEqual(stats, want)   # every field, the energy included
        self.assertEqual((stats.duration_s, stats.rms), (want.duration_s, want.rms))
        return stats

    def test_the_golden_container(self):
        self.assertGreater(self.assertSame(FIXTURE).frames_ok, 0)

    def test_bad_frames_extremes_and_block_edges(self):
        for block in (1, 333, 1 << 20):
            with self.subTest(block=block), mock.patch.object(container_pcm, "_BLOCK", block):
                stats = self.assertSame(FIXTURE, Pcm)
                self.assertGreater(stats.frames_bad, 0)
                self.assertEqual(stats.peak, 32768)

    def test_a_container_with_nothing_to_decode(self):
        class Bad:
            sample_rate = 16000

            def decode(self, frame):
                return None
        stats = self.assertSame(FIXTURE, Bad)
        self.assertEqual((stats.samples, stats.peak, stats.rms), (0, 0, 0.0))

    def test_an_unsupported_codec_is_refused_the_same_way(self):
        with mock.patch.object(opus_decoder.protocol, "SUPPORTED_CODEC_IDS", frozenset()):
            for decode in (container_pcm.decode_container, opus_decoder.decode_container):
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    decode(FIXTURE)

    def test_transcription_and_keeping_both_use_it(self):
        self.assertIs(offline_media.decode_container, container_pcm.decode_container)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(opus_decoder, "decode_container", side_effect=AssertionError("the slow one")):
            convert._decode_container(FIXTURE, Path(tmp) / "a.wav")
            self.assertTrue((Path(tmp) / "a.wav").stat().st_size > 44)


if __name__ == "__main__":
    unittest.main()

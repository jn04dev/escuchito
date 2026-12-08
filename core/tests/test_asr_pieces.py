"""Pieces of at most 10 minutes, cut at a pause (ENG-11), lane L05.

``pieces.plan`` is pure: it takes the file's length in samples and one loudness level
(RMS, full scale 1.0) per half second. ``pieces.read`` reads a WAV and yields the pieces.
Cut points below are worked by hand from the levels each test builds.
"""
import random
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from escuchito_core.asr import pieces

RATE = 16000
LOUD, QUIET = 0.1, 0.0


def levels(seconds, quiet=(), dips=()):
    """One level per half second: LOUD, with QUIET over each (start_s, end_s) in ``quiet``
    and a given level over each (start_s, end_s, level) in ``dips``."""
    out = [LOUD] * int(seconds * 2)
    for a, b in quiet:
        out[int(a * 2):int(b * 2)] = [QUIET] * (int(b * 2) - int(a * 2))
    for a, b, level in dips:
        out[int(a * 2):int(b * 2)] = [level] * (int(b * 2) - int(a * 2))
    return out


def frames(seconds):
    return int(round(seconds * RATE))


class PlanTest(unittest.TestCase):
    def test_ten_minutes_or_less_is_one_piece(self):
        self.assertEqual(pieces.plan(frames(30), levels(30)), [(0, frames(30))])
        self.assertEqual(pieces.plan(frames(600), levels(600)), [(0, frames(600))])

    def test_an_empty_file_has_no_piece(self):
        self.assertEqual(pieces.plan(0, []), [])

    def test_each_cut_falls_in_the_middle_of_a_pause_in_the_last_minute_before_the_limit(self):
        total = 1500
        lv = levels(total, quiet=[(560.0, 562.0), (1130.0, 1130.5)])
        self.assertEqual(pieces.plan(frames(total), lv),
                         [(0, frames(561.0)), (frames(561.0), frames(1130.25)), (frames(1130.25), frames(1500))])

    def test_the_longest_pause_wins_and_the_later_one_on_a_tie(self):
        lv = levels(700, quiet=[(545.0, 546.0), (570.0, 571.5), (590.0, 590.5)])
        self.assertEqual(pieces.plan(frames(700), lv)[0], (0, frames(570.75)))
        lv = levels(700, quiet=[(545.0, 546.0), (590.0, 591.0)])
        self.assertEqual(pieces.plan(frames(700), lv)[0], (0, frames(590.5)))

    def test_with_no_pause_the_cut_is_the_quietest_half_second_of_the_last_minute(self):
        """A noisy recording never drops below the pause floor; a pause earlier than the last
        minute does not count."""
        lv = levels(700, quiet=[(300.0, 310.0)], dips=[(560.0, 560.5, 0.05), (580.5, 581.0, 0.03)])
        self.assertEqual(pieces.plan(frames(700), lv)[0], (0, frames(580.75)))

    def test_pieces_cover_the_file_end_to_end_and_none_is_over_ten_minutes(self):
        rng = random.Random(7)
        for total in (600.5, 1199.0, 1800.0, 10800.0, 4321.75):
            lv = [rng.choice((0.0, 0.004, 0.02, 0.1, 0.3)) for _ in range(int(total * 2) + 1)]
            cuts = pieces.plan(frames(total), lv)
            self.assertEqual(cuts[0][0], 0)
            self.assertEqual(cuts[-1][1], frames(total))
            for (a, b), (c, _) in zip(cuts, cuts[1:]):
                self.assertEqual(b, c)
            self.assertTrue(all(0 < b - a <= frames(600) for a, b in cuts), (total, cuts))


def write_wav(path: Path, seconds: float, silent=()):
    """A 16 kHz mono PCM16 WAV of a 440 Hz tone at 0.3, silent over each (start_s, end_s)."""
    t = np.arange(frames(seconds)) / RATE
    pcm = (0.3 * 32767 * np.sin(2 * np.pi * 440 * t)).astype(np.int16)
    for a, b in silent:
        pcm[frames(a):frames(b)] = 0
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    return pcm


class ReadTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_a_long_wav_is_read_as_pieces_with_their_offsets(self):
        pcm = write_wav(self.dir / "a.wav", 900, silent=[(570.0, 572.0)])
        got = [(p.offset_s, len(p.samples), p.samples.dtype) for p in pieces.read(self.dir / "a.wav")]
        self.assertEqual(got, [(0.0, frames(571.0), np.float32), (571.0, frames(329.0), np.float32)])
        self.assertEqual(pieces.cuts(self.dir / "a.wav"), [(0, frames(571.0)), (frames(571.0), frames(900.0))])
        second = next(p for p in pieces.read(self.dir / "a.wav") if p.offset_s)
        np.testing.assert_allclose(second.samples[frames(1.0):frames(1.0) + 50],
                                   pcm[frames(572.0):frames(572.0) + 50] / 32768.0, rtol=0, atol=1e-7)

    def test_a_short_wav_is_one_piece_scaled_to_full_scale_one(self):
        pcm = write_wav(self.dir / "b.wav", 2.0)
        (only,) = list(pieces.read(self.dir / "b.wav"))
        self.assertEqual(only.offset_s, 0.0)
        self.assertAlmostEqual(float(np.max(only.samples)), pcm.max() / 32768.0, places=6)

    def test_an_empty_wav_has_no_piece(self):
        write_wav(self.dir / "c.wav", 0.0)
        self.assertEqual(list(pieces.read(self.dir / "c.wav")), [])

    def test_a_wav_in_another_format_is_refused(self):
        with wave.open(str(self.dir / "d.wav"), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(b"\x00\x00" * 200)
        with self.assertRaises(ValueError):
            list(pieces.read(self.dir / "d.wav"))


if __name__ == "__main__":
    unittest.main()

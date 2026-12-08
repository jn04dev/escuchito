"""Streaming resampler tests (plan task 18, Slice A unit 2).

The load-bearing assertion is EQUALITY WITH ``scipy.signal.resample_poly``, not
"the tone survived". A streaming resampler that resamples each block independently
still passes a tone test while leaving a filter transient at every block boundary --
a faint click every ~21 ms. Only sample-for-sample equality against the single-shot
call rules that out.

The filter is designed in numpy (REM-5); scipy is a test-only dependency here, the
reference both the design and the output are held to (``tests._resample_reference``
holds the tolerance and why it is that number).
"""
import math
import random
import subprocess
import sys
import unittest
from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

from escuchito_core.capture.resample import (
    StreamingResampler,
    expected_output_frames,
    kaiser_lowpass,
)
from tests._resample_reference import (
    DEVICE_RATES,
    TOLERANCE,
    assert_matches,
    reference_resampler,
    resample_poly_design,
    scipy_lowpass,
    stream,
)

TARGET = 16000


def _signal(n, rate, dtype=np.float32):
    """A deterministic multi-tone signal with content near the anti-alias edge, so a
    mishandled filter state shows up rather than hiding under a pure low tone."""
    t = np.arange(n, dtype=np.float64) / rate
    sig = (
        0.5 * np.sin(2 * np.pi * 440.0 * t)
        + 0.3 * np.sin(2 * np.pi * 3000.0 * t)
        + 0.15 * np.sin(2 * np.pi * 7200.0 * t)
    )
    return sig.astype(dtype)


def _stream(resampler, signal, block):
    out = [resampler.process(signal[i:i + block]) for i in range(0, signal.size, block)]
    out.append(resampler.flush())
    return np.concatenate(out) if out else np.zeros(0, dtype=np.float32)


class EqualityWithResamplePolyTests(unittest.TestCase):
    def assert_matches_single_shot(self, native_rate, n_in, block, dtype=np.float32):
        signal = _signal(n_in, native_rate, dtype)
        expected = resample_poly(signal, TARGET // np.gcd(TARGET, native_rate),
                                 native_rate // np.gcd(TARGET, native_rate))
        got = _stream(StreamingResampler(native_rate, TARGET, dtype), signal, block)
        self.assertEqual(
            got.size, expected.size,
            f"length differs at {native_rate} Hz, block={block}",
        )
        np.testing.assert_allclose(got, expected, rtol=0, atol=2e-6)

    def test_48k_matches_single_shot(self):
        self.assert_matches_single_shot(48000, 48000, 1024)

    def test_44100_matches_single_shot(self):
        self.assert_matches_single_shot(44100, 44100, 1024)

    def test_block_size_does_not_change_the_result(self):
        # If block boundaries left a transient, each block size would produce a
        # DIFFERENT signal. Every one must equal the single-shot reference.
        for block in (1, 7, 128, 1024, 4096, 50000):
            with self.subTest(block=block):
                self.assert_matches_single_shot(48000, 50000, block)

    def test_odd_ratio_matches_single_shot(self):
        # 32 kHz -> 16 kHz is a clean /2; 22050 exercises a different up/down pair.
        for rate in (32000, 22050, 8000, 96000):
            with self.subTest(rate=rate):
                self.assert_matches_single_shot(rate, 30000, 1024)

    def test_float64_matches_single_shot(self):
        self.assert_matches_single_shot(48000, 20000, 512, dtype=np.float64)

    def test_ragged_final_block_matches(self):
        # The last block is almost never a whole multiple of the block size.
        self.assert_matches_single_shot(48000, 48000 + 137, 1024)

    def test_16k_passthrough_is_identity(self):
        signal = _signal(4096, TARGET)
        got = _stream(StreamingResampler(TARGET, TARGET), signal, 512)
        np.testing.assert_array_equal(got, signal)


class NumpyDesignEqualsFirwinTests(unittest.TestCase):
    """REM-5: the numpy design equals ``scipy.signal.firwin``, tap for tap."""

    def assert_design_matches(self, numtaps, cutoff, beta):
        got = kaiser_lowpass(numtaps, cutoff, beta)
        want = scipy_lowpass(numtaps, cutoff, beta)
        self.assertEqual(got.shape, want.shape)
        self.assertEqual(got.dtype, np.float64)
        err = float(np.max(np.abs(got - want)))
        self.assertLessEqual(
            err, TOLERANCE,
            f"numtaps={numtaps} cutoff={cutoff!r} beta={beta!r}: max |tap diff| {err:.3e}",
        )

    def test_every_design_the_resampler_uses(self):
        for rate in DEVICE_RATES:
            if rate == TARGET:
                continue  # the passthrough designs no filter
            with self.subTest(rate=rate):
                self.assert_design_matches(*resample_poly_design(rate))

    def test_a_generated_spread_around_them(self):
        # Every max_rate up to 64, then a random spread to 2000 (an 11025 Hz device is
        # 640). Around each: an even length, a nudged cutoff, other Kaiser betas (past 8
        # the Bessel function takes its second branch), and a random design.
        rng = np.random.default_rng(20261119)
        max_rates = list(range(2, 65)) + [int(r) for r in rng.integers(65, 2001, 24)]
        for max_rate in max_rates:
            numtaps, cutoff = 20 * max_rate + 1, 1.0 / max_rate
            for n, fc, beta in (
                (numtaps - 1, cutoff, 5.0),
                (numtaps + 2, cutoff * (1 + 1e-3), 5.0),
                (numtaps, cutoff, float(rng.uniform(4.0, 6.0))),
                (numtaps, cutoff, float(rng.uniform(0.0, 14.0))),
                (int(rng.integers(1, 4001)), float(rng.uniform(1e-3, 0.999)),
                 float(rng.uniform(0.0, 14.0))),
            ):
                with self.subTest(max_rate=max_rate, numtaps=n, cutoff=fc, beta=beta):
                    self.assert_design_matches(n, fc, beta)


def _synthetic(rate, n):
    """Named synthetic signals of ``n`` samples at ``rate``, each within full scale."""
    t = np.arange(n, dtype=np.float64) / rate
    span = max(n / rate, 1.0 / rate)
    nyquist = rate / 2.0
    return {
        "tone": 0.9 * np.sin(2 * np.pi * min(7900.0, 0.45 * rate) * t),
        "chirp": np.sin(2 * np.pi * (20.0 * t + (nyquist - 20.0) * t * t / (2 * span))),
        "noise": np.random.default_rng(rate + n).uniform(-1.0, 1.0, n),
        "silence": np.zeros(n),
        "full-scale square": np.where(np.sin(2 * np.pi * 997.0 * t) >= 0, 1.0, -1.0),
    }


class NumpyDesignOutputTests(unittest.TestCase):
    """The resampler, numpy-designed, gives 5a743e6's scipy-designed output."""

    def assert_same_output(self, rate, n, block, dtype):
        for kind, signal in _synthetic(rate, n).items():
            x = signal.astype(dtype)
            peak = float(np.max(np.abs(x))) if n else 0.0
            got = stream(StreamingResampler(rate, TARGET, dtype), x, block)
            want = stream(reference_resampler(rate, dtype), x, block)
            what = f"{kind} at {rate} Hz, n={n}, block={block}, {np.dtype(dtype).name}"
            assert_matches(self, got, want, peak, what)

    def test_every_device_rate_both_dtypes(self):
        for rate in DEVICE_RATES:
            for dtype in (np.float32, np.float64):
                with self.subTest(rate=rate, dtype=np.dtype(dtype).name):
                    self.assert_same_output(rate, rate // 4 + 1, 1024, dtype)

    def test_edge_lengths(self):
        # Empty, one sample, primes, and lengths either side of one filter window
        # (the first output whose input the stream end cuts short).
        for rate in (8000, 44100, 48000):
            lb = StreamingResampler(rate)._lb
            for n in (0, 1, 2, 3, 61, 127, lb - 1, lb, lb + 1, 2 * lb + 1):
                for block in (1, 7, max(n, 1)):
                    with self.subTest(rate=rate, n=n, block=block):
                        self.assert_same_output(rate, n, block, np.float32)


class NoScipyInTheAppTests(unittest.TestCase):
    def test_a_run_of_the_resampler_loads_no_scipy(self):
        # REM-5. A fresh interpreter, because this test process has loaded scipy itself.
        # It builds, processes and flushes, so an import made only at run time is seen too.
        code = (
            "import sys, numpy as np; "
            "from escuchito_core.capture.resample import StreamingResampler; "
            "r = StreamingResampler(48000); r.process(np.ones(4800, dtype=np.float32)); r.flush(); "
            "print(sorted(m for m in sys.modules if m.split('.')[0] == 'scipy'))"
        )
        done = subprocess.run(
            [sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "[]")


class OutputLengthTests(unittest.TestCase):
    def test_output_length_matches_the_declared_formula(self):
        for rate, n_in in ((48000, 48000), (44100, 44100), (48000, 12345)):
            with self.subTest(rate=rate, n_in=n_in):
                got = _stream(StreamingResampler(rate), _signal(n_in, rate), 1024)
                self.assertEqual(got.size, expected_output_frames(n_in, rate))

    def test_empty_stream_produces_nothing(self):
        r = StreamingResampler(48000)
        self.assertEqual(r.process(np.zeros(0, dtype=np.float32)).size, 0)
        self.assertEqual(r.flush().size, 0)
        self.assertEqual(r.output_frames, 0)

    def test_counters_track_both_sides(self):
        r = StreamingResampler(48000)
        signal = _signal(48000, 48000)
        out = _stream(r, signal, 1024)
        self.assertEqual(r.input_frames, signal.size)
        self.assertEqual(r.output_frames, out.size)


class MemoryTests(unittest.TestCase):
    def test_retained_input_does_not_grow_with_stream_length(self):
        # The entire point of the class: peak memory must stop scaling with recording
        # duration. Reverting to accumulate-then-resample fails this.
        r = StreamingResampler(48000)
        block = _signal(1024, 48000)
        r.process(block)
        after_first = r._x.size
        for _ in range(400):  # ~8.5 s of audio at 48 kHz
            r.process(block)
        self.assertLessEqual(r._x.size, after_first + r._lb)


class GuardTests(unittest.TestCase):
    def test_process_after_flush_raises(self):
        r = StreamingResampler(48000)
        r.flush()
        with self.assertRaises(RuntimeError):
            r.process(np.zeros(16, dtype=np.float32))

    def test_double_flush_raises(self):
        r = StreamingResampler(48000)
        r.flush()
        with self.assertRaises(RuntimeError):
            r.flush()

    def test_rejects_nonpositive_rates(self):
        with self.assertRaises(ValueError):
            StreamingResampler(0)
        with self.assertRaises(ValueError):
            StreamingResampler(48000, 0)


class KaiserLowpassInputTests(unittest.TestCase):
    """A seeded sweep of generated inputs (L07 row 5): ``kaiser_lowpass`` refuses with
    ``ValueError`` exactly the inputs this oracle calls invalid, and gives finite taps of
    unit DC gain for every other. The oracle is ``firwin``'s domain, written out here: a
    whole number of taps of at least 1, a cutoff strictly between 0 and 1 (a fraction of
    Nyquist), and a finite Kaiser beta of at least 0."""

    NUMTAPS = (-3, -1, 0, 1, 2, 3, 7, 64, 101, 1.0, 3.5, True, np.int64(5), np.float64(5))
    CUTOFFS = (-0.5, 0.0, 1e-9, 0.25, 0.5, 0.999, 1.0, 1.5, np.float32(0.3),
               float("nan"), float("inf"), float("-inf"))
    BETAS = (-1.0, 0.0, 5.0, 14.0, float("nan"), float("inf"))

    @staticmethod
    def valid(numtaps, cutoff, beta):
        whole = isinstance(numtaps, (int, np.integer)) and not isinstance(numtaps, bool)
        return whole and numtaps >= 1 and 0 < cutoff < 1 and math.isfinite(beta) and beta >= 0

    def test_refuses_exactly_the_inputs_outside_firwins_domain(self):
        seeds = (0, 1, 2, random.SystemRandom().randrange(2 ** 32))
        for seed in seeds:
            rng = random.Random(seed)
            for n in range(300):
                numtaps = rng.choice(self.NUMTAPS)
                cutoff = rng.choice(self.CUTOFFS + (rng.uniform(-0.5, 1.5),))
                beta = rng.choice(self.BETAS + (rng.uniform(-2.0, 30.0),))
                with self.subTest(seed=seed, n=n, numtaps=numtaps, cutoff=cutoff, beta=beta):
                    if self.valid(numtaps, cutoff, beta):
                        taps = kaiser_lowpass(numtaps, cutoff, beta)
                        self.assertEqual(taps.shape, (numtaps,))
                        self.assertTrue(np.all(np.isfinite(taps)))
                        self.assertAlmostEqual(float(np.sum(taps)), 1.0, places=9)
                    else:
                        with self.assertRaises(ValueError):
                            kaiser_lowpass(numtaps, cutoff, beta)


if __name__ == "__main__":
    unittest.main()

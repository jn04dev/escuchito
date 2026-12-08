"""The scipy reference the numpy resampler is held to (REM-5, lane L07).

From L07 on, scipy is a test-only dependency: the app's resampler designs its
anti-alias filter in numpy (``capture.resample.kaiser_lowpass``), and the helpers here
rebuild the scipy design that ``5a743e6`` shipped, so the tests can hold the two equal.
``test_resample`` and ``test_resample_sweep`` share them, so both judge by one tolerance.

THE TOLERANCE. ``TOLERANCE`` bounds two things, both as a fraction of full scale:

* a filter tap: the filter has unit gain at DC (its taps sum to 1), so a tap's error is
  already a fraction of full scale;
* a resampled sample: as a fraction of the input's peak, because the resampler is
  linear, so an input at peak ``A`` carries at most ``A`` times the error (silence must
  come out exactly equal).

WHY 1e-14. The numpy design evaluates ``firwin``'s own formula step for step in float64.
The one difference is the Bessel function inside the Kaiser window (numpy's ``i0``
against scipy's compiled one), so the two agree to a few float64 roundings, each about
1.1e-16 at full scale. Measured on Apple Silicon macOS (numpy 2.4.6, scipy
1.18.0) over 11 million taps: at most 3.3e-16 on a tap and 8.9e-16 on a float64 output.
1e-14 leaves ten times that. It is also far below anything the app keeps: float32, the
dtype the app resamples in, resolves 6e-8 at full scale and the PCM16 it writes 3e-5.
So for float32 the tolerance asks for the same filter and the same output bit for bit,
which is what that measurement found: none of the 11 million float32 taps differed.
"""
from __future__ import annotations

import math
from unittest import mock

import numpy as np
from scipy.signal import firwin

from escuchito_core.capture import resample

TARGET = resample.TARGET_RATE

TOLERANCE = 1e-14

# The input rates audio devices report (CoreAudio's standard set). The resampler takes
# any positive rate; these are the ones a Mac's microphones actually hand it.
DEVICE_RATES = (
    8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000,
    88200, 96000, 176400, 192000, 352800, 384000,
)


def resample_poly_design(native_rate: int, target_rate: int = TARGET):
    """``(numtaps, cutoff, beta)`` of the filter ``scipy.signal.resample_poly`` designs.

    From scipy's own algorithm: ``max_rate = max(up, down)``, cutoff ``1 / max_rate``,
    ``2 * 10 * max_rate + 1`` taps, and its default window ``("kaiser", 5.0)``.
    """
    g = math.gcd(native_rate, target_rate)
    max_rate = max(target_rate // g, native_rate // g)
    return 2 * 10 * max_rate + 1, 1.0 / max_rate, 5.0


def scipy_lowpass(numtaps: int, cutoff: float, beta: float) -> np.ndarray:
    """The design ``5a743e6`` made: ``firwin`` with a Kaiser window."""
    return firwin(numtaps, cutoff, window=("kaiser", beta))


def reference_resampler(native_rate: int, dtype=np.float32):
    """``5a743e6``'s resampler: this streaming code with scipy's design.

    The design is asked for exactly the filter ``resample_poly`` designs for this rate,
    so a resampler that changed what it asks for fails here rather than being matched
    by a reference that changed with it.
    """
    want = resample_poly_design(native_rate)

    def design(numtaps, cutoff, beta):
        if (numtaps, cutoff, beta) != want:
            raise AssertionError(
                f"at {native_rate} Hz the resampler asked for {(numtaps, cutoff, beta)}; "
                f"resample_poly designs {want}"
            )
        return scipy_lowpass(numtaps, cutoff, beta)

    with mock.patch.object(resample, "kaiser_lowpass", design):
        return resample.StreamingResampler(native_rate, TARGET, dtype)


def stream(resampler, signal: np.ndarray, block: int) -> np.ndarray:
    """Feed ``signal`` in ``block``-sized pieces, flush, and join the output."""
    out = [resampler.process(signal[i:i + block]) for i in range(0, signal.size, block)]
    out.append(resampler.flush())
    return np.concatenate(out)


def assert_matches(testcase, got: np.ndarray, want: np.ndarray, peak: float, what: str):
    """``got`` equals ``want`` in length and dtype, and within ``TOLERANCE * peak``."""
    testcase.assertEqual(got.size, want.size, f"{what}: length {got.size} != {want.size}")
    testcase.assertEqual(got.dtype, want.dtype, f"{what}: dtype")
    if not got.size:
        return
    err = float(np.max(np.abs(got.astype(np.float64) - want.astype(np.float64))))
    bound = TOLERANCE * peak
    testcase.assertLessEqual(err, bound, f"{what}: max |diff| {err:.3e} > {bound:.3e}")

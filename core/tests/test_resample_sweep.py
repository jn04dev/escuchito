"""Differential sweep: the numpy-designed resampler against 5a743e6's scipy one (L07).

The coordinator's rule that rule code gets a generative sweep, adapted to a numerical
rule: generated inputs run through this resampler and through 5a743e6's, and any output
outside ``TOLERANCE`` (``tests._resample_reference`` says why it is that number), or of
a length other than ``expected_output_frames``, fails.

Inputs: rates (the device rates, and random rates whose filter stays at or under 40,001
taps), lengths (0 to 3, odd, prime, either side of one filter window, 1 to 2 seconds),
kinds (tone, chirp, noise, silence, full-scale square, impulse, DC), amplitudes (full
scale down to 1e-6), both dtypes, and block sizes from 1 sample to the whole signal.

Seeds: the pinned ones plus one fresh seed every run. A failure names its seed and case;
``ESCUCHITO_RESAMPLE_SWEEP_SEED=<n>`` replays seed ``n`` as the fresh one.

The base: by default ``reference_resampler``, this streaming code with scipy's ``firwin``
as the design, which is 5a743e6's resampler while the streaming code is unchanged (the
``resample_poly`` tests in ``test_resample`` hold that). The lane's done-check sets
``ESCUCHITO_RESAMPLE_BASE`` to 5a743e6's own ``capture/resample.py``, so the sweep runs
against that file itself.
"""
import hashlib
import importlib.util
import math
import os
import secrets
import sys
import unittest
from pathlib import Path

import numpy as np
import scipy.signal

from escuchito_core.capture.resample import StreamingResampler, expected_output_frames
from tests._resample_reference import (
    DEVICE_RATES,
    TARGET,
    assert_matches,
    reference_resampler,
    stream,
)

PINNED_SEEDS = (0, 1, 25, 5743, 20261119)
CASES_PER_SEED = 30

KINDS = ("tone", "chirp", "noise", "silence", "full-scale square", "impulse", "dc")
AMPLITUDES = (1.0, 0.5, 1e-3, 1e-6)

# A rate g * k, with g a divisor of 16000 of at least 8 and k at most 2000, has up and
# down both at most 2000, so its filter has at most 40,001 taps.
_DIVISORS = tuple(d for d in range(8, TARGET + 1) if TARGET % d == 0)


def _base():
    """``(description, factory(rate, dtype))`` of the resampler the head is judged by."""
    path = os.environ.get("ESCUCHITO_RESAMPLE_BASE")
    if not path:
        return "reference_resampler (this streaming code, scipy's firwin)", reference_resampler
    sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    spec = importlib.util.spec_from_file_location("_resample_base", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if getattr(module, "firwin", None) is not scipy.signal.firwin:
        raise AssertionError(f"{path} does not design with scipy's firwin")
    return f"{path} (sha256 {sha})", (
        lambda rate, dtype: module.StreamingResampler(rate, TARGET, dtype)
    )


def _fresh_seed() -> int:
    replay = os.environ.get("ESCUCHITO_RESAMPLE_SWEEP_SEED")
    return int(replay) if replay else secrets.randbits(32)


def _rate(rng) -> int:
    if rng.random() < 0.6:
        return int(rng.choice(DEVICE_RATES))
    g = int(rng.choice(_DIVISORS))
    return g * int(rng.integers(-(-4000 // g), min(2000, 400_000 // g) + 1))


def _prime_at_or_above(n: int) -> int:
    while n < 2 or any(n % d == 0 for d in range(2, math.isqrt(n) + 1)):
        n += 1
    return n


def _length(rng, rate: int) -> int:
    lb = StreamingResampler(rate)._lb  # one filter window, in input samples
    pick = int(rng.integers(0, 6))
    if pick == 0:
        return int(rng.integers(0, 4))
    if pick == 1:
        return 2 * int(rng.integers(0, 2000)) + 1
    if pick == 2:
        return _prime_at_or_above(int(rng.integers(2, 20_000)))
    if pick == 3:
        return max(0, lb + int(rng.integers(-2, 3)))
    if pick == 4:
        return int(rng.integers(0, 4 * lb + 2))
    return int(rng.integers(rate, 2 * rate + 1))


def _signal(rng, kind: str, n: int, rate: int, amplitude: float) -> np.ndarray:
    t = np.arange(n, dtype=np.float64) / rate
    nyquist = rate / 2.0
    if kind == "tone":
        x = np.sin(2 * np.pi * rng.uniform(0.0, nyquist) * t + rng.uniform(0.0, 2 * np.pi))
    elif kind == "chirp":
        f0, f1 = sorted(rng.uniform(0.0, nyquist, 2))
        span = max(n / rate, 1.0 / rate)
        x = np.sin(2 * np.pi * (f0 * t + (f1 - f0) * t * t / (2 * span)))
    elif kind == "noise":
        x = rng.uniform(-1.0, 1.0, n)
    elif kind == "full-scale square":
        x = np.where(np.sin(2 * np.pi * rng.uniform(20.0, nyquist) * t) >= 0, 1.0, -1.0)
    elif kind == "impulse":
        x = np.zeros(n)
        if n:
            x[int(rng.integers(0, n))] = rng.choice((-1.0, 1.0))
    elif kind == "dc":
        x = np.full(n, rng.choice((-1.0, 1.0)))
    else:  # silence
        x = np.zeros(n)
    return amplitude * x


def _block(rng, n: int) -> int:
    choices = [7, 127, 1024, 4096, int(rng.integers(1, 8193))]
    if n <= 3000:
        choices.append(1)
    if n <= 50_000:  # one call's window matrix stays small
        choices.append(max(n, 1))
    return int(rng.choice(choices))


def _case(rng) -> dict:
    rate = _rate(rng)
    n = _length(rng, rate)
    kind = str(rng.choice(KINDS))
    amplitude = float(rng.choice(AMPLITUDES)) if rng.random() < 0.7 else float(rng.uniform())
    return {
        "rate": rate,
        "n": n,
        "kind": kind,
        "amplitude": 1.0 if kind == "full-scale square" else amplitude,
        "dtype": np.float32 if rng.random() < 0.7 else np.float64,
        "block": _block(rng, n),
    }


class DifferentialSweepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_name, factory = _base()
        cls.base_factory = staticmethod(factory)
        cls.fresh_seed = _fresh_seed()
        cls.seeds = PINNED_SEEDS + (cls.fresh_seed,)
        print(
            f"\nresample sweep: base {cls.base_name}; seeds {cls.seeds} "
            f"(fresh {cls.fresh_seed}), {CASES_PER_SEED} cases each",
            file=sys.stderr,
        )

    def test_head_matches_base_on_generated_inputs(self):
        for seed in self.seeds:
            rng = np.random.default_rng(seed)
            for index in range(CASES_PER_SEED):
                case = _case(rng)
                signal_rng = np.random.default_rng((seed, index))
                with self.subTest(seed=seed, case=index):
                    self._check(seed, index, case, signal_rng)

    def _check(self, seed, index, case, signal_rng):
        rate, n, dtype, block = case["rate"], case["n"], case["dtype"], case["block"]
        x = _signal(signal_rng, case["kind"], n, rate, case["amplitude"]).astype(dtype)
        peak = float(np.max(np.abs(x))) if n else 0.0
        what = (
            f"seed {seed} case {index}: {case['kind']} amplitude {case['amplitude']:.3g} "
            f"at {rate} Hz, n={n}, block={block}, {np.dtype(dtype).name}"
        )
        got = stream(StreamingResampler(rate, TARGET, dtype), x, block)
        want = stream(self.base_factory(rate, dtype), x, block)
        self.assertEqual(got.size, expected_output_frames(n, rate), what)
        assert_matches(self, got, want, peak, what)


if __name__ == "__main__":
    unittest.main()

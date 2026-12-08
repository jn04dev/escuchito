"""Streaming polyphase resampling to the 16 kHz ASR staging rate (plan task 18).

WHY THIS EXISTS. Task 13's capture buffer held ONE WHOLE SEGMENT of native-rate audio
in RAM and resampled it in a single shot at stage time. At the 30-minute rotation
interval and a 48 kHz device that is ~345 MB of float32 for a single healthy segment,
and the only thing standing between that and an OOM was a log warning asking the caller
to please rotate. Task 13 said so in its own docstring and named the durable fix: stop
holding the segment at all.

This is that fix. ``StreamingResampler`` consumes native-rate blocks as they arrive from
the capture callback and emits 16 kHz samples incrementally, holding only the filter's
input history -- a few thousand samples, independent of segment length. Peak memory
stops scaling with recording duration.

EXACTNESS IS THE WHOLE POINT, AND IT IS TESTED. A streaming resampler that merely
"sounds fine" is the classic version of this mistake: resampling each block
independently leaves a filter transient at every block boundary, which is a faint click
every ~21 ms that no unit test asserting "the tone is still there" would catch. So this
does not approximate the single-shot polyphase ``resample_poly`` -- it reproduces it. The
filter design, the pre-padding and the front trim are lifted from that function's
algorithm, and the test suite asserts sample-for-sample equality between a streamed
signal and the single-shot call over the same input, at several block sizes and both
common device rates. If a future library bump changes those internals, that test fails
loudly, which is the correct outcome: a silent change to the audio path is worse than a
broken build.

THE FILTER IS DESIGNED HERE, IN NUMPY (REM-5). ``kaiser_lowpass`` makes the same filter
as ``firwin`` with the window ``resample_poly`` uses, so the app needs numpy alone. The
library those two functions come from is now a test dependency only: the tests hold the
taps and the resampled output to it within a stated tolerance, which at the app's
float32 means the same bits.

HOW THE STREAMING WORKS. For output index ``m``, polyphase resampling needs input
samples ``x[jmax-Lb+1 .. jmax]`` where ``jmax = (m*down)//up`` and the taps come from
branch ``p = (m*down) % up`` of the filter. So an output is computable exactly when its
``jmax`` has arrived. Each call emits every output whose input has landed, then discards
input older than the next output can reach. Samples before the stream start and after
its end read as zero, which is precisely what ``upfirdn`` does at the edges, so the
first and last outputs match the single-shot result rather than merely resembling it.
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np

# The ASR path consumes 16 kHz mono PCM16; this is the staging contract for every
# capture source (mirrors mic.TARGET_RATE, kept here so this module stands alone).
TARGET_RATE = 16000

# resample_poly's default window is ("kaiser", 5.0).
_KAISER_BETA = 5.0


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def kaiser_lowpass(numtaps: int, cutoff: float, beta: float) -> np.ndarray:
    """A windowed-sinc low-pass FIR filter with a Kaiser window, in float64.

    The same design as ``firwin(numtaps, cutoff, window=("kaiser", beta))``, formula
    for formula: ``cutoff`` is a fraction of the Nyquist frequency, in (0, 1), and the
    taps are scaled to sum to 1 (unit gain at DC). Only the Bessel function inside the
    Kaiser window is a different implementation, so the taps agree to float64
    rounding; the tests hold them to the reference design within a stated tolerance.
    Inputs outside ``firwin``'s domain raise ``ValueError``.
    """
    if isinstance(numtaps, bool) or not isinstance(numtaps, (int, np.integer)) or numtaps < 1:
        raise ValueError(f"numtaps must be a whole number of at least 1, got {numtaps!r}")
    if not 0 < cutoff < 1 or not (math.isfinite(beta) and beta >= 0):
        raise ValueError(f"cutoff must lie in (0, 1) and beta be finite and at least 0, "
                         f"got cutoff={cutoff!r}, beta={beta!r}")
    m = np.arange(numtaps) - 0.5 * (numtaps - 1)
    h = cutoff * np.sinc(cutoff * m)
    h = h * np.kaiser(numtaps, beta)
    return h / np.sum(h)


class StreamingResampler:
    """Resample a native-rate mono float stream to ``target_rate``, incrementally.

    Feed blocks to :meth:`process` and call :meth:`flush` exactly once at the end to
    drain the filter tail. The concatenation of every returned array equals
    ``resample_poly(whole_input, up, down)`` sample for sample.

    Not thread-safe: the caller serialises access (the capture path owns one instance
    per segment and feeds it from the audio callback thread).
    """

    def __init__(
        self,
        native_rate: int,
        target_rate: int = TARGET_RATE,
        dtype=np.float32,
    ) -> None:
        if native_rate <= 0:
            raise ValueError(f"native_rate must be positive, got {native_rate}")
        if target_rate <= 0:
            raise ValueError(f"target_rate must be positive, got {target_rate}")
        self.native_rate = int(native_rate)
        self.target_rate = int(target_rate)
        self.dtype = np.dtype(dtype)

        g = math.gcd(self.target_rate, self.native_rate)
        self.up = self.target_rate // g
        self.down = self.native_rate // g
        self.passthrough = self.up == 1 and self.down == 1

        self._n_in = 0
        self._m_next = 0      # next FULL-convolution output index to compute
        self._emitted = 0     # outputs returned to the caller (after the front trim)
        self._flushed = False

        if self.passthrough:
            # Same rate in and out: resample_poly is the identity here and designing a
            # filter would only add its rounding. Matches mic.resample_to_16k's own
            # short circuit.
            self.n_pre_remove = 0
            self._lb = 0
            self._branches = np.zeros((0, 0), dtype=self.dtype)
            self._x = np.zeros(0, dtype=self.dtype)
            self._base = 0
            return

        # --- resample_poly's filter design, reproduced exactly -------------------
        max_rate = max(self.up, self.down)
        f_c = 1.0 / max_rate
        half_len = 10 * max_rate
        h = kaiser_lowpass(2 * half_len + 1, f_c, _KAISER_BETA)
        # Cast BEFORE the gain, in that order: resample_poly casts the designed filter
        # to the input dtype and only then multiplies by `up`, and float32 rounding is
        # not commutative across those two steps.
        h = np.asarray(h, dtype=self.dtype)
        h = h * self.up

        # Zero-pad the front so the output samples land at the centre, then drop the
        # resulting leading outputs. Both figures are independent of input length,
        # which is what makes the single-shot algorithm streamable at all.
        n_pre_pad = self.down - (half_len % self.down)
        self.n_pre_remove = (half_len + n_pre_pad) // self.down
        h = np.concatenate((np.zeros(n_pre_pad, dtype=self.dtype), h))

        # resample_poly also appends `n_post_pad` ZEROS sized from the total input
        # length. Zero taps change no output value, and this implementation reads
        # past-the-end input as zero directly, so the post-pad is unnecessary here --
        # its only job upstream is making upfirdn's output array long enough.
        remainder = (-h.size) % self.up
        if remainder:
            h = np.concatenate((h, np.zeros(remainder, dtype=self.dtype)))
        self._lb = h.size // self.up

        # branches[p] holds branch p REVERSED, so one output is a plain dot product
        # against the input window in natural order.
        self._branches = np.stack(
            [h[p::self.up][::-1] for p in range(self.up)]
        ).astype(self.dtype)

        # Input before the stream start reads as zero. Materialising that padding once
        # keeps every window slice in range, so the hot path needs no edge branch.
        self._x = np.zeros(self._lb - 1, dtype=self.dtype)
        self._base = -(self._lb - 1)

    # -- internals ---------------------------------------------------------------

    def _compute(self, m_first: int, m_last: int) -> np.ndarray:
        """Full-convolution outputs for indices ``[m_first, m_last]``."""
        if m_last < m_first:
            return np.zeros(0, dtype=self.dtype)
        ms = np.arange(m_first, m_last + 1, dtype=np.int64)
        pos = ms * self.down
        jmax = pos // self.up
        phase = pos % self.up
        starts = (jmax - self._lb + 1 - self._base).astype(np.int64)
        windows = np.lib.stride_tricks.sliding_window_view(self._x, self._lb)[starts]
        return np.einsum("ij,ij->i", windows, self._branches[phase]).astype(self.dtype)

    def _trim_history(self) -> None:
        """Drop input the next output can no longer reach."""
        jmax_next = (self._m_next * self.down) // self.up
        keep_from = jmax_next - self._lb + 1
        drop = keep_from - self._base
        if drop > 0:
            self._x = self._x[drop:]
            self._base += drop

    def _apply_front_trim(self, values: np.ndarray, m_first: int) -> np.ndarray:
        """Discard the leading outputs that exist only to centre the filter."""
        skip = self.n_pre_remove - m_first
        if skip <= 0:
            return values
        return values[skip:] if skip < values.size else np.zeros(0, dtype=self.dtype)

    # -- public API --------------------------------------------------------------

    def process(self, block: np.ndarray) -> np.ndarray:
        """Consume one native-rate block, returning whatever is now resolvable."""
        if self._flushed:
            raise RuntimeError("StreamingResampler.process called after flush()")
        samples = np.asarray(block, dtype=self.dtype).reshape(-1)
        self._n_in += int(samples.size)
        if self.passthrough:
            self._emitted += int(samples.size)
            return samples
        if samples.size:
            self._x = np.concatenate((self._x, samples))

        # Every output whose jmax has arrived: jmax(m) <= last_index.
        last_index = self._base + self._x.size - 1
        m_last = _ceil_div((last_index + 1) * self.up, self.down) - 1
        m_first = self._m_next
        if m_last < m_first:
            return np.zeros(0, dtype=self.dtype)
        values = self._compute(m_first, m_last)
        self._m_next = m_last + 1
        self._trim_history()
        out = self._apply_front_trim(values, m_first)
        self._emitted += int(out.size)
        return out

    def flush(self) -> np.ndarray:
        """Drain the filter tail. Call once; ``process`` is closed afterwards.

        The tail reads past-the-end input as zero, which is what makes the final
        samples identical to the single-shot call rather than a truncation of it.
        """
        if self._flushed:
            raise RuntimeError("StreamingResampler.flush called twice")
        self._flushed = True
        if self.passthrough:
            return np.zeros(0, dtype=self.dtype)

        n_out_total = _ceil_div(self._n_in * self.up, self.down)
        m_end = self.n_pre_remove + n_out_total  # exclusive
        if self._m_next >= m_end:
            return np.zeros(0, dtype=self.dtype)

        # Materialise the implicit zeros the last outputs read past the input end.
        jmax_end = ((m_end - 1) * self.down) // self.up
        shortfall = jmax_end - (self._base + self._x.size - 1)
        if shortfall > 0:
            self._x = np.concatenate(
                (self._x, np.zeros(shortfall, dtype=self.dtype))
            )
        m_first = self._m_next
        values = self._compute(m_first, m_end - 1)
        self._m_next = m_end
        out = self._apply_front_trim(values, m_first)
        self._emitted += int(out.size)
        return out

    @property
    def output_frames(self) -> int:
        """Output samples emitted so far."""
        return self._emitted

    @property
    def input_frames(self) -> int:
        """Native-rate samples consumed so far."""
        return self._n_in


def expected_output_frames(n_in: int, native_rate: int, target_rate: int = TARGET_RATE) -> int:
    """How many output samples a complete stream of ``n_in`` inputs yields.

    Same formula ``resample_poly`` uses for its output length, exposed so a caller can
    assert the streamed result is complete rather than trusting it.
    """
    g = math.gcd(target_rate, native_rate)
    return _ceil_div(n_in * (target_rate // g), native_rate // g)

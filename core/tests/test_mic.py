"""Mic capture DSP tests (plan task 13).

Everything here runs headless: no audio device is touched. The live
sounddevice glue (MicCaptureSource.start/stop) is deliberately not exercised;
the DSP path it delegates to (MicSegmentWriter + module helpers) is fully
covered by feeding synthesized audio. Stdlib unittest, no third-party runner.

Resampling correctness lives in test_resample.py, which pins the streaming
resampler sample-for-sample against scipy's single-shot resample_poly. This file
covers the writer around it: WAV format, incremental writing, level metering,
overflow surfacing and the per-segment lifecycle.
"""
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from escuchito_core.capture.mic import (
    MAX_SEGMENT_SECONDS,
    TARGET_RATE,
    InputDevice,
    MicCaptureSource,
    MicSegmentWriter,
    block_levels,
    downmix_to_mono,
    float_to_pcm16,
    stage_wav_16k_mono,
    status_indicates_overflow,
)
from escuchito_core.capture.resample import StreamingResampler


_TMPDIRS = []


def _writer(native_rate, on_level=None, max_seconds=MAX_SEGMENT_SECONDS):
    """A MicSegmentWriter writing to a throwaway path.

    The writer streams to a real WAV now, so every test needs a destination even when
    the file itself is not the subject. The temp directories are held for the process
    lifetime rather than per-test, because a writer may still hold the handle open.
    """
    tmp = tempfile.TemporaryDirectory()
    _TMPDIRS.append(tmp)
    return MicSegmentWriter(
        native_rate,
        Path(tmp.name) / "segment.wav",
        on_level=on_level,
        max_seconds=max_seconds,
    )


class _FakeStatus:
    """Stand-in for a sounddevice CallbackFlags object.

    Truthy iff any flag is set (matching PortAudio's CallbackFlags), and exposes the
    ``input_overflow`` attribute the overflow detector reads.
    """

    def __init__(self, input_overflow: bool = False):
        self.input_overflow = input_overflow

    def __bool__(self) -> bool:
        return bool(self.input_overflow)


def _tone(freq: float, rate: int, seconds: float = 1.0, amp: float = 1.0) -> np.ndarray:
    t = np.arange(int(rate * seconds)) / rate
    return amp * np.sin(2.0 * np.pi * freq * t)


def _dominant_hz(signal: np.ndarray, rate: int) -> float:
    spectrum = np.abs(np.fft.rfft(signal))
    freqs = np.fft.rfftfreq(len(signal), 1.0 / rate)
    return float(freqs[int(np.argmax(spectrum))])


def _band_peak(signal: np.ndarray, rate: int, lo: float, hi: float) -> float:
    spectrum = np.abs(np.fft.rfft(signal))
    freqs = np.fft.rfftfreq(len(signal), 1.0 / rate)
    mask = (freqs >= lo) & (freqs <= hi)
    return float(spectrum[mask].max()) if mask.any() else 0.0


class ResampleFidelityTests(unittest.TestCase):
    """440 Hz survives with no pitch shift and no aliasing image, at 48k and 44.1k.

    Driven through the STREAMING resampler in realistic blocks, because that is the
    production path now. Asserting anti-aliasing against a single-shot helper the
    daemon no longer calls would be testing a road not taken.
    """

    def _assert_clean_440(self, native_rate: int, alias_lo: float, alias_hi: float):
        # A strong out-of-band tone that WOULD fold into the 0-8 kHz band if the
        # decimation had no anti-aliasing filter, plus the 440 Hz reference.
        oob = 20000.0 if native_rate == 48000 else 15000.0
        signal = _tone(440.0, native_rate, 1.0, 0.7) + _tone(oob, native_rate, 1.0, 0.7)

        resampler = StreamingResampler(native_rate, TARGET_RATE, np.float64)
        chunks = [
            resampler.process(signal[i : i + 1024])
            for i in range(0, signal.size, 1024)
        ]
        chunks.append(resampler.flush())
        out = np.concatenate(chunks)

        # Rate is exactly 16 kHz worth of samples for a 1 s input.
        self.assertEqual(len(out), TARGET_RATE)
        # No pitch shift: dominant frequency is still ~440 Hz.
        self.assertAlmostEqual(_dominant_hz(out, TARGET_RATE), 440.0, delta=2.0)
        # No aliasing image: the out-of-band tone did not fold into the band. Require
        # a real stopband, main peak > 1000x the alias band (~60 dB rejection), not a
        # token margin, so this proves the anti-alias filter actually works.
        main = _band_peak(out, TARGET_RATE, 400.0, 480.0)
        alias = _band_peak(out, TARGET_RATE, alias_lo, alias_hi)
        self.assertGreater(main, alias * 1000.0)

    def test_48k_to_16k_clean(self):
        # 20 kHz at 48k would alias to |20000 - 16000| = 4000 Hz without filtering.
        self._assert_clean_440(48000, 3800.0, 4200.0)

    def test_44100_to_16k_clean(self):
        # 15 kHz at 44.1k would alias to 16000 - 15000 = 1000 Hz without filtering.
        self._assert_clean_440(44100, 800.0, 1200.0)

    def test_16k_passthrough_unchanged(self):
        sig = _tone(440.0, TARGET_RATE, 0.5)
        resampler = StreamingResampler(TARGET_RATE, TARGET_RATE, np.float64)
        out = np.concatenate([resampler.process(sig), resampler.flush()])
        self.assertEqual(len(out), len(sig))
        np.testing.assert_allclose(out, sig)


class WavStagingTests(unittest.TestCase):
    """The staged WAV header is exactly 16 kHz / mono / PCM16."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "seg.wav"

    def tearDown(self):
        self.tmp.cleanup()

    def test_wav_header_exact(self):
        pcm = float_to_pcm16(_tone(440.0, TARGET_RATE, 0.25))
        stage_wav_16k_mono(pcm, self.path)
        with wave.open(str(self.path), "rb") as w:
            self.assertEqual(w.getnchannels(), 1)
            self.assertEqual(w.getsampwidth(), 2)
            self.assertEqual(w.getframerate(), 16000)
            self.assertEqual(w.getcomptype(), "NONE")
            self.assertEqual(w.getnframes(), len(pcm) // 2)

    def test_wav_riff_magic(self):
        stage_wav_16k_mono(float_to_pcm16(_tone(440.0, TARGET_RATE, 0.1)), self.path)
        head = self.path.read_bytes()[:12]
        self.assertEqual(head[0:4], b"RIFF")
        self.assertEqual(head[8:12], b"WAVE")

    def test_writer_streams_16k_mono_from_48k(self):
        # End-to-end through the seam: feed native 48k blocks, close, verify format
        # and that the 440 Hz content survived the resample into the WAV.
        writer = MicSegmentWriter(48000, self.path)
        native = _tone(440.0, 48000, 1.0, 0.5)
        for start in range(0, len(native), 1024):
            writer.add_block(native[start : start + 1024])
        writer.close()
        with wave.open(str(self.path), "rb") as w:
            self.assertEqual(w.getframerate(), 16000)
            self.assertEqual(w.getnchannels(), 1)
            self.assertEqual(w.getsampwidth(), 2)
            frames = w.readframes(w.getnframes())
        recovered = np.frombuffer(frames, dtype="<i2").astype(np.float64) / 32767.0
        self.assertAlmostEqual(_dominant_hz(recovered, 16000), 440.0, delta=2.0)


class LevelMeterTests(unittest.TestCase):
    """RMS/peak are sane for a known-amplitude tone vs silence."""

    def test_silence_is_zero(self):
        rms, peak = block_levels(np.zeros(1024, dtype=np.float32))
        self.assertAlmostEqual(rms, 0.0, places=6)
        self.assertAlmostEqual(peak, 0.0, places=6)

    def test_known_amplitude_tone(self):
        # 0.5-amplitude sine: peak ~0.5, RMS ~0.5/sqrt(2) ~= 0.3536.
        rms, peak = block_levels(_tone(1000.0, TARGET_RATE, 0.5, amp=0.5))
        self.assertAlmostEqual(peak, 0.5, delta=0.01)
        self.assertAlmostEqual(rms, 0.5 / np.sqrt(2), delta=0.01)

    def test_tone_louder_than_silence(self):
        loud, _ = block_levels(_tone(1000.0, TARGET_RATE, 0.1, amp=0.8))
        quiet, _ = block_levels(np.zeros(1600, dtype=np.float32))
        self.assertGreater(loud, quiet)

    def test_buffer_feeds_level_callback(self):
        seen = []
        buf = _writer(48000, on_level=lambda r, p: seen.append((r, p)))
        buf.add_block(_tone(440.0, 48000, 0.02, amp=0.5))
        buf.add_block(np.zeros(512, dtype=np.float32))
        self.assertEqual(len(seen), 2)
        self.assertGreater(seen[0][0], 0.2)  # tone block has real RMS
        self.assertAlmostEqual(seen[1][0], 0.0, places=6)  # silence block


class DownmixTests(unittest.TestCase):
    def test_stereo_averaged_to_mono(self):
        left = _tone(440.0, TARGET_RATE, 0.05, amp=0.4)
        right = _tone(440.0, TARGET_RATE, 0.05, amp=0.6)
        stereo = np.stack([left, right], axis=1)
        mono = downmix_to_mono(stereo)
        self.assertEqual(mono.ndim, 1)
        np.testing.assert_allclose(mono, (left + right) / 2.0)

    def test_mono_passthrough(self):
        sig = _tone(440.0, TARGET_RATE, 0.05)
        np.testing.assert_allclose(downmix_to_mono(sig), sig)

    def test_single_channel_2d_flattened(self):
        sig = _tone(440.0, TARGET_RATE, 0.05).reshape(-1, 1)
        out = downmix_to_mono(sig)
        self.assertEqual(out.ndim, 1)

    def test_rejects_3d(self):
        with self.assertRaises(ValueError):
            downmix_to_mono(np.zeros((4, 2, 2)))


class Pcm16Tests(unittest.TestCase):
    def test_clip_beyond_unity(self):
        pcm = float_to_pcm16(np.array([2.0, -2.0, 0.0]))
        vals = np.frombuffer(pcm, dtype="<i2")
        self.assertEqual(vals[0], 32767)
        self.assertEqual(vals[1], -32767)
        self.assertEqual(vals[2], 0)

    def test_little_endian_width(self):
        pcm = float_to_pcm16(np.zeros(10))
        self.assertEqual(len(pcm), 20)  # 2 bytes per sample


class DeviceInfoTests(unittest.TestCase):
    def test_input_device_shape(self):
        dev = InputDevice(index=3, name="Built-in", default_samplerate=48000.0,
                          max_input_channels=2, is_default=True)
        self.assertEqual(dev.index, 3)
        self.assertEqual(dev.max_input_channels, 2)
        self.assertTrue(dev.is_default)


class OverflowSurfacingTests(unittest.TestCase):
    """XRUN / input-overflow is counted and logged, not silently dropped."""

    def test_detector_reads_input_overflow_flag(self):
        self.assertFalse(status_indicates_overflow(None))
        self.assertFalse(status_indicates_overflow(_FakeStatus(input_overflow=False)))
        self.assertTrue(status_indicates_overflow(_FakeStatus(input_overflow=True)))

    def test_record_overflow_counts_and_warns(self):
        buf = _writer(48000)
        self.assertEqual(buf.overflow_events, 0)
        with self.assertLogs("escuchito_core.capture.mic", level="WARNING") as cm:
            buf.record_overflow()
        self.assertEqual(buf.overflow_events, 1)
        self.assertTrue(any("overflow" in m.lower() for m in cm.output))

    def test_callback_overflow_increments_counter_and_buffers_audio(self):
        # Drive the source's callback path directly with a fake overflow status: the
        # counter must increment, a warning must fire, and the surviving block is kept.
        src = MicCaptureSource()
        src.writer = _writer(48000)
        block = _tone(440.0, 48000, 0.01, amp=0.5).astype(np.float32)
        with self.assertLogs("escuchito_core.capture.mic", level="WARNING"):
            src._process_callback(block, _FakeStatus(input_overflow=True))
        self.assertEqual(src.overflow_events, 1)
        self.assertEqual(src.writer.frames_captured, block.size)

    def test_callback_clean_status_does_not_count(self):
        src = MicCaptureSource()
        src.writer = _writer(48000)
        block = _tone(440.0, 48000, 0.01, amp=0.5).astype(np.float32)
        src._process_callback(block, _FakeStatus(input_overflow=False))
        src._process_callback(block, None)
        self.assertEqual(src.overflow_events, 0)
        self.assertEqual(src.writer.frames_captured, 2 * block.size)

    def test_overflow_events_zero_before_start(self):
        self.assertEqual(MicCaptureSource().overflow_events, 0)


class PerSegmentContractTests(unittest.TestCase):
    """Accumulated duration is exposed and an un-rotated buffer warns once."""

    def test_accumulated_seconds_tracks_native_frames(self):
        buf = _writer(16000)
        self.assertEqual(buf.accumulated_seconds, 0.0)
        buf.add_block(np.zeros(1600, dtype=np.float32))
        self.assertAlmostEqual(buf.accumulated_seconds, 0.1, places=6)
        buf.add_block(np.zeros(8000, dtype=np.float32))
        self.assertAlmostEqual(buf.accumulated_seconds, 0.6, places=6)

    def test_exceeding_bound_warns_once(self):
        # Tiny bound so the guardrail fires cheaply (no need to buffer 35 minutes).
        buf = _writer(1000, max_seconds=0.05)
        with self.assertLogs("escuchito_core.capture.mic", level="WARNING") as cm:
            buf.add_block(np.zeros(100, dtype=np.float32))  # 0.1 s > 0.05 s bound
            buf.add_block(np.zeros(100, dtype=np.float32))  # still over, no 2nd warn
        overrun_warnings = [m for m in cm.output if "per-segment" in m or "rotat" in m]
        self.assertEqual(len(overrun_warnings), 1)
        self.assertAlmostEqual(buf.accumulated_seconds, 0.2, places=6)

    def test_within_bound_does_not_warn(self):
        buf = _writer(16000, max_seconds=10.0)
        with self.assertNoLogs("escuchito_core.capture.mic", level="WARNING"):
            buf.add_block(np.zeros(1600, dtype=np.float32))  # 0.1 s, well under bound

    def test_default_bound_is_above_rotation_interval(self):
        # The advisory over-length threshold sits ABOVE the 30-min segment rotation
        # interval, so a HEALTHY segment (which rotates at ~30 min) never trips it;
        # only a caller that fails to rotate is flagged. Since task 18 the writer
        # streams, so this is about rotation discipline (one enormous WAV, an
        # ASR job sized for a segment) and NOT about memory.
        rotation_s = 30 * 60
        self.assertGreater(MAX_SEGMENT_SECONDS, rotation_s)
        self.assertLessEqual(MAX_SEGMENT_SECONDS, 45 * 60)  # an advisory, not a full extra interval
        # the writer default is wired to the module constant
        buf = _writer(48000)
        self.assertEqual(buf._max_seconds, float(MAX_SEGMENT_SECONDS))

    def test_warning_fires_at_the_lowered_threshold(self):
        # Prove the guardrail fires exactly when accumulation crosses the (injected,
        # small stand-in for the lowered) threshold, not before.
        buf = _writer(1000, max_seconds=0.10)
        with self.assertNoLogs("escuchito_core.capture.mic", level="WARNING"):
            buf.add_block(np.zeros(100, dtype=np.float32))  # 0.1 s == bound, not over
        with self.assertLogs("escuchito_core.capture.mic", level="WARNING") as cm:
            buf.add_block(np.zeros(1, dtype=np.float32))    # now strictly over
        self.assertTrue(any("rotat" in m or "per-segment" in m for m in cm.output))


class StreamingWriteTests(unittest.TestCase):
    """The writer emits audio as it goes and never holds the segment in memory."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "seg.wav"

    def tearDown(self):
        self.tmp.cleanup()

    def _read_wav(self):
        with wave.open(str(self.path), "rb") as w:
            return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")

    def test_frames_appear_before_close(self):
        # THE point of streaming: audio is on disk during capture, not at the end.
        # Reverting to accumulate-then-write leaves the file empty until close().
        writer = MicSegmentWriter(48000, self.path)
        native = _tone(440.0, 48000, 1.0, 0.5)
        for start in range(0, len(native), 1024):
            writer.add_block(native[start : start + 1024])
        self.assertGreater(writer.frames_written, 0)
        self.assertGreater(self.path.stat().st_size, 1000)
        writer.close()

    def test_close_is_idempotent(self):
        writer = MicSegmentWriter(48000, self.path)
        writer.add_block(_tone(440.0, 48000, 0.05, amp=0.5))
        first = writer.close()
        self.assertEqual(writer.close(), first)

    def test_close_flushes_the_resampler_tail(self):
        # The tail is the end of the recording. Dropping it silently truncates every
        # segment by the filter's group delay.
        writer = MicSegmentWriter(48000, self.path)
        writer.add_block(_tone(440.0, 48000, 0.5, amp=0.5))
        before = writer.frames_written
        writer.close()
        self.assertGreater(writer.frames_written, before)

    def test_written_frame_count_matches_the_wav(self):
        writer = MicSegmentWriter(48000, self.path)
        writer.add_block(_tone(440.0, 48000, 0.5, amp=0.5))
        writer.close()
        with wave.open(str(self.path), "rb") as w:
            self.assertEqual(w.getnframes(), writer.frames_written)

    def test_tone_survives_the_streamed_path(self):
        writer = MicSegmentWriter(48000, self.path)
        native = _tone(440.0, 48000, 1.0, 0.5)
        for start in range(0, len(native), 1024):
            writer.add_block(native[start : start + 1024])
        writer.close()
        recovered = self._read_wav().astype(np.float64) / 32767.0
        self.assertAlmostEqual(_dominant_hz(recovered, 16000), 440.0, delta=2.0)

    def test_block_size_does_not_change_the_written_audio(self):
        # A per-block resample would leave a transient at every boundary, so the
        # written bytes would depend on the device's block size.
        native = _tone(440.0, 48000, 0.5, 0.5)
        outputs = []
        for block in (256, 1024, 4096):
            path = Path(self.tmp.name) / f"seg-{block}.wav"
            writer = MicSegmentWriter(48000, path)
            for start in range(0, len(native), block):
                writer.add_block(native[start : start + block])
            writer.close()
            with wave.open(str(path), "rb") as w:
                outputs.append(w.readframes(w.getnframes()))
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[1], outputs[2])

    def test_write_after_close_is_refused(self):
        # Audio vanishing without a trace is the failure this path exists to prevent,
        # so a late block is an error rather than a silent drop.
        #
        # Match the WRITER's message specifically. A bare assertRaises(RuntimeError)
        # passes even with the writer's guard deleted, because the resampler underneath
        # refuses a process() after flush() and raises its own RuntimeError -- so the
        # test would be pinning a different component while appearing to pin this one.
        # The writer's guard earns its place by naming the segment and the fix; the
        # resampler's message ("process called after flush") tells a daemon operator
        # nothing about which recording was affected.
        writer = MicSegmentWriter(48000, self.path)
        writer.close()
        with self.assertRaisesRegex(RuntimeError, "closed segment writer"):
            writer.add_block(np.zeros(128, dtype=np.float32))

    def test_rejects_nonpositive_rate(self):
        with self.assertRaises(ValueError):
            MicSegmentWriter(0, self.path)


class SourceGuardTests(unittest.TestCase):
    """The real lifecycle guards on MicCaptureSource (no device needed)."""

    def test_stop_before_start_is_noop(self):
        src = MicCaptureSource()
        src.stop()  # must not raise
        self.assertIsNone(src._stream)

    def test_stop_before_start_returns_no_path(self):
        # There is no separate staging step any more: stop() closes the WAV that has
        # been written all along, and there is nothing to close before start().
        self.assertIsNone(MicCaptureSource().stop())


if __name__ == "__main__":
    unittest.main()

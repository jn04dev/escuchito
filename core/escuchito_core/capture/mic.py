"""Mic CaptureSource (plan task 13).

Captures from the default or a selected input device at the device's native rate,
resamples in-process to 16 kHz mono PCM16 (the rate the ASR path consumes), and
stages the result as a WAV. Also exposes input-device enumeration for the device
picker and a per-block level feed for the UI meter.

Design seam (why this is testable without a mic):

    query_input_devices()  --.
    MicCaptureSource         |  live sounddevice glue (needs a device; untested)
      -> stream callback ----'
            |
            v
    MicSegmentWriter  <---- downmix, level, STREAMING resample, incremental WAV
            |                (fully unit-testable with synthesized audio)
            v
    the segment's 16 kHz mono PCM16 WAV, written as capture proceeds

``sounddevice`` is imported lazily inside the live path only, so importing this
module (and exercising the DSP path) never requires PortAudio to find a device.
The DSP helpers depend only on numpy / scipy / the stdlib ``wave`` module.

Per-segment lifetime (IMPORTANT):

    A ``MicSegmentWriter`` is STRICTLY per-segment. It STREAMS: each native-rate
    block is resampled and appended to the segment's WAV as it arrives, so nothing
    proportional to segment length is ever held in memory. It is not a rolling
    buffer and it does not rotate itself. The segment state machine (SLICE A, task
    18) owns rotation: it constructs a fresh writer per segment and closes the old
    one at every boundary. ``accumulated_seconds`` is exposed so a caller can decide
    when to rotate.

    HISTORY, BECAUSE THE OLD NAME IS STILL IN THE PLAN. This was ``MicCaptureBuffer``
    and it accumulated one whole segment of native-rate float32 in RAM, single-shot
    resampling at stage time -- ~345 MB for a healthy 30-minute segment at 48 kHz,
    with only a log warning between a non-rotating caller and an OOM. Task 13
    documented that as an interim and named this fix. The class was renamed with the
    behaviour: a type called ``Buffer`` that no longer buffers is the same defect as
    a constant called ``MAX_`` that caps nothing, which is a mistake this codebase
    has already shipped once.

Data integrity: PortAudio can drop input samples when its ring buffer overflows
(an XRUN / input-overflow). The capture callback surfaces that via the ``status``
argument; we count those events (``overflow_events``) and log a warning rather
than dropping the signal silently, so the daemon's segment state machine can later
mark the affected segment ``partial`` (``segments.error`` in the schema). Wiring
that flag through the DB is the segment machine's job, not this module's.
"""
from __future__ import annotations

import logging
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Union

import numpy as np

from .resample import StreamingResampler

_log = logging.getLogger(__name__)

# The ASR path (mlx-whisper) consumes 16 kHz mono PCM16; this is the staging
# contract for every capture source, not a mic-only choice.
TARGET_RATE = 16000
TARGET_CHANNELS = 1
TARGET_SAMPWIDTH = 2  # bytes per sample -> PCM signed 16-bit

# Fixed callback block size (frames per native-rate block). A fixed size gives the
# level meter predictable cadence instead of PortAudio's variable host blocks.
# 1024 frames is ~21 ms at 48 kHz, a common low-latency meter interval.
DEFAULT_BLOCK_FRAMES = 1024

# We request float32 from PortAudio so the DSP path never touches integer PCM until
# the final WAV write; float keeps resampling and level math exact and clip-safe.
CAPTURE_DTYPE = "float32"

# Advisory bound on a single segment's length. It sits ABOVE the 30-min rotation
# interval, because a HEALTHY segment rotates at ~30 min and a threshold below that
# would warn on every normal segment (log noise). At 40 min a caller is a third past
# when it should have rotated, which is genuinely anomalous.
#
# WHAT THIS NO LONGER GUARDS. Until task 18 this was the only thing between a
# non-rotating caller and an OOM, because the whole segment sat in RAM. It is not that
# any more: the writer streams, so memory is flat regardless of segment length and no
# threshold is load-bearing for memory. What an over-long segment still costs is a
# single enormous WAV on disk and an ASR job whose chunking assumes segment-sized
# input, so the advisory is retained on those grounds -- but it is an advisory about
# ROTATION DISCIPLINE, not a memory guard, and it must not be read as one.
#
# It warns (once) rather than raising, so an in-flight capture is never killed by a
# guardrail.
MAX_SEGMENT_SECONDS = 40 * 60  # 2400 s (above the 30-min rotation; catches non-rotating callers)

LevelCallback = Callable[[float, float], None]  # (rms, peak), both linear [0, 1]


# --------------------------------------------------------------------------- #
# Device enumeration (device-picker data)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class InputDevice:
    """One selectable input device for the picker.

    ``index`` is PortAudio's device index (what ``MicCaptureSource`` accepts as
    ``device``). ``default_samplerate`` is the device's native rate; capture runs
    at that rate and resamples down to 16 kHz.
    """

    index: int
    name: str
    default_samplerate: float
    max_input_channels: int
    is_default: bool = False


def query_input_devices() -> List[InputDevice]:
    """Enumerate input-capable devices. Lazy-imports sounddevice (PortAudio).

    Devices with zero input channels (pure outputs) are skipped. Raises whatever
    sounddevice raises if PortAudio cannot initialise; callers own that failure.
    """
    import sounddevice as sd  # lazy: PortAudio init deferred to call time

    try:
        default_in = sd.default.device[0]  # (input, output) pair
    except Exception:  # noqa: BLE001 - no default configured is not fatal for listing
        default_in = None

    devices: List[InputDevice] = []
    for idx, dev in enumerate(sd.query_devices()):
        if int(dev["max_input_channels"]) <= 0:
            continue
        devices.append(
            InputDevice(
                index=idx,
                name=str(dev["name"]),
                default_samplerate=float(dev["default_samplerate"]),
                max_input_channels=int(dev["max_input_channels"]),
                is_default=(default_in is not None and idx == default_in),
            )
        )
    return devices


def refresh_input_devices() -> None:
    """Make PortAudio read the devices again. It lists them once, when it starts, so after a
    microphone goes away its default input is still the one that is gone. Call it with no
    stream in use: restarting PortAudio closes every open stream."""
    import sounddevice as sd

    sd._terminate()
    sd._initialize()


# --------------------------------------------------------------------------- #
# Pure DSP path (no device required; fully unit-testable)
# --------------------------------------------------------------------------- #
def downmix_to_mono(samples: np.ndarray) -> np.ndarray:
    """Collapse an interleaved (frames, channels) or 1-D block to mono float64.

    A plain channel average is the standard, phase-safe downmix for meter/ASR use.
    """
    arr = np.asarray(samples, dtype=np.float64)
    if arr.ndim == 1:
        return arr
    if arr.ndim == 2:
        if arr.shape[1] == 1:
            return arr[:, 0]
        return arr.mean(axis=1)
    raise ValueError(f"expected 1-D or 2-D audio block, got ndim={arr.ndim}")


def block_levels(block: np.ndarray) -> tuple[float, float]:
    """Return (rms, peak) as linear amplitudes in [0, 1] for a float block.

    Mirrors what the UI meter needs. Silence yields (0.0, 0.0). Values assume the
    block is already normalised float audio (float32 from PortAudio, |x| <= ~1).
    """
    mono = downmix_to_mono(block)
    if mono.size == 0:
        return 0.0, 0.0
    rms = float(np.sqrt(np.mean(np.square(mono))))
    peak = float(np.max(np.abs(mono)))
    return rms, peak


def float_to_pcm16(mono: np.ndarray) -> bytes:
    """Convert a float signal to little-endian PCM16 bytes, clipping to [-1, 1].

    Scaling by 32767 (not 32768) keeps +1.0 and -1.0 symmetric and in-range; the
    clip guards against resampler overshoot pushing a sample slightly past 1.0.
    """
    arr = np.asarray(mono, dtype=np.float64)
    clipped = np.clip(arr, -1.0, 1.0)
    pcm = np.round(clipped * 32767.0).astype("<i2")
    return pcm.tobytes()


def status_indicates_overflow(status) -> bool:
    """True if a PortAudio callback ``status`` signals dropped input (XRUN).

    ``status`` is a ``sounddevice.CallbackFlags`` object (falsy when no flag is set).
    We treat ``input_overflow`` as the data-integrity signal: PortAudio's input ring
    filled and samples were discarded before the callback could copy them. PortAudio
    does not report HOW MANY frames it dropped, so callers count events, not frames.
    A ``None`` / falsy status (the common case) means a clean block.

    Factored out as a pure function so the overflow branch is unit-testable without a
    live audio device (feed it a fake status object with ``input_overflow`` set).
    """
    if not status:
        return False
    return bool(getattr(status, "input_overflow", False))


def open_staging_wav(path: Union[str, Path]) -> wave.Wave_write:
    """Open a canonical 16 kHz / mono / 16-bit PCM WAV for incremental writing.

    ONE definition of the staging header, used by both the streaming writer and the
    one-shot helper below. Two copies of "nchannels=1, sampwidth=2, framerate=16000"
    is exactly the divergent-twin shape this codebase keeps having to un-form.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    handle = wave.open(str(p), "wb")
    handle.setnchannels(TARGET_CHANNELS)
    handle.setsampwidth(TARGET_SAMPWIDTH)
    handle.setframerate(TARGET_RATE)
    return handle


def stage_wav_16k_mono(pcm16: bytes, path: Union[str, Path]) -> Path:
    """Write PCM16 bytes as a canonical 16 kHz / mono / 16-bit WAV in one shot.

    Returns the written path. The streaming capture path does NOT use this (it writes
    as audio arrives); this is for callers that already hold a complete buffer, such
    as the decode/ingest staging path.
    """
    p = Path(path)
    with open_staging_wav(p) as w:
        w.writeframes(pcm16)
    return p


# --------------------------------------------------------------------------- #
# Capture buffer (the testable seam) + live source
# --------------------------------------------------------------------------- #
class MicSegmentWriter:
    """Streams ONE segment's audio to a 16 kHz mono WAV as blocks arrive.

    This is the seam: ``MicCaptureSource`` feeds it live blocks, but tests feed it
    synthesized blocks directly, so the whole downmix -> level -> resample -> WAV path
    is exercised with no audio device. Each block is downmixed to mono, pushed through
    a stateful ``StreamingResampler``, converted to PCM16 and appended to the open WAV.
    Memory is flat in segment length: only the resampler's filter history is retained.

    Boundary fidelity is not assumed. Resampling blocks independently would leave a
    filter transient at every block edge; the resampler is asserted sample-for-sample
    equal to a single-shot ``resample_poly`` over the same input, so streaming costs
    nothing in audio quality (see ``capture.resample``).

    STRICTLY per-segment. The caller (segment state machine / SLICE A, task 18)
    constructs a fresh writer per segment and calls ``close()`` at every rotation
    boundary; this class never rotates itself. ``accumulated_seconds`` is exposed so
    the caller can decide when to rotate, and a segment past ``MAX_SEGMENT_SECONDS``
    logs a one-time warning about rotation discipline. ``overflow_events`` counts
    PortAudio input-overflow (XRUN) events for this segment so the daemon can mark it
    ``partial`` downstream.

    Thread-safety: ``add_block`` runs on PortAudio's callback thread and ``close`` on
    the main thread. A lock serialises them, so a close racing an in-flight callback
    truncates cleanly at a block boundary rather than interleaving a partial frame
    into the WAV. Writing to a closed writer is refused rather than silently dropped:
    audio vanishing without a trace is the failure mode this path exists to prevent.
    """

    def __init__(
        self,
        native_rate: int,
        wav_path: Union[str, Path],
        on_level: Optional[LevelCallback] = None,
        max_seconds: float = MAX_SEGMENT_SECONDS,
    ):
        if native_rate <= 0:
            raise ValueError(f"native_rate must be positive, got {native_rate}")
        self.native_rate = int(native_rate)
        self.path = Path(wav_path)
        self._on_level = on_level
        self._max_seconds = float(max_seconds)
        self._resampler = StreamingResampler(self.native_rate, TARGET_RATE, np.float32)
        self._wav = open_staging_wav(self.path)
        self._lock = threading.Lock()
        self._closed = False
        self.frames_captured = 0  # native-rate frames in
        self.frames_written = 0   # 16 kHz frames on disk
        self.overflow_events = 0  # PortAudio input-overflow (XRUN) events this segment
        self._overrun_warned = False

    @property
    def accumulated_seconds(self) -> float:
        """Seconds of native-rate audio captured so far (for rotation decisions)."""
        return self.frames_captured / self.native_rate

    @property
    def closed(self) -> bool:
        return self._closed

    def record_overflow(self) -> None:
        """Record one PortAudio input-overflow (XRUN): count it and log a warning.

        Called from the capture callback when ``status_indicates_overflow`` is true.
        The dropped-frame COUNT is unknown (PortAudio does not report it), so we count
        events; the daemon treats any overflow as grounds to mark the segment partial.
        """
        with self._lock:
            self.overflow_events += 1
            count = self.overflow_events
        _log.warning(
            "mic input overflow (XRUN): samples were dropped by PortAudio; "
            "segment should be marked partial (overflow_events=%d)",
            count,
        )

    def add_block(self, block: np.ndarray) -> None:
        """Ingest one native-rate block (1-D mono or 2-D interleaved multichannel)."""
        mono = downmix_to_mono(block)
        if self._on_level is not None:
            rms, peak = block_levels(mono)
            self._on_level(rms, peak)
        # float32 through the resampler: ample for 16 kHz PCM16 output (a 24-bit
        # mantissa against a 16-bit sink) and it is the dtype the equality test pins
        # against resample_poly.
        mono32 = np.asarray(mono, dtype=np.float32)
        with self._lock:
            if self._closed:
                raise RuntimeError(
                    f"add_block on a closed segment writer ({self.path.name}); the "
                    f"caller must open a new writer at a rotation boundary"
                )
            resampled = self._resampler.process(mono32)
            if resampled.size:
                self._wav.writeframes(float_to_pcm16(resampled))
                self.frames_written += int(resampled.size)
            self.frames_captured += int(mono32.size)
            over_bound = (
                not self._overrun_warned
                and self.frames_captured / self.native_rate > self._max_seconds
            )
            if over_bound:
                self._overrun_warned = True
                seconds = self.frames_captured / self.native_rate
        if over_bound:
            _log.warning(
                "mic segment exceeded %.0f s (now %.0f s) without rotation; a segment "
                "is per-rotation, and an over-long one yields one enormous WAV and an "
                "ASR job sized for a segment",
                self._max_seconds,
                seconds,
            )

    def close(self) -> Path:
        """Drain the resampler tail, close the WAV, return its path. Idempotent.

        The tail matters: it is the final samples of the recording, and dropping it
        would silently truncate every segment by the filter's group delay.
        """
        with self._lock:
            if self._closed:
                return self.path
            self._closed = True
            tail = self._resampler.flush()
            if tail.size:
                self._wav.writeframes(float_to_pcm16(tail))
                self.frames_written += int(tail.size)
            self._wav.close()
        return self.path

    def __enter__(self) -> "MicSegmentWriter":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


class MicCaptureSource:
    """Live mic capture over a sounddevice InputStream (the untested-in-CI seam).

    Opens the device at its native rate and streams float32 blocks into a
    ``MicSegmentWriter``, which resamples and writes the segment WAV as capture
    proceeds. ``device=None`` selects PortAudio's default input; ``native_rate=None``
    uses the device's ``default_samplerate``.

    All audio DSP lives in ``MicSegmentWriter`` / the module helpers; this class is
    only the device glue, deliberately thin so the part CI cannot cover is minimal.

    Contract: ``start(wav_path)`` then ``stop()``. There is no separate staging step
    any more -- the WAV is being written the whole time, and ``stop()`` closes it. A
    source is per-segment: rotate by stopping and constructing a fresh source for the
    next segment.

    ``on_frames`` is called after each block lands, with the running native-rate frame
    count. The daemon uses it to persist a capture heartbeat; it is deliberately a
    callback rather than a DB write here, because this module must stay importable and
    testable with no store, and audio DSP has no business holding a connection.
    """

    def __init__(
        self,
        device: Optional[int] = None,
        native_rate: Optional[int] = None,
        channels: int = 1,
        block_frames: int = DEFAULT_BLOCK_FRAMES,
        on_level: Optional[LevelCallback] = None,
        on_frames: Optional[Callable[[int], None]] = None,
    ):
        self.device = device
        self._requested_rate = native_rate
        self.channels = channels
        self.block_frames = block_frames
        self._on_level = on_level
        self._on_frames = on_frames
        self.native_rate: Optional[int] = native_rate
        self._stream = None  # sounddevice.InputStream once started
        self.writer: Optional[MicSegmentWriter] = None

    def _resolve_native_rate(self) -> int:
        if self._requested_rate is not None:
            return int(self._requested_rate)
        import sounddevice as sd

        info = sd.query_devices(self.device, "input")
        return int(round(float(info["default_samplerate"])))

    @property
    def overflow_events(self) -> int:
        """PortAudio input-overflow (XRUN) events seen for the current segment."""
        return self.writer.overflow_events if self.writer is not None else 0

    def _process_callback(self, indata, status) -> None:
        """Handle one callback block: surface XRUNs, then write the audio.

        Split out from the live callback closure so the status/overflow branch is
        unit-testable without a device (call directly with a fake status object).
        """
        if status_indicates_overflow(status):
            # PortAudio dropped input samples for THIS block; record and warn instead
            # of losing the signal silently. The block PortAudio still hands us is
            # kept (it is the surviving audio); only the dropped part is unrecoverable.
            self.writer.record_overflow()
        # Copy: PortAudio reuses the indata buffer after the callback returns.
        self.writer.add_block(np.array(indata, dtype=np.float64, copy=True))
        if self._on_frames is not None:
            # AFTER the write, never before: the heartbeat asserts that audio reached
            # the segment file, and a heartbeat stamped ahead of the write would claim
            # liveness for a block that a raising writer never stored.
            self._on_frames(self.writer.frames_captured)

    def start(self, wav_path: Union[str, Path]) -> None:
        """Open the input stream and begin writing ``wav_path``. Needs a real device."""
        import sounddevice as sd

        self.native_rate = self._resolve_native_rate()
        self.writer = MicSegmentWriter(
            self.native_rate, wav_path, on_level=self._on_level
        )

        def _callback(indata, frames, time_info, status):  # pragma: no cover - live audio
            self._process_callback(indata, status)

        try:
            self._stream = sd.InputStream(
                samplerate=self.native_rate,
                device=self.device,
                channels=self.channels,
                dtype=CAPTURE_DTYPE,
                blocksize=self.block_frames,
                callback=_callback,
            )
            self._stream.start()
        except BaseException:
            # The WAV handle is already open. Leaking it on a failed device open would
            # strand a zero-length file and an unclosed descriptor for the life of the
            # daemon, and the retry would find its own path occupied.
            self.writer.close()
            self.writer = None
            raise

    def stop(self) -> Optional[Path]:
        """Stop the stream and close the segment WAV. Returns its path, or None if
        capture never started. Safe to call more than once."""
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        if self.writer is None:
            return None
        return self.writer.close()

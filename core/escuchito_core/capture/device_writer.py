"""One device segment's audio: BLE packets in, a 16 kHz mono WAV out (Slice B, B1c).

The device counterpart of ``mic.MicSegmentWriter``, and deliberately the simpler of the
two: the CV1 streams Opus FS320 (320-sample / 20 ms frames at 16 kHz mono), which is
ALREADY the pipeline's target format, so there is no downmix and no resampling here. The
chain is packets -> ``protocol.FrameAssembler`` -> ``OpusFrameDecoder`` -> PCM16 -> WAV.

IT REUSES THE MIC'S WAV HEADER ON PURPOSE. ``mic.open_staging_wav`` is documented as the
ONE definition of the staging header, and a second "nchannels=1, sampwidth=2,
framerate=16000" here is exactly the divergent-twin shape this codebase keeps having to
un-form. The cost is that importing this module pulls numpy in through mic.py; the
supervisor process already pays that for the mic controller.

FRAMES BEFORE THE DB ROWS EXIST ARE EXPECTED, NOT AN ERROR. Capture starts the audio
BEFORE writing any session or segment row (the ordering ``MicCaptureController`` proved:
a source that fails to open then leaves nothing to compensate). So the writer accepts
packets from the moment the sink is installed, and the audio clock -- which needs a
segment id -- is attached afterwards via ``set_audio_clock``. Packets that arrive in that
window are decoded and written; they simply do not advance a clock that does not exist
yet, which is correct, because they belong to the segment about to be created.

THREAD-SAFETY. ``add_packet`` runs on the BLE notify callback (the device runtime
thread); ``close`` runs on the supervisor's main thread. A lock serialises them so a
close racing an in-flight packet truncates at a frame boundary rather than interleaving a
partial frame into the WAV, and writing to a closed writer is REFUSED rather than
silently dropped -- audio vanishing without a trace is the failure this path exists to
prevent.
"""
from __future__ import annotations

import threading
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

from . import protocol
from ._log import get
from .mic import TARGET_RATE, open_staging_wav
from .opus_decoder import FrameDecoder, OpusFrameDecoder

log = get("capture.device_writer")

# One 16-bit sample.
_SAMPLE_WIDTH = 2


@dataclass(frozen=True)
class RotationBoundary:
    path: Path
    frames_written: int
    frames_bad: int


class DeviceSegmentWriter:
    """Streams ONE device segment's audio to a 16 kHz mono WAV as packets arrive."""

    def __init__(
        self,
        wav_path: Union[str, Path],
        *,
        decoder: Optional[FrameDecoder] = None,
        audio_clock=None,
    ) -> None:
        self.path = Path(wav_path)
        # A fresh decoder AND a fresh assembler per segment. Both are stateful: the
        # decoder carries inter-frame prediction state and the assembler carries a
        # partial frame and the packet counter, so sharing either across segments would
        # bleed one segment's audio into the next.
        self._decoder: FrameDecoder = decoder if decoder is not None else OpusFrameDecoder()
        self._assembler = protocol.FrameAssembler()
        self._audio_clock = audio_clock
        self._wav = open_staging_wav(self.path)
        self._lock = threading.Lock()
        self._closed = False

        self.frames_written = 0   # 16 kHz sample frames on disk (the AUTHORITATIVE count)
        self.frames_ok = 0        # codec frames decoded
        self.frames_bad = 0       # codec frames the decoder rejected
        self.packets = 0

    # -- properties ------------------------------------------------------------

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def duration_s(self) -> float:
        return self.frames_written / TARGET_RATE

    def set_audio_clock(self, audio_clock) -> None:
        """Attach the marker clock once the segment row exists (see the module note)."""
        with self._lock:
            self._audio_clock = audio_clock

    def attach_audio_clock_with_existing_samples(self, audio_clock) -> None:
        """Attach a successor clock without losing frames written before attachment.

        Rotation exposes the fresh WAV before the successor DB row exists, so callback
        frames can legitimately arrive while the controller is committing that row.
        Take the writer lock, advance the new clock by the exact samples already in the
        successor file, then attach it.  The next callback observes the clock already
        installed, making the handoff one indivisible writer operation.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("cannot attach a clock to a closed device writer")
            if self.frames_written:
                audio_clock.advance_samples(self.frames_written)
            self._audio_clock = audio_clock

    # -- the frame sink --------------------------------------------------------

    def add_packet(self, packet: bytes) -> None:
        """Ingest one raw BLE notification payload.

        This IS the ``standby.frame_sink``: it runs on the notify callback, so it must be
        cheap and must not raise into the BLE stack for anything recoverable. A frame the
        decoder rejects is COUNTED and dropped rather than raised -- one corrupt Opus
        frame is 20 ms of audio, and taking the connection down over it would cost the
        rest of the meeting."""
        with self._lock:
            if self._closed:
                raise RuntimeError(
                    f"add_packet on a closed device segment writer ({self.path.name}); "
                    f"the caller must open a new writer at a rotation boundary"
                )
            self.packets += 1
            for frame in self._assembler.feed(packet):
                self._write_frame(frame)

    def _write_frame(self, frame: bytes) -> None:
        """Decode and append one complete codec frame. Caller holds the lock."""
        try:
            pcm = self._decoder.decode(frame)
        except Exception as e:  # noqa: BLE001 - a decoder fault is not a link fault
            self.frames_bad += 1
            log.warning("opus decode raised: %s: %s", type(e).__name__, e)
            return
        if not pcm:
            self.frames_bad += 1
            return
        self._wav.writeframes(pcm)
        samples = len(pcm) // _SAMPLE_WIDTH
        self.frames_written += samples
        self.frames_ok += 1
        clock = self._audio_clock
        if clock is not None:
            # Advance by DECODED samples, which is what a marker offset is measured in.
            # Nothing here uses wall time: a tap's position in the audio is a property of
            # the audio, not of when the packet happened to arrive.
            clock.advance_samples(samples)

    # -- close -----------------------------------------------------------------

    def close(self) -> Path:
        """Flush the assembler's in-flight frame, close the WAV, return its path.

        Idempotent. THE FLUSH MATTERS: ``FrameAssembler`` only knows a frame is complete
        when the NEXT index-0 packet arrives, so the final frame of every segment is
        still held when capture stops. Dropping it would silently truncate every segment
        by its last 20 ms, and at a rotation boundary that loss lands mid-word."""
        with self._lock:
            if self._closed:
                return self.path
            self._closed = True
            tail = self._assembler.flush()
            if tail:
                self._write_frame(tail)
            self._wav.close()
        stats = self._assembler.stats
        log.info(
            "device segment closed: %s frames=%d bad=%d packets=%d short=%d gaps=%d "
            "duration=%.2fs",
            self.path.name, self.frames_ok, self.frames_bad, self.packets,
            stats.short_packets, stats.counter_gaps, self.duration_s,
        )
        self._close_decoder()
        return self.path

    def rotate_to(self, new_path: Union[str, Path]) -> RotationBoundary:
        """Close this WAV and atomically move the sink to ``new_path``.

        The decoder and frame assembler remain alive, so a partial Opus frame and
        prediction state cross the boundary. The lock is held for the entire swap;
        the BLE callback therefore observes either the old or the new file and never
        a half-swapped writer. The caller must create the successor DB row before
        exposing its marker clock.
        """
        destination = Path(new_path)
        with self._lock:
            if self._closed:
                raise RuntimeError("cannot rotate a closed device segment writer")
            new_wav = open_staging_wav(destination)
            old_path = self.path
            old_frames = self.frames_written
            old_bad = self.frames_bad
            try:
                flush = getattr(self._wav, "_file", None)
                if flush is not None:
                    flush.flush()
                self._wav.close()
                # Closing the Python wave object flushes user-space buffers.  Persist
                # the completed old segment before exposing the successor boundary.
                fd = os.open(old_path, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except BaseException:
                new_wav.close()
                raise
            self.path = destination
            self._wav = new_wav
            self.frames_written = 0
            self.frames_ok = 0
            self.frames_bad = 0
            self.packets = 0
            return RotationBoundary(old_path, old_frames, old_bad)

    def _close_decoder(self) -> None:
        """Release the libopus decoder if this decoder owns one. Best effort: the audio
        is already on disk by here, so a failure to free a decoder must not turn a
        successful segment into a failed one."""
        close = getattr(self._decoder, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception as e:  # noqa: BLE001 - the WAV is already safe
            log.warning("closing the opus decoder raised: %s: %s", type(e).__name__, e)

    def __enter__(self) -> "DeviceSegmentWriter":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

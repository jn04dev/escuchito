"""Opus -> PCM decode via libopus over ctypes (FR-4, OD-1; proven in the Phase-0 spike).

Decoded PCM is transient (NFR-3): callers hold it in memory or a temp file for ASR
and never persist it alongside the stored Opus.

Also provides the dev-only PCM passthrough decoder (R2 fallback interface). It is
NEVER selected by default; only an explicit dev flag (D5 config `dev_pcm_passthrough`,
default off) may choose it, and SAT-8 asserts the default path never uses it.
"""

import ctypes
import math
import os
import struct
import sys
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from . import protocol
from ._log import get
from .opus_container import read_frames

log = get("audio.decode")

def _libopus_candidates() -> list[Path]:
    """Return bundled libopus locations before the developer fallback.

    PyInstaller exposes its unpacked resource root as ``sys._MEIPASS``.  The
    packaged layout puts the dylib beside the bundled ffmpeg executable under
    ``bin``.  The source checkout keeps the same layout in ``build/vendor`` so
    tests and local runs exercise the release path.  Homebrew is deliberately
    considered only when running unfrozen.
    """
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        root = Path(meipass)
        candidates.append(root / "bin" / "libopus.dylib")
        candidates.append(root / "libopus.dylib")
    executable_root = Path(sys.executable).resolve().parent
    candidates.append(executable_root / "bin" / "libopus.dylib")
    here = Path(__file__).resolve()
    candidates.append(here.parents[3] / "build" / "vendor" / "opus" / "libopus.dylib")
    if not getattr(sys, "frozen", False):
        candidates.append(Path("/opt/homebrew/opt/opus/lib/libopus.dylib"))
    return candidates


def resolve_libopus_path() -> str:
    for candidate in _libopus_candidates():
        if candidate.is_file():
            return str(candidate)
    searched = ", ".join(str(path) for path in _libopus_candidates())
    raise FileNotFoundError(f"bundled libopus.dylib not found; searched: {searched}")


LIBOPUS_PATH = resolve_libopus_path()
MAX_FRAME_SAMPLES = 5760  # opus_decode output buffer capacity per channel


class FrameDecoder(Protocol):
    sample_rate: int

    def decode(self, frame: bytes) -> bytes | None:
        """One codec frame -> little-endian PCM16 bytes, or None on a bad frame."""


class OpusFrameDecoder:
    """Stateful libopus decoder. One instance per stream; do not share across streams."""

    def __init__(
        self,
        sample_rate: int = protocol.SAMPLE_RATE,
        channels: int = protocol.CHANNELS,
        libopus_path: str | None = None,
    ):
        self.sample_rate = sample_rate
        self.channels = channels
        self._lib = self._load(libopus_path or resolve_libopus_path())
        err = ctypes.c_int(0)
        self._dec = self._lib.opus_decoder_create(sample_rate, channels, ctypes.byref(err))
        if not self._dec or err.value != 0:
            raise RuntimeError(f"opus_decoder_create failed (err={err.value})")
        self._buf = (ctypes.c_int16 * (MAX_FRAME_SAMPLES * channels))()

    @staticmethod
    def _load(path: str) -> ctypes.CDLL:
        lib = ctypes.CDLL(path)
        lib.opus_decoder_create.restype = ctypes.c_void_p
        lib.opus_decoder_create.argtypes = [
            ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
        ]
        lib.opus_decode.restype = ctypes.c_int
        lib.opus_decode.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int,
        ]
        lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
        return lib

    def decode(self, frame: bytes) -> bytes | None:
        n = self._lib.opus_decode(self._dec, frame, len(frame), self._buf, MAX_FRAME_SAMPLES, 0)
        if n <= 0:
            return None
        return bytes(memoryview(self._buf))[: n * 2 * self.channels]

    def close(self) -> None:
        if self._dec:
            self._lib.opus_decoder_destroy(self._dec)
            self._dec = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class PcmPassthroughDecoder:
    """Dev-only R2 fallback: treats each frame as already-PCM16. Default OFF."""

    def __init__(self, sample_rate: int = protocol.SAMPLE_RATE):
        self.sample_rate = sample_rate
        log.warning("dev PCM passthrough decoder active; this is not a production path")

    def decode(self, frame: bytes) -> bytes | None:
        return frame if len(frame) % 2 == 0 else frame[:-1]


def rms16(pcm: bytes) -> float:
    """RMS of little-endian PCM16 bytes (silence gating input for the segmenter)."""
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", pcm[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


def make_energy_fn(decoder: FrameDecoder | None = None):
    """Per-frame energy function for SessionSegmenter (FR-3 silence gating)."""
    dec = decoder or OpusFrameDecoder()

    def energy(frame: bytes) -> float:
        pcm = dec.decode(frame)
        return rms16(pcm) if pcm else 0.0

    return energy


@dataclass
class DecodeStats:
    frames_ok: int = 0
    frames_bad: int = 0
    samples: int = 0
    peak: int = 0
    _sq_sum: float = field(default=0.0, repr=False)

    @property
    def duration_s(self) -> float:
        return self.samples / protocol.SAMPLE_RATE

    @property
    def rms(self) -> float:
        return math.sqrt(self._sq_sum / self.samples) if self.samples else 0.0


def decode_container(path: Path, decoder: FrameDecoder | None = None) -> tuple[bytes, DecodeStats]:
    """Decode a stored .omiopus container to transient PCM16 bytes."""
    info, frames = read_frames(path)
    if decoder is None:
        if info.codec_id not in protocol.SUPPORTED_CODEC_IDS:
            raise ValueError(f"container codec {protocol.codec_name(info.codec_id)} unsupported")
        decoder = OpusFrameDecoder(sample_rate=info.sample_rate)
    stats = DecodeStats()
    pcm_all = bytearray()
    for frame in frames:
        pcm = decoder.decode(frame)
        if pcm is None:
            stats.frames_bad += 1
            continue
        pcm_all += pcm
        stats.frames_ok += 1
        n = len(pcm) // 2
        samples = struct.unpack(f"<{n}h", pcm)
        stats.samples += n
        for s in samples:
            a = abs(s)
            if a > stats.peak:
                stats.peak = a
            stats._sq_sum += s * s
    return bytes(pcm_all), stats


def write_wav(pcm: bytes, path: Path, sample_rate: int = protocol.SAMPLE_RATE,
              channels: int = protocol.CHANNELS) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)

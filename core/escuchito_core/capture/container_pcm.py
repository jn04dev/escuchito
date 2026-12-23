"""Decode a pendant container to PCM without looking at every sample in Python.

``opus_decoder.decode_container`` is the frozen reference (A-7): it decodes, and it adds up
the peak and the energy one sample at a time, which is nine tenths of its time (an hour of
audio is 58 million samples). This one drives the same frame decoder over the same frames and
takes the same figures from the finished PCM with numpy, so its bytes and its ``DecodeStats``
are equal to the reference's; ``test_container_pcm`` holds the two together.
"""
from __future__ import annotations

from pathlib import Path

from . import protocol
from .opus_container import read_frames
from .opus_decoder import DecodeStats, FrameDecoder, OpusFrameDecoder

_BLOCK = 1 << 20   # samples measured at a time, so the widened copies stay small


def decode_container(path: Path, decoder: FrameDecoder | None = None) -> tuple[bytes, DecodeStats]:
    """Decode a stored .omiopus container to transient PCM16 bytes, as the reference does."""
    info, frames = read_frames(path)
    if decoder is None:
        if info.codec_id not in protocol.SUPPORTED_CODEC_IDS:
            raise ValueError(f"container codec {protocol.codec_name(info.codec_id)} unsupported")
        decoder = OpusFrameDecoder(sample_rate=info.sample_rate)
    stats = DecodeStats()
    pieces = []
    for frame in frames:
        pcm = decoder.decode(frame)
        if pcm is None:
            stats.frames_bad += 1
            continue
        pieces.append(pcm)
        stats.frames_ok += 1
    pcm = b"".join(pieces)
    _measure(pcm, stats)
    return pcm, stats


def _measure(pcm: bytes, stats: DecodeStats) -> None:
    import numpy as np   # lazily, as the callers import the microphone's audio code

    samples = np.frombuffer(pcm, "<i2")
    stats.samples = len(samples)
    square_sum = 0
    for start in range(0, len(samples), _BLOCK):
        block = samples[start:start + _BLOCK].astype(np.int64)
        stats.peak = max(stats.peak, int(np.abs(block).max()))
        square_sum += int(np.dot(block, block))
    stats._sq_sum = float(square_sum)

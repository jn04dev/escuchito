"""The pieces a recording is handed to the engine in (ENG-11), lane L05.

One engine call over a long recording grows with its length: in #16, Parakeet alone
peaked at 1,475 MB on 129 minutes and at 288 MB on five. So the backend hands it pieces
of at most 10 minutes, cut where nobody speaks, and holds one piece in memory at a time.

``plan`` chooses the cuts from one loudness level per half second; ``read`` takes two
passes over a WAV: the first keeps only those levels (one float per half second, about
86 KB for three hours), the second reads and yields one piece at a time.
"""
from __future__ import annotations

import math
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

import numpy as np

from .backend import CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH

PIECE_MAX_S = 600.0  # ENG-11: at most 10 minutes per engine call
SEARCH_S = 60.0      # the cut is looked for in the last minute before that limit
LEVEL_S = 0.5        # one loudness level (RMS) per half second

# A half second whose RMS is under this (full scale 1.0, about -40 dBFS) counts as a
# pause. Pendant audio may never be this quiet; the quietest half second is used then.
PAUSE_RMS = 0.01

_LEVEL_FRAMES = int(LEVEL_S * SAMPLE_RATE)


@dataclass(frozen=True)
class Piece:
    """One piece: where it starts in the recording, and its samples (float32, mono,
    16 kHz, full scale 1.0, the engine's input)."""

    offset_s: float
    samples: np.ndarray


def plan(total_frames: int, levels: Sequence[float]) -> list[tuple[int, int]]:
    """The pieces of a recording of ``total_frames`` samples, as (begin, end) samples.

    ``levels[i]`` is the RMS of samples ``[i * 8000, (i + 1) * 8000)``. While more than
    ``PIECE_MAX_S`` remain, the next cut is looked for among the half seconds that lie
    wholly within the last ``SEARCH_S`` before the limit: the middle of the longest run
    of pause half seconds (the later run on a tie), or, with no pause there, the middle
    of the quietest half second (the later one on a tie). A cut in the middle of a half
    second leaves a quarter second of it on each side, and keeps every piece under the
    limit."""
    limit = int(PIECE_MAX_S * SAMPLE_RATE)
    search = int(SEARCH_S * SAMPLE_RATE)
    cuts, begin = [], 0
    while total_frames - begin > limit:
        first = math.ceil((begin + limit - search) / _LEVEL_FRAMES)
        last = (begin + limit) // _LEVEL_FRAMES  # exclusive
        lo, hi = _best_quiet(levels, first, last)
        cut = (lo * _LEVEL_FRAMES + hi * _LEVEL_FRAMES) // 2
        cuts.append((begin, cut))
        begin = cut
    if total_frames > begin:
        cuts.append((begin, total_frames))
    return cuts


def _best_quiet(levels: Sequence[float], first: int, last: int) -> tuple[int, int]:
    """The half seconds ``[lo, hi)`` to cut in the middle of, within ``[first, last)``."""
    best, run_start = None, None
    for i in range(first, last + 1):
        quiet = i < last and levels[i] < PAUSE_RMS
        if quiet and run_start is None:
            run_start = i
        elif not quiet and run_start is not None:
            if best is None or i - run_start >= best[1] - best[0]:
                best = (run_start, i)
            run_start = None
    if best is not None:
        return best
    quietest = min(range(first, last), key=lambda i: (levels[i], -i))
    return quietest, quietest + 1


def cuts(wav_path: str | Path) -> list[tuple[int, int]]:
    """The pieces ``read`` gives a 16 kHz mono PCM16 WAV, as (begin, end) samples: one
    pass that keeps only the loudness levels. Any other format is refused, as
    ``asr.backend.read_wav_pcm16`` refuses it: the WAV upstream makes is the seam's
    contract, not something to resample here."""
    with _open(wav_path) as wav:
        return _plan_open(wav)


def read(wav_path: str | Path) -> Iterator[Piece]:
    """The pieces of a 16 kHz mono PCM16 WAV, one at a time (cut as ``cuts`` says).

    Only one piece is held at a time: the caller drops the piece before asking for the
    next, and this generator drops its own reference to the samples before it reads the
    next piece (it does hold them across the ``yield``, while the caller has the piece)."""
    with _open(wav_path) as wav:
        for begin, end in _plan_open(wav):
            wav.setpos(begin)
            samples = np.frombuffer(wav.readframes(end - begin), dtype=np.int16).astype(np.float32)
            samples /= 32768.0
            yield Piece(begin / SAMPLE_RATE, samples)
            del samples


def _open(wav_path: str | Path) -> wave.Wave_read:
    path = Path(wav_path)
    wav = wave.open(str(path), "rb")
    rate, channels, width = wav.getframerate(), wav.getnchannels(), wav.getsampwidth()
    if (rate, channels, width) != (SAMPLE_RATE, CHANNELS, SAMPLE_WIDTH):
        wav.close()
        raise ValueError(f"{path}: need {SAMPLE_RATE} Hz mono PCM16 WAV, got "
                         f"{rate} Hz / {channels} ch / {width * 8} bit")
    return wav


def _plan_open(wav: wave.Wave_read) -> list[tuple[int, int]]:
    """``plan`` for an open WAV, from its start: one level per half second, over the frames
    the file holds. A header can claim more (a capture killed before it rewrote it), and the
    cut must not be looked for past the last level read."""
    wav.rewind()
    levels, frames = [], 0
    while raw := wav.readframes(_LEVEL_FRAMES):
        half = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        frames += len(half)
        levels.append(float(np.sqrt(np.mean(np.square(half)) + 1e-12)))
    return plan(frames, levels)

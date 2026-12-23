"""Voiceprints: SPK-14 step 2, and the one ``voiceprint`` call lane L12 makes.

A voiceprint is the unit-length mean of the unit-length embeddings of consecutive
``VOICEPRINT_WINDOW_S`` windows of a speaker's solo speech, longest stretches first, up
to ``VOICEPRINT_MAX_S`` (a last window under ``LAST_WINDOW_MIN_S`` is dropped unless it is
the only one). #17's ``spk_pieces.py`` (``windowed_vec``, ``gather``) and ``spk_common.py``
(``solo_spans``) are the reference; one long pass through the model took over 1 GB of
memory there, which is why the windows exist.

``model`` is any object with ``vec(samples) -> unit-length numpy vector`` (16 kHz mono
float32 samples) and ``model_id`` (the catalogue id a stored voiceprint records); the
loaded ``diarize.SpeakerModels`` is one.
"""
from __future__ import annotations

import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence, Union

import numpy as np

from . import constants

RATE = constants.SAMPLE_RATE


@dataclass(frozen=True)
class Voiceprint:
    vector: np.ndarray   # unit length, float32
    seconds: float       # how much solo speech it was made from
    model: str           # the catalogue id of the model that made it


def usable(vector) -> bool:
    """Whether a voiceprint can be compared: every value a number, and not all zero. Digital
    silence and a damaged row give one that is not, and one such vector in a profile would
    make every score of that person NaN."""
    return bool(len(vector)) and bool(np.isfinite(vector).all()) and bool(np.any(vector))


def solo_spans(turns: Sequence, min_s: float = 0.0) -> dict:
    """Per speaker, the parts of its turns that no other speaker's turn overlaps.

    ``turns``: ``(start_s, end_s, speaker)``. Returns ``{speaker: [[start_s, end_s], ...]}``
    in time order, speakers in order of first solo speech, stretches under ``min_s`` dropped.
    """
    edges = sorted({t[0] for t in turns} | {t[1] for t in turns})
    out: dict = {}
    if not edges:
        return out
    starts = np.array([t[0] for t in turns])
    ends = np.array([t[1] for t in turns])
    who = [t[2] for t in turns]
    for a, b in zip(edges, edges[1:]):
        if b - a <= 0:
            continue
        mid = (a + b) / 2
        active = {who[i] for i in np.nonzero((starts <= mid) & (ends > mid))[0]}
        if len(active) == 1:
            spans = out.setdefault(active.pop(), [])
            if spans and abs(spans[-1][1] - a) < 1e-6:
                spans[-1][1] = b
            else:
                spans.append([a, b])
    return {k: [x for x in v if x[1] - x[0] >= min_s] for k, v in out.items()}


def _plan(spans: Sequence, max_s: float) -> list:
    """``(start_s, seconds)`` to read, longest stretches first, ``max_s`` in all."""
    plan, used = [], 0.0
    for s, e in sorted(spans, key=lambda x: x[0] - x[1]):
        take = min(e - s, max_s - used)
        if take <= 0:
            break
        plan.append((s, take))
        used += take
    return plan


def _agreeing(vecs: np.ndarray) -> np.ndarray:
    """The windows of one voiceprint without those unlike the rest (``WINDOW_AGREE_BELOW``),
    if that leaves more than half; with fewer than three, all."""
    if len(vecs) < 3:
        return vecs
    rest = vecs.sum(0) - vecs
    alike = np.sum(rest * vecs, axis=1) / (np.linalg.norm(rest, axis=1) * np.linalg.norm(vecs, axis=1) + 1e-12)
    agree = vecs[alike >= constants.WINDOW_AGREE_BELOW]
    return agree if len(agree) * 2 > len(vecs) else vecs


def _windowed(model, samples: np.ndarray, *, trim: bool) -> np.ndarray:
    width = int(constants.VOICEPRINT_WINDOW_S * RATE)
    shortest = int(constants.LAST_WINDOW_MIN_S * RATE)
    vecs = [model.vec(samples[a:a + width]) for a in range(0, len(samples), width)
            if len(samples[a:a + width]) >= shortest or a == 0]
    mean = np.mean(_agreeing(np.stack(vecs)) if trim else vecs, axis=0)
    return (mean / (np.linalg.norm(mean) + 1e-12)).astype(np.float32)


def _make(model, parts: list, seconds: float, min_s: float, *, trim: bool = True) -> Optional[Voiceprint]:
    if seconds < min_s or not parts:
        return None
    samples = np.concatenate(parts)
    if not len(samples):
        return None
    vector = _windowed(model, samples, trim=trim)
    return Voiceprint(vector, seconds, getattr(model, "model_id", "")) if usable(vector) else None


def from_parts(parts: list, model, *, min_s: float) -> Optional[Voiceprint]:
    """The voiceprint of a speaker's solo speech already read: 16 kHz mono float32 ``parts``
    in the order ``voiceprints.plan`` chose them. As ``voiceprint`` makes it from a file."""
    return _make(model, parts, sum(len(p) for p in parts) / RATE, min_s)


def voiceprint(wav_path: Union[str, Path], spans: Sequence, model, *,
               min_s: float) -> Optional[Voiceprint]:
    """The voiceprint of the speech at ``spans`` of a 16 kHz mono 16-bit WAV, or None
    when less than ``min_s`` seconds of it could be read (a span past the file's end
    reads only what is there).

    ``spans`` are ``(start_s, end_s)`` in the file's own seconds, each a stretch where the
    speaker speaks alone; the caller chooses them (``solo_spans`` with
    ``constants.SOLO_SPAN_MIN_S`` is SPK-14's rule). Only those stretches are read, up to
    ``VOICEPRINT_MAX_S``, so a long file is never held in memory. The caller names its
    floor: a stored or compared voiceprint (lane L12) passes
    ``min_s=constants.STORED_VOICEPRINT_MIN_S``."""
    parts, seconds = [], 0.0
    with wave.open(str(wav_path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
            raise ValueError(f"{wav_path}: a voiceprint needs 16 kHz mono 16-bit audio")
        for start, take in _plan(spans, constants.VOICEPRINT_MAX_S):
            w.setpos(min(int(start * RATE), w.getnframes()))
            raw = w.readframes(int(round(take * RATE)))
            parts.append(np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0)
            seconds += len(parts[-1]) / RATE
    return _make(model, parts, seconds, min_s)


def piece_voiceprints(pcm: np.ndarray, offset_s: float, turns: Sequence, model) -> dict:
    """SPK-14 step 2 for one piece: ``{speaker: Voiceprint}`` for each speaker with at
    least ``PIECE_VOICEPRINT_MIN_S`` of solo speech (stretches under ``SOLO_SPAN_MIN_S``
    dropped). ``pcm`` is the piece's audio, which starts at ``offset_s`` of the recording;
    ``turns`` are ``(start_s, end_s, speaker)`` in recording seconds."""
    prints = {}
    for speaker, spans in solo_spans(turns, min_s=constants.SOLO_SPAN_MIN_S).items():
        parts, seconds = [], 0.0
        for start, take in _plan(spans, constants.VOICEPRINT_MAX_S):
            a = max(0, int((start - offset_s) * RATE))
            parts.append(pcm[a:a + int(round(take * RATE))])
            seconds += len(parts[-1]) / RATE
        vp = _make(model, parts, seconds, constants.PIECE_VOICEPRINT_MIN_S, trim=False)   # as #17 measured it
        if vp is not None:
            prints[speaker] = vp
    return prints

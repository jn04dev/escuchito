"""Stored voiceprints (SPK-9, SPK-16; appendix A ``voiceprints``) and the voiceprint
step's progress marks.

A stored voiceprint belongs to a person, not to a recording: it outlives the recording
and the audio it was taken from (C2a). It records the model that made it and the
speaker it was taken from (``source_speaker_id``), so that removing or changing that
speaker's name removes it (C2b). Its vector is the unit-length float32 voiceprint of
``embed.voiceprint``, stored as little-endian bytes. No vector ever leaves the core.

THE PROGRESS MARKS (the card: "its progress mark lives in ``meta``"). The worker's
voiceprint step (``voice_job``) keeps one mark per speaker it has looked at, under
``MARK + <speaker id>``: what it found, for which name, against which set of stored
voiceprints. A speaker edit clears the marks of the speakers it changed, so the step
looks at them again (``edits``).

THE SPEECH A VOICEPRINT IS MADE FROM (spec section 2). Whether stored for a person or
computed for a suggestion: 30 to 60 seconds of the speaker's speech with nobody else
speaking (``plan``), read from the recording's kept audio (SPK-15), and made by lane
L11's ``embed.voiceprint`` with the 3D-Speaker model (``Embedder``).
"""
from __future__ import annotations

import wave
from pathlib import Path
from typing import Iterable

import numpy as np

from . import constants, embed

MARK = "speakers.voice."
RATE = constants.SAMPLE_RATE


def marks(conn, speaker_ids: Iterable[int]) -> dict:
    """``{speaker id: mark text}`` for those of ``speaker_ids`` that have one."""
    ids = [int(k) for k in speaker_ids]
    if not ids:
        return {}
    rows = conn.execute(f"SELECT key, value FROM meta WHERE key IN ({','.join('?' * len(ids))})",
                        [MARK + str(k) for k in ids]).fetchall()
    return {int(key[len(MARK):]): value for key, value in rows}


def set_marks(conn, speaker_ids: Iterable[int], values: dict) -> None:
    """Make the marks of ``speaker_ids`` exactly ``values`` (missing ones are cleared)."""
    ids = [int(k) for k in speaker_ids]
    if ids:
        conn.execute(f"DELETE FROM meta WHERE key IN ({','.join('?' * len(ids))})", [MARK + str(k) for k in ids])
    conn.executemany("INSERT INTO meta(key, value) VALUES (?, ?)",
                     [(MARK + str(k), v) for k, v in values.items() if int(k) in ids])


_COLUMNS = ("id", "person_id", "model", "vector", "source_session_id", "source_speaker_id", "created_at")


def drop_from(conn, speaker_ids: Iterable[int], *, after_id: int = 0) -> list:
    """Remove the voiceprints taken from ``speaker_ids`` (only those stored after row
    ``after_id``, when given); returns the removed rows."""
    ids = [int(k) for k in speaker_ids]
    if not ids:
        return []
    where = f"source_speaker_id IN ({','.join('?' * len(ids))}) AND id > ?"
    rows = [dict(zip(_COLUMNS, r)) for r in conn.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM voiceprints WHERE {where} ORDER BY id", [*ids, after_id])]
    conn.execute(f"DELETE FROM voiceprints WHERE {where}", [*ids, after_id])
    return rows


def last_id(conn) -> int:
    """The newest voiceprint row's id (rows are never renumbered), or 0."""
    return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM voiceprints").fetchone()[0])


def restore(conn, rows: list) -> None:
    """Put back rows ``drop_from`` removed, with their own ids."""
    conn.executemany(f"INSERT INTO voiceprints({', '.join(_COLUMNS)}) VALUES ({','.join('?' * len(_COLUMNS))})",
                     [tuple(r[c] for c in _COLUMNS) for r in rows])


def delete_all(conn) -> int:
    """"Delete all saved voices" (SPK-16): every stored voiceprint goes, and every
    suggestion still offered (each was made from them). What **Not them** said stays, and
    so do the marks of speakers already taken from, so the step does not take them again."""
    conn.execute("DELETE FROM speaker_suggestions WHERE state = 'offered'")
    return conn.execute("DELETE FROM voiceprints").rowcount


def to_blob(vector) -> bytes:
    return np.asarray(vector, dtype="<f4").tobytes()


def key(conn, model: str) -> list:
    """``[count, newest id]`` of the stored voiceprints of ``model``: it changes whenever
    one is stored or removed (ids are never reused), so a suggestion checked against an
    older key is checked again."""
    row = conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM voiceprints WHERE model = ?", (model,)).fetchone()
    return [int(row[0]), int(row[1])]


def by_person(conn, model: str) -> dict:
    """``{person id: [voiceprint, ...]}`` of ``model``, for ``suggest.choose``."""
    out: dict = {}
    for pid, blob in conn.execute("SELECT person_id, vector FROM voiceprints WHERE model = ? ORDER BY id", (model,)):
        out.setdefault(int(pid), []).append(np.frombuffer(blob, dtype="<f4"))
    return out


def taken_from(conn, model: str) -> set:
    """The speakers a voiceprint of ``model`` was taken from."""
    return {int(r[0]) for r in conn.execute(
        "SELECT DISTINCT source_speaker_id FROM voiceprints WHERE model = ? AND source_speaker_id IS NOT NULL",
        (model,))}


def plan(turns, segments, speaker_id) -> tuple:
    """The speech to make ``speaker_id``'s voiceprint from: ``([(segment, offset_s,
    seconds)], seconds)``. ``turns`` are the recording's ``(start_s, end_s, speaker)`` on
    the session clock and ``segments`` its kept ``diarize.SegmentAudio``. The speaker's
    stretches with nobody else speaking (``embed.solo_spans``), cut where segments meet,
    each at least ``SOLO_SPAN_MIN_S``, longest first, up to ``STORED_VOICEPRINT_MAX_S``."""
    solo = embed.solo_spans(turns, min_s=constants.SOLO_SPAN_MIN_S).get(speaker_id, [])
    parts = []
    for s, e in solo:
        for seg in segments:
            a, b = max(s, seg.base_s), min(e, seg.base_s + seg.length_s)
            if b - a >= constants.SOLO_SPAN_MIN_S:
                parts.append((seg, a - seg.base_s, b - a))
    chosen, used = [], 0.0
    for seg, offset, seconds in sorted(parts, key=lambda p: -p[2]):
        take = min(seconds, constants.STORED_VOICEPRINT_MAX_S - used)
        if take <= 0:
            break
        chosen.append((seg, offset, take))
        used += take
    return chosen, used


def write_speech(path: Path, parts: list) -> float:
    """Write float32 sample ``parts`` one after the other as a 16 kHz mono 16-bit WAV, the
    form ``embed.voiceprint`` reads; returns its seconds."""
    pcm = np.concatenate(parts) if parts else np.zeros(0, np.float32)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(np.clip(np.round(pcm * 32768.0), -32768, 32767).astype("<i2").tobytes())
    return len(pcm) / RATE


class Embedder:
    """The 3D-Speaker voiceprint model alone (no segmentation model: a voiceprint needs
    only this one), found only through ``models.store.resolve`` (plan 6.2, W15), loaded
    by the step when it has work and released when it has none."""

    model_id = constants.VOICEPRINT_MODEL_ID

    def __init__(self) -> None:
        self._extractor = None

    @property
    def loaded(self) -> bool:
        return self._extractor is not None

    def installed(self, paths) -> bool:
        """The model is installed and passes its check (``models.store.resolve``)."""
        from ..models import store as model_store
        return model_store.resolve(self.model_id, paths) is not None

    def load(self, paths) -> bool:
        """Load the model; False (nothing loaded) when it is not installed."""
        if self.loaded:
            return True
        from ..models import store as model_store
        found = model_store.resolve(self.model_id, paths)
        if found is None:
            return False
        import sherpa_onnx
        config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(found), num_threads=constants.NUM_THREADS)
        if not config.validate():
            raise RuntimeError("the voiceprint model does not make a valid sherpa-onnx configuration")
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
        return True

    def release(self) -> None:
        self._extractor = None

    def vec(self, samples) -> np.ndarray:
        """The unit-length embedding of ``samples`` (16 kHz mono float32), as lane L11's
        ``diarize.SpeakerModels.vec`` makes it."""
        stream = self._extractor.create_stream()
        stream.accept_waveform(RATE, np.ascontiguousarray(samples, dtype=np.float32))
        stream.input_finished()
        v = np.array(self._extractor.compute(stream), dtype=np.float32)
        return v / (np.linalg.norm(v) + 1e-12)

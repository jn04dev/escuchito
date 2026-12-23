"""Stored voiceprints (SPK-9, SPK-16; appendix A ``voiceprints``) and the voiceprint
step's progress marks.

A stored voiceprint belongs to a person, not to a recording: it outlives the recording
and the audio it was taken from (C2a). It records the model that made it and the
speaker it was taken from (``source_speaker_id``), so that removing or changing that
speaker's name removes it (C2b). Its vector is the unit-length float32 voiceprint of
``embed.from_parts``, stored as little-endian bytes. No vector ever leaves the core.

THE PROGRESS MARKS (the card: "its progress mark lives in ``meta``"). The worker's
voiceprint step (``voice_job``) keeps one mark per speaker it has looked at, under
``MARK + <speaker id>``: what it found, for which name, against which set of stored
voiceprints. A speaker edit clears the marks of the speakers it changed, so the step
looks at them again (``edits``).

THE SPEECH A VOICEPRINT IS MADE FROM (spec section 2). Whether stored for a person or
computed for a suggestion: 20 to 60 seconds of the speaker's speech with nobody else
speaking (``plan``), read from the recording's kept audio (SPK-15), and made by
``embed.from_parts`` with the 3D-Speaker model (``Embedder``). A voice's own voiceprint,
named or not, is kept apart from these (``heard``).
"""
from __future__ import annotations

from typing import Iterable

import numpy as np

from . import constants, embed, heard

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


_COLUMNS = ("id", "person_id", "model", "vector", "source_session_id", "source_speaker_id", "created_at", "talk_s",
            "speech_s")


def taken_rows(conn, speaker_ids: Iterable[int]) -> list:
    """The voiceprint rows taken from ``speaker_ids``, oldest first."""
    ids = [int(k) for k in speaker_ids]
    if not ids:
        return []
    return [dict(zip(_COLUMNS, r)) for r in conn.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM voiceprints WHERE source_speaker_id IN ({','.join('?' * len(ids))}) "
        "ORDER BY id", ids)]


def drop_from(conn, speaker_ids: Iterable[int]) -> int:
    """Remove the voiceprints taken from ``speaker_ids``; returns how many."""
    ids = [int(k) for k in speaker_ids]
    if not ids:
        return 0
    return conn.execute(f"DELETE FROM voiceprints WHERE source_speaker_id IN ({','.join('?' * len(ids))})",
                        ids).rowcount


def store(conn, person_id: int, speaker_id: int, session_id: int, voice, *, talk_s: float, now: str) -> None:
    """Store ``voice`` (``embed.Voiceprint``) as the one voiceprint ``person_id`` has from
    ``speaker_id``, in place of one made from the turns the speaker had before. The same one
    again changes nothing, so no voice is compared again for it."""
    blob = to_blob(voice.vector)
    rows = [r for r in taken_rows(conn, [speaker_id]) if r["model"] == voice.model]
    if len(rows) == 1 and (rows[0]["person_id"], rows[0]["vector"]) == (person_id, blob):
        conn.execute("UPDATE voiceprints SET talk_s = ?, speech_s = ? WHERE id = ?",
                     (talk_s, voice.seconds, rows[0]["id"]))
        return
    conn.executemany("DELETE FROM voiceprints WHERE id = ?", [(r["id"],) for r in rows])
    conn.execute("INSERT INTO voiceprints(person_id, model, vector, source_session_id, source_speaker_id, "
                 "created_at, talk_s, speech_s) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (person_id, voice.model, blob, session_id, speaker_id, now, talk_s, voice.seconds))


def rehome(conn, speaker_ids: Iterable[int], into_id: int) -> None:
    """Speakers merged into ``into_id``: it holds one voiceprint for them all, the one made
    from the most speech (then the most talk, then the newest). The worker's step takes a new
    one from all their speech while the audio is kept."""
    rows = taken_rows(conn, [*speaker_ids, into_id])
    for model in {r["model"] for r in rows}:
        one, *others = sorted((r for r in rows if r["model"] == model), reverse=True,
                              key=lambda r: (r["speech_s"] or 0.0, r["talk_s"] or 0.0, r["id"]))
        conn.executemany("DELETE FROM voiceprints WHERE id = ?", [(r["id"],) for r in others])
        conn.execute("UPDATE voiceprints SET source_speaker_id = ? WHERE id = ?", (into_id, one["id"]))


def restore(conn, rows: list) -> None:
    """Put back rows as ``taken_rows`` read them, with their own ids."""
    conn.executemany(f"INSERT INTO voiceprints({', '.join(_COLUMNS)}) VALUES ({','.join('?' * len(_COLUMNS))})",
                     [tuple(r[c] for c in _COLUMNS) for r in rows])


def saved_count(conn) -> int:
    """How many voices are saved, those with no name too: what "Delete all saved voices"
    deletes, each voice once. A voice taken for a person has a row of its own beside theirs
    (``heard``), which is not counted again; one with no such person's row, unnamed or
    auto-matched, is. 0 only when neither table has a row."""
    return conn.execute(
        "SELECT (SELECT COUNT(*) FROM voiceprints) + (SELECT COUNT(*) FROM speaker_prints WHERE speaker_id "
        "NOT IN (SELECT source_speaker_id FROM voiceprints WHERE source_speaker_id IS NOT NULL))").fetchone()[0]


def delete_all(conn) -> int:
    """"Delete all saved voices" (SPK-16): every stored voiceprint goes, and every
    suggestion still offered (each was made from them). What **Not them** said stays, and
    so do the marks of speakers already taken from, so the step does not take them again. The
    voiceprints of the voices with no name (``heard``) go too. Returns how many voices were
    saved (``saved_count``)."""
    gone = saved_count(conn)
    conn.execute("DELETE FROM speaker_suggestions WHERE state = 'offered'")
    heard.drop_all(conn)
    conn.execute("DELETE FROM voiceprints")
    return gone


def to_blob(vector) -> bytes:
    return np.asarray(vector, dtype="<f4").tobytes()


def key(conn, model: str) -> list:
    """``[count, newest id, rule]`` of the stored voiceprints of ``model``: it changes whenever
    one is stored or removed (ids are never reused), and with an app whose rules are others
    (``constants.VOICE_RULE``), so a suggestion checked against an older key is checked again."""
    row = conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM voiceprints WHERE model = ?", (model,)).fetchone()
    return [int(row[0]), int(row[1]), constants.VOICE_RULE]


def taken_from(conn, model: str) -> set:
    """The speakers with a voiceprint of ``model`` made from the turns they have now: their
    talk is what it was then (or that was not recorded, before schema version 7)."""
    return {int(r[0]) for r in conn.execute(
        "SELECT v.source_speaker_id FROM voiceprints v JOIN speakers k ON k.id = v.source_speaker_id "
        "WHERE v.model = ? AND (v.talk_s IS NULL OR ABS(v.talk_s - k.talk_s) < 0.01)", (model,))}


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

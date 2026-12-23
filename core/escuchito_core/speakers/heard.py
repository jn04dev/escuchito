"""The voiceprint kept for each voice of a labelled recording, named or not (2026-12-23).

Until then the voiceprint of a voice with no name was never written down, so each time a
stored voiceprint came or went, every such voice was heard again: its audio decoded and the
model run over it. Now a voice is heard once. Its voiceprint is a row of ``speaker_prints``
(schema version 7), and comparing it again is arithmetic, which needs no audio, so it also
goes on after the audio's keep time has ended.

WHEN IT IS WRITTEN. By the labelling job, which has the audio decoded and the model loaded
(``job``), or by the voiceprint step for a recording labelled before (``voice_job``); only
while ``suggest_names`` is on (SPK-9), read again inside the transaction that writes.

WHEN IT COUNTS. ``turns`` says what the speaker's turns were (``turns_key``). A row whose
speaker's turns are others now is not read, whichever edit or older version changed them.

WHEN IT GOES. When its voice is dismissed or loses its turns (Undo of that edit puts it
back), when its recording goes to the Trash, when the person it was named for is deleted, and
all of them with "Delete all saved voices" (SPK-16). Like the voiceprints of people, none
ever leaves the core.
"""
from __future__ import annotations

import hashlib
from itertools import groupby
from typing import Iterable

import numpy as np

from .embed import Voiceprint, usable

_COLUMNS = "speaker_id, model, vector, speech_s, turns, created_at"


def turns_key(spans: Iterable[tuple]) -> str:
    """What a speaker's turns are, as text: a hash of every ``(start_s, end_s)``, exact and in
    order. No total stands for them: other turns can have the same count and the same sums."""
    return hashlib.sha256(np.array([tuple(s) for s in spans], dtype="<f8").tobytes()).hexdigest()


def _turns(conn, speaker_ids: list) -> dict:
    """``{speaker id: turns_key}`` of the turns each of ``speaker_ids`` has now."""
    found = conn.execute(f"SELECT speaker_id, start_s, end_s FROM speaker_turns WHERE speaker_id IN "
                         f"({','.join('?' * len(speaker_ids))}) ORDER BY speaker_id, start_s, end_s", speaker_ids)
    keys = {k: turns_key((s, e) for _k, s, e in spans) for k, spans in groupby(found, key=lambda r: r[0])}
    return {k: keys.get(k) or turns_key(()) for k in speaker_ids}


def keep(conn, speaker_id: int, voice: Voiceprint, *, now: str) -> None:
    """Write ``speaker_id``'s voiceprint, made from the turns it has now, over any before."""
    speaker_id = int(speaker_id)
    conn.execute(f"INSERT OR REPLACE INTO speaker_prints({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)",
                 (speaker_id, voice.model, np.asarray(voice.vector, dtype="<f4").tobytes(),
                  round(float(voice.seconds), 3), _turns(conn, [speaker_id])[speaker_id], now))


def load(conn, speaker_ids: Iterable[int], model: str) -> dict:
    """``{speaker id: Voiceprint}`` for those of ``speaker_ids`` whose row counts."""
    found = {}
    ids = [int(k) for k in speaker_ids]
    for at in range(0, len(ids), 500):
        some = ids[at:at + 500]
        now = _turns(conn, some)
        for k, blob, seconds, turns in conn.execute(
                f"SELECT speaker_id, vector, speech_s, turns FROM speaker_prints WHERE model = ? "
                f"AND speaker_id IN ({','.join('?' * len(some))})", [model, *some]):
            vector = np.frombuffer(blob, dtype="<f4")
            if turns == now[k] and usable(vector):
                found[int(k)] = Voiceprint(vector, float(seconds), model)
    return found


def rows(conn, session_id: int) -> list:
    """The rows of a recording's voices, for Undo."""
    return [tuple(r) for r in conn.execute(
        f"SELECT {_COLUMNS} FROM speaker_prints WHERE speaker_id IN (SELECT id FROM speakers WHERE session_id = ?)",
        (session_id,))]


def restore(conn, kept: list) -> None:
    conn.executemany(f"INSERT OR REPLACE INTO speaker_prints({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)", kept)


def drop(conn, speaker_ids: Iterable[int]) -> None:
    conn.executemany("DELETE FROM speaker_prints WHERE speaker_id = ?", [(int(k),) for k in speaker_ids])


def drop_recording(conn, session_id: int) -> None:
    conn.execute("DELETE FROM speaker_prints WHERE speaker_id IN (SELECT id FROM speakers WHERE session_id = ?)",
                 (session_id,))


def drop_all(conn) -> int:
    return conn.execute("DELETE FROM speaker_prints").rowcount


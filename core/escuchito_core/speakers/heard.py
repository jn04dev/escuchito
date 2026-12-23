"""The voiceprint kept for each voice of a labelled recording, named or not (2026-12-23).

Until then the voiceprint of a voice with no name was never written down, so each time a
stored voiceprint came or went, every such voice was heard again: its audio decoded and the
model run over it. Now a voice is heard once. Its voiceprint is a row of ``speaker_prints``
(schema version 7), and comparing it again is arithmetic, which needs no audio, so it also
goes on after the audio's keep time has ended.

WHEN IT IS WRITTEN. By the labelling job, which has the audio decoded and the model loaded
(``job``), or by the voiceprint step for a recording labelled before (``voice_job``); only
while ``suggest_names`` is on (SPK-9), read again inside the transaction that writes.

WHEN IT COUNTS. ``turns`` says what the speaker's turns were (``TURNS``). A row whose
speaker's turns are others now is not read, whichever edit or older version changed them.

WHEN IT GOES. When its voice is dismissed or loses its turns (Undo of that edit puts it
back), when its recording goes to the Trash, when the person it was named for is deleted, and
all of them with "Delete all saved voices" (SPK-16). Like the voiceprints of people, none
ever leaves the core.
"""
from __future__ import annotations

from typing import Iterable

import numpy as np

from .embed import Voiceprint, usable

# What the turns of the speaker ``p.speaker_id`` are, as text.
TURNS = ("(SELECT COUNT(*) || ':' || CAST(ROUND(TOTAL(t.start_s) * 1000) AS INTEGER) || ':' || "
         "CAST(ROUND(TOTAL(t.end_s) * 1000) AS INTEGER) FROM speaker_turns t WHERE t.speaker_id = {})")
_COLUMNS = "speaker_id, model, vector, speech_s, turns, created_at"


def keep(conn, speaker_id: int, voice: Voiceprint, *, now: str) -> None:
    """Write ``speaker_id``'s voiceprint, made from the turns it has now, over any before."""
    conn.execute(f"INSERT OR REPLACE INTO speaker_prints({_COLUMNS}) VALUES (?, ?, ?, ?, {TURNS.format('?')}, ?)",
                 (speaker_id, voice.model, np.asarray(voice.vector, dtype="<f4").tobytes(),
                  round(float(voice.seconds), 3), speaker_id, now))


def load(conn, speaker_ids: Iterable[int], model: str) -> dict:
    """``{speaker id: Voiceprint}`` for those of ``speaker_ids`` whose row counts."""
    found = {}
    ids = [int(k) for k in speaker_ids]
    for at in range(0, len(ids), 500):
        some = ids[at:at + 500]
        for k, blob, seconds in conn.execute(
                f"SELECT p.speaker_id, p.vector, p.speech_s FROM speaker_prints p WHERE p.model = ? "
                f"AND p.speaker_id IN ({','.join('?' * len(some))}) AND p.turns = {TURNS.format('p.speaker_id')}",
                [model, *some]):
            vector = np.frombuffer(blob, dtype="<f4")
            if usable(vector):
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


"""Schema version 7: voiceprints that know what they were made from, and one kept for
every voice, named or not (2026-12-23).

``apply`` is the schema step, run inside the one transaction ``_apply_version`` opens,
with ``conn.execute`` only and every statement guarded, as versions 2 to 6 are. It only
adds, so a version 6 binary still opens and uses the store (R14):

* ``voiceprints.talk_s`` and ``speech_s``: the talk of the speaker a voiceprint was taken
  from, and the solo speech in it. Before, a voiceprint's weight was read from its
  speaker's row, which a merge empties. ``talk_s`` is filled for the rows already stored,
  from the speaker the turns are now under; ``speech_s`` was never recorded and stays NULL.
* ``speaker_prints``: the voiceprint of each voice of a labelled recording, whether it has
  a name or not, so that a voice is heard once and compared any number of times without its
  audio. ``turns`` says what the speaker's turns were (``voiceprints.turns_key``); a row whose
  turns have changed is not used. The foreign key removes a row with its speaker, whichever
  binary removes that.
* indexes on ``speaker_turns``, which had none: every read of one recording's turns, or one
  speaker's, went through the turns of all of them.
"""
from __future__ import annotations

import sqlite3

from .migrate_v6 import _add_columns

VOICEPRINT_COLUMNS = (("talk_s", "REAL"), ("speech_s", "REAL"))
STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS speaker_prints (
      speaker_id INTEGER PRIMARY KEY REFERENCES speakers(id) ON DELETE CASCADE,
      model TEXT NOT NULL,
      vector BLOB NOT NULL,
      speech_s REAL NOT NULL,
      turns TEXT NOT NULL,
      created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_speaker_turns_session ON speaker_turns(session_id, start_s)",
    "CREATE INDEX IF NOT EXISTS idx_speaker_turns_speaker ON speaker_turns(speaker_id, start_s)",
    "UPDATE voiceprints SET talk_s = (SELECT r.talk_s FROM speakers k "
    "JOIN speakers r ON r.id = COALESCE(k.merged_into, k.id) WHERE k.id = voiceprints.source_speaker_id) "
    "WHERE talk_s IS NULL",
)


def apply(conn: sqlite3.Connection) -> None:
    """The version 7 schema step. ``conn.execute`` only (see the module docstring)."""
    _add_columns(conn, "voiceprints", VOICEPRINT_COLUMNS)
    for statement in STATEMENTS:
        conn.execute(statement)

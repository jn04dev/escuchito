"""Schema version 6: the data model of spec appendix A (lane L02).

``apply`` is the schema step. It runs inside the one transaction ``_apply_version``
opens, after MIG-1's backup (``db/backup.py``), and uses ``conn.execute`` only, so the
step and its version stamp commit or roll back together. Every statement is guarded to
be idempotent, as versions 2 to 5 are, so a store that already carries a column or a
table cannot be bricked by the step.

What it does and does not touch (MIG-2, MIG-4, AUD-10):

* It adds the columns and tables below and nothing else: no version 5 column changes, no
  ``meta`` key changes, and no file is read or written. The only row updates are
  ``mark_legacy``'s, in two version 6 columns (the next point).
* It marks every segment already transcribed as ``legacy`` in ``kept_audio_state`` and
  sets ``speakers_status`` to ``no_audio`` on the sessions that hold one. The reconciler
  then keeps no audio and queues no speaker step for them (spec appendix A, AUD-10).
* ``logical_day`` and ``lines_fts`` stay empty: the resumable fill job fills them after
  this step, outside its transaction (MIG-1; lane L10).
"""
from __future__ import annotations

import sqlite3

SEGMENT_COLUMNS = (
    ("asr_words", "TEXT"),  # JSON [[start_s, end_s, "word"], ...]
    ("asr_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("kept_audio_path", "TEXT"),  # NULL once expired or never kept
    ("kept_audio_format", "TEXT"),  # 'm4a' in 1.0.0
    ("kept_audio_state", "TEXT"),  # NULL (to do) | kept | expired | failed | legacy
)
SESSION_COLUMNS = (
    ("speakers_status", "TEXT"),  # none | pending | running | ready | failed | no_audio
    ("speaker_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("logical_day", "TEXT"),  # YYYY-MM-DD; recomputed when day parts change
)
TABLES = (
    """CREATE TABLE IF NOT EXISTS people (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL,
      name_key TEXT NOT NULL UNIQUE,           -- the name, NFC-normalised and case-folded
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS speakers (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      session_id INTEGER NOT NULL REFERENCES sessions(id),
      label INTEGER NOT NULL,                  -- 1-based, order of first appearance
      person_id INTEGER REFERENCES people(id),
      merged_into INTEGER REFERENCES speakers(id),
      talk_s REAL NOT NULL,
      clip_path TEXT, clip_at_s REAL,
      dismissed INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL,
      UNIQUE (session_id, label))""",
    """CREATE TABLE IF NOT EXISTS voiceprints (  -- belongs to the person (SPK-16)
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      person_id INTEGER NOT NULL REFERENCES people(id),
      model TEXT NOT NULL,
      vector BLOB NOT NULL,
      source_session_id INTEGER,               -- for reference only; outlives the recording
      source_speaker_id INTEGER,               -- unnaming or renaming that speaker removes the row
      created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS speaker_turns (  -- times on the session clock
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      session_id INTEGER NOT NULL REFERENCES sessions(id),
      speaker_id INTEGER NOT NULL REFERENCES speakers(id),
      start_s REAL NOT NULL, end_s REAL NOT NULL,
      source TEXT NOT NULL CHECK (source IN ('engine','user')))""",
    """CREATE TABLE IF NOT EXISTS speaker_suggestions (
      speaker_id INTEGER NOT NULL REFERENCES speakers(id),
      person_id INTEGER NOT NULL REFERENCES people(id),
      score REAL NOT NULL,
      state TEXT NOT NULL CHECK (state IN ('offered','accepted','rejected')),
      created_at TEXT NOT NULL,
      PRIMARY KEY (speaker_id, person_id))""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS lines_fts USING fts5(
      text, session_id UNINDEXED, segment_id UNINDEXED, start_s UNINDEXED, end_s UNINDEXED,
      tokenize = 'unicode61 remove_diacritics 2')""",  # a line is (segment_id, start_s)
)


def _add_columns(conn: sqlite3.Connection, table: str, columns) -> None:
    have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, decl in columns:
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def mark_legacy(conn: sqlite3.Connection) -> None:
    """AUD-10: what 0.2.10 transcribed is legacy, and its sessions have no audio to label."""
    conn.execute("UPDATE segments SET kept_audio_state = 'legacy' "
                 "WHERE status = 'transcribed' AND kept_audio_state IS NULL")
    conn.execute("UPDATE sessions SET speakers_status = 'no_audio' WHERE speakers_status IS NULL "
                 "AND id IN (SELECT session_id FROM segments WHERE kept_audio_state = 'legacy')")


def apply(conn: sqlite3.Connection) -> None:
    """The version 6 schema step. ``conn.execute`` only (see the module docstring)."""
    _add_columns(conn, "segments", SEGMENT_COLUMNS)
    _add_columns(conn, "sessions", SESSION_COLUMNS)
    for statement in TABLES:
        conn.execute(statement)
    mark_legacy(conn)

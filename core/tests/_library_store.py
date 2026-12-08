"""A version 6 store in a temporary folder, and a builder for the library's tests (lane L10).

Every recording here is synthetic: made-up words, speakers by number, people with code
names. ``StoreCase`` makes the store under a temporary home (PD-5's guard refuses the
real one) and closes it after the test.
"""
import json
import tempfile
import unittest
from pathlib import Path

from escuchito_core.config import Paths
from escuchito_core.db import open_db

NOW = "2026-11-17T12:00:00-07:00"


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = Paths(home=self.root / "home", transcripts_dir=self.root / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        self._uuid = 0

    def session(self, started_at=NOW, *, kind="live", status="published", title=None,
                title_source=None, created_at=None, transcript_path=None, review=None,
                updated_at=NOW, speakers_status=None):
        """One recording; ``review`` is its ``review.<id>`` record."""
        self._uuid += 1
        ident = self.conn.execute(
            "INSERT INTO sessions(uuid, kind, status, started_at, ended_at, user_title, title_source, "
            "transcript_path, created_at, updated_at, speakers_status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (f"u{self._uuid:04d}", kind, status, started_at, started_at, title, title_source,
             transcript_path, created_at or started_at, updated_at, speakers_status)).lastrowid
        if review is not None:
            self.set_review(ident, review)
        return ident

    def set_review(self, ident, record):
        value = record if isinstance(record, str) else json.dumps(record)
        self.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                          "SET value = excluded.value", (f"review.{ident}", value))

    def segment(self, session_id, lines=(), *, seq=None, status="transcribed", source="mic",
                started_at=NOW, ended_at=None, duration_s=None, words=None, incomplete=None,
                withheld=None, media_path=None, kept_state=None, kept_path=None):
        """One segment; ``lines`` are ``(start_s, end_s, text)`` within the segment."""
        if seq is None:
            seq = self.conn.execute("SELECT COUNT(*) FROM segments WHERE session_id = ?",
                                    (session_id,)).fetchone()[0]
        asr = json.dumps([[s, e, t, "en"] for s, e, t in lines]) if status == "transcribed" else None
        return self.conn.execute(
            "INSERT INTO segments(session_id, seq, source, status, started_at, ended_at, duration_s, "
            "start_reason, asr_segments, asr_words, incomplete_reason, withheld_reason, media_path, "
            "kept_audio_state, kept_audio_path) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (session_id, seq, source, status, started_at, ended_at or started_at, duration_s, "voice",
             asr, json.dumps(words) if words is not None else None, incomplete, withheld, media_path,
             kept_state, kept_path)).lastrowid

    def person(self, name):
        return self.conn.execute(
            "INSERT INTO people(name, name_key, created_at, updated_at) VALUES (?,?,?,?)",
            (name, name.casefold(), NOW, NOW)).lastrowid

    def speaker(self, session_id, label, *, person_id=None, talk_s=1.0, merged_into=None, clip=None):
        return self.conn.execute(
            "INSERT INTO speakers(session_id, label, person_id, merged_into, talk_s, clip_path, created_at) "
            "VALUES (?,?,?,?,?,?,?)", (session_id, label, person_id, merged_into, talk_s, clip, NOW)).lastrowid

    def turn(self, session_id, speaker_id, start_s, end_s, source="engine"):
        self.conn.execute("INSERT INTO speaker_turns(session_id, speaker_id, start_s, end_s, source) "
                          "VALUES (?,?,?,?,?)", (session_id, speaker_id, start_s, end_s, source))

    def marker(self, session_id, segment_id, offset_s, wall_clock):
        self.conn.execute("INSERT INTO markers(session_id, segment_id, wall_clock, audio_offset_s, created_at) "
                          "VALUES (?,?,?,?,?)", (session_id, segment_id, wall_clock, offset_s, NOW))

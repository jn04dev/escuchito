"""Shared pieces of the kept-audio row tests of lane L31 (L09's deferred rows): a scratch
home's commands and ingest rows, the keep step's named points, and a stand-in crash.

Every file is made by the test in a scratch home (``tests._audio_home``).
"""
from datetime import timedelta
from unittest import mock

from tests._audio_home import NOW
from escuchito_core.audio_store import convert

DUE = NOW + timedelta(days=31)   # past the default retention of 30 days


def raw_command(home, kind, payload_text):
    """A pending command whose payload is stored exactly as ``payload_text``."""
    return home.conn.execute("INSERT INTO commands(kind, payload, created_at) VALUES (?,?,?)",
                             (kind, payload_text, NOW.isoformat())).lastrowid


def at_point(point, action):
    """Run ``action`` when the keep step reaches ``point`` of AUD-2's order."""
    return mock.patch.object(convert, "_checkpoint", lambda reached: action() if reached == point else None)


class Crash(BaseException):
    """The process died here."""


def crash(point):
    def die():
        raise Crash(point)
    return at_point(point, die)


def import_row(home, session, status="copied", original=None):
    """An ingest row for ``session``'s import, in ``status``."""
    return home.conn.execute(
        "INSERT INTO ingest_files(sha256, size_bytes, original_path, original_name, source_kind, "
        "first_seen_at, session_id, status) VALUES (?,?,?,?,?,?,?,?)",
        (f"{session:064x}", 1, str(original or home.root / "watch" / "dropped.wav"), "dropped.wav", "watch",
         NOW.isoformat(), session, status)).lastrowid


def import_status(home, row):
    return home.conn.execute("SELECT status FROM ingest_files WHERE id = ?", (row,)).fetchone()[0]

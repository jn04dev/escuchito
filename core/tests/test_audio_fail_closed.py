"""Every path of lane L09 that deletes fails closed (agent lesson L16; plan review W14).

Each is pointed at a store it cannot read (a file that is not a database) and at an old
store (one missing the version 6 columns), with files in place that it would otherwise
remove, and must raise with every file still there.
"""
import sqlite3
import unittest

from datetime import timedelta

from tests._audio_home import CREATED, AudioHome, speech_wav
from escuchito_core import audio_store
from escuchito_core.audio_store import expire


def unreadable_store(home):
    path = home.root / "not-a-store.sqlite3"
    path.write_bytes(b"this is not a database " * 64)
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def old_store(home):
    """The scratch home's own store taken back to version 5: no kept-audio columns."""
    conn = home.conn
    for column in ("kept_audio_path", "kept_audio_format", "kept_audio_state"):
        conn.execute(f"ALTER TABLE segments DROP COLUMN {column}")
    conn.execute("ALTER TABLE sessions DROP COLUMN speakers_status")
    conn.execute("PRAGMA user_version = 5")
    return conn


class KeepStepFailsClosedTests(unittest.TestCase):
    def setUp(self):
        self.home = AudioHome(self)
        kept = self.home.paths.kept_dir
        kept.mkdir()
        session = self.home.session()
        self.files = [kept / ".keep-1-0123456789abcdef0123456789abcdef.m4a", kept / "2.m4a"]
        for path in self.files:
            path.write_bytes(b"synthetic")
        for n in (1, 2, 3):
            source = self.home.place(speech_wav(60), "staging", f"mic-{n}.wav")
            self.home.segment(session, path=source, duration_s=60.0,
                              state="kept" if n == 3 else None,
                              kept_path=kept / "3.m4a" if n == 3 else None)
            self.files.append(source)

    def assertNothingDeleted(self, conn):
        with self.assertRaises(sqlite3.DatabaseError):
            audio_store.reconcile_step(self.home.reconcile_ctx(first_tick=True, conn=conn))
        self.assertEqual([p.name for p in self.files if not p.exists()], [])

    def test_an_unreadable_store(self):
        self.assertNothingDeleted(unreadable_store(self.home))

    def test_a_store_without_the_version_6_columns(self):
        self.assertNothingDeleted(old_store(self.home))



class ExpiryFailsClosedTests(unittest.TestCase):
    def setUp(self):
        self.home = AudioHome(self)
        session = self.home.session()
        kept = self.home.paths.kept_dir
        kept.mkdir()
        seg = self.home.segment(session, state="kept")
        self.files = [kept / f"{seg}.m4a"]
        self.files[0].write_bytes(b"synthetic kept audio")
        self.home.conn.execute("UPDATE segments SET kept_audio_path = ? WHERE id = ?",
                               (str(self.files[0]), seg))
        failed = self.home.place(speech_wav(60), "staging", "mic-failed.wav")
        self.home.segment(session, path=failed, state="failed")
        self.files.append(failed)

    def assertNothingDeleted(self, conn):
        with self.assertRaises(sqlite3.DatabaseError):
            expire.expire(conn, self.home.paths, self.home.settings, CREATED + timedelta(days=400))
        self.assertEqual([p.name for p in self.files if not p.exists()], [])

    def test_an_unreadable_store(self):
        self.assertNothingDeleted(unreadable_store(self.home))

    def test_a_store_without_the_version_6_columns(self):
        self.assertNothingDeleted(old_store(self.home))


if __name__ == "__main__":
    unittest.main()

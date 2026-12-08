"""Expiry's finish and an import's release, through the production path (lane L31, L09
deferred row 15; the fix round's A3 and A4). Each test fails when the rule it names is
removed.

Every file is made by the test in a scratch home (``tests._audio_home``).
"""
import unittest
from datetime import timedelta
from unittest import mock

from tests._audio_home import NOW, AudioHome, speech_wav
from tests._audio_rows import Crash, import_row, import_status
from escuchito_core import audio_store
from escuchito_core.audio_store import expire, guards
from escuchito_core.settings import Settings

DUE = NOW + timedelta(days=31)


def crash_at_removal():
    """The process dies as the source guard is about to remove a source."""
    return mock.patch.object(guards, "remove_source", side_effect=Crash("removal"))


class ProductionPathTests(unittest.TestCase):
    def test_expiry_finishes_a_segment_the_keep_step_kept(self):
        # A3: in production the keep step has removed the source already, so expiry finds
        # it gone (ABSENT) and must count the row done with it.
        home = AudioHome(self)
        wav = home.place(speech_wav(60), "staging", "mic-synthetic.wav")
        seg = home.segment(home.session(), path=wav, duration_s=60.0)
        self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 1)
        self.assertFalse(wav.exists())
        self.assertIsNotNone(home.row(seg)["media_path"])
        expire.expire(home.conn, home.paths, Settings(), DUE)
        row = home.row(seg)
        self.assertEqual((row["kept_audio_state"], row["kept_audio_path"]), ("expired", None))
        self.assertEqual(home.kept_names(), [])


class ReleaseOrderTests(unittest.TestCase):
    """A4: an import is released in a transaction committed before its copy goes, so a
    crash between the two leaves ``processed`` with the copy still there (the watcher
    ignores it), never ``copied`` with no copy."""

    def an_import(self, home, state=None):
        session = home.session(kind="ingest")
        copy = home.place(speech_wav(60), "staging", f"import-{session}.wav")
        seg = home.segment(session, path=copy, source="file", duration_s=60.0, state=state)
        return seg, copy, import_row(home, session, "copied")

    def test_expiry_releases_a_failed_import_before_it_removes_the_copy(self):
        home = AudioHome(self)
        _seg, copy, row = self.an_import(home, state="failed")
        with crash_at_removal(), self.assertRaises(Crash):
            expire.expire(home.conn, home.paths, Settings(), DUE)
        home.conn.rollback()   # what a process that died had not committed
        self.assertEqual((import_status(home, row), copy.exists()), ("processed", True))
        expire.expire(home.conn, home.paths, Settings(), DUE)   # the next pass
        self.assertFalse(copy.exists())

    def test_the_start_up_clean_up_releases_an_import_before_it_removes_the_copy(self):
        # A7: the watcher's start-up pass put a kept import's copy back and set its row
        # ``copied`` again; the clean-up releases it before it removes that copy.
        home = AudioHome(self)
        seg, copy, row = self.an_import(home)
        self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 1)
        copy.write_bytes(speech_wav(60).read_bytes())   # copied back
        home.conn.execute("UPDATE ingest_files SET status = 'copied' WHERE id = ?", (row,))
        with crash_at_removal(), self.assertRaises(Crash):
            audio_store.reconcile_step(home.reconcile_ctx(first_tick=True))
        home.conn.rollback()
        self.assertEqual((home.row(seg)["kept_audio_state"], import_status(home, row), copy.exists()),
                         ("kept", "processed", True))

    def test_keeping_one_import_releases_no_other(self):
        home = AudioHome(self)
        first, _copy, first_row = self.an_import(home)
        second_session = home.session(kind="ingest")
        home.segment(second_session, path=home.place(speech_wav(60), "staging", "other.wav"),
                     source="file", status="captured", duration_s=60.0)
        second_row = import_row(home, second_session, "copied")
        self.assertEqual(audio_store.reconcile_step(home.reconcile_ctx()), 1)
        self.assertEqual(home.row(first)["kept_audio_state"], "kept")
        self.assertEqual((import_status(home, first_row), import_status(home, second_row)),
                         ("processed", "copied"))


if __name__ == "__main__":
    unittest.main()

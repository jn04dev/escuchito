"""Fixes to the daily expiry of kept audio from lane L09's deferred rows (lane L31): each
test names its row.

Every file here is made by the test in a scratch home (``tests._audio_home``).
"""
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from tests._audio_home import NOW, AudioHome, speech_wav
from tests._audio_rows import DUE, import_row, import_status
from escuchito_core.audio_store import expire
from escuchito_core.settings import Settings


class SourceOutOfScopeTests(unittest.TestCase):
    def test_a_source_outside_the_removal_folders_ends_its_row_with_one_warning(self):
        # Row 11: refused for good (not in ``staging`` or ``audio``), so the row expires
        # with one last warning and the file is left; no warning a day after that.
        for state in ("failed", "kept"):
            with self.subTest(state=state):
                home = AudioHome(self)
                gated = home.place(speech_wav(60), "gated", "set-aside.wav")
                seg = home.segment(home.session(), path=gated, duration_s=60.0, state=state,
                                   kept_path=home.paths.kept_dir / "1.m4a" if state == "kept" else None)
                with self.assertLogs("escuchito_core.audio_store", "WARNING") as first:
                    expire.expire(home.conn, home.paths, Settings(), DUE)
                self.assertEqual(home.row(seg)["kept_audio_state"], "expired")
                self.assertIsNone(home.row(seg)["kept_audio_path"])
                self.assertTrue(gated.exists())
                self.assertEqual(len(first.records), 1, first.output)
                with self.assertNoLogs("escuchito_core.audio_store", "WARNING"):
                    expire.expire(home.conn, home.paths, Settings(), DUE + timedelta(days=1))


class LinkAtKeptNameTests(unittest.TestCase):
    def test_expiry_removes_a_link_at_the_kept_name_without_following_it(self):
        # Row 12: the row's kept path is cleared, so no link is left that no row names.
        home = AudioHome(self)
        target = home.root / "outside.m4a"
        target.write_bytes(b"not the app's")
        seg = home.segment(home.session(), state="kept", kept_path=home.paths.kept_dir / "1.m4a")
        link = home.paths.kept_dir / f"{seg}.m4a"
        link.parent.mkdir(exist_ok=True)
        link.symlink_to(target)
        done = expire.expire(home.conn, home.paths, Settings(), DUE)
        self.assertFalse(link.is_symlink())
        self.assertTrue(target.exists())
        self.assertEqual(done["kept_files"], 0)   # no audio went
        self.assertIsNone(home.row(seg)["kept_audio_path"])


class StuckFileTests(unittest.TestCase):
    def test_a_file_that_cannot_be_removed_holds_back_no_later_row(self):
        # Row 24: the error is logged per row, the row is left for the next pass, and the
        # pass goes on.
        home = AudioHome(self)
        home.paths.kept_dir.mkdir(exist_ok=True)
        segs = []
        for n in range(2):
            seg = home.segment(home.session(), state="kept", kept_path=home.paths.kept_dir / f"{n + 1}.m4a")
            (home.paths.kept_dir / f"{seg}.m4a").write_bytes(b"synthetic kept audio")
            segs.append(seg)
        stuck = home.paths.kept_dir / f"{segs[0]}.m4a"
        real_unlink = expire.os.unlink

        def unlink(path, *args, **kwargs):
            if Path(path) == stuck:
                raise PermissionError(1, "Operation not permitted", str(path))
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(expire.os, "unlink", unlink), \
                self.assertLogs("escuchito_core.audio_store.expire", "WARNING"):
            done = expire.expire(home.conn, home.paths, Settings(), DUE)
        self.assertFalse((home.paths.kept_dir / f"{segs[1]}.m4a").exists())
        self.assertEqual(done["kept_files"], 1)
        self.assertTrue(stuck.exists())
        self.assertEqual(home.row(segs[0])["kept_audio_path"], str(home.paths.kept_dir / "1.m4a"))
        expire.expire(home.conn, home.paths, Settings(), DUE)   # the next pass takes it up
        self.assertFalse(stuck.exists())
        self.assertIsNone(home.row(segs[0])["kept_audio_path"])


class CopiedBackAfterExpiryTests(unittest.TestCase):
    def test_an_expired_imports_copy_put_back_by_the_watcher_goes_at_the_next_pass(self):
        # Row 22: the watcher's start-up pass copied the import back after expiry released
        # it (row ``copied`` again). ``states.expirable`` selects that row again, so the
        # next pass releases it and removes the copy (AUD-9).
        home = AudioHome(self)
        session = home.session(kind="ingest")
        copy = home.place(speech_wav(60), "staging", "abc-1.wav")
        seg = home.segment(session, path=copy, source="file", duration_s=60.0, state="expired")
        row = import_row(home, session, "copied")
        expire.expire(home.conn, home.paths, Settings(), NOW)   # whatever the retention
        self.assertFalse(copy.exists())
        self.assertEqual(import_status(home, row), "processed")
        self.assertEqual(home.row(seg)["kept_audio_state"], "expired")
        with mock.patch.object(expire.guards, "remove_source", wraps=expire.guards.remove_source) as removal:
            expire.expire(home.conn, home.paths, Settings(), NOW)
        removal.assert_not_called()   # once released, the row is not read again

    def test_an_expired_import_whose_row_is_finished_is_not_read_again(self):
        home = AudioHome(self)
        session = home.session(kind="ingest")
        copy = home.place(speech_wav(60), "staging", "abc-1.wav")
        home.segment(session, path=copy, source="file", duration_s=60.0, state="expired")
        import_row(home, session, "processed")
        expire.expire(home.conn, home.paths, Settings(), DUE)
        self.assertTrue(copy.exists())   # nothing names it as copied back, so nothing reads it


if __name__ == "__main__":
    unittest.main()

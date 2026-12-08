"""Fixes to the Trash's share of the kept audio and imports from lane L09's deferred rows
(lane L31): each test names its row.

Every file here is made by the test in a scratch home (``tests._audio_home``).
"""
import unittest
from pathlib import Path

from tests._audio_home import NOW, AudioHome, speech_wav
from tests._audio_rows import DUE, import_row, import_status
from escuchito_core import trash
from escuchito_core.audio_store import expire
from escuchito_core.pipeline.decode import DecodingFolderSource
from escuchito_core.pipeline.ingest import PriorityWorkQueue, WatchIngest
from escuchito_core.settings import Settings


class StillNeedsTests(unittest.TestCase):
    """Row 21: the Trash and the source guard share one rule for "still needs": a segment
    that is kept or expired needs its source no more. A recording in the Trash needs none
    for the Trash, which moves the file to the Mac Trash; for the source guard, which
    removes it for good, it still does (ADV-F1). A (failed conversion, due) and B (a failed
    transcription) share a staged file."""

    def setUp(self):
        self.home = home = AudioHome(self)
        self.shared = home.place(speech_wav(60), "staging", "shared.wav")
        self.first = home.segment(home.session(), path=self.shared, duration_s=60.0, state="failed")
        self.second_session = home.session(status="failed")
        home.segment(self.second_session, path=self.shared, status="failed", duration_s=60.0)
        self.bin = home.root / "mac-trash"
        self.bin.mkdir()

    def move(self, path):
        return str(Path(path).rename(self.bin / Path(path).name))

    def empty_the_trash(self):
        self.home.review(self.second_session, {"deleted": True, "deleted_at": NOW.isoformat()})
        result = trash.empty_deleted(self.home.conn, self.home.paths, now=DUE, mover=self.move)
        self.assertEqual(result["trashed"], 1, result)

    def test_expiry_then_the_trash_takes_the_file(self):
        expire.expire(self.home.conn, self.home.paths, Settings(), DUE)
        self.assertEqual(self.home.row(self.first)["kept_audio_state"], "expired")
        self.empty_the_trash()
        self.assertFalse(self.shared.exists())
        self.assertEqual(sorted(p.name for p in self.bin.iterdir()), ["shared.wav"])

    def test_the_trash_then_expiry_leaves_the_file_its_plan_left(self):
        self.empty_the_trash()
        self.assertTrue(self.shared.exists())   # A still needed it then
        expire.expire(self.home.conn, self.home.paths, Settings(), DUE)
        self.assertTrue(self.shared.exists())   # B's audio, never moved to the Mac Trash
        self.assertEqual(self.home.row(self.first)["kept_audio_state"], "expired")

    def test_a_pending_command_still_holds_the_file_for_the_trash(self):
        # A8: a pending command on the expired segment's recording keeps the file.
        expire.expire(self.home.conn, self.home.paths, Settings(), DUE)
        first_session = self.home.row(self.first)["session_id"]
        self.home.command("set_title", {"session_id": first_session})
        self.empty_the_trash()
        self.assertTrue(self.shared.exists())


class TrashedImportTests(unittest.TestCase):
    def test_the_trash_finishes_an_imports_row_so_the_next_start_does_not_copy_it_back(self):
        # Row 13: when the Trash takes the import's copy in ``staging/``, the import's row
        # is released (``processed``) first, as the keep step and expiry release it.
        home = AudioHome(self)
        watch = home.root / "watch"
        watch.mkdir()
        original = watch / "dropped.wav"
        original.write_bytes(speech_wav(60).read_bytes())
        session = home.session(kind="ingest")
        copy = home.place(speech_wav(60), "staging", "abc-1.wav")
        home.segment(session, path=copy, source="file", duration_s=60.0)
        row = import_row(home, session, "copied", original=original)
        home.review(session, {"deleted": True, "deleted_at": NOW.isoformat()})
        bin_ = home.root / "mac-trash"
        bin_.mkdir()
        result = trash.empty_deleted(home.conn, home.paths, now=DUE,
                                     mover=lambda path: str(Path(path).rename(bin_ / Path(path).name)))
        self.assertEqual(result["trashed"], 1, result)
        self.assertFalse(copy.exists())
        self.assertEqual(import_status(home, row), "processed")
        watcher = WatchIngest(home.conn, PriorityWorkQueue(), DecodingFolderSource(watch, home.paths.staging_dir))
        self.assertEqual(watcher.reconcile(), [])   # the next start
        self.assertEqual(sorted(p.name for p in home.paths.staging_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

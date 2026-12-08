"""An expired import's copy that the watcher put back stays expiry's work until its removal
has ended (lane L31, fix round 1, A2-R; AUD-5, AUD-9).

Expiry releases the import (its ingest row ``copied`` to ``processed``, committed) before
it removes the copy, and the release ended the only reason the row was read. Now the same
transaction marks the row's expiry as not finished, so a removal that is refused, raises
or is cut short by a stop is taken up by the next pass, and a row that has finished is
read no more.

Every file here is made by the test in a scratch home (``tests._audio_home``).
"""
import os
import unittest
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest import mock

from tests._audio_home import NOW, AudioHome, speech_wav
from tests._audio_rows import Crash, import_row, import_status
from escuchito_core import trash
from escuchito_core.audio_store import expire, guards
from escuchito_core.settings import Settings


class CopiedBackTests(unittest.TestCase):
    """An expired import (no kept path) whose copy the watcher's start-up pass put back:
    its ingest row reads ``copied`` again, so expiry reads it, whatever the retention."""

    def setUp(self):
        self.home = home = AudioHome(self)
        self.session = home.session(kind="ingest")
        self.copy = home.place(speech_wav(60), "staging", "abc-1.wav")
        self.seg = home.segment(self.session, path=self.copy, source="file", duration_s=60.0, state="expired")
        self.ingest = import_row(home, self.session, "copied")

    def expire(self, day=0):
        return expire.expire(self.home.conn, self.home.paths, Settings(), NOW + timedelta(days=day))

    def assert_finished_and_read_no_more(self):
        self.assertFalse(self.copy.exists())
        row = self.home.row(self.seg)
        self.assertEqual((row["kept_audio_state"], row["kept_audio_path"]), ("expired", None))
        self.assertEqual(import_status(self.home, self.ingest), "processed")
        with mock.patch.object(guards, "remove_source", wraps=guards.remove_source) as removal:
            self.expire(day=3)
        removal.assert_not_called()

    def assert_still_work(self):
        self.assertTrue(self.copy.exists())
        self.assertEqual(import_status(self.home, self.ingest), "processed")   # released first

    def test_a_refused_removal_is_tried_again_and_finishes(self):
        second = self.home.root / "second-link.wav"
        os.link(self.copy, second)   # a file with two links is refused for now
        self.expire()
        self.assert_still_work()
        second.unlink()
        self.expire(day=1)
        self.assertFalse(self.copy.exists(), "the copy stayed with no pass left to remove it")
        self.assert_finished_and_read_no_more()

    def test_a_removal_that_raises_is_tried_again_and_finishes(self):
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if Path(path) == self.copy:
                raise PermissionError(1, "Operation not permitted", str(path))
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(guards.os, "unlink", unlink), \
                self.assertLogs("escuchito_core.audio_store.expire", "WARNING"):
            self.expire()
        self.assert_still_work()
        self.expire(day=1)
        self.assertFalse(self.copy.exists(), "the copy stayed with no pass left to remove it")
        self.assert_finished_and_read_no_more()

    def test_a_stop_at_the_removal_is_taken_up_by_the_next_pass(self):
        with mock.patch.object(guards, "remove_source", side_effect=Crash("removal")):
            with self.assertRaises(Crash):
                self.expire()
        self.assert_still_work()
        self.expire(day=1)
        self.assertFalse(self.copy.exists(), "the copy stayed with no pass left to remove it")
        self.assert_finished_and_read_no_more()

    def test_a_stop_just_after_the_release_commits_is_taken_up_by_the_next_pass(self):
        # The process stops as soon as the transaction that released the import has
        # committed: whatever keeps the work readable must have committed with it.
        real = expire.immediate_transaction

        @contextmanager
        def then_stop(conn):
            with real(conn):
                yield
            if import_status(self.home, self.ingest) == "processed":
                raise Crash("just after the release")

        with mock.patch.object(expire, "immediate_transaction", then_stop), self.assertRaises(Crash):
            self.expire()
        self.assert_still_work()
        self.expire(day=1)
        self.assertFalse(self.copy.exists(), "the copy stayed with no pass left to remove it")
        self.assert_finished_and_read_no_more()

    def test_the_hold_of_a_trash_move_not_finished_ends_with_the_move(self):
        # A1-R's refusal. B, a re-transcribe of the import that failed to transcribe, was
        # planned for the Trash while a command on A was pending, so its plan left the copy
        # to A; the move of B's transcript fails. A's removal is refused until B's move
        # completes; A's next pass then ends A's row and leaves the copy, which B, in the
        # Trash, still needs (ADV-F1).
        b_session = self.home.session(kind="ingest", status="failed")
        self.home.segment(b_session, path=self.copy, source="file", status="failed", duration_s=60.0)
        transcript = self.home.paths.library_dir / "b.md"
        transcript.parent.mkdir(exist_ok=True)
        transcript.write_text("synthetic transcript\n")
        self.home.conn.execute("UPDATE sessions SET transcript_path = ? WHERE id = ?", (str(transcript), b_session))
        command = self.home.command("set_title", {"session_id": self.session})
        self.home.review(b_session, {"deleted": True, "deleted_at": NOW.isoformat()})
        bin_ = self.home.root / "mac-trash"
        bin_.mkdir()

        def fail(path):
            raise OSError("macOS could not move this file to Trash")

        self.assertEqual(trash.empty_deleted(self.home.conn, self.home.paths, now=NOW, mover=fail)["failed"], 1)
        self.home.conn.execute("UPDATE commands SET done_at = ? WHERE id = ?", (NOW.isoformat(), command))
        self.expire()
        self.assert_still_work()
        result = trash.empty_deleted(self.home.conn, self.home.paths, now=NOW,
                                     mover=lambda path: str(Path(path).rename(bin_ / Path(path).name)))
        self.assertEqual(result["trashed"], 1)
        self.assertEqual(sorted(p.name for p in bin_.iterdir()), ["b.md"])
        self.expire(day=1)
        self.assertTrue(self.copy.exists(), "B's audio was removed outside the Mac Trash")
        row = self.home.row(self.seg)
        self.assertEqual((row["kept_audio_state"], row["kept_audio_path"]), ("expired", None))
        self.assertEqual(import_status(self.home, self.ingest), "processed")
        with mock.patch.object(guards, "remove_source", wraps=guards.remove_source) as removal:
            self.expire(day=3)
        removal.assert_not_called()


if __name__ == "__main__":
    unittest.main()

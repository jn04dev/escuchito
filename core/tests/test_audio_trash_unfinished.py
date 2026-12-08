"""A recording that shares a source stops needing it only once its Trash move has
completed (``trashed_at``), the rule ``trash._shared`` uses (lane L31, fix round 1, A1-R).

A committed Trash plan whose move has not finished still protects the source: the keep
step, the start-up clean-up and expiry of the other recordings leave it, so a failed move
never ends with the file removed instead of moved to the Mac Trash. Once the move is
retried and completes, the others' work finishes. A recording whose completed plan left
the file out, as another still needed it, and whose own segment still needs it keeps it
from the source guard: the file stays, as it may be the last copy of that recording's
audio (fix round 3, ADV-F1).

Every file here is made by the test in a scratch home (``tests._audio_home``).
"""
import unittest
from datetime import timedelta
from pathlib import Path

from tests._audio_home import NOW, AudioHome, speech_wav
from tests._audio_rows import DUE, import_row
from escuchito_core import review, trash
from escuchito_core.audio_store import convert, expire, states
from escuchito_core.settings import Settings


class TrashBin:
    """A stand-in for the Mac Trash: a folder in the scratch root, and a mover that can be
    made to fail as macOS can."""

    def __init__(self, home):
        self.folder = home.root / "mac-trash"
        self.folder.mkdir()
        self.failing = False

    def __call__(self, path):
        if self.failing:
            raise OSError("macOS could not move this file to Trash")
        return str(Path(path).rename(self.folder / Path(path).name))

    def names(self) -> list:
        return sorted(p.name for p in self.folder.iterdir())


def empty_deleted(home, bin_) -> dict:
    return trash.empty_deleted(home.conn, home.paths, now=DUE, mover=bin_)


class FailedMoveTests(unittest.TestCase):
    """Recording A was imported and kept; B, a re-transcribe of the same staged copy, failed
    to transcribe, so the copy stayed for B. B goes to the Trash: its plan lists the copy
    (A needs it no more), and the move fails."""

    def setUp(self):
        self.home = home = AudioHome(self)
        self.shared = home.place(speech_wav(60), "staging", "abc-1.wav")
        self.original = self.shared.read_bytes()
        self.a_session = home.session(kind="ingest")
        import_row(home, self.a_session, "processed")
        self.a = home.segment(self.a_session, path=self.shared, source="file", duration_s=60.0, state="kept")
        kept = states.kept_file(home.paths, self.a)
        kept.parent.mkdir(exist_ok=True)
        kept.write_bytes(b"synthetic kept audio")
        home.conn.execute("UPDATE segments SET kept_audio_path = ?, kept_audio_format = 'm4a' WHERE id = ?",
                          (str(kept), self.a))
        self.b_session = home.session(kind="ingest", status="failed")
        import_row(home, self.b_session, "processed")
        home.segment(self.b_session, path=self.shared, source="file", status="failed", duration_s=60.0)
        home.review(self.b_session, {"deleted": True, "deleted_at": NOW.isoformat()})
        self.bin = TrashBin(home)
        self.bin.failing = True
        self.assertEqual(empty_deleted(home, self.bin)["failed"], 1)
        plan = review.metadata(home.conn, self.b_session)
        self.assertEqual([item["path"] for item in plan["trash_plan"]["files"]], [str(self.shared)])
        self.assertNotIn("trashed_at", plan)

    def assert_source_stays(self):
        self.assertTrue(self.shared.exists(), "the shared copy was removed before B's move to the Trash finished")
        self.assertEqual(self.shared.read_bytes(), self.original)

    def retry_the_move(self):
        self.bin.failing = False
        self.assertEqual(empty_deleted(self.home, self.bin)["trashed"], 1)
        self.assertFalse(self.shared.exists())
        self.assertEqual(self.bin.names(), ["abc-1.wav"])
        self.assertEqual((self.bin.folder / "abc-1.wav").read_bytes(), self.original)

    def test_the_other_recordings_expiry_leaves_the_source_until_the_move_completes(self):
        expire.expire(self.home.conn, self.home.paths, Settings(), DUE)
        self.assert_source_stays()
        self.assertFalse(states.has_kept_file(self.home.paths, self.a))   # A's own audio expired
        self.retry_the_move()
        expire.expire(self.home.conn, self.home.paths, Settings(), DUE)   # A's row finishes
        row = self.home.row(self.a)
        self.assertEqual((row["kept_audio_state"], row["kept_audio_path"]), ("expired", None))

    def test_the_other_recordings_start_up_clean_up_leaves_the_source(self):
        convert.startup_cleanup(self.home.reconcile_ctx(first_tick=True))
        self.assert_source_stays()
        self.retry_the_move()
        convert.startup_cleanup(self.home.reconcile_ctx(first_tick=True))   # nothing left to remove
        self.assertEqual(self.bin.names(), ["abc-1.wav"])
        self.assertTrue(states.has_kept_file(self.home.paths, self.a))

    def test_the_keep_step_of_a_recording_sharing_the_source_leaves_it(self):
        # A third recording C, a re-transcribe of A's import made after B's plan, is kept.
        c_session = self.home.session(kind="ingest")
        import_row(self.home, c_session, "copied")
        c = self.home.segment(c_session, path=self.shared, source="file", duration_s=60.0)
        self.assertEqual(convert.keep_one(self.home.reconcile_ctx()), 1)
        self.assertEqual(self.home.row(c)["kept_audio_state"], "kept")
        self.assert_source_stays()
        self.retry_the_move()


class PlanNotFinishedHoldTests(unittest.TestCase):
    """The hold itself: while B's move has not finished, the source is refused for now,
    not left to B, so the other recording's row waits and finishes after the move."""

    def setUp(self):
        self.home = AudioHome(self)
        self.shared = self.home.place(speech_wav(60), "staging", "shared.wav")
        self.bin = TrashBin(self.home)

    def plan_and_fail(self, session):
        self.home.review(session, {"deleted": True, "deleted_at": NOW.isoformat()})
        self.bin.failing = True
        self.assertEqual(empty_deleted(self.home, self.bin)["failed"], 1)

    def kept(self, session) -> int:
        """A kept segment naming the shared source, with its kept file."""
        seg = self.home.segment(session, path=self.shared, duration_s=60.0, state="kept")
        kept = states.kept_file(self.home.paths, seg)
        kept.parent.mkdir(exist_ok=True)
        kept.write_bytes(b"synthetic kept audio")
        self.home.conn.execute("UPDATE segments SET kept_audio_path = ? WHERE id = ?", (str(kept), seg))
        return seg

    def test_a_plan_that_left_the_copy_out_holds_it_until_the_move_completes(self):
        # B's plan left the copy out (A's conversion had failed, so A needed it) and the
        # move of B's transcript fails. Left to B now, the copy would stay for good once
        # B's move completed, with A's row ended; held, A waits and then removes it.
        a = self.home.segment(self.home.session(), path=self.shared, duration_s=60.0, state="failed")
        self.b_session = self.home.session(status="failed")
        self.home.segment(self.b_session, path=self.shared, status="failed", duration_s=60.0)
        transcript = self.home.paths.library_dir / "b.md"
        transcript.parent.mkdir(exist_ok=True)
        transcript.write_text("synthetic transcript\n")
        self.home.conn.execute("UPDATE sessions SET transcript_path = ? WHERE id = ?", (str(transcript), self.b_session))
        self.plan_and_fail(self.b_session)
        expire.expire(self.home.conn, self.home.paths, Settings(), DUE)
        self.assertTrue(self.shared.exists())
        self.assertEqual(self.home.row(a)["kept_audio_state"], "failed")   # its work waits
        self.bin.failing = False
        self.assertEqual(empty_deleted(self.home, self.bin)["trashed"], 1)
        self.assertEqual(self.bin.names(), ["b.md"])
        expire.expire(self.home.conn, self.home.paths, Settings(), DUE + timedelta(days=1))
        self.assertTrue(self.shared.exists())   # B, in the Trash, still needs it (ADV-F1)
        self.assertEqual(self.home.row(a)["kept_audio_state"], "expired")   # A's row ends

    def test_a_kept_sharer_whose_move_has_not_finished_still_holds_the_source(self):
        # A and B were both kept (the source stayed, refused at the time), so neither
        # segment needs it; B's plan lists it with B's kept file, and the move fails.
        a = self.kept(self.home.session())
        b_session = self.home.session()
        b = self.kept(b_session)
        self.plan_and_fail(b_session)
        plan = review.metadata(self.home.conn, b_session)["trash_plan"]
        self.assertIn(str(self.shared), [item["path"] for item in plan["files"]])
        expire.expire(self.home.conn, self.home.paths, Settings(), DUE)
        self.assertEqual(self.home.row(a)["kept_audio_state"], "expired")
        self.assertTrue(self.shared.exists())
        self.bin.failing = False
        self.assertEqual(empty_deleted(self.home, self.bin)["trashed"], 1)
        self.assertEqual(self.bin.names(), sorted([f"{b}.m4a", "shared.wav"]))
        expire.expire(self.home.conn, self.home.paths, Settings(), DUE + timedelta(days=1))
        self.assertIsNone(self.home.row(a)["kept_audio_path"])   # A's row finishes


class CompletedMoveTests(unittest.TestCase):
    def test_once_the_move_has_completed_the_other_recordings_keep_step_leaves_the_source(self):
        # L09 row 21's own case: B's plan left the copy out, as A still had to keep its
        # audio. B's segment (a failed transcription) still needs the copy once B's move
        # has completed, so A's keep step records its kept file and leaves the copy, the
        # audio B's deletion never moved to the Mac Trash (ADV-F1).
        home = AudioHome(self)
        shared = home.place(speech_wav(60), "staging", "abc-1.wav")
        a = home.segment(home.session(), path=shared, duration_s=60.0)
        b_session = home.session(status="failed")
        home.segment(b_session, path=shared, status="failed", duration_s=60.0)
        home.review(b_session, {"deleted": True, "deleted_at": NOW.isoformat()})
        bin_ = TrashBin(home)
        self.assertEqual(empty_deleted(home, bin_)["trashed"], 1)
        self.assertEqual(bin_.names(), [])   # the copy was A's then
        self.assertEqual(convert.keep_one(home.reconcile_ctx()), 1)
        self.assertEqual(home.row(a)["kept_audio_state"], "kept")
        self.assertTrue(shared.exists())
        self.assertTrue(states.has_kept_file(home.paths, a))


if __name__ == "__main__":
    unittest.main()

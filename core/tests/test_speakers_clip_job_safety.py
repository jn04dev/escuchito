"""The worker's clip cut (``speakers/clip_job.py``) under races, a stop, deaths and failed
removals: findings F1 to F5 of the L12 re-gate 3, held to ruling ADV1-R (points 2, 5
and 6; SPK-1's crash count, SPK-5, NFR-6). Through the real ``speakers.*`` handlers, the
worker's step and coordinator, L11's clip code and the clips folder.

The recording is ``test_speakers_clip_edits``'s: moving speaker 1's turn from 0 to 45 s
to speaker 2 withdraws speaker 1's clip at 20 s (``1-1.m4a``), and the worker cuts it a
fresh one at 75 s. ``SystemExit`` stands for the worker dying, as in the lane's other
crash tests."""
import json
import os
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from escuchito_core import commands
from escuchito_core.asr import attempts
from escuchito_core.asr.backend import ASRBackend
from escuchito_core.db import open_db
from escuchito_core.speakers import clip_job, clips, diarize, suggest, voice_failures
from escuchito_core.worker import WorkerCoordinator

from tests.test_speakers_clip_edits import ClipTestCase


class NoSpeech(ASRBackend):
    """No segment waits for transcription in these tests."""

    name = "none"

    def load(self) -> None:
        pass

    def transcribe(self, wav_path):
        raise AssertionError("nothing is transcribed here")


class QueueReadTests(ClipTestCase):
    """F1: the queue reads a clip and its withdrawal together, so a cut that commits while
    the queue reads never makes it serve the stale clip (point 2)."""

    def test_a_cut_committing_while_the_queue_reads_does_not_serve_the_stale_clip(self):
        self.switch(True)   # the queue then reads the suggestions after its rows
        self.move()
        real, steps = suggest.shown, []

        def shown_after_a_cut(conn, **kw):   # the worker's cut commits in the middle of the read
            if not steps:
                steps.append(self.step())
            return real(conn, **kw)
        with mock.patch.object(suggest, "shown", shown_after_a_cut):
            card = self.voice(self.one)
        self.assertEqual(steps, [1])
        fresh = self.clip_of(self.one)
        self.assertNotEqual(fresh[0], self.old["clip_path"])   # the cut was recorded meanwhile
        self.assertEqual(card, (None, None))   # read as it was before the cut: no clip at all
        self.assertEqual(self.voice(self.one), fresh)   # the next read serves the fresh clip


class UndoBeforeTheCutReadsTests(ClipTestCase):
    """F2: an Undo that commits after the worker listed the speaker and before the cut
    reads it leaves the restored clip alone (point 5)."""

    def test_an_undo_committing_as_the_cut_reads_the_speaker_keeps_the_restored_clip(self):
        self.move()
        real, undone = clip_job._state, []

        def undo_then_read(conn, sid, k):   # the user's Undo lands as the cut reads the speaker
            if not undone:
                undone.append(self.undo())
            return real(conn, sid, k)
        with mock.patch.object(clip_job, "_state", undo_then_read):
            self.step()
        self.assertEqual(len(undone), 1)
        restored = (self.old["clip_path"], self.old["clip_at_s"])
        self.assertEqual(self.clip_of(self.one), restored)   # not overwritten by a cut
        self.run_steps()
        self.assertEqual((self.clip_of(self.one), self.voice(self.one)), (restored, restored))
        self.assertEqual(self.digest(self.old["clip_path"]), self.old_digest)
        self.assertEqual(self.files(), self.named())


class StopDuringTheCutTests(ClipTestCase):
    """F3: the cut yields as the worker's other units do. After its one decode it answers
    the worker's commands and, when the worker is stopping, encodes and records nothing;
    the clip is cut at the next start, and the stop counts nothing."""

    def worker(self):
        return WorkerCoordinator(self.conn, self.paths, NoSpeech(), settings=self.settings, stop=self.stop)

    def test_a_stop_asked_while_the_cut_decodes_is_answered_and_records_nothing(self):
        self.move()
        worker = self.worker()
        worker.reconciler.first_pass()   # the worker's start
        decode, decoded, encoded = diarize.SessionAudio.decode, [], []

        def a_long_decode(segments, folder):   # meanwhile the app asks the worker to stop
            decoded.append(len(segments))
            with closing(open_db(self.paths.store)) as app:
                commands.enqueue(app, "shutdown_for_update")
            return decode(segments, folder)
        write = clips.write

        def encode(*args):
            encoded.append(1)
            return write(*args)
        with mock.patch.object(diarize.SessionAudio, "decode", a_long_decode), \
                mock.patch.object(clips, "write", encode):
            worker.tick()
        done = self.conn.execute("SELECT done_at, result FROM commands WHERE kind = 'shutdown_for_update'").fetchone()
        self.assertIsNotNone(done["done_at"], "the worker answered no command while it cut the clip")
        self.assertTrue(self.stop.is_set())
        self.assertEqual((decoded, encoded), ([1], []))   # one segment decoded; nothing encoded after
        self.assertEqual(self.clip_of(self.one), (self.old["clip_path"], self.old["clip_at_s"]))
        self.assertEqual(self.voice(self.one), (None, None))   # still withdrawn
        self.assertEqual(self.files(), self.named())
        self.stop.clear()   # the next start
        worker = self.worker()
        self.assertEqual(worker.reconciler.first_pass()["voiceprints"], 0)   # nothing left under way to count
        worker.tick()
        self.assertEqual(self.clip_of(self.one)[1], 75.0)   # cut at the next start
        self.assertEqual(self.voice(self.one), self.clip_of(self.one))


class DeathDuringTheCutTests(ClipTestCase):
    """F4: a worker death during a cut counts against that cut as a death in a voiceprint
    unit counts against the unit (SPK-1, PD-4): ``attempts.FAIL_AT`` in a row and it is
    passed over until its speaker or the recording's turns change. It is never counted
    against a voiceprint unit or the speaker job, and the clip stays withdrawn meanwhile."""

    def deaths(self, times):
        """``times`` worker starts, each followed by a pass whose cut kills the worker:
        returns how many cuts began."""
        began = []

        def die(segments, folder):
            began.append(1)
            raise SystemExit("the worker died while it cut the clip")
        with mock.patch.object(diarize.SessionAudio, "decode", die):
            for _ in range(times):
                self.step(first_tick=True)   # the worker's start
                try:
                    self.step()
                except SystemExit:
                    pass
        self.step(first_tick=True)
        return len(began)

    def voice_failures_of(self):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (voice_failures.STATE,)).fetchone()
        return json.loads(row[0])["failures"] if row else {}

    def test_a_cut_that_kills_the_worker_is_counted_and_passed_over_until_its_work_changes(self):
        self.move()
        self.assertEqual(self.deaths(attempts.FAIL_AT + 1), attempts.FAIL_AT,
                         "a cut that killed the worker FAIL_AT times in a row was tried again")
        self.assertEqual(self.run_steps(), 0)   # passed over
        self.assertEqual(self.voice(self.one), (None, None))   # and never served stale meanwhile
        self.assertEqual(self.voice_failures_of(), {})   # not counted against a voiceprint unit
        self.assertEqual(self.store.status(self.sid), ("ready", 0))   # nor the speaker job
        self.call("speakers.move_turn", {"session_id": self.sid, "speaker_id": self.one, "start_s": 93,
                                         "end_s": 95, "to_speaker_id": self.two})   # the work changes
        self.assertEqual(self.run_steps(), 1)
        path, at_s = self.voice(self.one)
        self.assertNotEqual(path, self.old["clip_path"])
        self.assertTrue(self.inside_own_turns(self.one, at_s), (at_s, self.turns(self.one)))

    def test_one_death_is_tried_again(self):
        self.move()
        self.assertEqual(self.deaths(1), 1)
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual(self.voice(self.one)[1], 75.0)
        self.assertEqual(self.step(first_tick=True), 0)   # nothing left under way to count

    def test_a_cut_that_runs_to_its_end_ends_its_count(self):
        self.move()
        self.assertEqual(self.deaths(1), 1)
        self.run_steps()   # the same cut runs to its end
        self.undo()
        self.move()        # the same speaker state again: the same cut
        self.assertEqual(self.deaths(1), 1)   # its count started again at 0
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual(self.voice(self.one)[1], 75.0)

    def test_a_cut_left_at_a_stop_the_app_made_is_not_counted(self):
        self.move()
        for _ in range(attempts.FAIL_AT):   # two quits while the clip is cut
            with mock.patch.object(diarize.SessionAudio, "decode", side_effect=SystemExit("the app quit")), \
                    self.assertRaises(SystemExit):
                self.step()
            attempts.mark_deliberate_stop(self.paths)
            self.step(first_tick=True)   # the next start: PD-4's marker says the stop was on purpose
            attempts.clear_stop_marker(self.paths)   # as the worker's first pass does
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual(self.voice(self.one)[1], 75.0)


class FailedRemovalTests(ClipTestCase):
    """F5: an old clip file whose removal failed is looked at again (point 6), and one file
    found gone does not end the look at the others."""

    def setUp(self):
        super().setUp()
        self.move()
        self.run_steps()   # cut again: the old file is held by the Undo only
        self.undo(closed=True)   # the reader closes the recording: no Undo can name it now

    def test_a_removal_that_fails_once_succeeds_at_the_next_look(self):
        old = Path(self.old["clip_path"])
        clock = [1000.0]
        with mock.patch.object(time, "monotonic", lambda: clock[0]), \
                mock.patch.object(clip_job, "RETRY_S", 60.0, create=True):   # the wait, pinned here
            os.chmod(self.paths.clips_dir, 0o555)   # a removal fails, once
            try:
                with self.assertLogs("escuchito_core.speakers.clip_job", "ERROR"):
                    self.run_steps()
            finally:
                os.chmod(self.paths.clips_dir, 0o755)
            self.assertTrue(old.exists())
            clock[0] += 59.0
            self.run_steps()   # not looked at again at every pass
            self.assertTrue(old.exists())
            clock[0] += 1.0
            self.run_steps()
        self.assertFalse(old.exists(), "the file whose removal failed was never looked at again")
        self.assertEqual(self.files(), self.named())

    def test_a_file_found_gone_does_not_end_the_look_at_the_others(self):
        gone = self.paths.clips_dir / f"{self.sid}-3-9000.m4a"   # a clip file of the recording no row names
        gone.write_bytes(b"m4a")
        real = os.listdir

        def listed_then_removed(path):   # another hand removes it after the listing
            names = real(path)
            if isinstance(path, int) and gone.name in names:
                gone.unlink()
                names.sort(key=lambda n: n != gone.name)   # listed first
            return names
        with mock.patch.object(os, "listdir", listed_then_removed):
            self.run_steps()
        self.assertFalse(Path(self.old["clip_path"]).exists(), "the file after it was not looked at")
        self.assertEqual(self.files(), self.named())


if __name__ == "__main__":
    unittest.main()

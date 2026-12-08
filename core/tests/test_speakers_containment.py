"""SAT-13 at the core, through ``speakers.job.reconcile_step``: a speaker failure is
contained and never touches a transcript, waiting transcription goes first, and the first
tick after a worker start counts a job cut short (SPK-1, PD-4) and removes what it left.

A real version 6 store in a scratch home, the real ``afconvert`` and the stand-in models
of ``_speakers_fakes``.
"""
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.speakers import clips, job

from tests._speakers_fakes import SpeakerJobTestCase


class ContainmentTests(SpeakerJobTestCase):

    def test_a_failing_job_says_failed_and_leaves_the_transcript_alone(self):
        def boom(pcm):
            raise RuntimeError("synthetic speaker failure")
        self.models.on_diarize = boom
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        transcript = Path(self.conn.execute("SELECT transcript_path FROM sessions WHERE id = ?",
                                            (sid,)).fetchone()[0])
        before = transcript.read_bytes()
        with self.assertLogs("escuchito_core.speakers.job", "ERROR"):
            self.step()
        self.assertEqual(self.store.status(sid), ("failed", 0))
        self.assertEqual(transcript.read_bytes(), before)
        self.assertEqual(self.conn.execute("SELECT status, transcript_path FROM sessions WHERE id = ?",
                                           (sid,)).fetchone()[:], ("published", str(transcript)))
        self.assertEqual(self.store.speakers(sid), [])
        self.assertFalse((self.paths.home / job.TEMP_DIR).exists())
        self.models.on_diarize = None                  # the next recording is unaffected
        nxt = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.step()
        self.assertEqual(self.store.status(nxt)[0], "ready")
        self.assertEqual(self.store.status(sid)[0], "failed")

    def test_with_transcription_waiting_the_reconciler_starts_no_speaker_job(self):
        from escuchito_core import reconciler
        for _ in range(3):
            self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        waiting = self.store.recording([(60.0, [(0, 20, 0)])], status="ended")
        self.conn.execute("UPDATE segments SET status = 'captured' WHERE session_id = ?", (waiting,))
        rec = reconciler.Reconciler(self.conn, self.paths)
        rec.tick()                                     # the first pass after a start
        rec.tick()
        self.assertEqual(self.models.loads, 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM speakers").fetchone()[0], 0)
        self.conn.execute("UPDATE segments SET status = 'transcribed' WHERE session_id = ?", (waiting,))
        rec.tick()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sessions WHERE speakers_status = 'ready'"
                                           ).fetchone()[0], 1)

    def test_a_recording_sent_to_the_trash_meanwhile_is_not_stored(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.models.on_diarize = lambda pcm: self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?)", (f"review.{sid}", '{"trash_plan": []}'))
        self.step()
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertEqual(self.store.speakers(sid), [])
        self.assertEqual(list(self.paths.clips_dir.iterdir()), [])

    def test_a_job_that_fails_after_writing_a_clip_leaves_no_clip(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        real, encodes = clips.afconvert, []

        def encode(args, timeout):
            encodes.append(args)
            if len(encodes) == 2:                          # the second speaker's clip
                raise RuntimeError("synthetic clip encode failure")
            real(args, timeout)
        with mock.patch.object(clips, "afconvert", encode), \
                self.assertLogs("escuchito_core.speakers", "INFO"):
            self.step()
        self.assertEqual(len(encodes), 2)                  # the first clip was written
        self.assertEqual(list(self.paths.clips_dir.iterdir()), [])   # and is gone (AUD-6)
        self.assertEqual(self.store.status(sid), ("failed", 0))
        self.assertEqual(self.store.speakers(sid), [])

    def test_speakers_already_stored_are_never_replaced(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.paths.clips_dir.mkdir()
        recorded = self.paths.clips_dir / f"{sid}-1.m4a"
        recorded.write_bytes(b"the stored speaker's clip")
        self.conn.execute("INSERT INTO speakers(session_id, label, talk_s, clip_path, created_at) "
                          "VALUES (?, 1, 9, ?, ?)", (sid, str(recorded), "x"))
        self.conn.execute("UPDATE sessions SET speakers_status = 'pending' WHERE id = ?", (sid,))
        with self.assertLogs("escuchito_core.speakers.job", "ERROR"):
            self.step()
        self.assertEqual(self.store.status(sid)[0], "failed")
        self.assertEqual([(s["label"], s["talk_s"]) for s in self.store.speakers(sid)], [(1, 9.0)])
        self.assertEqual(recorded.read_bytes(), b"the stored speaker's clip")   # a recorded clip stays

    def test_clips_an_interrupted_run_left_are_replaced_and_others_kept(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.paths.clips_dir.mkdir(parents=True)
        stale = self.paths.clips_dir / f"{sid}-3.m4a"
        other = self.paths.clips_dir / f"{sid + 1}-1.m4a"
        odd = self.paths.clips_dir / f"{sid}-1.m4a.note"
        for f in (stale, other, odd):
            f.write_bytes(b"x")
        self.step()
        self.assertEqual(sorted(p.name for p in self.paths.clips_dir.iterdir()),
                         sorted([f"{sid}-1.m4a", f"{sid}-2.m4a", other.name, odd.name]))

    def test_a_job_never_decodes_through_a_link_in_place_of_its_temporary_folder(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        target = self.paths.home.parent / "elsewhere"
        target.mkdir()
        (self.paths.home / job.TEMP_DIR).symlink_to(target, target_is_directory=True)
        with mock.patch.object(job, "_folder_fault", False), \
                self.assertLogs("escuchito_core.speakers.job", "WARNING"):
            self.step()
        self.assertEqual(self.store.status(sid)[0], "pending")   # a fault of the install: it waits
        self.assertEqual(list(target.iterdir()), [])        # no audio left the home (AUD-7)
        self.assertFalse(self.models.loaded)                # never loaded

    def test_a_link_in_place_of_the_clips_folder_is_never_written_or_removed_through(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        target = self.paths.home.parent / "elsewhere"
        target.mkdir()
        theirs = target / f"{sid}-3.m4a"          # named as a clip of this recording
        theirs.write_bytes(b"not the step's")
        self.paths.clips_dir.symlink_to(target, target_is_directory=True)
        with self.assertLogs("escuchito_core.speakers", "INFO"):
            self.step()
        self.assertEqual([p.name for p in target.iterdir()], [theirs.name])   # no clip left the home
        self.assertEqual(theirs.read_bytes(), b"not the step's")              # nothing removed through it
        self.assertEqual(self.store.status(sid)[0], "failed")
        self.assertEqual(self.store.speakers(sid), [])

    def test_a_link_in_place_of_the_job_s_own_folder_takes_no_audio_out_of_the_home(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        target = self.paths.home.parent / "elsewhere"
        target.mkdir()
        (target / "keep.txt").write_text("keep")
        top = self.paths.home / job.TEMP_DIR             # a real folder ...
        top.mkdir()
        (top / str(sid)).symlink_to(target, target_is_directory=True)   # ... holding a link
        with self.assertLogs("escuchito_core.speakers", "INFO"):
            self.step()
        self.assertEqual([p.name for p in target.iterdir()], ["keep.txt"])   # no audio left the home
        self.assertEqual((target / "keep.txt").read_text(), "keep")
        self.assertEqual(self.store.status(sid)[0], "failed")

    def test_a_clip_is_never_installed_through_entries_planted_in_the_clips_folder(self):
        # The frozen atomic_publish falls back to copying into .tmp-<name> when the
        # replace onto <name> fails: a folder at <name> makes it fail, a link at the
        # fallback name would take the copy out of the home.
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        target = self.paths.home.parent / "elsewhere"
        target.mkdir()
        self.paths.clips_dir.mkdir()
        (self.paths.clips_dir / f"{sid}-1.m4a").mkdir()
        (self.paths.clips_dir / f".tmp-{sid}-1.m4a").symlink_to(target / f"{sid}-1.m4a")
        with self.assertLogs("escuchito_core.speakers.job", "ERROR"):
            self.step()
        self.assertEqual(list(target.iterdir()), [])              # nothing written at the link's target
        self.assertEqual(self.store.status(sid)[0], "failed")
        self.assertEqual(self.store.speakers(sid), [])
        nxt = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        left = self.paths.clips_dir / f".tmp-{nxt}-1.m4a"        # a fallback copy a crash left
        left.write_bytes(b"x")
        self.step()
        self.assertEqual(self.store.status(nxt)[0], "ready")     # a normal clip still installs
        self.assertEqual(len(self.store.speakers(nxt)), 2)
        for row in self.store.speakers(nxt):
            self.assertTrue(Path(row["clip_path"]).is_file())
            self.assertFalse(Path(row["clip_path"]).is_symlink())

    def test_a_clip_is_never_copied_into_a_file_a_name_outside_the_home_shares(self):
        # A regular file at <name> that refuses the replace (immutable) also sends
        # atomic_publish to its fallback; a second name at .tmp-<name> for a file
        # outside the home would then take the copy. Planted once the job is past its
        # first check, whose removal of unrecorded clips the immutable file would stop.
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        target = self.paths.home.parent / "elsewhere"
        target.mkdir()
        theirs = target / "theirs.m4a"
        theirs.write_bytes(b"not the step's")
        self.paths.clips_dir.mkdir()
        final, real = self.paths.clips_dir / f"{sid}-1.m4a", clips.afconvert

        def encode(args, timeout):
            real(args, timeout)
            if not final.exists():
                final.write_bytes(b"x")
                os.chflags(final, stat.UF_IMMUTABLE)
                self.addCleanup(os.chflags, final, 0)
                os.link(theirs, self.paths.clips_dir / f".tmp-{sid}-1.m4a")
        with mock.patch.object(clips, "afconvert", encode), \
                self.assertLogs("escuchito_core.speakers.job", "ERROR"):
            self.step()
        self.assertEqual(theirs.read_bytes(), b"not the step's")
        self.assertEqual(self.store.status(sid)[0], "failed")

    def test_a_link_put_in_place_of_the_clips_folder_after_the_job_checked_it_takes_no_clip(self):
        # A real folder when the job first checks it (removing unrecorded clips); a
        # link by the time the first clip is installed, so the install's own check
        # is the one that must refuse it.
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        target = self.paths.home.parent / "elsewhere"
        target.mkdir()
        self.paths.clips_dir.mkdir()
        real, encodes = clips.afconvert, []

        def encode(args, timeout):
            encodes.append(args)
            real(args, timeout)
            if not self.paths.clips_dir.is_symlink():
                self.paths.clips_dir.rmdir()
                self.paths.clips_dir.symlink_to(target, target_is_directory=True)
        with mock.patch.object(clips, "afconvert", encode), \
                self.assertLogs("escuchito_core.speakers", "INFO"):
            self.step()
        self.assertEqual(list(target.iterdir()), [])      # nothing installed through the link
        self.assertEqual(len(encodes), 1)                 # refused at the first clip's install
        self.assertEqual(self.store.status(sid)[0], "failed")
        self.assertEqual(self.store.speakers(sid), [])


class StartUpTests(SpeakerJobTestCase):
    """The first tick after a worker start: SPK-1's crash counter and the clean-up."""

    def running(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.conn.execute("UPDATE sessions SET speakers_status = 'running' WHERE id = ?", (sid,))
        return sid

    def test_a_job_cut_short_counts_once_and_waits_for_the_next_tick(self):
        sid = self.running()
        with self.assertLogs("escuchito_core.speakers.store", "WARNING"):
            self.assertEqual(self.step(first_tick=True), 1)
        self.assertEqual(self.store.status(sid), ("pending", 1))
        self.assertEqual(self.models.loads, 0)           # no job inside the first pass
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))

    def test_the_second_cut_fails_the_job(self):
        sid = self.running()
        self.conn.execute("UPDATE sessions SET speaker_attempts = 1 WHERE id = ?", (sid,))
        with self.assertLogs("escuchito_core.speakers.store", "WARNING"):
            self.step(first_tick=True)
        self.assertEqual(self.store.status(sid), ("failed", 2))
        self.step()
        self.assertEqual(self.store.status(sid), ("failed", 2))
        self.assertEqual(self.models.loads, 0)

    def test_a_job_failed_at_its_second_cut_leaves_no_clip(self):
        sid = self.running()
        self.conn.execute("UPDATE sessions SET speaker_attempts = 1 WHERE id = ?", (sid,))
        self.paths.clips_dir.mkdir()
        (self.paths.clips_dir / f"{sid}-1.m4a").write_bytes(b"written by the run cut short")
        other = self.paths.clips_dir / f"{sid + 1}-1.m4a"   # another recording's clip stays
        other.write_bytes(b"x")
        with self.assertLogs("escuchito_core.speakers.store", "WARNING"):
            self.step(first_tick=True)
        self.assertEqual(self.store.status(sid), ("failed", 2))
        self.assertEqual([p.name for p in self.paths.clips_dir.iterdir()], [other.name])

    def test_a_deliberate_stop_is_not_counted(self):
        sid = self.running()
        with mock.patch("escuchito_core.asr.attempts.count_reclaim", return_value="not_counted") as count, \
                self.assertLogs("escuchito_core.speakers.store", "WARNING"):
            self.step(first_tick=True)
        count.assert_called_once_with(self.conn, "speakers", sid, self.paths)
        self.assertEqual(self.store.status(sid), ("pending", 0))

    def test_the_reclaim_runs_even_while_a_segment_waits(self):
        sid = self.running()
        with self.assertLogs("escuchito_core.speakers.store", "WARNING"):
            self.step(first_tick=True, waiting=True)
        self.assertEqual(self.store.status(sid), ("pending", 1))

    def test_temporary_files_left_by_a_crash_are_removed(self):
        left = self.paths.home / job.TEMP_DIR / "7"
        left.mkdir(parents=True)
        (left / "session.wav").write_bytes(b"RIFF")
        self.assertEqual(self.step(first_tick=True), 0)
        self.assertFalse((self.paths.home / job.TEMP_DIR).exists())

    def test_a_link_in_place_of_the_temporary_folder_is_not_followed(self):
        target = self.paths.home.parent / "elsewhere"
        target.mkdir()
        (target / "keep.txt").write_text("keep")
        (self.paths.home / job.TEMP_DIR).symlink_to(target, target_is_directory=True)
        with self.assertLogs("escuchito_core.speakers.job", "ERROR"):
            self.step(first_tick=True)
        self.assertEqual((target / "keep.txt").read_text(), "keep")



if __name__ == "__main__":
    unittest.main()

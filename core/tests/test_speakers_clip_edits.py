"""A speaker's clip after an edit (ADV-1 of final round 2, ruling ADV1-R; SPK-5, SPK-7,
SPK-11, SPK-13, AUD-6), through the ``speakers.*`` handlers, the worker's step, the
recording read, lane L11's clip code and lane L09's expiry and Trash.

The gate's scenario: speaker 1 speaks from 0 to 45 s and from 60 to 95 s, speaker 2 from
45 to 60 s, each stretch in its own tone (voices 0, 1 and 2), so a clip tells by its tone
which stretch it was cut from. L11's job stores the speakers and cuts the clips
(``clips.window`` puts speaker 1's at 20 s, speaker 2's at 50 s). Moving speaker 1's turn
from 0 to 45 s to speaker 2 leaves speaker 1 35 s of talk, still in the queue; its clip
is then speech that is now speaker 2's."""
import hashlib
import shutil
import unittest
import wave
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import numpy as np

from escuchito_core import review, trash
from escuchito_core.audio_store import expire
from escuchito_core.library import query
from escuchito_core.settings import Settings
from escuchito_core.speakers import clips, diarize, store
from escuchito_core.speakers.constants import CLIP_S

from tests._speakers_fakes import NOW, voice_of
from tests._voices_fakes import VoiceJobTestCase

AUDIO = [(96.0, [(0, 45, 0), (45, 60, 1), (60, 95, 2)])]
ONE, TWO = [(0, 45), (60, 95)], [(45, 60)]


class ClipTestCase(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.sid, (self.one, self.two) = self.with_clips(AUDIO, [ONE, TWO])
        self.old = self.speaker(self.one)
        self.old_digest = self.digest(self.old["clip_path"])

    def with_clips(self, segments, voices):
        """A recording labelled by L11's own code: its kept audio decoded, each speaker's
        clip cut by ``clips.window`` and ``clips.write``, all stored by ``store.save``."""
        sid = self.store.recording(segments)
        self.conn.execute("UPDATE sessions SET speakers_status = 'running' WHERE id = ?", (sid,))
        work = self.root / f"cut-{sid}"
        work.mkdir()
        audio = diarize.SessionAudio.decode(store.segments(self.conn, sid), work)
        every = [(s, e, label) for label, turns in enumerate(voices, start=1) for s, e in turns]
        labelled = []
        for label, turns in enumerate(voices, start=1):
            start, seconds = clips.window(audio, every, label)
            final = clips.write(audio, start, seconds, self.paths, clips.clip_name(sid, label), work)
            labelled.append(store.Labelled(label, sum(e - s for s, e in turns), turns, str(final),
                                           audio.to_session(start, start + seconds)[0][0]))
        self.assertTrue(store.save(self.conn, sid, labelled, now=NOW))
        return sid, [r[0] for r in self.conn.execute(
            "SELECT id FROM speakers WHERE session_id = ? ORDER BY label", (sid,))]

    def move(self, start_s=0):
        turn = self.conn.execute("SELECT id FROM speaker_turns WHERE speaker_id = ? AND start_s = ?",
                                 (self.one, start_s)).fetchone()[0]
        return self.call("speakers.move_turn", {"turn_id": turn, "to_speaker_id": self.two})

    def undo(self, **params):
        return self.call("speakers.undo", {"session_id": self.sid, **params})

    def voice(self, speaker_id):
        """``speaker_id``'s card in the queue: ``(clip_path, clip_at_s)``."""
        (card,) = [v for v in self.call("speakers.queue")["voices"] if v["speaker_id"] == speaker_id]
        return card["clip_path"], card["clip_at_s"]

    def read(self, speaker_id):
        """``speaker_id`` in the recording read: ``(clip, clip_at_s)``."""
        (sp,) = [s for s in query.recording_view(self.conn, self.sid)["speakers"] if s["id"] == speaker_id]
        return sp["clip"], sp["clip_at_s"]

    def clip_of(self, speaker_id):
        row = self.speaker(speaker_id)
        return row["clip_path"], row["clip_at_s"]

    def digest(self, path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def heard(self, path):
        """The voice a clip file plays, decoded as the step decodes kept audio."""
        out = self.root / "heard.wav"
        diarize.afconvert([*diarize.DECODE_ARGS, str(path), str(out)], 60)
        with wave.open(str(out), "rb") as w:
            pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768.0
        out.unlink()
        return voice_of(pcm)

    def files(self):
        return sorted(p.name for p in self.paths.clips_dir.iterdir())

    def named(self):
        return sorted(Path(r[0]).name for r in self.conn.execute(
            "SELECT clip_path FROM speakers WHERE clip_path IS NOT NULL"))

    def inside_own_turns(self, speaker_id, at_s):
        return any(s <= at_s and at_s + CLIP_S <= e for s, e in self.turns(speaker_id))


class TheGatesScenario(ClipTestCase):
    def test_the_source_is_not_offered_the_old_clip_and_its_new_clip_lies_in_its_own_turns(self):
        self.assertEqual(self.old["clip_at_s"], 20.0)          # where L11's window cut it
        self.move()
        self.assertEqual(self.voice(self.one), (None, None))   # neither the queue
        self.assertEqual(self.read(self.one), (None, None))    # nor the reader offers it
        self.assertTrue(Path(self.old["clip_path"]).is_file())   # kept: Undo may need it
        self.assertEqual(self.run_steps(), 1)                  # the worker cuts it again
        path, at_s = self.voice(self.one)
        self.assertNotEqual(path, self.old["clip_path"])
        self.assertEqual(at_s, 75.0)                           # the middle of 60 to 95 s
        self.assertTrue(self.inside_own_turns(self.one, at_s), (at_s, self.turns(self.one)))
        self.assertEqual(self.heard(path), 2)                  # the speech speaker 1 kept
        self.assertEqual(self.read(self.one), (path, at_s))


class UndoTests(ClipTestCase):
    def assertRestored(self):
        self.assertEqual(self.clip_of(self.one), (self.old["clip_path"], self.old["clip_at_s"]))
        self.assertEqual(self.voice(self.one), (self.old["clip_path"], self.old["clip_at_s"]))
        self.assertEqual(self.digest(self.old["clip_path"]), self.old_digest)   # the same window
        self.assertEqual(self.heard(self.old["clip_path"]), 0)

    def test_undo_straight_after_the_move_restores_the_clip_and_its_file(self):
        self.move()
        self.undo()
        self.assertRestored()
        self.assertEqual(self.run_steps(), 0)   # nothing to cut again

    def test_undo_after_the_clip_was_cut_again_restores_the_old_one_and_the_new_file_goes(self):
        self.move()
        self.run_steps()
        new, _ = self.clip_of(self.one)
        self.step(first_tick=True)              # a worker restart meanwhile keeps the old file
        self.run_steps()
        self.assertTrue(Path(self.old["clip_path"]).is_file())
        self.undo()
        self.assertRestored()
        self.run_steps()
        self.assertFalse(Path(new).exists())    # no row names it, and no Undo can
        self.assertEqual(self.files(), self.named())


class ExpiredAudioTests(ClipTestCase):
    def setUp(self):
        super().setUp()
        later = datetime(2027, 1, 1, tzinfo=timezone.utc)
        expire.expire(self.conn, self.paths, Settings(audio_retention_days=30), later)
        self.assertEqual({r[0] for r in self.conn.execute(
            "SELECT kept_audio_state FROM segments WHERE session_id = ?", (self.sid,))}, {"expired"})
        self.before = self.files()

    def test_the_move_withdraws_the_stale_clip_cuts_nothing_keeps_the_file_and_undo_restores_it(self):
        self.move()
        self.assertEqual(self.voice(self.one), (None, None))
        self.assertEqual(self.read(self.one), (None, None))
        self.assertEqual(self.run_steps(), 0)                  # no audio: nothing is cut
        self.assertEqual(self.files(), self.before)            # and the file stays
        self.assertEqual(self.digest(self.old["clip_path"]), self.old_digest)
        self.undo()
        self.assertEqual(self.voice(self.one), (self.old["clip_path"], self.old["clip_at_s"]))

    def test_once_undo_is_no_longer_possible_the_clip_stays_withdrawn_and_its_row_names_it(self):
        self.move()
        self.undo(closed=True)
        self.run_steps()
        self.assertEqual(self.voice(self.one), (None, None))
        self.assertEqual(self.files(), self.before)
        self.assertEqual(self.files(), self.named())           # so the Trash still takes it


class UnchangedTests(ClipTestCase):
    def test_a_move_that_leaves_the_clip_inside_the_speakers_turns_changes_no_clip(self):
        self.move(start_s=60)                                  # 20 to 25 s stays speaker 1's
        self.assertEqual(self.voice(self.one), (self.old["clip_path"], 20.0))
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual(self.clip_of(self.one), (self.old["clip_path"], 20.0))
        self.assertEqual(self.digest(self.old["clip_path"]), self.old_digest)

    def test_the_target_of_a_move_keeps_its_clip(self):
        target = self.clip_of(self.two)
        digest = self.digest(target[0])
        self.move()
        self.assertEqual((self.clip_of(self.two), self.voice(self.two)), (target, target))
        self.run_steps()
        self.assertEqual((self.clip_of(self.two), self.read(self.two)), (target, target))
        self.assertEqual(self.digest(target[0]), digest)

    def test_a_merge_keeps_both_clips_as_today(self):
        before = (self.clip_of(self.one), self.clip_of(self.two))
        self.call("speakers.merge", {"speaker_id": self.two, "into_speaker_id": self.one})
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual((self.clip_of(self.one), self.clip_of(self.two)), before)
        self.assertEqual(self.voice(self.one), before[0])


class OldFileTests(ClipTestCase):
    """No clip file is left that no speaker row names once Undo is no longer possible, and
    the Trash still takes every clip of the recording (AUD-6)."""

    def cut_again(self):
        self.move()
        self.run_steps()
        self.assertNotEqual(self.clip_of(self.one)[0], self.old["clip_path"])
        self.assertTrue(Path(self.old["clip_path"]).is_file())   # Undo may still restore it

    def assertOnlyNamedFiles(self):
        self.run_steps()
        self.assertFalse(Path(self.old["clip_path"]).exists())
        self.assertEqual(self.files(), self.named())

    def test_when_the_reader_closes_the_recording_and_the_trash_takes_every_clip(self):
        self.cut_again()
        self.undo(closed=True)
        self.assertOnlyNamedFiles()
        review.update(self.conn, self.sid, {"deleted": True})
        bin_ = self.root / "bin"
        bin_.mkdir()
        trash.empty_deleted(self.conn, self.paths, mover=lambda p: shutil.move(str(p), bin_ / Path(p).name))
        self.assertEqual(self.files(), [])
        self.assertEqual(sorted(p.name for p in bin_.iterdir() if p.suffix == ".m4a" and "-" in p.name),
                         self.named())

    def test_when_the_next_edit_replaces_the_undo(self):
        self.cut_again()
        self.call("speakers.dismiss", {"speaker_id": self.two})
        self.assertOnlyNamedFiles()

    def test_when_a_restart_lost_the_undo(self):
        self.cut_again()
        self.setUpHandlers()                    # the app restarted: its Undo is gone
        self.call("speakers.undo", {"session_id": self.sid, "closed": True})
        self.assertOnlyNamedFiles()

    def test_when_the_recording_is_deleted(self):
        self.cut_again()
        review.update(self.conn, self.sid, {"deleted": True})   # Undo refuses it now
        self.assertOnlyNamedFiles()

    def test_when_a_people_change_ends_the_undo(self):
        self.cut_again()
        self.call("people.delete_voiceprints", {"confirm": True})
        self.assertOnlyNamedFiles()

    def test_a_worker_that_dies_between_writing_a_clip_and_recording_it_leaves_no_file(self):
        self.move()
        write = clips.write

        def write_then_die(*args):
            write(*args)
            raise SystemExit("the worker dies before the clip is recorded")
        with mock.patch.object(clips, "write", write_then_die), self.assertRaises(SystemExit):
            self.step()
        self.assertEqual(len(self.files()), 3)   # written, recorded by no row
        # The audio expires before the worker is back, so nothing cuts that clip again.
        expire.expire(self.conn, self.paths, Settings(audio_retention_days=30),
                      datetime(2027, 1, 1, tzinfo=timezone.utc))
        self.step(first_tick=True)
        self.run_steps()
        self.assertEqual(self.files(), self.named())
        self.assertEqual(self.voice(self.one), (None, None))   # still withdrawn, its file kept

    def test_a_clip_cut_while_the_move_is_undone_is_not_recorded_and_its_file_goes(self):
        self.move()
        decode = diarize.SessionAudio.decode

        def undo_first(segments, folder):   # the user's Undo lands while the step cuts
            self.undo()
            return decode(segments, folder)
        with mock.patch.object(diarize.SessionAudio, "decode", undo_first):
            self.step()
        self.assertEqual(self.clip_of(self.one), (self.old["clip_path"], self.old["clip_at_s"]))
        self.assertEqual(len(self.files()), 3)   # the cut's file, recorded by no row
        self.run_steps()
        self.assertEqual(self.files(), self.named())
        self.assertEqual(self.digest(self.old["clip_path"]), self.old_digest)


if __name__ == "__main__":
    unittest.main()

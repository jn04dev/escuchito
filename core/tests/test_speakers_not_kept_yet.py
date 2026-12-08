"""A queued recording with a part transcribed but not yet kept waits (SPK-1, SPK-13).

A part retried after the recording was queued is transcribed before the keep step has
kept its audio (``kept_audio_state`` NULL). That is not audio that expired: the job is
left ``pending`` until the part is kept, other recordings go on meanwhile, and then it is
labelled whole (``DEFERRED - speakers-engine`` row 2).
"""
import json
import unittest
from unittest import mock

from escuchito_core.speakers import store

from tests._speakers_fakes import SpeakerJobTestCase, kept_m4a, tone_wav


class NotKeptYetTests(SpeakerJobTestCase):
    def queued_with_a_retried_part(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)]), ("failed", 30.0)])
        self.assertEqual(store.decide(self.conn), 1)
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.part = self.conn.execute("SELECT id FROM segments WHERE session_id = ? AND seq = 2",
                                      (sid,)).fetchone()[0]
        self.conn.execute("UPDATE segments SET status = 'transcribed', asr_segments = ? WHERE id = ?",
                          (json.dumps([[2.0, 12.0, "word", None]]), self.part))   # not kept yet
        return sid

    def keep(self):
        wav, kept = self.paths.home / "part.wav", self.paths.kept_dir / f"{self.part}.m4a"
        tone_wav(wav, 30.0, [(2, 12, 0)])
        kept_m4a(wav, kept)
        wav.unlink()
        self.conn.execute("UPDATE segments SET kept_audio_state = 'kept', kept_audio_path = ?, "
                          "kept_audio_format = 'm4a' WHERE id = ?", (str(kept), self.part))

    def test_the_job_waits_for_the_part_to_be_kept_then_labels_it_whole(self):
        sid = self.queued_with_a_retried_part()
        later = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.step()
        self.step()
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertEqual(self.store.status(later), ("ready", 0))   # the queue goes on meanwhile
        self.keep()
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))
        first = self.store.speakers(sid)[0]
        self.assertTurns(self.store.turns(sid, first["id"]), [(0, 20), (62, 72)])   # the part at 60 s

    def test_a_part_found_not_kept_after_the_claim_puts_the_job_back(self):
        sid = self.queued_with_a_retried_part()
        with mock.patch.object(store, "next_pending", return_value=sid), \
                self.assertLogs("escuchito_core.speakers.job", "INFO"):
            self.step()
        self.assertEqual(self.store.status(sid), ("pending", 0))


if __name__ == "__main__":
    unittest.main()

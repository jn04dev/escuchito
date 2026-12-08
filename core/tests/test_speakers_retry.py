"""``speakers.retry``: a recording whose speakers are unavailable is queued again, its
attempt count back to 0 (SPK-1)."""
import unittest

from escuchito_core import review
from escuchito_core.library import change_mark

from tests._voices_fakes import VoicesTestCase


class RetryTests(VoicesTestCase):
    def failed(self):
        sid = self.store.recording([(30.0, [(0, 30, 0)])], kept_state="expired")
        self.conn.execute("UPDATE sessions SET speakers_status = 'failed', speaker_attempts = 2 WHERE id = ?",
                          (sid,))
        return sid

    def test_a_failed_recording_is_queued_again_with_its_count_at_zero(self):
        sid = self.failed()
        mark = change_mark.current(self.conn)
        self.assertEqual(self.call("speakers.retry", {"session_id": sid}), {"session_id": sid, "status": "pending"})
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertNotEqual(change_mark.current(self.conn), mark)

    def test_only_a_failed_recording_is_retried(self):
        sid = self.failed()
        for status in ("ready", "pending", "running", "none", "no_audio", None):
            self.conn.execute("UPDATE sessions SET speakers_status = ? WHERE id = ?", (status, sid))
            with self.subTest(status=status), self.assertRaises(ValueError):
                self.call("speakers.retry", {"session_id": sid})
            self.assertEqual(self.store.status(sid), (status, 2))
        with self.assertRaises(ValueError):
            self.call("speakers.retry", {"session_id": 9999})

    def test_a_recording_in_deleted_or_with_speakers_is_not_retried(self):
        gone = self.failed()
        review.update(self.conn, gone, {"deleted": True})
        labelled, _ = self.labelled([[(0, 10)]])
        self.conn.execute("UPDATE sessions SET speakers_status = 'failed' WHERE id = ?", (labelled,))
        for sid in (gone, labelled):
            with self.subTest(sid=sid), self.assertRaises(ValueError):
                self.call("speakers.retry", {"session_id": sid})
            self.assertEqual(self.store.status(sid)[0], "failed")

    def test_a_recording_whose_audio_could_not_be_kept_is_not_retried_here(self):
        # AUD-2: lane L09 marks it "Speakers unavailable: the audio could not be kept".
        sid = self.failed()
        self.conn.execute("UPDATE segments SET kept_audio_state = 'failed' WHERE session_id = ?", (sid,))
        with self.assertRaises(ValueError):
            self.call("speakers.retry", {"session_id": sid})
        self.assertEqual(self.store.status(sid), ("failed", 2))


if __name__ == "__main__":
    unittest.main()

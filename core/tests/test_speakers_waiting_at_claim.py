"""A segment captured during a reconciler pass is taken before the next speaker job (SPK-1).

The pass reads whether a segment waits once, before its index and keep steps run; a
segment captured while they run must still stop the speaker step from claiming a job,
so the step asks again just before its claim (``DEFERRED - speakers-engine`` row 4).
"""
import unittest
from unittest import mock

from escuchito_core import reconciler
from escuchito_core.speakers import job

from tests._speakers_fakes import NOW, SpeakerJobTestCase


class WaitingAtClaimTests(SpeakerJobTestCase):
    def capture(self, ctx):
        """A step ahead of the speaker step, during which a segment is captured (once,
        after the start-up pass)."""
        if ctx.first_tick or ctx.transcription_waiting:
            return 0
        sid = self.conn.execute(
            "INSERT INTO sessions(uuid, kind, status, live_state, started_at, created_at, updated_at) "
            "VALUES ('live', 'live', 'open', 'capturing', ?, ?, ?)", (NOW, NOW, NOW)).lastrowid
        self.conn.execute(
            "INSERT INTO segments(session_id, seq, source, status, started_at, ended_at, start_reason) "
            "VALUES (?, 1, 'mic', 'captured', ?, ?, 'voice')", (sid, NOW, NOW))
        return 0

    def test_a_segment_captured_earlier_in_the_pass_keeps_the_job_from_starting(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.enterContext(mock.patch.object(reconciler, "STEPS",
                                            (("capture", self.capture), ("speakers", job.reconcile_step))))
        rec = reconciler.Reconciler(self.conn, self.paths)
        rec.first_pass()   # the start-up pass: no job
        self.assertEqual(rec.tick()["speakers"], 1)   # decided, not run
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertEqual(self.models.loads, 0)

    def test_with_nothing_waiting_the_job_runs(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.step()
        self.assertEqual(self.store.status(sid), ("ready", 0))


if __name__ == "__main__":
    unittest.main()

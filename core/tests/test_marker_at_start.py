"""PD-4's marker as the worker found it at its start (ENG-7, SPK-1; plan 6.2).

The reconciler reads the marker once, at the start of the worker's first pass, keeps
what it found in ``ReconcileContext.stop_marker_at_start``, and clears it before any step
runs. The steps' start-up reclaims count against what it found, so:

* a reclaim that runs after a first pass whose setup failed is still not counted after a
  deliberate stop (``DEFERRED - crash-safety`` row 7, ``DEFERRED - speakers-engine`` row 14);
* a marker the app writes during the first pass stays for the next start (row 11);
* a crash inside the first pass after a deliberate stop finds the marker already gone, so
  the next start counts it (row 14).

The real marker, the real ``Reconciler`` and a real version 6 store; the speaker step with
the stand-in models of ``_speakers_fakes`` (``speakers-engine`` row 15).
"""
import json
import sqlite3
import unittest
from unittest import mock

from escuchito_core import reconciler
from escuchito_core.asr import attempts
from escuchito_core.speakers import voice_failures, voice_job

from tests._speakers_fakes import SpeakerJobTestCase
from tests._voices_fakes import VoiceJobTestCase


class Killed(BaseException):
    """Stands in for the worker's death inside a step: nothing in the worker catches it."""


class BusyOnce:
    """The worker's connection, its first ``execute`` failing as a busy store does."""

    def __init__(self, conn):
        self._conn, self.fail = conn, True

    def execute(self, *args):
        if self.fail:
            self.fail = False
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(*args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class SpeakerReclaimTests(SpeakerJobTestCase):
    def setUp(self):
        super().setUp()
        self.marker = self.paths.locks_dir / attempts.STOP_MARKER

    def running(self):
        """A speaker job the last worker left ``running``."""
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.conn.execute("UPDATE sessions SET speakers_status = 'running' WHERE id = ?", (sid,))
        return sid

    def test_a_job_left_at_a_deliberate_stop_is_requeued_uncounted_by_the_first_pass(self):
        # speakers-engine row 15, case A: the real marker through the real first pass.
        sid = self.running()
        attempts.mark_deliberate_stop(self.paths)
        with self.assertLogs("escuchito_core.speakers.store", "WARNING"):
            reconciler.Reconciler(self.conn, self.paths).first_pass()
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertFalse(self.marker.exists())

    def test_a_reclaim_after_a_first_pass_whose_setup_failed_is_not_counted(self):
        # crash-safety row 7, speakers-engine row 14 (row 15's case B): the first pass's
        # setup fails, so the speaker reclaim runs at the next pass, after the clear.
        sid = self.running()
        attempts.mark_deliberate_stop(self.paths)
        rec = reconciler.Reconciler(BusyOnce(self.conn), self.paths)
        with self.assertLogs("escuchito_core.reconciler", "ERROR"):
            self.assertEqual(rec.first_pass(), {})
        self.assertEqual(self.store.status(sid), ("running", 0))
        with self.assertLogs("escuchito_core.speakers.store", "WARNING"):
            rec.tick()
        self.assertEqual(self.store.status(sid), ("pending", 0))
        self.assertFalse(self.marker.exists())


class FirstPassTests(SpeakerJobTestCase):
    def setUp(self):
        super().setUp()
        self.marker = self.paths.locks_dir / attempts.STOP_MARKER
        self.seen = []

    def start(self, step):
        self.enterContext(mock.patch.object(reconciler, "STEPS", (("probe", step),)))
        return reconciler.Reconciler(self.conn, self.paths)

    def test_a_marker_the_app_writes_during_the_first_pass_stays_for_the_next_start(self):
        # crash-safety row 11: the app stops the worker while its first pass runs.
        def step(ctx):
            self.seen.append(ctx.stop_marker_at_start)
            return 0 if self.seen[1:] else attempts.mark_deliberate_stop(self.paths) and 0
        rec = self.start(step)
        rec.first_pass()
        self.assertTrue(self.marker.exists())
        rec.tick()
        self.assertTrue(self.marker.exists())
        reconciler.Reconciler(self.conn, self.paths).first_pass()   # the next start
        self.assertEqual(self.seen, [False, False, True])
        self.assertFalse(self.marker.exists())

    def test_the_marker_is_gone_before_any_step_of_the_first_pass_works(self):
        # crash-safety row 14: a crash inside the first pass after a deliberate stop.
        def step(ctx):
            self.seen.append((ctx.first_tick, self.marker.exists()))
            raise Killed()
        attempts.mark_deliberate_stop(self.paths)
        with self.assertRaises(Killed):
            self.start(step).first_pass()
        self.assertEqual(self.seen, [(True, False)])
        self.assertFalse(self.marker.exists())   # the next start counts what it finds

    def test_with_no_marker_at_start_the_steps_are_told_so_and_nothing_is_cleared(self):
        clear = self.enterContext(mock.patch.object(attempts, "clear_stop_marker"))
        rec = self.start(lambda ctx: self.seen.append(ctx.stop_marker_at_start) or 0)
        rec.first_pass()
        rec.tick()
        self.assertEqual(self.seen, [False, False])
        clear.assert_not_called()

    def test_a_marker_seen_at_start_is_kept_for_every_later_pass(self):
        attempts.mark_deliberate_stop(self.paths)
        rec = self.start(lambda ctx: self.seen.append(ctx.stop_marker_at_start) or 0)
        rec.first_pass()
        rec.tick()
        self.assertEqual(self.seen, [True, True])


class VoiceprintReclaimTests(VoiceJobTestCase):
    """The voiceprint step's start-up reclaim counts against the same snapshot."""

    def setUp(self):
        super().setUp()
        self.switch(True)
        self.sid, (self.one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})

    def test_a_unit_left_at_a_deliberate_stop_is_not_counted_by_the_first_pass(self):
        def die(paths):
            raise SystemExit("the worker died while the model loaded")
        self.embedder.load = die
        with self.assertRaises(SystemExit):
            self.step()
        del self.embedder.load
        attempts.mark_deliberate_stop(self.paths)
        self.enterContext(mock.patch.object(reconciler, "STEPS",
                                            (("voiceprints", voice_job.reconcile_step),)))
        with self.assertLogs("escuchito_core.speakers.voice_failures", "INFO") as logs:
            reconciler.Reconciler(self.conn, self.paths, settings=self.settings).first_pass()
        self.assertIn("not counted", "\n".join(logs.output))
        state = json.loads(self.conn.execute("SELECT value FROM meta WHERE key = ?",
                                             (voice_failures.STATE,)).fetchone()[0])
        self.assertEqual((state["running"], state["failures"].get(str(self.sid))), (None, None))


if __name__ == "__main__":
    unittest.main()

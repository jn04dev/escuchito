"""A speaker job is never left ``running`` by a state write that raised (SPK-1, PD-4).

A busy store (``database is locked`` past the busy timeout) can make the write that ends
a job (``store.fail``, ``store.no_audio``, ``store.requeue``) or the start-up reclaim
(``store.reclaim_running``) raise. Left ``running``, the job would wait for the next worker
start, which counts it as a crash. The step keeps a failed end write and writes it at its
next call, before any other work (``DEFERRED - speakers-engine`` row 16), and takes up a
job an earlier worker left ``running`` at a later call when the start-up reclaim raised,
counted against PD-4's marker as the worker found it at its start (row 18).
"""
import sqlite3
import unittest
from unittest import mock

from escuchito_core import reconciler
from escuchito_core.asr import attempts
from escuchito_core.speakers import job, store

from tests._speakers_fakes import SpeakerJobTestCase


def busy(real, times):
    """``real``, its first ``times`` calls raising as a busy store does."""
    calls = []

    def write(*args, **kwargs):
        calls.append(args)
        if len(calls) <= times:
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)
    return write


class Broken(Exception):
    pass


class StateWriteTestCase(SpeakerJobTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(getattr(job, "_owed", {}), clear=True))

    def recording(self):
        return self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])


class EndWriteTests(StateWriteTestCase):
    def test_a_failed_job_whose_failed_state_did_not_write_is_failed_at_the_next_call(self):
        sid, later = self.recording(), self.recording()
        self.models.on_diarize = lambda pcm: (_ for _ in ()).throw(Broken("synthetic"))
        self.enterContext(mock.patch.object(store, "fail", busy(store.fail, 2)))
        with self.assertLogs("escuchito_core.speakers.job", "ERROR"):
            self.step()
        self.assertEqual(self.store.status(sid), ("running", 0))
        with self.assertLogs("escuchito_core.speakers.job", "ERROR"):
            self.assertEqual(self.step(), 0)   # still busy: nothing else is done
        self.assertEqual((self.store.status(sid), self.store.status(later)), (("running", 0), ("pending", 0)))
        self.assertEqual(self.step(), 1)
        self.assertEqual((self.store.status(sid), self.store.status(later)), (("failed", 0), ("pending", 0)))
        self.step(first_tick=True)   # the next worker start finds nothing to count
        self.assertEqual(self.store.status(sid), ("failed", 0))

    def test_a_job_whose_audio_went_and_whose_state_did_not_write_ends_without_audio(self):
        sid = self.recording()
        self.enterContext(mock.patch.object(store, "segments", side_effect=store.AudioGone("expired")))
        self.enterContext(mock.patch.object(store, "no_audio", busy(store.no_audio, 1)))
        with self.assertLogs("escuchito_core.speakers.job", "INFO"):
            self.step()
        self.assertEqual(self.store.status(sid), ("running", 0))
        self.step()
        self.assertEqual(self.store.status(sid), ("no_audio", 0))

    def test_a_job_put_back_whose_state_did_not_write_is_put_back_at_the_next_call(self):
        sid = self.recording()
        self.models.load = lambda paths, threshold=None: False   # uninstalled since the check
        self.enterContext(mock.patch.object(store, "requeue", busy(store.requeue, 1)))
        with self.assertLogs("escuchito_core.speakers.job", "ERROR"):
            self.step()
        self.assertEqual(self.store.status(sid), ("running", 0))
        self.step()
        self.assertEqual(self.store.status(sid), ("pending", 0))


class StartUpReclaimTests(StateWriteTestCase):
    def running(self):
        sid = self.recording()
        self.conn.execute("UPDATE sessions SET speakers_status = 'running' WHERE id = ?", (sid,))
        return sid

    def start(self, *, marker):
        if marker:
            attempts.mark_deliberate_stop(self.paths)
        self.enterContext(mock.patch.object(store, "reclaim_running", busy(store.reclaim_running, 1)))
        rec = reconciler.Reconciler(self.conn, self.paths)
        with self.assertLogs("escuchito_core.reconciler", "ERROR"):
            rec.first_pass()   # the speaker step's reclaim raises; the pass counts as run
        return rec

    def test_a_reclaim_that_raised_after_a_deliberate_stop_is_done_uncounted_at_a_later_pass(self):
        sid = self.running()
        rec = self.start(marker=True)
        self.assertEqual(self.store.status(sid), ("running", 0))
        with self.assertLogs("escuchito_core.speakers.store", "WARNING"):
            rec.tick()
        self.assertEqual(self.store.status(sid), ("pending", 0))
        rec.tick()
        self.assertEqual(self.store.status(sid), ("ready", 0))

    def test_a_reclaim_that_raised_after_a_crash_is_counted_once_at_a_later_pass(self):
        sid = self.running()
        rec = self.start(marker=False)
        with self.assertLogs("escuchito_core.speakers.store", "WARNING"):
            rec.tick()
        self.assertEqual(self.store.status(sid), ("pending", 1))


if __name__ == "__main__":
    unittest.main()

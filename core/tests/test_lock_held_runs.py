"""Lock-held worker exits (ENG-12): spaced when they count, and a new run after an app stop.

A worker that exits because another holds its lock is started again after
``LOCK_RETRY_S``, uncounted, ``LOCK_RETRIES`` times in a row; the next such exits count.
Those counted restarts are spaced the same way, so a lock held by a worker that is finishing
its queue (an orphan of a core that was killed) spends the hour's three restarts over
minutes, not seconds, and does not reach "Transcription stopped" within about 90 seconds.
A stop the app makes itself (a settings restart, consent off) starts a new run of the
worker, so the lock-held exits before it no longer count toward the ones in a row.
"""
import unittest

from escuchito_core import worker_restart
from tests import test_worker_restart

RETRY = worker_restart.LOCK_RETRY_S


class LockHeldRunTests(test_worker_restart.GuardCase):
    other_process = test_worker_restart.LockHeldExitTests.other_process

    def setUp(self):
        super().setUp()
        holder = self.other_process(holds_the_lock=True)   # another worker holds the lock
        self.paths.lock_file("worker").write_text(str(holder.pid), encoding="utf-8")

    def state(self):
        return len(self.children), self.guard.restarts, self.guard.stopped

    def test_counted_lock_held_exits_are_started_again_after_the_retry_interval(self):
        for _ in range(worker_restart.LOCK_RETRIES):   # uncounted, each after RETRY
            self.exit(code=1)
            self.now += RETRY
            self.guard.watch()
        self.assertEqual(self.state(), (4, 0, False))
        for n in (1, 2, 3):   # these count, and each waits RETRY too
            self.exit(code=1, after=1.0)
            self.assertEqual(self.state(), (3 + n, n, False))
            self.now += RETRY - 1
            self.guard.watch()
            self.assertEqual(self.state(), (3 + n, n, False))
            self.now += 1
            self.guard.watch()
            self.assertEqual(self.state(), (4 + n, n, False))
        started = self.now
        self.exit(code=1)   # the fourth counted exit in the hour is not restarted
        self.assertEqual(self.state(), (7, 3, True))
        self.assertGreaterEqual(started, 6 * RETRY)

    def test_a_stop_the_app_makes_starts_a_new_run_of_lock_held_exits(self):
        for _ in range(worker_restart.LOCK_RETRIES):
            self.exit(code=1)
            self.now += RETRY
            self.guard.watch()
        self.assertEqual(self.state(), (4, 0, False))   # this worker runs
        self.guard.stopping(self.children[-1])   # a settings restart: stopped, then started
        self.children[-1].returncode = 0
        self.spawn()
        self.exit(code=1)   # the first lock-held exit of the new run: not counted
        self.assertEqual(self.state(), (5, 0, False))
        self.now += RETRY
        self.guard.watch()
        self.assertEqual(self.state(), (6, 0, False))


if __name__ == "__main__":
    unittest.main()

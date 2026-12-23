"""The recorder outlives a locked store and an exit of its own: ``supervisor.run_loop`` waits
for a lock another process holds, and the app starts a supervisor that exits by itself again
(``supervisor_restart``)."""
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core import commands, runtime, startup, supervisor, supervisor_restart
from escuchito_core.config import Paths
from escuchito_core.db.migrations import open_db
from tests.test_supervisor_tick import RecordingController
from tests.test_worker_restart import Child
from tests.test_worker_restart_app import RunningAppCase


class LockedStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.paths = Paths(home=home, transcripts_dir=home / "transcripts")
        self.paths.ensure_dirs()
        open_db(self.paths.store).close()
        # Stands in for another process: it takes the store's write lock.
        self.other = sqlite3.connect(self.paths.store, isolation_level=None, check_same_thread=False)
        self.addCleanup(self.other.close)
        self.stop = threading.Event()
        quick = mock.patch.object(supervisor, "LOCK_RETRY_S", 0.02)
        quick.start()
        self.addCleanup(quick.stop)

    def run_loop(self, controller):
        """The loop on its own thread, its store locked before the first tick, and the list
        that takes what it raises."""
        raised, started = [], threading.Event()

        def body():
            with startup.role_startup(runtime.SUPERVISOR, self.paths) as state:
                state.conn.execute("PRAGMA busy_timeout=20")
                self.other.execute("BEGIN IMMEDIATE")
                started.set()
                try:
                    supervisor.run_loop(state, controller, stop=self.stop, interval_s=0.01)
                except Exception as exc:  # noqa: BLE001 - what the process would end with
                    raised.append(exc)

        thread = threading.Thread(target=body)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(self.stop.set)
        self.assertTrue(started.wait(10))
        return thread, raised

    def test_a_command_waits_out_the_lock_and_runs_once(self):
        controller = RecordingController()
        commands.enqueue(self.other, "start_capture", None)
        thread, raised = self.run_loop(controller)
        time.sleep(0.3)   # many tries' worth
        self.assertTrue(thread.is_alive())
        self.assertEqual(controller.calls, [])
        self.other.execute("ROLLBACK")
        deadline = time.monotonic() + 10
        while not controller.calls and time.monotonic() < deadline:
            time.sleep(0.02)
        self.stop.set()
        thread.join(10)
        self.assertEqual([name for name, _ in controller.calls], ["start_capture"])
        self.assertEqual(raised, [])
        self.assertEqual(self.other.execute("SELECT result FROM commands").fetchone()[0], "ok")

    def test_stopping_does_not_wait_for_the_lock(self):
        thread, raised = self.run_loop(RecordingController())
        self.stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(raised, [])

    def test_a_lock_that_outlasts_the_patience_ends_the_process(self):
        with mock.patch.object(supervisor, "LOCK_PATIENCE_S", 0.1):
            thread, raised = self.run_loop(RecordingController())
            thread.join(10)
        self.assertEqual([type(exc) for exc in raised], [sqlite3.OperationalError])
        self.assertIn("locked", str(raised[0]))

    def test_any_other_store_failure_is_not_waited_for(self):
        gone = mock.Mock()
        gone.execute.side_effect = sqlite3.OperationalError("disk I/O error")
        with self.assertRaisesRegex(sqlite3.OperationalError, "disk I/O"):
            supervisor.wait_until_writable(gone, self.stop)
        self.assertEqual(gone.execute.call_count, 1)

    def test_the_wait_changes_nothing_another_connection_can_see(self):
        version = lambda: self.other.execute("PRAGMA data_version").fetchone()[0]
        conn = open_db(self.paths.store)
        self.addCleanup(conn.close)
        before = version()
        for _ in range(5):
            self.assertTrue(supervisor.wait_until_writable(conn, self.stop))
        self.assertEqual(version(), before)   # the app's change-gated monitor stays asleep
        self.assertFalse(conn.in_transaction)


class RestartPolicyTests(unittest.TestCase):
    def setUp(self):
        self.now, self.children, self.client, self.refuse = 0.0, [], False, False
        self.lock, self.stop = threading.RLock(), threading.Event()
        self.guard = supervisor_restart.SupervisorRestarts(
            start=self.spawn, current=lambda: self.children[-1] if self.children else None,
            lock=self.lock, stop=self.stop, client=lambda: self.client, clock=lambda: self.now)
        self.spawn()

    def spawn(self):
        if self.refuse:
            raise OSError(24, "Too many open files")
        self.children.append(Child())

    def exit(self, code=1):
        self.children[-1].returncode = code
        self.guard.watch()

    def at(self, now):
        self.now = now
        self.guard.watch()
        return len(self.children)

    def test_restarts_are_spaced_three_an_hour_and_never_given_up(self):
        self.exit()
        self.assertEqual(len(self.children), 2)          # at once
        self.exit()
        self.assertEqual((self.at(29), self.at(30)), (2, 3))
        self.exit()
        self.assertEqual((self.at(329), self.at(330)), (3, 4))
        self.exit()
        self.assertEqual((self.at(3599), self.at(3600)), (4, 5))   # the first has left the hour
        self.exit()
        self.assertEqual((self.at(3629), self.at(3630)), (5, 6))   # and then the second

    def test_an_exit_long_after_the_last_is_restarted_at_once(self):
        self.exit()
        self.now = 4000.0
        self.exit(-9)
        self.assertEqual(len(self.children), 3)

    def test_a_clean_exit_nobody_asked_for_counts_too(self):
        self.exit(0)
        self.assertEqual(len(self.children), 2)

    def test_a_start_that_fails_is_tried_again_later(self):
        self.refuse = True
        with self.assertLogs(supervisor_restart.log, "ERROR"):
            self.exit()
        self.refuse = False
        self.assertEqual((self.at(1), self.at(31)), (1, 2))

    def test_nothing_starts_in_a_client_app_at_shutdown_or_during_a_stop(self):
        self.client = True
        self.exit()
        self.client = False
        self.stop.set()
        self.guard.watch()
        self.stop.clear()
        held = threading.Event()
        release = threading.Event()

        def stopping():
            with self.lock:
                held.set()
                release.wait(10)

        thread = threading.Thread(target=stopping)
        thread.start()
        held.wait(10)
        self.guard.watch()
        release.set()
        thread.join(10)
        self.assertEqual(len(self.children), 1)
        self.children.clear()   # what a stop leaves
        self.guard.watch()
        self.assertEqual(self.children, [])


class RestartInTheAppTests(RunningAppCase):
    def recorders(self):
        return [child for child in self.spawned if child.role == "supervisor"]

    def test_a_recorder_that_exits_is_started_again_and_the_worker_is_left_alone(self):
        self.start_app()
        self.wait_for(lambda: len(self.spawned) == 2)
        self.recorders()[0].returncode = 1
        self.wait_for(lambda: len(self.recorders()) == 2)
        self.assertEqual(len(self.spawned), 3)
        self.assertEqual(self.server.call("status")["errors"], [])

    def test_a_stop_the_app_makes_is_not_undone(self):
        self.start_app()
        self.wait_for(lambda: len(self.spawned) == 2)
        self.app._stop_child("supervisor")
        time.sleep(1.2)   # two monitor passes
        self.assertEqual(len(self.recorders()), 1)


if __name__ == "__main__":
    unittest.main()

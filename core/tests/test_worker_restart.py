"""ENG-12's restart guard (``worker_restart``): the app restarts a worker that exits
unexpectedly, at most three times in any hour.

The guard is driven here with stand-in children, a clock the test moves and a real scratch
home (for PD-4's marker and the worker's lock file). The last test pins, on the real
``worker`` role, the exit the guard reads as "another worker is already running": the frozen
``runtime.single_instance_lock`` decides it, so the lane cannot change it, only read it.
"""
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core import real_home_guard, runtime, worker_restart
from escuchito_core.asr import attempts
from escuchito_core.config import Paths

CORE = Path(__file__).resolve().parents[1]
HOUR = 3600.0


class Child:
    """A stand-in worker process: ``returncode`` None while it runs."""

    def __init__(self):
        self.returncode, self.pid = None, None

    def poll(self):
        return self.returncode


class GuardCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = Paths(home=root / "home", transcripts_dir=root / "out")
        self.paths.ensure_dirs()
        self.children, self.now, self.client = [], 0.0, False
        self.stop = threading.Event()
        self.guard = worker_restart.WorkerRestarts(
            start=self.spawn, current=lambda: self.children[-1] if self.children else None,
            paths=lambda: self.paths, stop=self.stop, clock=lambda: self.now,
            client=lambda: self.client, consent=lambda: True)
        self.spawn()   # the app's own start, not a restart

    def spawn(self):
        self.children.append(Child())

    def exit(self, code=-9, after=1.0):
        """The current worker exits with ``code`` ``after`` seconds on; one monitor pass."""
        self.now += after
        self.children[-1].returncode = code
        self.guard.watch()

    def marker(self):
        return (self.paths.locks_dir / attempts.STOP_MARKER).exists()


class RestartLimitTests(GuardCase):
    def test_three_unexpected_exits_in_an_hour_are_restarted_and_the_fourth_is_not(self):
        for n in (1, 2, 3):
            self.exit()
            self.assertEqual((len(self.children), self.guard.restarts, self.guard.stopped), (n + 1, n, False))
        self.exit()
        self.assertEqual((len(self.children), self.guard.stopped), (4, True))
        self.guard.watch()   # each exit is handled once
        self.assertEqual(len(self.children), 4)

    def test_a_clean_exit_the_app_did_not_ask_for_is_unexpected_too(self):
        self.exit(code=0)   # a plain `kill` of an idle worker: SIGTERM, then exit 0
        self.assertEqual((len(self.children), self.guard.restarts), (2, 1))

    def test_restarts_more_than_an_hour_old_no_longer_count(self):
        for _ in range(3):
            self.exit(after=10.0)
        self.now += HOUR - 15.0   # the first restart is now more than an hour old
        self.exit(after=0.0)
        self.assertEqual((len(self.children), self.guard.restarts, self.guard.stopped), (5, 3, False))

    def test_restart_worker_resets_the_hour_and_starts_the_worker(self):
        for _ in range(4):
            self.exit()
        self.assertEqual(self.guard.restart(), {"started": True})
        self.assertEqual((len(self.children), self.guard.restarts, self.guard.stopped), (5, 0, False))
        for _ in range(3):
            self.exit()
        self.assertFalse(self.guard.stopped)
        self.exit()
        self.assertTrue(self.guard.stopped)

    def test_restart_worker_with_a_worker_running_only_resets_the_count(self):
        self.exit()
        self.assertEqual(self.guard.restart(), {"started": False})
        self.assertEqual((len(self.children), self.guard.restarts), (2, 0))

    def test_a_worker_the_app_starts_again_itself_ends_the_stopped_state(self):
        for _ in range(4):
            self.exit()
        self.spawn()   # e.g. a settings restart starts the worker
        self.assertFalse(self.guard.stopped)


class ExpectedExitTests(GuardCase):
    def test_a_stop_the_app_makes_writes_the_marker_first_and_is_neither_restarted_nor_counted(self):
        self.guard.stopping(self.children[-1])
        self.assertTrue(self.marker())
        self.exit(code=0)
        self.assertEqual((len(self.children), self.guard.restarts, self.guard.stopped), (1, 0, False))

    def test_stopping_a_worker_that_already_exited_writes_no_marker(self):
        self.children[-1].returncode = -9
        self.guard.stopping(self.children[-1])
        self.guard.stopping(None)
        self.assertFalse(self.marker())

    def test_nothing_is_restarted_once_the_app_is_shutting_down(self):
        self.stop.set()
        self.exit()
        self.assertEqual((len(self.children), self.guard.restarts), (1, 0))

    def test_a_client_app_restarts_nothing_and_refuses_restart_worker(self):
        self.client = True
        self.exit()
        self.assertEqual(len(self.children), 1)
        with self.assertRaisesRegex(RuntimeError, "desktop app"):
            self.guard.restart()


class FailureTests(GuardCase):
    def test_a_marker_that_cannot_be_written_does_not_stop_the_stop(self):
        with mock.patch.object(attempts, "mark_deliberate_stop", side_effect=OSError("disk full")):
            self.guard.stopping(self.children[-1])
        self.exit(code=0)   # the stop goes on, and is still the app's own
        self.assertEqual((len(self.children), self.guard.restarts), (1, 0))

    def test_a_restart_that_cannot_start_the_worker_shows_transcription_stopped(self):
        with mock.patch.object(self, "spawn", side_effect=OSError("no process")):
            self.guard._start = self.spawn
            self.exit()
        self.assertTrue(self.guard.stopped)

    def test_a_lock_file_the_guard_may_not_read_makes_the_exit_unexpected(self):
        refused = real_home_guard.RealHomeRefused("synthetic refusal")
        self.guard._paths = lambda: SimpleNamespace(locks_dir=self.paths.locks_dir,
                                                    lock_file=mock.Mock(side_effect=refused))
        self.exit(code=1)
        self.assertEqual((len(self.children), self.guard.restarts), (2, 1))


class LockHeldExitTests(GuardCase):
    def hold_the_worker_lock(self):
        held = runtime.single_instance_lock(self.paths.lock_file(runtime.WORKER), role=runtime.WORKER)
        held.__enter__()
        self.addCleanup(held.__exit__, None, None, None)

    def test_a_worker_that_exits_because_another_holds_the_lock_is_not_counted(self):
        self.hold_the_worker_lock()   # this process stands for the other worker
        self.exit(code=1)
        self.assertEqual((len(self.children), self.guard.restarts, self.guard.stopped), (1, 0, False))
        self.now += worker_restart.LOCK_RETRY_S - 1
        self.guard.watch()
        self.assertEqual(len(self.children), 1)
        self.now += 1   # then it is started again, uncounted, in case the other has gone
        self.guard.watch()
        self.assertEqual((len(self.children), self.guard.restarts), (2, 0))

    def test_a_pending_lock_retry_is_forgotten_once_a_later_exit_is_handled(self):
        self.hold_the_worker_lock()
        self.exit(code=1)
        self.spawn()   # the app starts a worker itself (a settings restart), then stops it
        self.guard.stopping(self.children[-1])
        self.exit(code=0)
        self.now += worker_restart.LOCK_RETRY_S
        self.guard.watch()
        self.assertEqual(len(self.children), 2)

    def test_an_exit_1_with_no_live_lock_holder_is_unexpected(self):
        self.paths.lock_file(runtime.WORKER).write_text("999999999", encoding="utf-8")
        self.exit(code=1)
        self.assertEqual((len(self.children), self.guard.restarts), (2, 1))

    def other_process(self, *, holds_the_lock):
        """A live process that is not the worker; with ``holds_the_lock`` it holds the worker
        lock (``flock``), as a running worker does."""
        code = ("import fcntl, sys; f = open(sys.argv[1], 'a'); "
                "sys.argv[2] == '1' and fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB); "
                "print('ready', flush=True); sys.stdin.read()")
        proc = subprocess.Popen([sys.executable, "-c", code, str(self.paths.lock_file(runtime.WORKER)),
                                 "1" if holds_the_lock else "0"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait, 30)
        self.addCleanup(proc.stdin.close)   # it exits, releasing the lock
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        return proc

    def test_an_exit_1_while_the_lock_is_free_counts_though_the_file_names_a_live_process(self):
        # C3: the lock file keeps a PID after its holder exits; that PID may be reused.
        other = self.other_process(holds_the_lock=False)
        self.paths.lock_file(runtime.WORKER).write_text(str(other.pid), encoding="utf-8")
        self.exit(code=1)   # e.g. a config error before the worker took its lock
        self.assertEqual((len(self.children), self.guard.restarts), (2, 1))

    def test_an_exit_1_while_another_process_holds_the_lock_is_not_counted_whatever_pid_the_file_names(self):
        self.other_process(holds_the_lock=True)
        self.paths.lock_file(runtime.WORKER).write_text("999999999", encoding="utf-8")
        self.exit(code=1)
        self.assertEqual((len(self.children), self.guard.restarts, self.guard.stopped), (1, 0, False))

    def test_the_fourth_lock_held_exit_in_a_row_counts(self):
        holder = self.other_process(holds_the_lock=True)
        self.paths.lock_file(runtime.WORKER).write_text(str(holder.pid), encoding="utf-8")
        for n in (1, 2, 3):   # not counted; the worker is started again after LOCK_RETRY_S
            self.exit(code=1)
            self.now += worker_restart.LOCK_RETRY_S
            self.guard.watch()
            self.assertEqual((len(self.children), self.guard.restarts), (n + 1, 0))
        self.exit(code=1)   # counted, and started again after LOCK_RETRY_S as well
        self.assertEqual((len(self.children), self.guard.restarts), (4, 1))
        self.now += worker_restart.LOCK_RETRY_S
        self.guard.watch()
        self.assertEqual((len(self.children), self.guard.restarts), (5, 1))
        self.guard.restart()   # a restart request starts the run again
        self.exit(code=1)
        self.assertEqual((len(self.children), self.guard.restarts), (5, 0))

    def test_a_killed_worker_is_unexpected_even_while_the_lock_file_names_a_live_process(self):
        self.hold_the_worker_lock()
        self.exit(code=-9)
        self.assertEqual((len(self.children), self.guard.restarts), (2, 1))

    def test_the_real_worker_that_loses_the_lock_exits_1_and_leaves_the_holder_s_pid(self):
        self.hold_the_worker_lock()
        env = {k: v for k, v in os.environ.items() if not k.startswith("ESCUCHITO_")}
        env.update(ESCUCHITO_HOME=str(self.paths.home),
                   ESCUCHITO_TRANSCRIPTS_DIR=str(self.paths.transcripts_dir))
        done = subprocess.run([sys.executable, "-m", "escuchito_core", "worker"], cwd=CORE, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("AlreadyRunningError", done.stderr.strip().splitlines()[-1])
        self.assertEqual(self.paths.lock_file(runtime.WORKER).read_text(encoding="utf-8"), str(os.getpid()))


if __name__ == "__main__":
    unittest.main()

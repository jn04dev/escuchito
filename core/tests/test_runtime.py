"""Runtime primitive tests (plan task 12, extended task 18): the single-instance lock
that makes command-bus reclaim provably safe, and the token that makes "under the
lock" a property of a call rather than of a docstring. Stdlib unittest, no third-party
deps."""
import os
import tempfile
import unittest
from pathlib import Path

from escuchito_core import runtime
from escuchito_core.runtime import (
    AlreadyRunningError,
    InstanceLock,
    LockNotHeldError,
    require_lock,
    single_instance_lock,
)


class SingleInstanceLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "supervisor.lock")

    def tearDown(self):
        self.tmp.cleanup()

    def test_second_acquire_refused_while_held(self):
        # A second acquisition of the same role lock (a competing open file
        # description) must be refused, not block, so a second consumer never runs.
        with single_instance_lock(self.path, role=runtime.SUPERVISOR):
            with self.assertRaises(AlreadyRunningError):
                with single_instance_lock(self.path, role=runtime.SUPERVISOR):
                    pass

    def test_lock_released_after_context(self):
        # The kernel drops the flock on context exit, so the lock is re-acquirable.
        with single_instance_lock(self.path, role=runtime.SUPERVISOR):
            pass
        with single_instance_lock(self.path, role=runtime.SUPERVISOR):
            pass  # would raise if the first hold leaked

    def test_lock_file_persists_and_records_pid(self):
        # The lock file is a STABLE inode: it records the holder's PID while held
        # and is NOT unlinked on release (unlinking opens the inode-replacement
        # race that lets two holders co-exist).
        with single_instance_lock(self.path, role=runtime.SUPERVISOR):
            self.assertTrue(Path(self.path).exists())
            self.assertEqual(Path(self.path).read_text().strip(), str(os.getpid()))
        self.assertTrue(Path(self.path).exists())  # survives release

    def test_unknown_role_refused(self):
        # The token's role is what scopes a reclaim to its own command kinds, so it
        # cannot be free text: a typo'd role would mint a token no ROLE_COMMANDS entry
        # matches, and fail later and further from its cause.
        with self.assertRaises(ValueError):
            with single_instance_lock(self.path, role="daemon"):
                pass


class InstanceLockTokenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "supervisor.lock")

    def tearDown(self):
        self.tmp.cleanup()

    def test_token_is_held_inside_and_released_outside(self):
        with single_instance_lock(self.path, role=runtime.SUPERVISOR) as lock:
            self.assertTrue(lock.held)
            self.assertEqual(lock.role, runtime.SUPERVISOR)
            captured = lock
        # The kernel lock is gone; a token retained past the context must say so,
        # otherwise a stashed token would keep authorising unguarded recovery long
        # after another instance could have started.
        self.assertFalse(captured.held)

    def test_released_token_is_refused(self):
        with single_instance_lock(self.path, role=runtime.SUPERVISOR) as lock:
            captured = lock
        with self.assertRaises(LockNotHeldError):
            require_lock(captured, "some recovery op")

    def test_wrong_role_token_is_refused(self):
        lock = InstanceLock(runtime.SUPERVISOR, Path(self.path))
        require_lock(lock, "supervisor op", runtime.SUPERVISOR)  # correct role passes
        with self.assertRaises(LockNotHeldError):
            require_lock(lock, "worker op", runtime.WORKER)

    def test_non_token_values_are_refused(self):
        # The required argument is only worth having if it cannot be satisfied by
        # something that proves nothing. A bare True, a path, or a duck-typed
        # stand-in with the right attribute names must all fail.
        class Duck:
            held = True
            role = runtime.WORKER

            def require_held(self, operation, role=None):
                return None

        for value in (None, True, 1, self.path, Path(self.path), Duck()):
            with self.subTest(value=type(value).__name__):
                with self.assertRaises(LockNotHeldError):
                    require_lock(value, "recovery op")


if __name__ == "__main__":
    unittest.main()

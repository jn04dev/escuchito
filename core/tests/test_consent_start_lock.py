"""No child role starts without consent, checked under the start lock (C5, ENG-12).

Every start and stop of a child holds the restart guard's lock. A start that checked
consent before it took the lock could wait there behind a consent-off's stops and then
start its child after them, with consent off: the claim thread's supervisor start after a
pairing is the case. The check is made under the lock, so a start that waited behind the
stops sees consent off and starts nothing.
"""
import threading
import unittest
from unittest.mock import patch

from escuchito_core import app_service
from escuchito_core.settings import Settings
from tests import test_app_service


class WatchedLock:
    """The guard's lock, with an event set when another thread has to wait for it."""

    def __init__(self):
        self._lock, self.contended = threading.RLock(), threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        if self._lock.acquire(blocking=False):
            return True
        if not blocking:
            return False
        self.contended.set()
        return self._lock.acquire(True, timeout)

    def release(self):
        self._lock.release()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


class ConsentStartLockTests(unittest.TestCase):
    make_app = test_app_service.AppServiceTests.make_app

    def running(self, app):
        return sorted(role for role, proc in app.children.items() if proc.poll() is None)

    def test_a_claim_s_supervisor_start_that_waited_behind_a_consent_off_starts_nothing(self):
        app = self.make_app(consent=True)
        app._start_children()
        app._stop_child("supervisor")   # a claim stops the supervisor while it pairs
        app.restarts.lock = lock = WatchedLock()
        claim = threading.Thread(target=app._claim_worker, daemon=True)
        with patch.object(app_service.runtime, "single_instance_lock",
                          side_effect=OSError("synthetic pairing failure")):
            with lock:   # a consent-off's stops are under way
                claim.start()   # it ends, sees consent on, and waits for the lock
                self.assertTrue(lock.contended.wait(5))
                app.settings = Settings(consent_accepted=False)   # as settings.set does
                app._shutdown_children(final=False)
            claim.join(5)
        self.assertFalse(claim.is_alive())
        self.assertEqual(self.running(app), [])
        self.assertEqual([p.argv[-1] for p in app._test_procs], ["worker", "supervisor"])

    def test_with_consent_off_no_start_of_either_role_starts_a_child(self):
        app = self.make_app(consent=False)
        for role in ("worker", "supervisor"):
            app._start_child(role)
        self.assertEqual((app._test_procs, self.running(app)), ([], []))


if __name__ == "__main__":
    unittest.main()

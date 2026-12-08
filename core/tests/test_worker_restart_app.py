"""ENG-12 in the app process: SAT-23's restart limits in the lane, ``processes.restart_worker``
and the "Transcription stopped" state in ``status``.

The app runs for real (``AppService.run`` on a thread, its monitor loop included) in a
scratch home, with stand-in children: killing one is setting its exit code.
"""
import tempfile
import threading
import time
import unittest
from pathlib import Path

from escuchito_core.app_service import AppService
from escuchito_core.settings import Settings
from tests.test_worker_restart import Child


class Server:
    """Answers nothing itself: the test calls the registered handlers; ``stop`` ends ``run``."""

    def __init__(self):
        self.handlers, self.done = {}, threading.Event()

    def register(self, name, fn):
        self.handlers[name] = fn

    def push_event(self, name, payload=None):
        pass

    def serve_forever(self):
        self.done.wait(60)

    def stop(self):
        self.done.set()

    def call(self, method, params=None):
        return self.handlers[method](params)


class RunningAppCase(unittest.TestCase):
    def start_app(self, *, consent=True, client=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.spawned, self.refuse_start = [], False

        def popen(argv, **kwargs):
            if self.refuse_start:   # worker creation fails: Popen's own error
                raise OSError(24, "Too many open files")
            child = Child()
            child.role = argv[-1]
            child.terminate = child.kill = lambda c=child: setattr(c, "returncode", -15)
            child.wait = lambda timeout=None, c=child: c.returncode
            self.spawned.append(child)
            return child

        self.app = AppService(home=root / "home", transcripts_dir=root / "out", popen_factory=popen,
                              settings=Settings(consent_accepted=consent))
        self.server = Server()
        thread = threading.Thread(target=self.app.run, args=(self.server,), kwargs={"client": client})
        thread.start()
        self.addCleanup(thread.join, 30)
        self.addCleanup(self.server.stop)
        self.wait_for(lambda: self.server.handlers and (client or not consent or len(self.workers()) == 1))

    def workers(self):
        return [c for c in self.spawned if c.role == "worker"]

    def wait_for(self, condition, timeout=10.0):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail("timed out")
            time.sleep(0.05)

    def kill_worker(self):
        self.workers()[-1].returncode = -9


class Sat23RestartLimitTests(RunningAppCase):
    def test_an_idle_worker_killed_four_times_is_restarted_three_times_and_recording_still_starts(self):
        self.start_app()
        for n in (2, 3, 4):
            self.kill_worker()
            self.wait_for(lambda: len(self.workers()) == n)
            self.assertFalse(self.server.call("status")["transcription_stopped"])
        self.kill_worker()
        self.wait_for(lambda: self.server.call("status")["transcription_stopped"])
        time.sleep(1.2)   # two more monitor passes: no fifth worker
        self.assertEqual(len(self.workers()), 4)
        self.assertIn("command_id", self.server.call("command", {"kind": "start_capture",
                                                                 "payload": {"source": "mic"}}))
        self.assertTrue(self.server.call("status")["processes"]["supervisor"])

    def test_the_restart_action_starts_the_worker_and_ends_transcription_stopped(self):
        self.start_app()
        for n in (2, 3, 4):
            self.kill_worker()
            self.wait_for(lambda: len(self.workers()) == n)
        self.kill_worker()
        self.wait_for(lambda: self.server.call("status")["transcription_stopped"])
        self.assertEqual(self.server.call("processes.restart_worker"), {"started": True})
        status = self.server.call("status")
        self.assertEqual((status["transcription_stopped"], status["processes"]["worker"]), (False, True))
        self.kill_worker()   # the hour's count starts again
        self.wait_for(lambda: len(self.workers()) == 6)

    def test_a_restart_action_that_cannot_start_the_worker_keeps_transcription_stopped(self):
        # C1: the requested restart takes the automatic restart's start-result path.
        self.start_app()
        for n in (2, 3, 4):
            self.kill_worker()
            self.wait_for(lambda: len(self.workers()) == n)
        self.kill_worker()
        self.wait_for(lambda: self.server.call("status")["transcription_stopped"])
        self.refuse_start = True
        with self.assertRaises(OSError):
            self.server.call("processes.restart_worker")
        status = self.server.call("status")
        self.assertEqual((status["transcription_stopped"], status["processes"]["worker"]), (True, False))
        time.sleep(1.2)   # two more monitor passes: still stopped, and no worker started
        self.assertTrue(self.server.call("status")["transcription_stopped"])
        self.refuse_start = False
        self.assertEqual(self.server.call("processes.restart_worker"), {"started": True})
        status = self.server.call("status")
        self.assertEqual((status["transcription_stopped"], status["processes"]["worker"]), (False, True))
        self.assertEqual(len(self.workers()), 5)


class RestartWorkerRefusalTests(RunningAppCase):
    def test_restart_worker_is_refused_before_consent(self):
        self.start_app(consent=False)
        with self.assertRaisesRegex(ValueError, "consent"):
            self.server.call("processes.restart_worker")
        self.assertEqual(self.workers(), [])

    def test_restart_worker_is_refused_in_a_client_app(self):
        self.start_app(client=True)
        with self.assertRaisesRegex(RuntimeError, "desktop app"):
            self.server.call("processes.restart_worker")
        self.assertEqual(self.workers(), [])

    def test_a_worker_that_exits_while_consent_is_off_is_not_restarted(self):
        # C5: no child role starts without consent, by any path, the guard's restart too.
        # Consent is saved off before the children stop, and the session's end between them
        # can take 15 s.
        self.start_app()
        self.app.settings = Settings(consent_accepted=False)
        self.kill_worker()
        self.wait_for(lambda: len(self.workers()) > 1 or self.server.call("status")["transcription_stopped"])
        status = self.server.call("status")
        self.assertEqual((len(self.workers()), status["processes"]["worker"], status["transcription_stopped"]),
                         (1, False, True))


if __name__ == "__main__":
    unittest.main()

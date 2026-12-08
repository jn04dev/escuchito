"""A speech model that fails to load is tried again after a while, and ``health`` says it
cannot be used (lane L33, L05 rows 10 and 17; MOD-6).

The worker holds the failed load; ``health`` runs in the app. Between them is the record
of the failed load beside the check record, which ``health`` reads.
"""
import unittest
from types import SimpleNamespace
from unittest import mock

from escuchito_core.asr import get_backend, transcribe_cpp_backend
from escuchito_core.models import store

from tests import _fake_transcribe_cpp as fake
from tests.models_fixtures import ModelWorld

MODEL = b"a stand-in speech model"


class FailedLoadCase(unittest.TestCase):
    def setUp(self):
        self.world = self.enterContext(ModelWorld())
        self.world.offer("speech-1", MODEL)
        self.path = self.world.install("speech-1", MODEL)
        self.engine = fake.FakeEngine(load_error=fake.TranscribeError("metal: no device"))
        fake.install(self, self.engine.module())
        self.clock = [1000.0]
        self.enterContext(mock.patch.object(transcribe_cpp_backend, "_now", lambda: self.clock[0]))
        self.settings = SimpleNamespace(model="speech-1")

    def backend(self):
        return get_backend("transcribe_cpp", model_id="speech-1", paths=self.world.paths)

    def fail_once(self, backend):
        with self.assertRaises(fake.TranscribeError), self.assertLogs(transcribe_cpp_backend.log, "WARNING"):
            backend.load()

    def health(self):
        return store.health_check(self.world.paths, self.settings)


class RetryTest(FailedLoadCase):
    def test_a_failed_load_is_tried_again_once_the_retry_time_has_passed(self):
        backend = self.backend()
        self.assertTrue(backend.available())
        self.fail_once(backend)
        self.assertFalse(backend.available())
        self.clock[0] += transcribe_cpp_backend.RETRY_LOAD_S - 1
        self.assertFalse(backend.available())
        self.clock[0] += 1
        self.assertTrue(backend.available())
        self.engine.load_error = None
        backend.load()
        self.assertEqual(self.engine.loads, 2)
        self.assertTrue(backend.available())

    def test_a_second_failure_waits_the_whole_time_again(self):
        backend = self.backend()
        self.fail_once(backend)
        self.clock[0] += transcribe_cpp_backend.RETRY_LOAD_S
        self.fail_once(backend)
        self.assertFalse(backend.available())
        self.clock[0] += transcribe_cpp_backend.RETRY_LOAD_S
        self.assertTrue(backend.available())

    def test_the_warning_names_the_retry_and_the_restart(self):
        backend = self.backend()
        with self.assertRaises(fake.TranscribeError), self.assertLogs(transcribe_cpp_backend.log, "WARNING") as logs:
            backend.load()
        message = logs.records[-1].getMessage()
        self.assertIn("tried again in 10 minutes", message)
        self.assertIn("worker restarts", message)


class HealthTest(FailedLoadCase):
    def test_health_says_the_model_failed_to_load_while_recordings_wait(self):
        self.assertEqual(self.health()["status"], "ok")
        self.fail_once(self.backend())
        check = self.health()
        self.assertEqual(check["status"], "error", check)
        self.assertIn(f"{self.path} (app) failed to load", check["detail"])
        self.assertIn("TranscribeError: metal: no device", check["detail"])
        self.assertIn("recordings wait", check["detail"])

    def test_a_later_load_that_succeeds_clears_it_in_another_backend_too(self):
        self.fail_once(self.backend())
        self.engine.load_error = None
        self.backend().load()  # the worker after a restart
        self.assertEqual(self.health()["status"], "ok")
        self.assertFalse((self.world.paths.models_dir / "speech-1" / "load_failed.json").exists())

    def test_a_file_that_changed_since_its_failed_load_is_not_reported_as_failed(self):
        self.fail_once(self.backend())
        other = MODEL[::-1]
        self.world.models[0].update(size=len(other), sha256=__import__("hashlib").sha256(other).hexdigest())
        self.world.write_catalogue()
        self.world.install("speech-1", other)
        self.assertEqual(self.health()["status"], "ok")

    def test_a_record_that_cannot_be_read_does_not_take_health_down(self):
        self.fail_once(self.backend())
        (self.world.paths.models_dir / "speech-1" / "load_failed.json").write_text("{not json")
        self.assertEqual(self.health()["status"], "ok")


if __name__ == "__main__":
    unittest.main()

"""The engine's model is freed on every error path of a load and a close (lane L33, L05 row 3).

A model the native library opened holds its memory until it is closed; a failed load that
drops it unclosed keeps that memory until the worker restarts, and a retried load adds to
it on each try.
"""
import sys
import unittest
from unittest import mock

from tests.test_asr import BackendCase


class EngineHandleTest(BackendCase):
    def test_a_session_that_fails_to_open_closes_the_model_it_was_opened_on(self):
        module = sys.modules["transcribe_cpp"]
        with mock.patch.object(module.Model, "session", side_effect=module.TranscribeError("no session")):
            with self.assertRaises(module.TranscribeError):
                self.backend().load()
        self.assertEqual((len(self.engine.opened), self.engine.closed), (1, 1))

    def test_a_session_that_fails_to_close_still_closes_its_model(self):
        self.engine.outcomes = []
        backend = self.backend()
        backend.load()
        module = sys.modules["transcribe_cpp"]
        session = backend._engine._session
        with mock.patch.object(type(session), "close", side_effect=module.TranscribeError("stuck")):
            with self.assertRaises(module.TranscribeError):
                backend.unload()
        self.assertEqual(self.engine.closed, 1)


if __name__ == "__main__":
    unittest.main()

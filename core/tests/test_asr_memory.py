"""Idle transcription must release model memory, including failure paths (ENG-6)."""
import io
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from escuchito_core.asr import get_backend
from escuchito_core.models.store import SPEECH_MODEL_ID
from escuchito_core.pipeline.transcribe import TranscriptionDriver
from tests import _fake_transcribe_cpp as fake
from tests import test_transcribe as fixtures
from tests.test_transcribe import FakeBackend, result
from tests._realstore import BASE, RealStoreTestCase


def wav_bytes(seconds=1.0):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(seconds * 16000))
    return buffer.getvalue()


class MemoryLifecycleTests(RealStoreTestCase):
    audio = fixtures.TranscriptionDriverTests.audio
    segment = fixtures.TranscriptionDriverTests.segment

    def test_queue_releases_once_then_reloads_on_next_batch(self):
        session = self.insert_session(n=1, kind="live")
        first = self.segment(session, 0, "mic", BASE, self.audio("one.wav"))
        second = self.segment(session, 1, "mic", BASE, self.audio("two.wav"))
        backend = FakeBackend([result(), RuntimeError("inference failed"), result()])
        backend.unload = Mock()
        driver = TranscriptionDriver(self.conn, backend)
        self.assertEqual(driver.drain(), [first, second])
        backend.unload.assert_called_once_with()
        self.assertEqual(backend.load_calls, 1)
        self.assertEqual(driver.drain(), [])
        backend.unload.assert_called_once_with()
        third = self.segment(session, 2, "mic", BASE, self.audio("three.wav"))
        self.assertEqual(driver.drain(), [third])
        self.assertEqual(backend.load_calls, 2)
        self.assertEqual(backend.unload.call_count, 2)

    def test_unexpected_pipeline_error_still_releases(self):
        backend = FakeBackend([])
        backend.unload = Mock()
        driver = TranscriptionDriver(self.conn, backend)
        driver._ensure_loaded()
        with patch.object(driver, "run_once", side_effect=RuntimeError("store failure")):
            with self.assertRaisesRegex(RuntimeError, "store failure"):
                driver.drain()
        backend.unload.assert_called_once_with()
        self.assertFalse(driver._loaded)

    def test_a_batch_of_the_new_backend_loads_its_model_once_and_closes_it_at_the_end(self):
        """ENG-6 through the real driver and store: two recordings, one model load, and the
        model closed when the queue is empty, so memory returns to the idle budget."""
        engine = fake.FakeEngine([fake.result(("One.", 100, 600, [("One.", 100, 600)])),
                                  fake.result(("Two.", 100, 600, [("Two.", 100, 600)]))])
        fake.install(self, engine.module())
        model = self.root / "parakeet-ultra-Q8_0.gguf"
        model.write_bytes(b"")
        session = self.insert_session(n=1, kind="live")
        ids = [self.segment(session, n, "mic", BASE, self.audio(f"{n}.wav", wav_bytes())) for n in (0, 1)]
        with patch("escuchito_core.models.store.resolve", return_value=model):
            paths = SimpleNamespace(models_dir=self.root / "models")
            backend = get_backend("transcribe_cpp", model_id=SPEECH_MODEL_ID, paths=paths)
            self.assertEqual(TranscriptionDriver(self.conn, backend).drain(), ids)
        self.assertEqual((len(engine.opened), engine.closed), (1, 1))
        statuses = [r["status"] for r in self.conn.execute("SELECT status FROM segments ORDER BY id")]
        self.assertEqual(statuses, ["transcribed", "transcribed"])


class TranscribeCppReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "m.gguf").write_bytes(b"")
        (self.dir / "a.wav").write_bytes(wav_bytes())
        resolve = patch("escuchito_core.models.store.resolve", return_value=self.dir / "m.gguf")
        resolve.start()
        self.addCleanup(resolve.stop)

    def backend(self):
        return get_backend("transcribe_cpp", model_id=SPEECH_MODEL_ID,
                           paths=SimpleNamespace(models_dir=self.dir / "models"))

    def test_unload_closes_the_model_and_a_later_transcribe_loads_it_again(self):
        engine = fake.FakeEngine([fake.result(), fake.result()])
        fake.install(self, engine.module())
        backend = self.backend()
        backend.transcribe(self.dir / "a.wav")
        backend.unload()
        self.assertEqual((len(engine.opened), engine.closed), (1, 1))
        backend.transcribe(self.dir / "a.wav")
        backend.unload()
        backend.unload()  # safe twice
        self.assertEqual((len(engine.opened), engine.closed), (2, 2))

    def test_an_idle_unload_touches_no_engine(self):
        engine = fake.FakeEngine()
        fake.install(self, engine.module())
        self.backend().unload()
        self.assertEqual((engine.opened, engine.closed), ([], 0))


if __name__ == "__main__":
    unittest.main()

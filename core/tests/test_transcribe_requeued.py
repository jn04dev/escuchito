"""A recording put back in the queue after a failed model load is not reported as
transcribed (lane L33, L05 row 30; DR-1): the drain does not list it, and its session's
model and ``updated_at`` are not written."""
from escuchito_core.pipeline.transcribe import TranscriptionDriver
from tests import test_transcribe as fixtures
from tests._realstore import BASE, RealStoreTestCase
from tests.test_transcribe import FakeBackend


class FailingLoad(FakeBackend):
    """A backend whose load raises, after which it reports itself unavailable (MOD-6)."""

    name = "parakeet-ultra-Q8_0"

    def __init__(self):
        super().__init__([])
        self.usable = True

    def available(self):
        return self.usable

    def load(self):
        self.usable = False
        raise RuntimeError("metal: no device")


class RequeuedTest(RealStoreTestCase):
    audio = fixtures.TranscriptionDriverTests.audio
    segment = fixtures.TranscriptionDriverTests.segment

    def test_a_claim_put_back_after_a_failed_load_is_neither_listed_nor_recorded(self):
        session = self.insert_session(n=1, kind="live")
        segment = self.segment(session, 0, "mic", BASE, self.audio("one.wav"))
        before = dict(self.conn.execute("SELECT model, updated_at FROM sessions WHERE id=?", (session,)).fetchone())
        with self.assertLogs("escuchito_core.pipeline.transcribe", "WARNING"):
            self.assertEqual(TranscriptionDriver(self.conn, FailingLoad()).drain(), [])
        row = self.conn.execute("SELECT status FROM segments WHERE id=?", (segment,)).fetchone()
        self.assertEqual(row["status"], "captured")
        after = dict(self.conn.execute("SELECT model, updated_at FROM sessions WHERE id=?", (session,)).fetchone())
        self.assertEqual(after, before)

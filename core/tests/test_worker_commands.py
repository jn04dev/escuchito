"""Worker command regressions that cross retry, transcription, and publication."""
import hashlib
import wave
import unittest
from pathlib import Path

from escuchito_core.asr.backend import ASRBackend, Segment, TranscriptionResult
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.quarantine import quarantine_failed
from escuchito_core.pipeline.worker_commands import dispatch
from escuchito_core.worker import WorkerCoordinator
from tests._realstore import BASE, RealStoreTestCase


class FakeBackend(ASRBackend):
    name = "fake"

    def load(self):
        pass

    def transcribe(self, wav_path):
        return TranscriptionResult("recovered", "en", [Segment(0, 1, "recovered")])


class RetryWorkerRegressionTests(RealStoreTestCase):
    def _wav(self, path, frame=b"\x00\x00"):
        with wave.open(str(path), "wb") as out:
            out.setnchannels(1); out.setsampwidth(2); out.setframerate(16000)
            out.writeframes(frame * 16000)

    def _failed_file_session(self, n=101):
        paths = Paths(self.root / "app", self.root / "vault")
        paths.ensure_dirs()
        source = paths.staging_dir / "source.wav"
        self._wav(source)
        session_id = self.insert_session(n=n, kind="ingest", status="failed")
        segment_id = self.insert_segment(session_id, seq=0, source="file", status="captured",
                                         start_reason="ingest", media_path=str(source),
                                         ended_at=BASE.isoformat(), duration_s=1.0)
        quarantine_failed(self.conn, segment_id, source, paths.home,
                          vault_root=paths.transcripts_dir, error="first attempt")
        retained = Path(self.segment_row(segment_id)["media_path"])
        digest = hashlib.sha256(retained.read_bytes()).hexdigest()
        return paths, session_id, segment_id, retained, digest

    def test_retry_dispatch_reactivates_and_real_tick_publishes(self):
        paths, session_id, segment_id, retained, digest = self._failed_file_session()
        result = dispatch(self.conn, paths, None, "retry_segment", {"segment_id": segment_id})
        self.assertEqual(result, str(retained))
        self.assertEqual(self.conn.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()[0], "ended")

        worker = WorkerCoordinator(self.conn, paths, FakeBackend(), now=lambda: BASE)
        tick = worker.tick()
        self.assertEqual(tick.published, [session_id])
        self.assertEqual(self.conn.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()[0], "published")
        self.assertEqual(hashlib.sha256(retained.read_bytes()).hexdigest(), digest)
        self.assertTrue(list(paths.library_dir.glob("*.md")))

    def test_published_partial_retry_creates_recovery_session(self):
        paths, session_id, segment_id, retained, digest = self._failed_file_session()
        original_note = paths.transcripts_dir / "original-failure.md"
        paths.transcripts_dir.mkdir(parents=True, exist_ok=True)
        original_note.write_text("[TRANSCRIPTION FAILED]\nuser edit\n")
        original_bytes = original_note.read_bytes()
        self.conn.execute("UPDATE sessions SET status='published', transcript_path=? WHERE id=?", (str(original_note), session_id))
        recovery = dispatch(self.conn, paths, None, "retry_segment", {"segment_id": segment_id})
        self.assertNotEqual(recovery["session_id"], session_id)
        self.assertEqual(self.conn.execute("SELECT status FROM segments WHERE id=?", (segment_id,)).fetchone()[0], "failed")
        self.assertEqual(hashlib.sha256(retained.read_bytes()).hexdigest(), digest)
        worker = WorkerCoordinator(self.conn, paths, FakeBackend(), now=lambda: BASE)
        tick = worker.tick()
        self.assertEqual(tick.published, [recovery["session_id"]])
        self.assertEqual(self.conn.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()[0], "published")
        self.assertEqual(original_note.read_bytes(), original_bytes)
        self.assertTrue(list(paths.library_dir.glob("*.md")))

    def test_parent_update_fault_rolls_back_segment_retry(self):
        paths, session_id, segment_id, _, _ = self._failed_file_session()
        self.conn.execute(
            "CREATE TRIGGER reject_retry_parent BEFORE UPDATE OF status ON sessions "
            f"WHEN OLD.id={session_id} AND NEW.status='ended' BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )
        with self.assertRaisesRegex(Exception, "injected"):
            dispatch(self.conn, paths, None, "retry_segment", {"segment_id": segment_id})
        self.assertEqual(self.conn.execute("SELECT status FROM segments WHERE id=?", (segment_id,)).fetchone()[0], "failed")
        self.assertEqual(self.conn.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()[0], "failed")

    def test_recovery_hash_is_streamed_and_attempt_collision_is_advanced(self):
        paths, session_id, segment_id, retained, _ = self._failed_file_session()
        expected = hashlib.sha256(retained.read_bytes()).hexdigest()
        other = self.insert_session(n=102, kind="ingest", status="ended")
        self.conn.execute(
            "INSERT INTO ingest_files "
            "(sha256,attempt,size_bytes,original_path,original_name,source_kind,first_seen_at,status,session_id) "
            "VALUES (?,?,?,?,?,?,?,'copied',?)",
            (expected, 0, retained.stat().st_size, str(retained), retained.name,
             "dragdrop", BASE.isoformat(), other),
        )
        self.conn.execute("UPDATE sessions SET status='published' WHERE id=?", (session_id,))
        recovery = dispatch(self.conn, paths, None, "retry_segment", {"segment_id": segment_id})
        provenance = self.conn.execute(
            "SELECT attempt FROM ingest_files WHERE session_id=?", (recovery["session_id"],)
        ).fetchone()
        self.assertEqual(provenance[0], 1)
        self.assertNotEqual(recovery["session_id"], session_id)

    def test_native_retry_uses_requested_segment_in_mixed_session(self):
        for source in ("mic", "omi"):
            with self.subTest(source=source):
                paths, session_id, _, _, _ = self._failed_file_session(200 if source == "mic" else 201)
                second = paths.staging_dir / f"{source}.wav"
                self._wav(second, b"\x01\x00")
                native_digest = hashlib.sha256(second.read_bytes()).hexdigest()
                segment_id = self.insert_segment(
                    session_id, seq=1, source=source, status="captured",
                    start_reason="user_start", media_path=str(second),
                    ended_at=BASE.isoformat(), duration_s=1.0,
                )
                quarantine_failed(self.conn, segment_id, second, paths.home,
                                  vault_root=paths.transcripts_dir, error="native failure")
                self.conn.execute("UPDATE sessions SET status='published' WHERE id=?", (session_id,))
                recovery = dispatch(self.conn, paths, None, "retry_segment", {"segment_id": segment_id})
                recovered_media = self.conn.execute(
                    "SELECT media_path FROM segments WHERE session_id=?", (recovery["session_id"],)
                ).fetchone()[0]
                self.assertEqual(hashlib.sha256(Path(recovered_media).read_bytes()).hexdigest(), native_digest)
                tick = WorkerCoordinator(self.conn, paths, FakeBackend(), now=lambda: BASE).tick()
                self.assertEqual(tick.published, [recovery["session_id"]])

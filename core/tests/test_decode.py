import shutil
import tempfile
import unittest
import wave
from pathlib import Path

from escuchito_core.asr.backend import ASRBackend, Segment, TranscriptionResult
from escuchito_core.db import open_db
from escuchito_core.config import Paths
from escuchito_core.pipeline.decode import DecodingFolderSource, prepare_decoded_audio
from escuchito_core.pipeline.ingest import PriorityWorkQueue, WatchIngest
from escuchito_core.worker import WorkerCoordinator


class _FileBackend(ASRBackend):
    name = "test-file-backend"

    def load(self):
        pass

    def transcribe(self, wav_path):
        return TranscriptionResult(
            text="file test",
            language="en",
            segments=[Segment(0.0, 1.0, "file test")],
        )


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
class DecodeIngestTests(unittest.TestCase):
    def test_decode_is_canonical_and_dedupes_without_touching_original(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            watch = root / "watch"
            staging = root / "staging"
            watch.mkdir()
            source = watch / "sample.wav"
            original = b""
            with wave.open(str(source), "wb") as out:
                out.setnchannels(2)
                out.setsampwidth(2)
                out.setframerate(44100)
                original = b"\x01\x00\x02\x00" * 4410
                out.writeframes(original)
            before = source.read_bytes()
            conn = open_db(root / "state.db")
            try:
                watcher = WatchIngest(conn, PriorityWorkQueue(),
                                      DecodingFolderSource(watch, staging))
                first = watcher.ingest_path(source.name)
                second = watcher.ingest_path(source.name)
                self.assertIsNotNone(first)
                self.assertIsNone(second)
                row = conn.execute("SELECT media_path FROM segments").fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(Path(row["media_path"]).read_bytes(), before)
                prepared = prepare_decoded_audio(row["media_path"], staging)
                with wave.open(str(prepared.wav_path), "rb") as decoded:
                    self.assertEqual((decoded.getframerate(), decoded.getnchannels(),
                                      decoded.getsampwidth()), (16000, 1, 2))
                prepared.delete()
                self.assertEqual(source.read_bytes(), before)
            finally:
                conn.close()

    def test_worker_persists_decoded_file_duration_before_asr(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            paths = Paths(home=root / "home", transcripts_dir=root / "output")
            paths.ensure_dirs()
            watch = root / "watch"
            watch.mkdir()
            source = watch / "spoken.wav"
            original = b"\x01\x00\x02\x00" * 8000
            with wave.open(str(source), "wb") as out:
                out.setnchannels(2)
                out.setsampwidth(2)
                out.setframerate(8000)
                out.writeframes(original)
            before = source.read_bytes()
            conn = open_db(paths.store)
            try:
                watcher = WatchIngest(
                    conn, PriorityWorkQueue(),
                    DecodingFolderSource(watch, paths.staging_dir),
                )
                self.assertIsNotNone(watcher.ingest_path(source.name))
                row = conn.execute(
                    "SELECT id, media_path, media_format, duration_s, frame_count "
                    "FROM segments"
                ).fetchone()
                self.assertIsNone(row["duration_s"])
                self.assertEqual(row["frame_count"], 0)
                source_path = row["media_path"]

                result = WorkerCoordinator(
                    conn, paths, _FileBackend(), publish_enabled=False,
                ).tick()

                self.assertEqual(result.transcribed, [row["id"]])
                updated = conn.execute(
                    "SELECT status, media_path, media_format, duration_s, frame_count "
                    "FROM segments WHERE id=?", (row["id"],)
                ).fetchone()
                self.assertEqual(updated["status"], "transcribed")
                self.assertEqual(updated["media_path"], source_path)
                self.assertEqual(updated["media_format"], "wav")
                self.assertEqual(updated["frame_count"], 16000)
                self.assertAlmostEqual(updated["duration_s"], 1.0, places=6)
                self.assertEqual(source.read_bytes(), before)
            finally:
                conn.close()

"""Worker integration for one-shot offline decode, gating, and ASR staging."""
from __future__ import annotations

import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core.asr.backend import ASRBackend, Segment, TranscriptionResult
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline import offline_media
from escuchito_core.worker import WorkerCoordinator
from tests._realstore import BASE


class _Backend(ASRBackend):
    name = "fake"

    def __init__(self, order=None):
        self.paths = []
        self.order = order

    def load(self):
        pass

    def transcribe(self, wav_path):
        path = Path(wav_path)
        if self.order is not None:
            self.order.append("asr")
        self.paths.append(path)
        self.asserted_wav = path.is_file()
        with wave.open(str(path), "rb") as wav:
            self.header = (
                wav.getnchannels(),
                wav.getsampwidth(),
                wav.getframerate(),
            )
        return TranscriptionResult(
            text="speech",
            language="en",
            segments=[Segment(0.0, 1.0, "speech")],
        )


class _FailBackend(ASRBackend):
    name = "fail"

    def __init__(self):
        self.path = None

    def load(self):
        pass

    def transcribe(self, wav_path):
        self.path = Path(wav_path)
        self.existed_during_asr = self.path.is_file()
        raise RuntimeError("ASR failed")


class OfflineMediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = Paths(
            home=self.root / "home", transcripts_dir=self.root / "vault"
        )
        self.paths.ensure_dirs()
        self.paths.transcripts_dir.mkdir()
        self.conn = open_db(self.paths.store)
        now = BASE.isoformat()
        cur = self.conn.execute(
            "INSERT INTO sessions "
            "(uuid, kind, status, started_at, ended_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("offline-default-1784624400", "offline", "ended", now, now, now, now),
        )
        self.session_id = int(cur.lastrowid)
        self.container = self.paths.home / "media" / "recording.omiopus"
        self.container.parent.mkdir()
        self.container.write_bytes(b"archival container")
        cur = self.conn.execute(
            "INSERT INTO segments "
            "(session_id, seq, source, status, started_at, ended_at, duration_s, "
            "media_path, media_format, start_reason, end_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.session_id,
                0,
                "omi_offline",
                "captured",
                now,
                now,
                1.0,
                str(self.container),
                "omiopus",
                "offline_drain",
                "session_end",
            ),
        )
        self.segment_id = int(cur.lastrowid)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _extra_segment(self, seq, source, media_path):
        cur = self.conn.execute(
            "INSERT INTO segments "
            "(session_id, seq, source, status, started_at, ended_at, duration_s, "
            "media_path, media_format, start_reason, end_reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.session_id,
                seq,
                source,
                "captured",
                BASE.isoformat(),
                BASE.isoformat(),
                1.0,
                str(media_path),
                "omiopus" if source == "omi_offline" else "wav",
                "offline_drain" if source == "omi_offline" else "user_start",
                "session_end",
            ),
        )
        return int(cur.lastrowid)

    def test_an_unreadable_container_fails_its_own_segment_and_nothing_else(self):
        """Gate 1 A, scored 100. Reproduced against a real store before fixing.

        A truncated / garbage / missing container makes preparation raise. That raise
        used to escape the worker tick, and because the row stayed 'captured' the next
        worker start selected the same segment and died on it again: nothing
        transcribed or published ever again, live mic included. The segment therefore
        has to reach a TERMINAL state, not just be skipped -- it is first in FR-19
        order, so a skip re-selects it forever.
        """
        media = self.paths.home / "media"
        truncated = media / "truncated.omiopus"
        truncated.write_bytes(b"\x00\x01not-a-container")
        missing = media / "absent.omiopus"
        live = media / "live.wav"
        live.write_bytes(b"live audio")

        bad_ids = [
            self._extra_segment(1, "omi_offline", truncated),
            self._extra_segment(2, "omi_offline", missing),
        ]
        live_id = self._extra_segment(3, "mic", live)

        def decode(path):
            # Stand in for the real decoder: the two damaged containers raise the way
            # opus_decoder does on a bad header or an absent file; the good container
            # behind them still decodes normally.
            path = Path(path)
            if not path.is_file():
                raise FileNotFoundError(path)
            if path.read_bytes().startswith(b"\x00\x01"):
                raise ValueError("not an omi-scribe audio container")
            return b"\x10\x27" * 16_000, SimpleNamespace(duration_s=1.0)

        backend = _Backend()
        coordinator = WorkerCoordinator(self.conn, self.paths, backend)
        with mock.patch(
            "escuchito_core.pipeline.offline_media.decode_container",
            side_effect=decode,
        ):
            first = coordinator.tick()
            second = coordinator.tick()

        # The live segment queued behind the bad containers still gets transcribed,
        # in the SAME tick -- one bad container must not cost a tick of throughput.
        self.assertIn(live_id, first.transcribed)
        self.assertIn(self.segment_id, first.transcribed)
        for segment_id in bad_ids:
            row = self.conn.execute(
                "SELECT status, error FROM segments WHERE id=?", (segment_id,)
            ).fetchone()
            self.assertEqual(
                row["status"],
                "failed",
                "a segment that cannot be prepared must reach a terminal state, "
                "or the claim loop re-selects it forever",
            )
            self.assertIn("preparation failed", row["error"])
        # FR-39: a failed segment keeps whatever audio it has, for retry.
        self.assertTrue(truncated.is_file())
        # Second tick is clean: nothing is re-selected, so there is no crash loop.
        self.assertEqual(second.transcribed, [])

    def test_decode_uses_canonical_staging_wav_header(self):
        calls = []

        def decode(path):
            calls.append(Path(path))
            return b"\x10\x00" * 16_000, SimpleNamespace(duration_s=1.0)

        staged = offline_media.decode_segment(
            self.conn,
            self.segment_id,
            self.paths.staging_dir,
            decode=decode,
        )
        self.assertEqual(calls, [self.container])
        with wave.open(str(staged.wav_path), "rb") as wav:
            self.assertEqual(
                (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()),
                (1, 2, 16_000),
            )
        self.assertEqual(staged.container_path, self.container)
        self.assertEqual(self.conn.execute(
            "SELECT media_path FROM segments WHERE id=?", (self.segment_id,)
        ).fetchone()["media_path"], str(self.container))
        staged.delete()

    def test_worker_decodes_once_inside_claim_then_deletes_wav_and_container(self):
        order = []
        decode_calls = []
        gate_paths = []

        def decode(path):
            order.append("decode")
            decode_calls.append(Path(path))
            return b"\x10\x27" * 16_000, SimpleNamespace(duration_s=1.0)

        from escuchito_core.pipeline import ambient_classify, junk_gate

        real_ambient = ambient_classify.classify_segment
        real_gate = junk_gate.record_energy_diagnostic

        def classify(*args, **kwargs):
            order.append("ambient")
            return real_ambient(*args, **kwargs)

        def gate(*args, **kwargs):
            # FR-9's energy step now only RECORDS; the junk verdict is post-ASR.
            order.append("gate")
            gate_paths.append(Path(args[2]))
            return real_gate(*args, **kwargs)

        backend = _Backend(order)
        coordinator = WorkerCoordinator(self.conn, self.paths, backend)
        real_claim = coordinator.driver.claim_next

        def claim():
            order.append("claim")
            return real_claim()

        with (
            mock.patch(
                "escuchito_core.pipeline.offline_media.decode_container",
                side_effect=decode,
            ),
            mock.patch(
                "escuchito_core.worker.classify_segment",
                side_effect=classify,
            ),
            mock.patch(
                "escuchito_core.worker.record_energy_diagnostic",
                side_effect=gate,
            ),
            mock.patch.object(coordinator.driver, "claim_next", side_effect=claim),
        ):
            result = coordinator.tick()

        self.assertEqual(result.transcribed, [self.segment_id])
        self.assertEqual(decode_calls, [self.container])
        # Preparation runs INSIDE the claim now, so 'claim' brackets decode/ambient/gate
        # rather than following them. That ordering is the fix for the peek/claim race:
        # the segment prepared is by construction the segment claimed.
        self.assertEqual(order[:5], ["claim", "decode", "ambient", "gate", "asr"])
        self.assertEqual(gate_paths, backend.paths)
        self.assertTrue(backend.asserted_wav)
        self.assertEqual(backend.header, (1, 2, 16_000))
        self.assertFalse(backend.paths[0].exists())
        # AUD-1: the drained container stays after the transcribed commit; the
        # reconciler's keep-audio step converts it and only then removes it (L09).
        self.assertTrue(self.container.is_file())
        row = self.conn.execute(
            "SELECT status, media_path, rms_score FROM segments WHERE id=?",
            (self.segment_id,),
        ).fetchone()
        self.assertEqual(row["status"], "transcribed")
        # media_path stays the source of record: it is what a re-drain compares.
        self.assertEqual(row["media_path"], str(self.container))
        self.assertGreater(row["rms_score"], 900)

    def test_failed_asr_also_consumes_derived_wav_but_retains_container_for_retry(self):
        calls = []

        def decode(path):
            calls.append(Path(path))
            return b"\x10\x27" * 16_000, SimpleNamespace(duration_s=1.0)

        backend = _FailBackend()
        with mock.patch(
            "escuchito_core.pipeline.offline_media.decode_container",
            side_effect=decode,
        ):
            result = WorkerCoordinator(self.conn, self.paths, backend).tick()

        self.assertEqual(result.transcribed, [self.segment_id])
        self.assertEqual(calls, [self.container])
        self.assertTrue(backend.existed_during_asr)
        self.assertFalse(backend.path.exists())
        self.assertTrue(self.container.is_file())
        row = self.conn.execute(
            "SELECT status, media_path, error FROM segments WHERE id=?",
            (self.segment_id,),
        ).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["media_path"], str(self.container))
        self.assertIn("ASR failed", row["error"])


if __name__ == "__main__":
    unittest.main()

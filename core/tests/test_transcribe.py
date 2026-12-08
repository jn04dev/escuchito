"""Tests for transcription and worker-startup reclaim on the real store."""
import json
import sqlite3
from datetime import timedelta
from pathlib import Path

from escuchito_core import runtime, startup
from escuchito_core.asr.backend import ASRBackend, Segment, TranscriptionResult
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.transcribe import TranscriptionDriver, reclaim_transcribing
from tests import _locks
from tests._realstore import BASE, RealStoreTestCase


class FakeBackend(ASRBackend):
    name = "fake"

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.load_calls = 0
        self.transcribe_calls = []

    def load(self):
        self.load_calls += 1

    def transcribe(self, wav_path):
        self.transcribe_calls.append(str(wav_path))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def result(language="en", segments=()):
    spans = list(segments)
    return TranscriptionResult(
        text=" ".join(span.text for span in spans),
        language=language,
        segments=spans,
    )


class TranscriptionDriverTests(RealStoreTestCase):
    def audio(self, name, data=b"staged audio"):
        media = self.root / "media"
        media.mkdir(exist_ok=True)
        path = media / name
        path.write_bytes(data)
        return path

    def segment(self, session_id, seq, source, ended_at, media_path):
        reason = "ingest" if source == "file" else (
            "offline_drain" if source == "omi_offline" else "user_start"
        )
        return self.insert_segment(
            session_id,
            seq=seq,
            source=source,
            ended_at=ended_at.isoformat(),
            media_path=str(media_path),
            start_reason=reason,
        )

    def test_asr_reads_the_prepared_audio_never_the_source_container(self):
        """ASR must receive the derived WAV, never the ``media_path`` it was derived from.

        This is the harm the peek/claim split produced: preparation happened for one row
        while the claim independently re-selected another, so the ASR seam was handed a
        raw ``.omiopus`` container it cannot decode. Binding the audio to the claim is
        what makes that unrepresentable, and this asserts the binding directly -- a
        jumper arriving mid-preparation must not change which audio is transcribed.
        """
        offline_session = self.insert_session(n=1, kind="offline")
        live_session = self.insert_session(n=2, kind="live")
        container = self.audio("drained.omiopus")
        derived = self.audio("derived.wav")
        offline_id = self.segment(
            offline_session, 0, "omi_offline", BASE, container
        )

        class _Staged:
            wav_path = derived

            def delete(self):
                pass

        jumped = []

        def prepare(row):
            if not jumped:
                # A live segment outranks offline under FR-19, so an independent
                # re-select after this point would claim THIS row instead.
                jumped.append(
                    self.segment(live_session, 0, "mic", BASE, self.audio("jumper.wav"))
                )
            return _Staged() if row["source"] == "omi_offline" else None

        backend = FakeBackend([result("es")])
        driver = TranscriptionDriver(self.conn, backend, prepare=prepare)
        driver.run_once()

        self.assertEqual(backend.transcribe_calls, [str(derived)])
        self.assertNotIn(str(container), backend.transcribe_calls)
        self.assertEqual(self.segment_row(offline_id)["status"], "transcribed")

    def test_claim_releases_prepared_audio_when_the_row_leaves_captured(self):
        """A claim that loses its row must not leak the artefact it prepared.

        This is the FR-9 shape specifically: the gate transitions the row out of
        'captured' and RETURNS, the conditional UPDATE then matches nothing, and the
        derived WAV has no other owner to release it. The FR-57 shape is different -- it
        used to RAISE out of prepare, which this test cannot see -- and is covered by
        test_the_worker_classifying_an_ambient_segment_leaks_nothing.
        """
        session_id = self.insert_session(n=1, kind="offline")
        segment_id = self.segment(
            session_id, 0, "omi_offline", BASE, self.audio("drained.omiopus")
        )
        derived = self.audio("derived.wav")

        class _Staged:
            def __init__(self, path):
                self.wav_path = path
                self.deleted = 0

            def delete(self):
                self.deleted += 1
                Path(self.wav_path).unlink(missing_ok=True)

        staged = _Staged(derived)

        def prepare(row):
            # Stand in for the gate: move the row out of 'captured' while preparing it.
            self.conn.execute(
                "UPDATE segments SET status='gated' WHERE id=?", (int(row["id"]),)
            )
            return staged

        driver = TranscriptionDriver(
            self.conn, FakeBackend([]), prepare=prepare
        )
        self.assertIsNone(driver.claim_next())
        self.assertEqual(staged.deleted, 1)
        self.assertFalse(derived.exists())
        self.assertEqual(self.segment_row(segment_id)["status"], "gated")

    def test_a_failing_claim_update_releases_the_prepared_audio(self):
        """Until the claim UPDATE returns, nothing else owns the artefact.

        The release handlers cover a prepare that RAISED and a claim that was LOST. This
        is the third door: the UPDATE itself failing (a SQLite lock, an IO error) left
        the decoded WAV with no owner at all.
        """
        session_id = self.insert_session(n=1, kind="offline")
        self.segment(
            session_id, 0, "omi_offline", BASE, self.audio("drained.omiopus")
        )
        derived = self.audio("derived.wav")

        class _Staged:
            def __init__(self, path):
                self.wav_path = path
                self.deleted = 0

            def delete(self):
                self.deleted += 1
                Path(self.wav_path).unlink(missing_ok=True)

        staged = _Staged(derived)
        driver = TranscriptionDriver(
            self.conn, FakeBackend([]),
            prepare=lambda row: staged,
        )

        class _FailingClaim:
            """sqlite3.Connection.execute is read-only, so wrap rather than patch."""

            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                if sql.startswith("UPDATE segments SET status='transcribing'"):
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        driver.conn = _FailingClaim(self.conn)
        with self.assertRaises(sqlite3.OperationalError):
            driver.claim_next()

        self.assertEqual(staged.deleted, 1)
        self.assertFalse(derived.exists())

    def test_claim_order_is_live_then_offline_then_ingest_and_fifo(self):
        live = self.insert_session(n=1, kind="live")
        offline = self.insert_session(n=2, kind="offline")
        ingest = self.insert_session(n=3, kind="ingest")
        live_old = self.segment(
            live, 0, "mic", BASE + timedelta(minutes=1), self.root / "live-old.wav"
        )
        live_tie_1 = self.segment(
            live, 1, "mic", BASE + timedelta(minutes=2), self.root / "live-tie-1.wav"
        )
        live_tie_2 = self.segment(
            live, 2, "mic", BASE + timedelta(minutes=2), self.root / "live-tie-2.wav"
        )
        offline_new = self.segment(
            offline, 1, "omi_offline", BASE + timedelta(minutes=10),
            self.root / "offline-new.wav",
        )
        offline_old = self.segment(
            offline, 0, "omi_offline", BASE - timedelta(minutes=10),
            self.root / "offline-old.wav",
        )
        ingest_new = self.segment(
            ingest, 1, "file", BASE + timedelta(minutes=20),
            self.root / "ingest-new.wav",
        )
        ingest_old = self.segment(
            ingest, 0, "file", BASE - timedelta(minutes=20),
            self.root / "ingest-old.wav",
        )
        expected = [
            live_old, live_tie_1, live_tie_2, offline_old, offline_new,
            ingest_old, ingest_new,
        ]
        driver = TranscriptionDriver(self.conn, FakeBackend([]))

        claimed = []
        for segment_id in expected:
            got = driver.claim_next()
            self.assertIsNotNone(got)
            row = got.row
            claimed.append(row["id"])
            self.assertEqual(row["status"], "captured")
            self.assertEqual(self.segment_row(segment_id)["status"], "transcribing")
        self.assertEqual(claimed, expected)
        self.assertIsNone(driver.claim_next())

    def test_success_writes_exact_spans_language_and_empty_result(self):
        session_id = self.insert_session(n=1, kind="live")
        first_audio = self.audio("first.wav")
        empty_audio = self.audio("empty.wav")
        first_id = self.segment(session_id, 0, "mic", BASE, first_audio)
        empty_id = self.segment(
            session_id, 1, "mic", BASE + timedelta(seconds=1), empty_audio
        )
        backend = FakeBackend([
            result("es", [
                Segment(0.0, 1.25, "hola"),
                Segment(1.25, 2.5, "mundo"),
            ]),
            result("en"),
        ])

        processed = TranscriptionDriver(self.conn, backend).drain()

        self.assertEqual(processed, [first_id, empty_id])
        self.assertEqual(backend.load_calls, 1)
        self.assertEqual(
            backend.transcribe_calls, [str(first_audio), str(empty_audio)]
        )
        first = self.segment_row(first_id)
        self.assertEqual(first["status"], "transcribed")
        self.assertEqual(first["asr_language"], "es")
        self.assertEqual(
            json.loads(first["asr_segments"]),
            [[0.0, 1.25, "hola", "es"], [1.25, 2.5, "mundo", "es"]],
        )
        empty = self.segment_row(empty_id)
        self.assertEqual(empty["status"], "transcribed")
        self.assertEqual(empty["asr_language"], "en")
        self.assertEqual(empty["asr_segments"], "[]")

    def test_backend_failure_marks_failed_records_error_and_keeps_audio(self):
        session_id = self.insert_session(n=1, kind="offline")
        audio = self.audio("failure.wav")
        segment_id = self.segment(session_id, 0, "omi_offline", BASE, audio)
        processed = TranscriptionDriver(
            self.conn, FakeBackend([RuntimeError("decoder exploded")])
        ).run_once()

        self.assertEqual(processed, segment_id)
        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "failed")
        self.assertIn("RuntimeError", row["error"])
        self.assertIn("decoder exploded", row["error"])
        self.assertTrue(audio.is_file())

    def test_successful_live_audio_is_kept_for_the_reconciler(self):
        # AUD-1: the delete-after-transcribe rule is gone; the source stays until the
        # reconciler's keep-audio step (L09) has recorded a checked copy.
        session_id = self.insert_session(n=1, kind="live")
        audio = self.audio("kept.wav")
        segment_id = self.segment(session_id, 0, "mic", BASE, audio)
        driver = TranscriptionDriver(self.conn, FakeBackend([result()]))
        self.assertEqual(driver.run_once(), segment_id)
        self.assertEqual(self.segment_row(segment_id)["status"], "transcribed")
        self.assertTrue(audio.is_file())

    def test_ingest_staged_copy_is_kept(self):
        session_id = self.insert_session(n=1, kind="ingest")
        audio = self.audio("ingest-copy.wav")
        segment_id = self.segment(session_id, 0, "file", BASE, audio)
        driver = TranscriptionDriver(self.conn, FakeBackend([result()]))
        self.assertEqual(driver.run_once(), segment_id)
        self.assertEqual(self.segment_row(segment_id)["status"], "transcribed")
        self.assertTrue(audio.is_file())

    def test_captured_segment_without_media_path_fails_and_does_not_crash(self):
        # A 'captured' segment with NULL media_path is reachable (media_path is
        # nullable); the driver must fail it with a clear reason rather than call the
        # backend on None and let the whole worker loop die. Remove the `if not
        # media_path` guard and the recorded error is an IndexError, not this message.
        session_id = self.insert_session(n=1, kind="offline")
        segment_id = self.insert_segment(
            session_id, source="omi_offline", status="captured",
            ended_at=BASE.isoformat(),  # media_path left NULL
        )
        driver = TranscriptionDriver(self.conn, FakeBackend([]))
        self.assertEqual(driver.run_once(), segment_id)
        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "failed")
        self.assertIn("media_path", row["error"])

    def test_session_asr_metadata_rolled_up_for_publish(self):
        # publish renders sessions.model / sessions.language in the transcript header;
        # the driver must set them or the header reads 'unknown'. Remove the rollup
        # call and both stay NULL -> this fails.
        session_id = self.insert_session(n=1, kind="live")
        audio = self.audio("meta.wav")
        self.segment(session_id, 0, "mic", BASE, audio)
        backend = FakeBackend([result("es", [Segment(0.0, 1.0, "hola")])])
        TranscriptionDriver(self.conn, backend).run_once()
        srow = self.conn.execute(
            "SELECT language, model FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertEqual(srow["language"], "es")
        self.assertEqual(srow["model"], backend.name)


class TranscriptionReclaimTests(RealStoreTestCase):
    def test_worker_startup_reclaims_crashed_ingest_and_it_retranscribes(self):
        self.conn.close()
        paths = Paths(
            home=self.root / "state", transcripts_dir=self.root / "transcripts"
        )
        paths.ensure_dirs()
        self.db_path = str(paths.store)
        self.conn = open_db(paths.store)
        watched = self.root / "watched"
        watched.mkdir()
        original = watched / "original.wav"
        original.write_bytes(b"watched-folder original")
        staged = paths.staging_dir / "ingest-copy.wav"
        staged.write_bytes(b"staged re-transcribe source")
        session_id = self.insert_session(n=1, kind="ingest")
        segment_id = self.insert_segment(
            session_id,
            source="file",
            start_reason="ingest",
            ended_at=BASE.isoformat(),
            media_path=str(staged),
        )
        self.conn.execute(
            "INSERT INTO ingest_files "
            "(sha256, attempt, size_bytes, original_path, original_name, "
            "source_kind, first_seen_at, session_id, status) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "a" * 64, 1, original.stat().st_size, str(original),
                original.name, "watch", BASE.isoformat(), session_id, "copied",
            ),
        )
        claimed = TranscriptionDriver(
            self.conn, FakeBackend([result("es")])
        ).claim_next()
        self.assertEqual(claimed.row["id"], segment_id)
        self.assertEqual(self.segment_row(segment_id)["status"], "transcribing")
        self.assertTrue(staged.is_file())
        self.assertEqual(original.read_bytes(), b"watched-folder original")
        self.conn.close()

        with startup.role_startup(runtime.WORKER, paths) as state:
            self.assertEqual(state.reclaimed_segments, [segment_id])
            reclaimed = state.conn.execute(
                "SELECT status FROM segments WHERE id=?", (segment_id,)
            ).fetchone()
            self.assertEqual(reclaimed["status"], "captured")
            self.assertTrue(staged.is_file())
            self.assertEqual(original.read_bytes(), b"watched-folder original")
            backend = FakeBackend([
                result("es", [Segment(0.0, 1.0, "hola")])
            ])
            processed = TranscriptionDriver(state.conn, backend).drain()
            self.assertEqual(processed, [segment_id])
            final = state.conn.execute(
                "SELECT status, asr_segments FROM segments WHERE id=?", (segment_id,)
            ).fetchone()
            self.assertEqual(final["status"], "transcribed")
            self.assertEqual(
                json.loads(final["asr_segments"]), [[0.0, 1.0, "hola", "es"]]
            )
            self.assertEqual(backend.load_calls, 1)
            self.assertEqual(backend.transcribe_calls, [str(staged)])
            self.assertTrue(staged.is_file())
            self.assertEqual(original.read_bytes(), b"watched-folder original")

    def test_reclaim_requires_a_held_worker_lock(self):
        with self.assertRaises(runtime.LockNotHeldError):
            reclaim_transcribing(self.conn, None)
        with self.assertRaises(runtime.LockNotHeldError):
            reclaim_transcribing(self.conn, _locks.held(runtime.SUPERVISOR))
        with runtime.single_instance_lock(
            self.root / "released-worker.lock", role=runtime.WORKER
        ) as released:
            pass
        with self.assertRaises(runtime.LockNotHeldError):
            reclaim_transcribing(self.conn, released)

    def test_reclaim_refuses_a_non_autocommit_connection(self):
        self.conn.execute("BEGIN")
        try:
            with self.assertRaisesRegex(
                RuntimeError, "requires an autocommit connection"
            ):
                reclaim_transcribing(self.conn, _locks.held(runtime.WORKER))
            self.assertTrue(self.conn.in_transaction)
        finally:
            self.conn.execute("ROLLBACK")


if __name__ == "__main__":
    import unittest

    unittest.main()

"""RMS junk-gate tests for the offline-drain-only contract."""
import multiprocessing
import os

import sqlite3
import tempfile
import unittest
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np
from escuchito_core.asr.backend import ASRBackend

from escuchito_core.pipeline.junk_gate import (
    DEFAULT_RMS_THRESHOLD,
    DEFAULT_WINDOW_SECONDS,
    decide_rms,
    gate_segment,
    max_windowed_rms,
    score_wav,
)
from escuchito_core.pipeline.quarantine import is_gated_purgeable

from tests._realstore import RealStoreTestCase, segments_ddl


BASE = datetime(2026, 7, 21, 9, 0, 0, tzinfo=timezone.utc)
RATE = 16000


def _connection(*, threshold_column=True):
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(segments_ddl(threshold_column=threshold_column))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return conn


def _write_wav(path: Path, chunks) -> Path:
    samples = np.concatenate(
        [np.full(count, amplitude, dtype="<i2") for count, amplitude in chunks]
    )
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(samples.tobytes())
    return path


def _crash_on_gated_update(
    db_path, segment_id, wav_path, app_support, vault_root
):
    conn = sqlite3.connect(db_path, isolation_level=None)

    def crash_between_filesystem_and_database(sql):
        if sql.startswith("UPDATE segments SET status='gated'"):
            os._exit(73)

    conn.set_trace_callback(crash_between_filesystem_and_database)
    gate_segment(
        conn,
        segment_id,
        wav_path,
        app_support,
        vault_root=vault_root,
        now=BASE,
    )
    os._exit(0)


class PureRmsTests(unittest.TestCase):
    def test_score_is_maximum_of_windows_including_partial_tail(self):
        samples = np.asarray([100, 100, 100, 100, 400, 400], dtype=np.int16)
        self.assertEqual(max_windowed_rms(samples, 2, window_seconds=2), 400.0)

    def test_exact_threshold_is_gated_because_no_window_exceeds_it(self):
        decision = decide_rms(DEFAULT_RMS_THRESHOLD)
        self.assertTrue(decision.gated)

    def test_above_threshold_is_kept(self):
        self.assertFalse(decide_rms(DEFAULT_RMS_THRESHOLD + 0.01).gated)

    def test_empty_audio_scores_zero(self):
        self.assertEqual(max_windowed_rms([], RATE), 0.0)

    def test_the_threshold_admits_the_real_speech_measured_on_2026_07_31(self):
        """The finding that moved this constant, pinned so it cannot drift back silently.

        Scored with this module's own `max_windowed_rms` across every real Omi recording on
        the development machine, the old 900 gated 20 of 21 files. These four are the
        borderline ones that were transcribed to find out what was being thrown away; three
        are substantial speech and the fourth is the clearest junk in the corpus.

        Note what the junk score proves: at 839 it is LOUDER than three real conversations,
        so no single threshold separates this corpus and 600 deliberately admits it. That
        asymmetry is the ruling -- a stray near-empty transcript costs nothing, a silently
        quarantined conversation costs the recording. Do not "fix" this test by raising the
        threshold to exclude the junk file; that is the behaviour it exists to prevent.
        """
        measured = [
            (742.7, "2133 chars, dictated app requirements"),
            (638.3, "1148 chars, the EN/ES test passage"),
            (791.0, "3352 chars, a real work conversation"),
            (865.4, "290 s bilingual conversation, the file that triggered this"),
        ]
        for score, what in measured:
            with self.subTest(what=what):
                self.assertFalse(
                    decide_rms(score).gated, f"real speech must not be gated: {what}"
                )

        # The known junk, admitted on purpose at this threshold.
        self.assertFalse(decide_rms(839.2).gated)


class SegmentGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.app_support = self.root / "appsupport"
        self.vault = self.root / "vault"
        self.media = self.app_support / "media"
        self.media.mkdir(parents=True)
        self.vault.mkdir()
        self.conn = _connection()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _segment(self, source, path, *, status="captured"):
        cur = self.conn.execute(
            "INSERT INTO segments (source, status, media_path) VALUES (?,?,?)",
            (source, status, str(path)),
        )
        return int(cur.lastrowid)

    def _row(self, segment_id):
        return self.conn.execute(
            "SELECT * FROM segments WHERE id=?", (segment_id,)
        ).fetchone()

    def test_low_energy_offline_audio_is_gated_with_audit_values(self):
        # Levels sit under the 600 threshold (they were 500/800/700 against 900). The
        # loudest window is what the score is, so 500 is the number every assertion below
        # reads; keeping the shape -- a quiet file with one louder window -- matters more
        # than the absolute values, which track DEFAULT_RMS_THRESHOLD and moved with it.
        path = _write_wav(
            self.media / "quiet.wav",
            [
                (RATE * 30, 300),
                (RATE * 30, 500),
                (RATE, 400),
            ],
        )
        segment_id = self._segment("omi_offline", path)

        with self.assertLogs(
            "escuchito_core.pipeline.junk_gate", level="INFO"
        ) as captured:
            result = gate_segment(
                self.conn,
                segment_id,
                path,
                self.app_support,
                vault_root=self.vault,
                now=BASE,
            )

        self.assertTrue(result.applied)
        self.assertTrue(result.gated)
        self.assertEqual(result.rms_score, 500.0)
        self.assertEqual(result.threshold, DEFAULT_RMS_THRESHOLD)
        self.assertEqual(result.media_path.parent, self.app_support / "gated")
        self.assertTrue(result.media_path.is_file())
        self.assertFalse(path.exists())
        row = self._row(segment_id)
        self.assertEqual(row["status"], "gated")
        self.assertEqual(row["rms_score"], 500.0)
        self.assertEqual(row["threshold"], DEFAULT_RMS_THRESHOLD)
        self.assertEqual(row["media_path"], str(result.media_path))
        joined = "\n".join(captured.output)
        self.assertIn("rms_score=500.000000", joined)
        # Derived, not hardcoded: a literal here silently pins a policy constant that is
        # expected to move again after task 31 calibrates it.
        self.assertIn(f"threshold={DEFAULT_RMS_THRESHOLD:.6f}", joined)
        self.assertIn("decision=gated", joined)

    def test_speech_level_offline_audio_is_kept_and_logged(self):
        path = _write_wav(self.media / "speech.wav", [(RATE * 31, 1741)])
        segment_id = self._segment("omi_offline", path)

        result = gate_segment(
            self.conn,
            segment_id,
            path,
            self.app_support,
            vault_root=self.vault,
            now=BASE,
        )

        self.assertTrue(result.applied)
        self.assertFalse(result.gated)
        self.assertEqual(result.rms_score, 1741.0)
        self.assertTrue(path.is_file())
        row = self._row(segment_id)
        self.assertEqual(row["status"], "captured")
        self.assertEqual(row["rms_score"], 1741.0)
        self.assertEqual(row["threshold"], DEFAULT_RMS_THRESHOLD)

    def test_old_logical_now_does_not_age_new_gated_copy(self):
        path = _write_wav(self.media / "old-segment.wav", [(RATE, 100)])
        segment_id = self._segment("omi_offline", path)
        old_logical_now = BASE - timedelta(days=30)

        with mock.patch(
            "escuchito_core.pipeline.quarantine._default_now", return_value=BASE
        ):
            result = gate_segment(
                self.conn,
                segment_id,
                path,
                self.app_support,
                vault_root=self.vault,
                now=old_logical_now,
            )

        self.assertTrue(result.gated)
        self.assertFalse(is_gated_purgeable(result.media_path, now=BASE))

    def test_wav_scoring_uses_thirty_second_windows(self):
        path = _write_wav(
            self.media / "two-windows.wav",
            [(RATE * 30, 300), (RATE * 30, 1200)],
        )
        self.assertEqual(score_wav(path, DEFAULT_WINDOW_SECONDS), 1200.0)

    def test_live_and_ingest_sources_are_never_gated_even_when_quiet(self):
        missing_quiet_wav = self.root / "must-not-be-opened.wav"
        for source in ("mic", "omi", "file"):
            with self.subTest(source=source):
                segment_id = self._segment(source, missing_quiet_wav)
                result = gate_segment(
                    self.conn,
                    segment_id,
                    missing_quiet_wav,
                    self.app_support,
                    vault_root=self.vault,
                    now=BASE,
                )
                self.assertFalse(result.applied)
                self.assertFalse(result.gated)
                row = self._row(segment_id)
                self.assertEqual(row["status"], "captured")
                self.assertIsNone(row["rms_score"])
                self.assertIsNone(row["threshold"])

    def test_missing_threshold_column_fails_before_audio_is_moved(self):
        self.conn.close()
        self.conn = _connection(threshold_column=False)
        path = _write_wav(self.media / "safe.wav", [(RATE, 100)])
        segment_id = self._segment("omi_offline", path)

        with self.assertRaisesRegex(RuntimeError, "segments.threshold"):
            gate_segment(
                self.conn,
                segment_id,
                path,
                self.app_support,
                vault_root=self.vault,
                now=BASE,
            )

        self.assertTrue(path.is_file())
        self.assertFalse((self.app_support / "gated").exists())
        self.assertEqual(self._row(segment_id)["status"], "captured")

    def test_missing_intent_store_fails_before_wav_is_opened(self):
        self.conn.execute("DROP TABLE meta")
        missing = self.media / "must-not-be-opened.wav"
        segment_id = self._segment("omi_offline", missing)

        with self.assertRaisesRegex(RuntimeError, "meta table"):
            gate_segment(
                self.conn,
                segment_id,
                missing,
                self.app_support,
                vault_root=self.vault,
                now=BASE,
            )

    def test_process_crash_before_gate_commit_keeps_original_audio(self):
        self.conn.close()
        db_path = self.root / "state.db"
        self.conn = sqlite3.connect(db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(segments_ddl())
        self.conn.execute(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        path = _write_wav(self.media / "crash.wav", [(RATE, 100)])
        segment_id = self._segment("omi_offline", path)
        self.conn.close()

        process = multiprocessing.get_context("spawn").Process(
            target=_crash_on_gated_update,
            args=(
                str(db_path),
                segment_id,
                str(path),
                str(self.app_support),
                str(self.vault),
            ),
        )
        process.start()
        process.join(timeout=10)
        if process.is_alive():
            process.kill()
            process.join()
            self.fail("fault-injection child did not exit")

        self.assertEqual(process.exitcode, 73)
        self.assertTrue(path.is_file())
        self.conn = sqlite3.connect(db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        row = self._row(segment_id)
        self.assertEqual(row["status"], "captured")
        self.assertEqual(row["media_path"], str(path))
        copies = list((self.app_support / "gated").glob("*.wav"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_bytes(), path.read_bytes())

        result = gate_segment(
            self.conn,
            segment_id,
            path,
            self.app_support,
            vault_root=self.vault,
            now=BASE,
        )
        self.assertTrue(result.gated)
        self.assertFalse(path.exists())
        self.assertTrue(result.media_path.is_file())


class JunkGateRealStoreTests(RealStoreTestCase):
    """``gate_segment`` against the store ``open_db`` actually produces.

    Every other test in this module runs against the hand-rolled ``_connection``
    fixture. That fixture is what let Wave 3's ship-blocker through: ``junk_gate``
    wrote and hard-guarded ``segments.threshold``, the frozen v1 schema had no such
    column, and the suite stayed green because ``_connection`` declared one. These
    tests are the structural answer -- the same write path through the MIGRATED
    schema, so a column the store lacks, or a status its CHECK refuses, fails here
    rather than on the first real drain.
    """

    def setUp(self):
        super().setUp()
        self.app_support = self.root / "appsupport"
        self.vault = self.root / "vault"
        self.media = self.app_support / "media"
        self.media.mkdir(parents=True)
        self.vault.mkdir()
        self.session_id = self.insert_session()

    def test_kept_segment_persists_rms_score_and_threshold_on_the_migrated_store(self):
        # The ship-blocker's exact shape: the audit write names `threshold`, which
        # exists only because the v2 migration added it. Against the frozen v1 store
        # this raises; against a fixture that declares the column it cannot. Assert
        # BOTH audit values land, since FR-9 retains the pair for tuning.
        loud = _write_wav(self.media / "speech.wav", [(RATE * 2, 5000)])
        segment_id = self.insert_segment(self.session_id, media_path=str(loud))

        result = gate_segment(
            self.conn,
            segment_id,
            loud,
            self.app_support,
            vault_root=self.vault,
            now=BASE,
        )

        self.assertTrue(result.applied)
        self.assertFalse(result.gated)
        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "captured")
        self.assertAlmostEqual(row["rms_score"], result.rms_score)
        self.assertEqual(row["threshold"], DEFAULT_RMS_THRESHOLD)
        self.assertTrue(loud.is_file())  # kept audio is never removed

    def test_gated_transition_is_accepted_by_the_shipped_status_check(self):
        # 'gated' is one of the seven values the shipped CHECK admits; the fixture
        # declares a bare `status TEXT NOT NULL` and would accept any string at all.
        # This pins the transition against the real constraint, and asserts the
        # durable intent is cleared so the happy path leaves no reconciliation work.
        quiet = _write_wav(self.media / "ambient.wav", [(RATE * 2, 100)])
        segment_id = self.insert_segment(self.session_id, media_path=str(quiet))

        result = gate_segment(
            self.conn,
            segment_id,
            quiet,
            self.app_support,
            vault_root=self.vault,
            now=BASE,
        )

        self.assertTrue(result.gated)
        row = self.segment_row(segment_id)
        self.assertEqual(row["status"], "gated")
        self.assertEqual(row["media_path"], str(result.media_path))
        self.assertEqual(row["threshold"], DEFAULT_RMS_THRESHOLD)
        self.assertFalse(quiet.exists())  # original removed after the durable copy
        self.assertTrue(result.media_path.is_file())
        self.assertEqual(self.meta_keys(), set())  # intent cleared, nothing to reconcile

    def test_gating_one_session_segment_leaves_another_session_untouched(self):
        # The fixture has no session_id column at all, so nothing in this module ever
        # proved gate_segment behaves on rows carrying a real FK to sessions. Two
        # sessions, one segment each: gating one must not disturb the other's row.
        other_session = self.insert_session(uuid="sess-2")
        quiet = _write_wav(self.media / "one.wav", [(RATE * 2, 100)])
        loud = _write_wav(self.media / "two.wav", [(RATE * 2, 5000)])
        gated_id = self.insert_segment(self.session_id, media_path=str(quiet))
        kept_id = self.insert_segment(other_session, media_path=str(loud))

        gate_segment(self.conn, gated_id, quiet, self.app_support,
                     vault_root=self.vault, now=BASE)

        self.assertEqual(self.segment_row(gated_id)["status"], "gated")
        untouched = self.segment_row(kept_id)
        self.assertEqual(untouched["status"], "captured")
        self.assertIsNone(untouched["rms_score"])
        self.assertEqual(untouched["session_id"], other_session)


if __name__ == "__main__":
    unittest.main()


# ===========================================================================
# FR-9 WIRED: the gate runs on the transcript, after ASR (amended 2026-08-31)
# ===========================================================================


class _JudgeBackend(ASRBackend):
    """Returns a fixed transcript, so the corpus signature drives the verdict."""

    name = "fake-whisper"

    def __init__(self, text):
        self.text = text

    def load(self):
        pass

    def transcribe(self, wav_path):
        from escuchito_core.asr.backend import Segment as _Seg, TranscriptionResult
        return TranscriptionResult(
            text=self.text, language="en", segments=[_Seg(0.0, 5.0, self.text)]
        )


class TranscriptGateWiringTests(unittest.TestCase):
    """The wiring, end to end through WorkerCoordinator against a real store.

    These exist because the suite was GREEN with the junk branch never executed: the
    gate module had 18 tests and no production caller, so nothing could tell "the gate
    works" from "the gate is never called". Every test here drives the real coordinator.
    """

    def setUp(self):
        import tempfile, wave
        from escuchito_core.config import Paths
        from escuchito_core.db import open_db

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.vault = root / "vault"
        self.vault.mkdir(parents=True)
        self.paths = Paths(home=root / "home", transcripts_dir=self.vault)
        self.paths.ensure_dirs()
        self.conn = open_db(str(self.paths.store))
        self.media = self.paths.home / "audio"
        self.media.mkdir(parents=True, exist_ok=True)
        self._wave = wave

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _segment(self, seconds, *, source="omi_offline", amplitude=b"\x00\x40"):
        wav = self.media / f"seg-{source}-{seconds}.wav"
        with self._wave.open(str(wav), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes((amplitude * 16000) * seconds)
        self.conn.execute(
            "INSERT INTO sessions (uuid, kind, status, started_at, created_at, updated_at)"
            " VALUES (?,'offline','ended','2026-07-29T19:20:31-07:00','x','x')",
            (f"s-{source}-{seconds}",),
        )
        sid = int(self.conn.execute("SELECT id FROM sessions ORDER BY id DESC").fetchone()["id"])
        cur = self.conn.execute(
            "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at, "
            "duration_s, start_reason, media_path, media_format) VALUES "
            "(?,0,?,'captured','2026-07-29T19:20:31-07:00','2026-07-29T19:22:07-07:00',"
            "?,'offline_drain',?,'wav')",
            (sid, source, float(seconds), str(wav)),
        )
        return int(cur.lastrowid), wav

    def _drain(self, text):
        from escuchito_core.worker import WorkerCoordinator

        coordinator = WorkerCoordinator(self.conn, self.paths, _JudgeBackend(text))
        coordinator.driver._prepare = None   # the media here is already a WAV
        coordinator.driver.drain()

    def _row(self, segment_id):
        return self.conn.execute(
            "SELECT status, withheld_reason, media_path, asr_segments "
            "FROM segments WHERE id=?", (segment_id,)
        ).fetchone()

    # -- the amendment's whole point -----------------------------------------

    def test_loud_junk_the_energy_gate_admitted_is_now_withheld(self):
        # offline-...1785246370: 96 s, RMS 839, "Thank you. We'll be right back."
        # It scores ABOVE the retired 600 threshold, so the energy gate kept it. This
        # audio is deliberately LOUD so the test fails if the energy gate is ever
        # reinstated in front of this path.
        segment_id, _wav = self._segment(96)
        self._drain("Thank you. Thank you. We'll be right back.")
        row = self._row(segment_id)
        self.assertEqual(row["status"], "gated")
        self.assertIn("distinct 4-grams", row["withheld_reason"])

    def test_a_real_conversation_at_the_same_loudness_survives(self):
        segment_id, _wav = self._segment(96)
        self._drain(
            "So the deposit was corrected to four thousand and we have the week free "
            "from the third to the twelfth of November. Alex is handling the "
            "reservations handoff and the guest who reserved last week wants the same "
            "unit again for December."
        )
        row = self._row(segment_id)
        self.assertEqual(row["status"], "transcribed")
        self.assertIsNone(row["withheld_reason"])

    def test_a_brief_real_utterance_is_never_judged(self):
        # Content volume cannot separate a brief real utterance from brief junk; the
        # duration condition is what stops the gate pretending it can.
        segment_id, _wav = self._segment(10)
        self._drain("Yes, do it. I'll send the deposit today.")
        self.assertEqual(self._row(segment_id)["status"], "transcribed")

    # -- scope, unchanged from the gate it replaces ---------------------------

    def test_live_mic_audio_is_never_gated_however_empty(self):
        segment_id, _wav = self._segment(96, source="mic")
        self._drain("Thank you. Thank you. We'll be right back.")
        self.assertEqual(self._row(segment_id)["status"], "transcribed")

    def test_a_deliberately_ingested_file_is_never_gated(self):
        segment_id, _wav = self._segment(96, source="file")
        self._drain("Thank you. Thank you. We'll be right back.")
        self.assertEqual(self._row(segment_id)["status"], "transcribed")

    # -- the FR-38 interaction, which is the dangerous one --------------------

    def test_a_withheld_segment_keeps_its_audio_in_the_quarantine(self):
        # THE ORDERING THAT MATTERS. The judge returns before the terminal UPDATE and
        # therefore before delete-after-transcribe: a junk verdict must send the audio to
        # the recoverable quarantine, never to the unlink. If this ever regresses the
        # audio is gone, and NFR-2's designed exception only covers a RECOVERABLE
        # quarantine.
        segment_id, wav = self._segment(96)
        self._drain("Thank you. Thank you. We'll be right back.")
        row = self._row(segment_id)
        self.assertEqual(row["status"], "gated")
        quarantined = Path(row["media_path"])
        self.assertTrue(quarantined.exists())
        self.assertNotEqual(quarantined, wav)
        self.assertIn("gated", quarantined.parts)

    def test_a_withheld_segment_writes_no_transcript_text(self):
        segment_id, _wav = self._segment(96)
        self._drain("Thank you. Thank you. We'll be right back.")
        self.assertIsNone(self._row(segment_id)["asr_segments"])

    def test_the_energy_step_still_records_its_measurement(self):
        # FR-9 retired the energy DECISION and kept the measurement: task 31's
        # calibration wants it, and the row must keep accumulating it.
        from escuchito_core.pipeline.junk_gate import record_energy_diagnostic

        segment_id, wav = self._segment(96)
        decision = record_energy_diagnostic(self.conn, segment_id, wav)
        row = self.conn.execute(
            "SELECT status, rms_score, threshold FROM segments WHERE id=?", (segment_id,)
        ).fetchone()
        self.assertEqual(row["status"], "captured")      # it decided NOTHING
        self.assertAlmostEqual(row["rms_score"], decision.rms_score)
        self.assertIsNotNone(row["threshold"])

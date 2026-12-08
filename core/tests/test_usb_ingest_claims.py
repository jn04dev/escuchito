"""Tests for concurrent unfinished ingest claims vs completed duplicates."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from escuchito_core.db import open_db
from escuchito_core.pipeline.audio_tree import AudioTreeFolderSource
from escuchito_core.pipeline.ingest import PriorityWorkQueue, WatchIngest


class UnfinishedIngestClaimTests(unittest.TestCase):
    def test_unfinished_ingest_claim_is_not_counted_as_completed_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "usb"
            inbox.mkdir()
            audio = inbox / "REC001.wav"
            audio.write_bytes(b"RIFF" + b"\x00" * 64)
            sha = hashlib.sha256(audio.read_bytes()).hexdigest()

            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)
            # Simulate another importer mid-flight: claimed 'queued' row with session_id=NULL
            conn.execute(
                "INSERT INTO ingest_files (sha256, attempt, size_bytes, original_path, original_name, "
                "source_kind, first_seen_at, status) VALUES (?,1,68,?,'REC001.wav','watch','2026-12-03T12:00:00Z','queued')",
                (sha, str(audio)),
            )

            w = WatchIngest(conn, PriorityWorkQueue(), AudioTreeFolderSource(inbox, root / "staging"))
            w.poll_once()
            w.poll_once()
            self.assertEqual(w.last_duplicates, 0)
            self.assertFalse(w._tracks["REC001.wav"].resolved)

            # Once the first importer finishes staging and maps a session + segment, next poll marks duplicate & resolves!
            staged_dir = root / "staging"
            staged_dir.mkdir(exist_ok=True)
            staged_file = staged_dir / f"{sha}-1.wav"
            staged_file.write_bytes(audio.read_bytes())
            sid = conn.execute(
                "INSERT INTO sessions (uuid, kind, status, started_at, ended_at, created_at, updated_at) "
                "VALUES ('u-dup','ingest','ended','2026-12-03T12:00:00Z','2026-12-03T12:00:00Z','2026-12-03T12:00:00Z','2026-12-03T12:00:00Z')"
            ).lastrowid
            conn.execute(
                "INSERT INTO segments (session_id, seq, source, status, started_at, ended_at, start_reason, end_reason, media_path, media_format) "
                "VALUES (?,0,'file','captured','2026-12-03T12:00:00Z','2026-12-03T12:00:00Z','ingest','session_end',?,'wav')",
                (sid, str(staged_file)),
            )
            conn.execute("UPDATE ingest_files SET status='copied', session_id=? WHERE sha256=?", (sid, sha))
            w.poll_once()
            self.assertEqual(w.last_duplicates, 1)
            self.assertTrue(w._tracks["REC001.wav"].resolved)

    def test_failed_snapshot_stays_unresolved_and_failed_attempt_one_recovers_once(self):
        import unittest.mock as mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "usb"
            inbox.mkdir()
            audio = inbox / "REC002.wav"
            audio.write_bytes(b"RIFF" + b"\x01" * 64)
            sha = hashlib.sha256(audio.read_bytes()).hexdigest()

            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)
            src = AudioTreeFolderSource(inbox, root / "staging")
            w = WatchIngest(conn, PriorityWorkQueue(), src)

            # 1) Failed copy_to_temp (e.g. disk full) MUST NOT mark track resolved!
            with mock.patch.object(src, "copy_to_temp", return_value=None):
                w.poll_once()
                w.poll_once()
            self.assertFalse(w._tracks["REC002.wav"].resolved)

            # 2) Terminal 'error' on attempt 1 recovers cleanly once via attempt 2!
            conn.execute(
                "INSERT INTO ingest_files (sha256, attempt, size_bytes, original_path, original_name, "
                "source_kind, first_seen_at, status) VALUES (?,1,68,?,'REC002.wav','watch','2026-12-03T12:00:00Z','error')",
                (sha, str(audio)),
            )
            added = w.poll_once()
            self.assertEqual(len(added), 1)
            self.assertTrue(w._tracks["REC002.wav"].resolved)
            row2 = conn.execute("SELECT attempt, status, session_id FROM ingest_files WHERE id=?", (added[0],)).fetchone()
            self.assertEqual(row2[0], 2)
            self.assertEqual(row2[1], "copied")
            self.assertIsNotNone(row2[2])

            # 3) If attempts 1 & 2 failed with 'error', a fresh watcher retries with attempt 3 and recovers!
            conn.execute("UPDATE ingest_files SET status='error', session_id=NULL WHERE sha256=?", (sha,))
            w2 = WatchIngest(conn, PriorityWorkQueue(), src)
            w2.poll_once()
            added3 = w2.poll_once()
            self.assertEqual(len(added3), 1)
            self.assertTrue(w2._tracks["REC002.wav"].resolved)
            row3 = conn.execute("SELECT attempt, status FROM ingest_files WHERE id=?", (added3[0],)).fetchone()
            self.assertEqual(row3[0], 3)
            self.assertEqual(row3[1], "copied")

    def test_failed_on_committed_recovers_on_next_poll_and_corrupt_staged_duplicate_repairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "usb"
            inbox.mkdir()
            audio = inbox / "REC003.wav"
            audio.write_bytes(b"RIFF" + b"\x02" * 64)

            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)
            src = AudioTreeFolderSource(inbox, root / "staging")
            w = WatchIngest(conn, PriorityWorkQueue(), src)

            # 1) Callback failure in _map_session_txn rolls back session and marks claim 'error'
            #    so next poll recovers cleanly with exactly ONE captured segment!
            def _boom(_conn):
                raise RuntimeError("callback boom")

            with self.assertRaises(RuntimeError):
                w.ingest_path("REC003.wav", on_committed=_boom)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0], 0)
            w.poll_once()
            added = w.poll_once()
            self.assertEqual(len(added), 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM segments WHERE status='captured'").fetchone()[0], 1)

            # 2) Same-length corrupted staged bytes (different SHA-256!) MUST be detected & repaired atomically
            #    only while segment is still 'captured' (and deferred when 'transcribing')!
            media = Path(conn.execute("SELECT media_path FROM segments LIMIT 1").fetchone()[0])
            media.write_bytes(b"BAD!" + b"\xff" * 64)
            self.assertEqual(media.stat().st_size, audio.stat().st_size)
            conn.execute("UPDATE segments SET status='transcribing'")
            w_busy = WatchIngest(conn, PriorityWorkQueue(), src)
            w_busy.poll_once()
            w_busy.poll_once()
            self.assertEqual(w_busy.last_duplicates, 0)
            self.assertFalse(w_busy._tracks["REC003.wav"].resolved)
            # Explicit ingest_path MUST also leave track unresolved when duplicate verification is deferred!
            self.assertIsNone(w_busy.ingest_path("REC003.wav"))
            self.assertFalse(w_busy._tracks["REC003.wav"].resolved)

            conn.execute("UPDATE segments SET status='captured'")
            w_rep = WatchIngest(conn, PriorityWorkQueue(), src)
            w_rep.poll_once()
            w_rep.poll_once()
            self.assertEqual(w_rep.last_duplicates, 1)
            repaired_media = Path(conn.execute("SELECT media_path FROM segments LIMIT 1").fetchone()[0])
            # In-place atomic repair preserves exact media_path so queued work items stay valid!
            self.assertEqual(repaired_media, media)
            self.assertEqual(repaired_media.read_bytes(), audio.read_bytes())

            # 3) Failed os.replace in verify_or_repair_duplicate_media preserves original staged file
            #    and cleans up the uncommitted candidate file!
            from escuchito_core.pipeline.work_queue import verify_or_repair_duplicate_media
            repaired_media.write_bytes(b"BAD2" + b"\xee" * 64)
            orig_bytes = repaired_media.read_bytes()
            sha3 = hashlib.sha256(audio.read_bytes()).hexdigest()
            before_files = set((root / "staging").iterdir())
            temp_copy = src.copy_to_temp("REC003.wav")
            self.assertIsNotNone(temp_copy)
            rows = conn.execute("SELECT id, status, session_id FROM ingest_files WHERE sha256=? AND status='copied'", (sha3,)).fetchall()
            import os as _os
            real_replace = _os.replace
            calls = [0]

            def _fail_second_replace(a, b):
                calls[0] += 1
                if calls[0] >= 2:
                    raise OSError(28, "No space")
                return real_replace(a, b)

            import unittest.mock as mock
            with mock.patch("escuchito_core.pipeline.work_queue.os.replace", side_effect=_fail_second_replace):
                self.assertFalse(verify_or_repair_duplicate_media(conn, src, rows, temp_copy, sha3))
            src.discard_temp(temp_copy)
            self.assertEqual(calls[0], 2)
            self.assertTrue(repaired_media.is_file())
            self.assertEqual(repaired_media.read_bytes(), orig_bytes)
            self.assertEqual(set((root / "staging").iterdir()), before_files)

            # 4) Terminal/non-captured duplicate segments (gated, discarded, failed, or deleted) settle immediately!
            for term_status in ("gated", "discarded", "failed"):
                conn.execute("UPDATE segments SET status=?", (term_status,))
                tcopy = src.copy_to_temp("REC003.wav")
                self.assertTrue(verify_or_repair_duplicate_media(conn, src, rows, tcopy, sha3))
                src.discard_temp(tcopy)
            conn.execute("DELETE FROM segments")
            tcopy = src.copy_to_temp("REC003.wav")
            self.assertTrue(verify_or_repair_duplicate_media(conn, src, rows, tcopy, sha3))
            src.discard_temp(tcopy)

            # 5) Persistent install_temp failure in poll_once marks track.failed=True, creates only ONE error row,
            #    and allows healthy sibling files in the same folder to continue importing!
            bad_audio = inbox / "REC004_bad.wav"
            good_audio = inbox / "REC005_good.wav"
            bad_audio.write_bytes(b"RIFF" + b"\x04" * 64)
            good_audio.write_bytes(b"RIFF" + b"\x05" * 64)
            w_iso = WatchIngest(conn, PriorityWorkQueue(), src)
            orig_install = src.install_temp
            bad_sha = hashlib.sha256(bad_audio.read_bytes()).hexdigest()

            def _fail_bad(t, staged_name):
                if staged_name.startswith(bad_sha):
                    raise OSError(28, "No space")
                return orig_install(t, staged_name)

            with mock.patch.object(src, "install_temp", side_effect=_fail_bad):
                w_iso.poll_once()
                added_good = w_iso.poll_once()
                w_iso.poll_once()
            self.assertEqual(len(added_good), 1)
            self.assertTrue(w_iso._tracks["REC004_bad.wav"].failed)
            self.assertFalse(w_iso._tracks["REC004_bad.wav"].resolved)
            self.assertTrue(w_iso._tracks["REC005_good.wav"].resolved)
            err_rows = conn.execute("SELECT COUNT(*) FROM ingest_files WHERE sha256=? AND status='error'", (bad_sha,)).fetchone()[0]
            self.assertEqual(err_rows, 1)
            # After backoff expires and the transient error clears, the file recovers automatically!
            from datetime import datetime, timezone
            w_iso._tracks["REC004_bad.wav"].retry_after = datetime(2020, 1, 1, tzinfo=timezone.utc)
            recovered_ids = w_iso.poll_once()
            self.assertEqual(len(recovered_ids), 1)
            self.assertTrue(w_iso._tracks["REC004_bad.wav"].resolved)
            self.assertFalse(w_iso._tracks["REC004_bad.wav"].failed)

            # 4) USB subpath validation preserves leading/trailing spaces in folder names and rejects whitespace-only!
            from escuchito_core import settings as _settings
            validated = _settings.validate({
                "usb_recorders": [{"volume_uuid": "UUID-1", "label": "DJI", "subpath": " Interviews/2026/", "enabled": True}]
            })
            self.assertEqual(validated["usb_recorders"][0]["subpath"], " Interviews/2026")
            with self.assertRaises(ValueError):
                _settings.validate({
                    "usb_recorders": [{"volume_uuid": "UUID-1", "label": "DJI", "subpath": "   ", "enabled": True}]
                })


if __name__ == "__main__":
    unittest.main()

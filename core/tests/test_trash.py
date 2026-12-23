"""Deleted lifecycle regressions against preserved, synthetic local fixtures only."""
import json
import os
import tempfile
import unicodedata
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from escuchito_core import commands, home_files, review, trash
from escuchito_core.app_service import AppError, AppService
from escuchito_core.capture.device_sync.pipeline import synced_file_ts_set
from escuchito_core.capture.opus_container import OpusContainerWriter
from escuchito_core.db import open_db
from escuchito_core.library.counts import deleted_count
from escuchito_core.pipeline.worker_commands import dispatch
from escuchito_core.settings import Settings, load_settings


NOW = datetime(2026, 9, 25, 12, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=90)


class TrashTests(unittest.TestCase):
    def setUp(self):
        # Keep artifacts for diagnosis. Never call the native mover or use live data.
        self.root = Path(tempfile.mkdtemp(prefix="escuchito-trash-test-"))
        self.app = AppService(home=self.root / "state", transcripts_dir=self.root / "vault",
                              settings=Settings(consent_accepted=False))
        self.paths = self.app.paths
        self.paths.library_dir.mkdir(exist_ok=True)
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        self.moved = []
        self.destination = self.root / "synthetic-trash"
        self.destination.mkdir()

    def mover(self, path):
        path = Path(path)
        self.assertIn(self.paths.home.resolve(), path.resolve().parents)
        target = self.destination / (str(len(self.moved)) + "-" + path.name)
        self.assertFalse(target.exists())
        path.rename(target)
        self.moved.append((path, target))
        return str(target)

    def session(self, *, status="published", deleted=True, deleted_at=OLD, path=None):
        number = self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] + 1
        if path is None:
            path = self.paths.library_dir / f"conversation-{number}.md"
            path.write_text(f"Synthetic conversation {number}.\n", encoding="utf-8")
        ident = self.conn.execute(
            "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at,transcript_path,user_title) VALUES (?,?,?,?,?,?,?,?)",
            (f"synthetic-{number}", "ingest", status, OLD.isoformat(), OLD.isoformat(),
             OLD.isoformat(), str(path), f"Conversation {number}"),
        ).lastrowid
        data = {"deleted": deleted}
        if deleted_at is not None:
            data["deleted_at"] = deleted_at.isoformat()
        self.meta(ident, data)
        return ident, path

    def meta(self, ident, data):
        self.conn.execute("INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (f"review.{ident}", json.dumps(data)))

    def audio(self, ident, *, folder="audio", name=None, status="transcribed", path=None):
        seq = self.conn.execute("SELECT COUNT(*) FROM segments WHERE session_id=?", (ident,)).fetchone()[0]
        if path is None:
            base = self.paths.home / folder
            base.mkdir(parents=True, exist_ok=True)
            path = base / (name or f"offline-synthetic-{ident}-{seq}.omiopus")
            path.write_bytes(b"synthetic recording, not real audio")
        segment = self.conn.execute(
            "INSERT INTO segments(session_id,seq,source,status,started_at,start_reason,media_path) VALUES (?,?,?,?,?,?,?)",
            (ident, seq, "omi_offline", status, OLD.isoformat(), "offline_drain", str(path)),
        ).lastrowid
        return segment, path

    def imported_file(self, ident):
        original = self.root / f"original-import-{ident}.m4a"
        original.write_bytes(b"synthetic original imported audio")
        return self.conn.execute(
            "INSERT INTO ingest_files(sha256,size_bytes,original_path,original_name,source_kind,first_seen_at,session_id,status) VALUES (?,?,?,?,?,?,?,?)",
            (f"synthetic-hash-{ident}", original.stat().st_size, str(original), original.name,
             "dragdrop", OLD.isoformat(), ident, "processed"),
        ).lastrowid

    def empty(self, **kwargs):
        return trash.empty_deleted(self.conn, self.paths, now=NOW, mover=self.mover, **kwargs)

    def assertFailedVisible(self, ident, result, *, visible=True):
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["trashed"], 0)
        self.assertEqual(result["errors"][0]["id"], ident)
        self.assertTrue(result["errors"][0]["error"])
        self.assertFalse(review.metadata(self.conn, ident).get("trashed_at"))
        if visible:
            self.assertTrue(review.metadata(self.conn, ident)["deleted"])
            self.assertGreaterEqual(deleted_count(self.conn), 1)

    def test_moves_transcript_and_owned_audio_keeps_session_and_segment_ids(self):
        ident, transcript = self.session()
        segment, audio = self.audio(ident)
        before = {transcript: transcript.read_bytes(), audio: audio.read_bytes()}
        result = self.empty()
        self.assertEqual(result["trashed"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertEqual({source for source, _ in self.moved}, set(before))
        for source, target in self.moved:
            self.assertFalse(source.exists())
            self.assertEqual(target.read_bytes(), before[source])
        self.assertEqual(self.conn.execute("SELECT uuid FROM sessions WHERE id=?", (ident,)).fetchone()[0], "synthetic-1")
        self.assertEqual(self.conn.execute("SELECT session_id FROM segments WHERE id=?", (segment,)).fetchone()[0], ident)
        self.assertTrue(review.metadata(self.conn, ident).get("trashed_at"))
        self.assertEqual(deleted_count(self.conn), 0)

    def test_trashed_failed_offline_audio_stays_in_device_dedup_set(self):
        ident, _ = self.session()
        file_ts = 1_700_000_100
        self.conn.execute("UPDATE sessions SET kind='offline', uuid=? WHERE id=?",
                          (f"offline-synthetic-device-{file_ts}", ident))
        audio = self.paths.home / "audio" / f"offline-synthetic-device-{file_ts}.omiopus"
        audio.parent.mkdir()
        writer = OpusContainerWriter(audio, codec_id=21)
        writer.add_frame(b"synthetic opus frame")
        writer.close()
        segment, _ = self.audio(ident, path=audio, status="failed")
        self.conn.execute("UPDATE segments SET media_format='omiopus',frame_count=1 WHERE id=?", (segment,))
        self.assertEqual(synced_file_ts_set(self.conn, "synthetic-device"), {file_ts})

        def interrupted_after_audio_move(path):
            destination = self.mover(path)
            if Path(path) == audio:
                raise OSError("Synthetic crash before audio move acknowledgement")
            return destination

        partial = trash.empty_deleted(self.conn, self.paths, now=NOW, mover=interrupted_after_audio_move)
        self.assertFailedVisible(ident, partial)
        self.assertFalse(audio.exists())
        self.assertEqual(synced_file_ts_set(self.conn, "synthetic-device"), {file_ts})
        self.assertEqual(self.empty()["trashed"], 1)
        self.assertFalse(audio.exists())
        self.assertEqual(synced_file_ts_set(self.conn, "synthetic-device"), {file_ts})

    def test_trash_metadata_does_not_dedup_incomplete_offline_processing(self):
        for index, segment_status in enumerate(("captured", "transcribing", "failed")):
            with self.subTest(segment_status=segment_status):
                ident, _ = self.session(status="ended")
                file_ts = 1_700_000_100 + index
                self.conn.execute("UPDATE sessions SET kind='offline',uuid=? WHERE id=?",
                                  (f"offline-synthetic-device-{file_ts}", ident))
                absent_audio = self.paths.home / "audio" / f"offline-synthetic-device-{file_ts}.omiopus"
                segment, _ = self.audio(ident, path=absent_audio, status=segment_status)
                self.conn.execute("UPDATE segments SET media_format='omiopus',frame_count=1 WHERE id=?", (segment,))
                self.meta(ident, {"deleted": True, "trash_plan": {"files": []}})
                self.assertNotIn(file_ts, synced_file_ts_set(self.conn, "synthetic-device"))

    def test_owned_terminal_audio_locations_are_covered(self):
        for folder, name, status in (("audio", "offline-device-123.omiopus", "transcribed"),
                                     ("gated", "gated-123.wav", "gated"),
                                     ("failed", "failed-123.omiopus", "failed"),
                                     ("staging", "mic-synthetic.wav", "transcribed"),
                                     ("staging", "import-synthetic.m4a", "transcribed")):
            with self.subTest(folder=folder):
                ident, transcript = self.session()
                _, audio = self.audio(ident, folder=folder, name=name, status=status)
                result = self.empty()
                self.assertEqual(result["trashed"], 1)
                self.assertFalse(transcript.exists())
                self.assertFalse(audio.exists())

    def test_legacy_vault_transcript_and_sent_copy_are_preserved(self):
        self.paths.transcripts_dir.mkdir()
        legacy = self.paths.transcripts_dir / "legacy.md"
        legacy.write_text("Existing legacy vault note")
        old_id, _ = self.session(path=legacy)
        ident, transcript = self.session(deleted=False, deleted_at=None)
        (exported := legacy.with_name("s.md")).write_text("Sent copy")
        exported_bytes = exported.read_bytes()
        self.app._review_update({"id": ident, "action": "delete"})
        result = self.empty()
        self.assertEqual(result["trashed"], 2)
        self.assertGreaterEqual(result["preserved_external"], 1)
        self.assertEqual(legacy.read_text(), "Existing legacy vault note")
        self.assertEqual(exported.read_bytes(), exported_bytes)
        self.assertFalse(transcript.exists())
        self.assertTrue(review.metadata(self.conn, old_id).get("trashed_at"))

    def test_undeleted_or_restored_conversations_never_move(self):
        _, transcript = self.session(deleted=False)
        result = self.empty()
        self.assertEqual(result["trashed"], 0)
        self.assertTrue(transcript.exists())
        self.assertEqual(self.moved, [])

    def test_open_unpublished_session_and_pending_audio_refuse_to_move(self):
        for state in ("open", "ended", "recording", "captured", "transcribing"):
            with self.subTest(state=state):
                unpublished = state in ("open", "ended")
                ident, transcript = self.session(status=state if unpublished else "published")
                _, audio = self.audio(ident, status="transcribed" if unpublished else state)
                result = self.empty()
                self.assertFailedVisible(ident, result, visible=not unpublished)
                self.assertTrue(transcript.exists())
                self.assertTrue(audio.exists())
                self.meta(ident, {"deleted": False})
                if state == "open":
                    self.conn.execute("UPDATE sessions SET status='published' WHERE id=?", (ident,))
        self.assertEqual(self.moved, [])

    def test_pending_retry_or_rename_prevents_trash(self):
        for kind in ("retry_segment", "retry_session", "rename_session", "set_title", "reingest_file"):
            for as_string in (False, True):
                with self.subTest(kind=kind, as_string=as_string):
                    ident, transcript = self.session()
                    segment, audio = self.audio(ident)
                    if kind == "retry_segment":
                        key, value = "segment_id", segment
                    elif kind == "reingest_file":
                        key, value = "ingest_file_id", self.imported_file(ident)
                    else:
                        key, value = "session_id", ident
                    command = commands.enqueue(self.conn, kind, {key: str(value) if as_string else value})
                    result = self.empty()
                    self.assertFailedVisible(ident, result)
                    self.assertTrue(transcript.exists())
                    self.assertTrue(audio.exists())
                    self.conn.execute("UPDATE commands SET done_at=? WHERE id=?", (NOW.isoformat(), command))
                    self.assertEqual(self.empty()["trashed"], 1)

    def test_external_audio_is_preserved(self):
        ident, transcript = self.session()
        external = self.root / "original-import.wav"
        external.write_bytes(b"original outside application ownership")
        self.audio(ident, path=external)
        result = self.empty()
        self.assertTrue(external.exists())
        self.assertEqual(result["preserved_external"], 1)
        self.assertEqual(result["trashed"], 1)
        self.assertNotIn(external, [source for source, _ in self.moved])

    def test_audio_symlink_and_directory_escape_fail_before_any_move(self):
        outside = self.root / "outside.wav"
        outside.write_bytes(b"outside recording")
        folder = self.paths.home / "audio"
        folder.mkdir()
        escape = folder / "escape.omiopus"
        escape.symlink_to(outside)
        ident, transcript = self.session()
        self.audio(ident, path=escape)
        result = self.empty()
        self.assertFailedVisible(ident, result)
        self.assertTrue(escape.is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside recording")
        self.assertTrue(transcript.exists())
        self.assertEqual(self.moved, [])

    def test_parent_directory_symlink_never_confers_audio_ownership(self):
        outside = self.root / "outside-audio"
        outside.mkdir()
        audio = outside / "offline-device-123.omiopus"
        audio.write_bytes(b"outside recording")
        (self.paths.home / "audio").symlink_to(outside, target_is_directory=True)
        ident, transcript = self.session()
        self.audio(ident, path=self.paths.home / "audio" / audio.name)
        result = self.empty()
        self.assertFailedVisible(ident, result)
        self.assertTrue(audio.exists())
        self.assertTrue(transcript.exists())
        self.assertEqual(self.moved, [])

    def test_unrecognized_owned_files_fail_closed(self):
        for folder, name in (("audio", ".reserved.wav"), ("audio", "settings.json"),
                             ("staging", "database.sqlite3")):
            with self.subTest(folder=folder, name=name):
                ident, transcript = self.session()
                _, audio = self.audio(ident, folder=folder, name=name)
                result = self.empty()
                self.assertFailedVisible(ident, result)
                self.assertTrue(audio.exists())
                self.assertTrue(transcript.exists())
                self.meta(ident, {"deleted": False})
        self.assertEqual(self.moved, [])

    def test_nested_audio_is_not_owned_by_direct_folder_allowlist(self):
        ident, transcript = self.session()
        _, audio = self.audio(ident, folder="audio/nested", name="clip.omiopus")
        result = self.empty()
        self.assertEqual(result["preserved_external"], 1)
        self.assertEqual(result["trashed"], 1)
        self.assertTrue(audio.exists())
        self.assertFalse(transcript.exists())

    def test_shared_audio_is_preserved_until_last_conversation_is_trashed(self):
        deleted_id, transcript = self.session()
        _, audio = self.audio(deleted_id)
        other_id, other_transcript = self.session(deleted=False)
        self.audio(other_id, path=audio)
        result = self.empty()
        self.assertEqual(result["trashed"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["preserved_external"], 0)
        self.assertTrue(audio.exists())
        self.assertFalse(transcript.exists())
        self.assertTrue(other_transcript.exists())
        self.assertEqual([source for source, _ in self.moved], [transcript])
        self.app._review_update({"id": other_id, "action": "delete"})
        final = self.empty()
        self.assertEqual(final["trashed"], 1)
        self.assertEqual(final["failed"], 0)
        self.assertEqual(final["preserved_external"], 0)
        self.assertFalse(audio.exists())
        self.assertFalse(other_transcript.exists())
        self.assertEqual([source for source, _ in self.moved].count(audio), 1)
        self.assertTrue(review.metadata(self.conn, deleted_id).get("trashed_at"))
        self.assertTrue(review.metadata(self.conn, other_id).get("trashed_at"))

    def test_a_row_that_reaches_the_file_through_a_link_of_another_name_still_shares_it(self):
        first, _ = self.session()
        _segment, audio = self.audio(first)
        second, _ = self.session(deleted=False)
        self.assertFalse(trash._shared(self.conn, first, audio))
        link = audio.with_name("another-name.omiopus")
        link.symlink_to(audio)
        self.audio(second, path=link)
        self.assertTrue(trash._shared(self.conn, first, audio))

    def recorded(self, name):
        audio = self.paths.home / "audio" / name
        audio.parent.mkdir(exist_ok=True)
        audio.write_bytes(b"synthetic recording, not real audio")
        return audio

    def spelled(self, audio, name):
        """``audio`` under another spelling of its name, on a volume that takes both as one."""
        other = audio.with_name(name)
        self.assertNotEqual(str(other), str(audio))
        if not other.exists():
            self.skipTest("this volume keeps the two spellings apart")
        return other

    def assertKeptWhileInUse(self, audio, other):
        """Deleting the recording that names ``audio`` leaves it while a live one names it as
        ``other``, whichever of the two spellings the deleted one holds."""
        for mine, theirs in ((audio, other), (other, audio)):
            with self.subTest(deleted=ascii(mine.name), live=ascii(theirs.name)):
                self.conn.execute("DELETE FROM segments")   # only these two recordings name it
                deleted, transcript = self.session()
                self.audio(deleted, path=mine)
                live, _ = self.session(deleted=False)
                self.audio(live, path=theirs)
                self.assertTrue(trash._shared(self.conn, deleted, mine))
                result = self.empty()
                self.assertEqual((result["trashed"], result["failed"]), (1, 0))
                self.assertFalse(transcript.exists())
                self.assertEqual(audio.read_bytes(), b"synthetic recording, not real audio")

    def test_audio_a_live_recording_names_in_another_case_is_not_moved(self):
        audio = self.recorded("Reunion-Uno.m4a")
        self.assertKeptWhileInUse(audio, self.spelled(audio, "REUNION-uno.M4A"))

    def test_audio_a_live_recording_names_in_another_unicode_form_is_not_moved(self):
        composed = unicodedata.normalize("NFC", "reuni\u00f3n-ma\u00f1ana.m4a")
        audio = self.recorded(composed)
        self.assertKeptWhileInUse(audio, self.spelled(audio, unicodedata.normalize("NFD", composed)))
        self.assertKeptWhileInUse(audio, self.spelled(audio, unicodedata.normalize("NFD", composed).upper()))

    def test_audio_named_through_a_folder_in_another_case_is_not_moved(self):
        audio = self.recorded("folder-case.m4a")
        other = audio.parent.with_name(audio.parent.name.upper()) / audio.name
        if not other.exists():
            self.skipTest("this volume keeps the two spellings apart")
        live, _ = self.session(deleted=False)
        self.audio(live, path=other)
        self.assertTrue(trash._shared(self.conn, self.session()[0], audio))

    def test_files_of_one_name_in_two_folders_are_two_files(self):
        first, _ = self.session()
        _segment, audio = self.audio(first, name="one-name.m4a")
        self.audio(self.session(deleted=False)[0], folder="staging", name="ONE-NAME.m4a")
        self.assertFalse(trash._shared(self.conn, first, audio))
        self.assertEqual(self.empty()["failed"], 0)
        self.assertFalse(audio.exists())

    def test_other_recordings_files_are_told_apart_without_resolving_their_paths(self):
        first, path = self.session()
        for _ in range(5):
            self.audio(self.session(deleted=False)[0])
        with patch.object(home_files.os.path, "realpath", side_effect=os.path.realpath) as resolve:
            self.assertFalse(trash._shared(self.conn, first, path))
        self.assertEqual(resolve.call_count, 0)

    def test_failure_then_retry_moves_each_remaining_file_once(self):
        ident, transcript = self.session()
        self.audio(ident)
        calls = 0

        def fail_second(path):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("Synthetic Trash failure")
            return self.mover(path)

        result = trash.empty_deleted(self.conn, self.paths, now=NOW, mover=fail_second)
        self.assertFailedVisible(ident, result)
        self.assertEqual(len(self.moved), 1)
        with self.assertRaises(ValueError):
            self.app._review_update({"id": ident, "action": "restore"})
        self.assertEqual(self.empty()["trashed"], 1)
        self.assertEqual(len(self.moved), 2)
        self.assertEqual(len({source for source, _ in self.moved}), 2)
        self.assertEqual(self.empty()["trashed"], 0)
        self.assertEqual(len(self.moved), 2)

    def test_crash_after_move_before_ack_does_not_recreate_or_duplicate_file(self):
        ident, transcript = self.session()

        def moved_then_failed(path):
            self.mover(path)
            raise OSError("Synthetic crash after filesystem move")

        first = trash.empty_deleted(self.conn, self.paths, now=NOW, mover=moved_then_failed)
        self.assertFailedVisible(ident, first)
        self.assertFalse(transcript.exists())
        self.assertEqual(self.empty()["trashed"], 1)
        self.assertEqual(len(self.moved), 1)

    def test_replaced_file_is_not_moved_when_retrying_partial_cleanup(self):
        ident, _ = self.session()
        _, audio = self.audio(ident)

        def fail_audio(path):
            if Path(path) == audio:
                raise OSError("Synthetic second-file interruption")
            return self.mover(path)

        first = trash.empty_deleted(self.conn, self.paths, now=NOW, mover=fail_audio)
        self.assertFailedVisible(ident, first)
        preserved = self.root / "original-planned-audio.omiopus"
        audio.rename(preserved)
        audio.write_bytes(b"new and unrelated replacement recording")
        result = self.empty()
        self.assertFailedVisible(ident, result)
        self.assertIn("changed", result["errors"][0]["error"].lower())
        self.assertEqual(audio.read_bytes(), b"new and unrelated replacement recording")
        self.assertTrue(preserved.exists())
        self.assertEqual(len(self.moved), 1)

    def test_single_session_failure_does_not_block_other_deleted_items(self):
        failed, transcript = self.session()
        success, other_transcript = self.session()

        def fail_one(path):
            if Path(path) == transcript:
                raise OSError("Synthetic one-item failure")
            return self.mover(path)

        result = trash.empty_deleted(self.conn, self.paths, now=NOW, mover=fail_one)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["trashed"], 1)
        self.assertEqual(result["errors"][0]["id"], failed)
        self.assertTrue(transcript.exists())
        self.assertFalse(other_transcript.exists())
        self.assertTrue(review.metadata(self.conn, success).get("trashed_at"))

    def test_seed_existing_deleted_rows_starts_clock_now_and_is_idempotent(self):
        legacy, _ = self.session(deleted_at=None)
        existing, _ = self.session(deleted_at=OLD)
        active, _ = self.session(deleted=False, deleted_at=None)
        trash.seed_deleted_dates(self.conn, now=NOW)
        self.assertEqual(datetime.fromisoformat(review.metadata(self.conn, legacy)["deleted_at"]), NOW)
        self.assertEqual(datetime.fromisoformat(review.metadata(self.conn, existing)["deleted_at"]), OLD)
        self.assertFalse(review.metadata(self.conn, active).get("deleted_at"))
        trash.seed_deleted_dates(self.conn, now=NOW + timedelta(days=1))
        self.assertEqual(datetime.fromisoformat(review.metadata(self.conn, legacy)["deleted_at"]), NOW)

    def test_exact_retention_boundary_and_never(self):
        boundary, boundary_path = self.session(deleted_at=NOW - timedelta(days=30))
        recent, recent_path = self.session(deleted_at=NOW - timedelta(days=30) + timedelta(microseconds=1))
        self.assertEqual(self.empty(days=0)["trashed"], 0)
        self.assertTrue(boundary_path.exists())
        result = self.empty(days=30)
        self.assertEqual(result["trashed"], 1)
        self.assertFalse(boundary_path.exists())
        self.assertTrue(recent_path.exists())
        self.assertTrue(review.metadata(self.conn, boundary).get("trashed_at"))
        self.assertFalse(review.metadata(self.conn, recent).get("trashed_at"))
        self.assertEqual(self.empty()["trashed"], 1)

    def test_redelete_keeps_original_clock_restore_resets_it(self):
        ident, _ = self.session(deleted=True, deleted_at=OLD)
        self.app._review_update({"id": ident, "action": "delete"})
        self.assertEqual(datetime.fromisoformat(review.metadata(self.conn, ident)["deleted_at"]), OLD)
        self.app._review_update({"id": ident, "action": "restore"})
        self.assertFalse(review.metadata(self.conn, ident).get("deleted_at"))
        self.assertFalse(review.metadata(self.conn, ident).get("deleted"))
        before = datetime.now(timezone.utc)
        self.app._review_update({"id": ident, "action": "delete"})
        after = datetime.now(timezone.utc)
        deleted_at = datetime.fromisoformat(review.metadata(self.conn, ident)["deleted_at"])
        self.assertLessEqual(before, deleted_at)
        self.assertLessEqual(deleted_at, after)

    def test_trashed_conversation_cannot_restore_retry_delete_or_read(self):
        ident, _ = self.session()
        self.assertEqual(self.empty()["trashed"], 1)
        for action in ("restore", "retry", "delete"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.app._review_update({"id": ident, "action": action})
        with self.assertRaises(ValueError):
            review.transcript_path(self.conn, self.paths, ident)

    def test_commands_cannot_republish_trashed_or_partly_moved_conversation(self):
        for completed in (False, True):
            with self.subTest(completed=completed):
                ident, transcript = self.session()
                segment, audio = self.audio(ident, status="failed")
                imported = self.imported_file(ident)
                if completed:
                    self.assertEqual(self.empty()["trashed"], 1)
                else:
                    def unavailable(path):
                        raise OSError("Synthetic Trash unavailable")
                    result = trash.empty_deleted(self.conn, self.paths, now=NOW, mover=unavailable)
                    self.assertFailedVisible(ident, result)
                for kind in ("retry_segment", "retry_session", "rename_session", "set_title", "reingest_file"):
                    if kind == "retry_segment":
                        named_key, value = "segment_id", segment
                    elif kind == "reingest_file":
                        named_key, value = "ingest_file_id", imported
                    else:
                        named_key, value = "session_id", ident
                    for id_key in ("id", named_key):
                        for encoded_id in (value, str(value), f"0{value}"):
                            payload = {id_key: encoded_id, "title": "Renamed"}
                            ingestor = Mock()
                            with self.subTest(kind=kind, id_key=id_key, encoded_id=encoded_id), self.assertRaisesRegex(ValueError, "Trash"):
                                dispatch(self.conn, self.paths, ingestor, kind, payload)
                            ingestor.reingest.assert_not_called()
                self.assertEqual(self.conn.execute("SELECT status FROM segments WHERE id=?", (segment,)).fetchone()[0], "failed")
                if not completed:
                    # Complete the first fixture before introducing the second.
                    self.assertTrue(transcript.exists())
                    self.assertTrue(audio.exists())
                    self.assertEqual(self.empty()["trashed"], 1)

    def test_manual_empty_works_with_automatic_retention_disabled(self):
        ident, transcript = self.session(deleted_at=NOW)
        self.app._settings_set({"values": {"deleted_retention_days": 0}})
        with patch.object(trash, "move_to_trash", self.mover):
            result = self.app._empty_deleted({})
        self.assertEqual(result["trashed"], 1)
        self.assertFalse(transcript.exists())
        self.assertTrue(review.metadata(self.conn, ident).get("trashed_at"))

    def test_automatic_not_due_pass_keeps_failed_manual_cleanup_error_visible(self):
        ident, transcript = self.session(deleted_at=datetime.now(timezone.utc))
        outside = self.root / "outside-original.wav"
        outside.write_bytes(b"synthetic original recording")
        owned_dir = self.paths.home / "audio"
        owned_dir.mkdir()
        linked = owned_dir / "unsafe.omiopus"
        linked.symlink_to(outside)
        self.audio(ident, path=linked)
        with patch.object(trash, "move_to_trash", self.mover):
            failed = self.app._empty_deleted({})
            self.assertFailedVisible(ident, failed)
            message = self.app._snapshot()["trash"]["last_error"]
            self.assertTrue(message)
            automatic = self.app._clean_deleted(automatic=True)
        self.assertEqual(automatic["trashed"], 0)
        self.assertEqual(automatic["failed"], 0)
        self.assertEqual(self.app._snapshot()["trash"]["last_error"], message)
        self.assertTrue(transcript.exists())
        self.assertTrue(outside.exists())
        self.assertEqual(self.moved, [])

    def test_batch_partial_success_and_duplicate_ids_do_not_repeat_actions(self):
        first, first_path = self.session(deleted=False, deleted_at=None)
        second, second_path = self.session(deleted=False, deleted_at=None)
        result = self.app._review_batch({"ids": [first, first, 99999, second], "action": "delete"})
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(len(result["results"]), 3)
        self.assertEqual({item["id"] for item in result["results"] if item["ok"]}, {first, second})
        self.assertEqual([item["id"] for item in result["results"] if not item["ok"]], [99999])
        self.assertTrue(review.metadata(self.conn, first)["deleted"])
        self.assertTrue(review.metadata(self.conn, second)["deleted"])
        self.assertTrue(first_path.exists())
        self.assertTrue(second_path.exists())
        restored = self.app._review_batch({"ids": [first, second], "action": "restore"})
        self.assertEqual(restored["succeeded"], 2)
        self.assertFalse(review.metadata(self.conn, first)["deleted"])

    def test_batch_validates_entire_request_before_any_changes(self):
        ident, _ = self.session(deleted=False, deleted_at=None)
        for ids in (None, "1", [], [ident, True], [ident, 2.0], [ident, "2"], [ident, -1]):
            with self.subTest(ids=ids), self.assertRaises((ValueError, AppError)):
                self.app._review_batch({"ids": ids, "action": "delete"})
            self.assertFalse(review.metadata(self.conn, ident).get("deleted"))
        for action in ("edit", "send"):  # send went with Send to vault (REM-1, Q10)
            with self.subTest(action=action), self.assertRaises((ValueError, AppError)):
                self.app._review_batch({"ids": [ident], "action": action})

    def test_retention_setting_defaults_validates_and_applies_without_restart(self):
        self.assertEqual(Settings().deleted_retention_days, 30)
        for value in (-1, 3651, True, False, 30.0, "30", None):
            with self.subTest(value=value), self.assertRaises((ValueError, TypeError, AppError)):
                self.app._settings_set({"values": {"deleted_retention_days": value}})
            self.assertEqual(self.app.settings.deleted_retention_days, 30)
        with patch.object(self.app, "_snapshot", return_value={"state": "recording"}), \
                patch.object(self.app, "_restart_children") as restart:
            for value in (0, 1, 30, 3650):
                result = self.app._settings_set({"values": {"deleted_retention_days": value}})
                self.assertEqual(result["deleted_retention_days"], value)
                self.assertEqual(load_settings(self.paths.home).deleted_retention_days, value)
            restart.assert_not_called()


if __name__ == "__main__":
    unittest.main()

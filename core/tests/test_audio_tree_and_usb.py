"""Tests for Phase 1A/1B: AudioTreeFolderSource, USB volume watcher, usb_service, and vault frontmatter."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from escuchito_core import services, usb_service
from escuchito_core.capture.usb_volumes import (
    UsbRecorderConfig,
    UsbVolumeIngest,
    VolumeInfo,
    eject_volume,
    resolve_volume_info,
)
from escuchito_core.db import open_db
from escuchito_core.pipeline.audio_tree import (
    AUDIO_EXTENSIONS,
    AudioTreeFolderSource,
    extract_file_recorded_at,
    infer_watch_source_detail,
)
from escuchito_core.pipeline.ingest import PriorityWorkQueue, WatchIngest
from escuchito_core.pipeline.publish import publish_session
from escuchito_core.pipeline.transcript_render import build_frontmatter
from escuchito_core.settings import Settings, load_settings, save_settings, validate


class AudioTreeFolderSourceTests(unittest.TestCase):
    def test_recursive_audio_filter_skips_hidden_metadata_stubs_and_non_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "recorder"
            staging = Path(tmp) / "staging"
            (root / "REC_FILE" / "FOLDER01").mkdir(parents=True)
            (root / ".Spotlight-V100").mkdir()
            (root / ".Trashes").mkdir()
            (root / "__MACOSX").mkdir()
            # Valid audio files (nested + flat + uppercase extensions)
            (root / "DJI_001.WAV").write_bytes(b"RIFFwav1")
            (root / "REC_FILE" / "FOLDER01" / "261202_001.MP3").write_bytes(b"ID3mp3")
            (root / "REC_FILE" / "memo.m4a").write_bytes(b"ftypm4a")
            (root / "REC_FILE" / "clip.opus").write_bytes(b"OggSopus")
            # Files that MUST be skipped
            (root / "SETTINGS.DAT").write_bytes(b"cfg")
            (root / "notes.txt").write_text("hello", encoding="utf-8")
            (root / "._DJI_001.WAV").write_bytes(b"appledouble")
            (root / ".hidden.wav").write_bytes(b"hidden")
            (root / ".memo.m4a.icloud").write_bytes(b"stub")
            (root / "evicted.m4a.icloud").write_bytes(b"stub2")
            (root / ".Spotlight-V100" / "index.wav").write_bytes(b"nope")
            (root / ".Trashes" / "deleted.wav").write_bytes(b"nope")
            (root / "__MACOSX" / "mac.wav").write_bytes(b"nope")
            # Symlink escaping root must be skipped
            outside = Path(tmp) / "outside.wav"
            outside.write_bytes(b"escape")
            (root / "escape.wav").symlink_to(outside)

            src = AudioTreeFolderSource(root, staging, recursive=True)
            self.assertEqual(
                src.list_files(),
                [
                    "DJI_001.WAV",
                    "REC_FILE/FOLDER01/261202_001.MP3",
                    "REC_FILE/clip.opus",
                    "REC_FILE/memo.m4a",
                ],
            )
            # Non-recursive mode sees only top-level audio
            flat = AudioTreeFolderSource(root, staging, recursive=False)
            self.assertEqual(flat.list_files(), ["DJI_001.WAV"])
            self.assertIn(".wav", AUDIO_EXTENSIONS)
            self.assertIn(".opus", AUDIO_EXTENSIONS)
            self.assertIn(".aac", AUDIO_EXTENSIONS)

            # TOCTOU guard: swapping a listed file for a symlink is refused at stat/copy time
            victim = root / "DJI_001.WAV"
            victim.unlink()
            victim.symlink_to(outside)
            self.assertIsNone(src.stat_of("DJI_001.WAV"))
            self.assertIsNone(src.copy_to_temp("DJI_001.WAV"))

    def test_extract_file_recorded_at_prefers_earlier_mtime_and_infer_watch_source_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "clip.wav"
            p.write_bytes(b"audio")
            # Set mtime to an earlier date than local creation birthtime (simulates iCloud/copied file)
            older = datetime(2025, 6, 15, 10, 0, 0, tzinfo=timezone.utc)
            os.utime(p, (older.timestamp(), older.timestamp()))
            extracted = extract_file_recorded_at(p)
            self.assertIsNotNone(extracted)
            self.assertEqual(extracted.year, 2025)
            self.assertEqual(extracted.month, 6)

            self.assertEqual(
                infer_watch_source_detail(Path("/Users/test/Library/Mobile Documents/com~apple~CloudDocs/Escuchito Inbox")),
                "icloud:Escuchito Inbox",
            )
            self.assertEqual(
                infer_watch_source_detail(Path("/Users/test/iCloud Drive/VoiceMemos")),
                "icloud:VoiceMemos",
            )
            self.assertEqual(
                infer_watch_source_detail(Path("/Users/test/DropAudio")),
                "folder:DropAudio",
            )


class UsbVolumeWatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = open_db(self.root / "state.db")
        self.addCleanup(self.conn.close)
        self.staging = self.root / "staging"
        self.volumes = self.root / "Volumes"
        self.volumes.mkdir()

    def test_opt_in_by_uuid_read_only_import_dedupe_and_safe_eject_event(self):
        sony = self.volumes / "IC_RECORDER"
        (sony / "REC_FILE" / "FOLDER01").mkdir(parents=True)
        rec_a = sony / "REC_FILE" / "FOLDER01" / "261202_001.MP3"
        rec_b = sony / "REC_FILE" / "FOLDER01" / "261202_002.WAV"
        non_audio = sony / "SETTINGS.DAT"
        rec_a.write_bytes(b"mp3-content-one")
        rec_b.write_bytes(b"wav-content-two")
        non_audio.write_bytes(b"do-not-ingest")

        # Unregistered USB drive must NEVER be scanned or imported
        unregistered = self.volumes / "OTHER_DRIVE"
        unregistered.mkdir()
        (unregistered / "secret.wav").write_bytes(b"unregistered-audio")

        mounted = [
            VolumeInfo("UUID-SONY-TX660", "Sony ICD-TX660", sony, is_removable=True),
            VolumeInfo("UUID-OTHER", "Other Drive", unregistered, is_removable=True),
        ]
        now = datetime(2026, 12, 3, 18, 0, 0, tzinfo=timezone.utc)
        queue = PriorityWorkQueue()
        watcher = UsbVolumeIngest(
            self.conn,
            queue,
            self.staging,
            [UsbRecorderConfig("UUID-SONY-TX660", "Sony ICD-TX660", subpath="REC_FILE")],
            list_mounted=lambda: list(mounted),
            now=lambda: now,
            stable_polls=2,
        )

        # Poll 1: files seen once (stability gate holds)
        self.assertEqual(watcher.poll_once(), [])
        # Poll 2: files stable -> copied, hashed, enqueued; usb_import_done emitted
        added = watcher.poll_once()
        self.assertEqual(len(added), 2)

        # Originals on USB recorder MUST be untouched (strictly read-only)
        self.assertEqual(rec_a.read_bytes(), b"mp3-content-one")
        self.assertEqual(rec_b.read_bytes(), b"wav-content-two")
        self.assertEqual(non_audio.read_bytes(), b"do-not-ingest")

        # Segments carry source='file' and source_detail='usb:Sony ICD-TX660'
        segs = self.conn.execute(
            "SELECT source, source_detail FROM segments ORDER BY id"
        ).fetchall()
        self.assertEqual([(r["source"], r["source_detail"]) for r in segs], [
            ("file", "usb:Sony ICD-TX660"),
            ("file", "usb:Sony ICD-TX660"),
        ])
        # Event emitted once for the mount
        events = self.conn.execute(
            "SELECT kind, payload FROM events WHERE kind='usb_import_done'"
        ).fetchall()
        self.assertEqual(len(events), 1)
        payload = json.loads(events[0]["payload"])
        self.assertEqual(payload["label"], "Sony ICD-TX660")
        self.assertEqual(payload["imported_count"], 2)
        self.assertEqual(payload["skipped_duplicates"], 0)

        # Unmount then replug: duplicates are skipped, no new sessions created
        mounted.clear()
        self.assertEqual(watcher.poll_once(), [])
        mounted.append(VolumeInfo("UUID-SONY-TX660", "Sony ICD-TX660", sony, is_removable=True))
        self.assertEqual(watcher.poll_once(), [])
        self.assertEqual(watcher.poll_once(), [])
        events = self.conn.execute(
            "SELECT payload FROM events WHERE kind='usb_import_done' ORDER BY id"
        ).fetchall()
        self.assertEqual(len(events), 2)
        replug_payload = json.loads(events[1]["payload"])
        self.assertEqual(replug_payload["imported_count"], 0)
        self.assertEqual(replug_payload["skipped_duplicates"], 2)

        # New batch while mounted: one file settles while another is still growing -> NO premature eject event
        rec_c = sony / "REC_FILE" / "FOLDER01" / "261202_003.WAV"
        rec_d = sony / "REC_FILE" / "FOLDER01" / "261202_004.WAV"
        rec_c.write_bytes(b"batch-file-c")
        rec_d.write_bytes(b"batch-file-d-part1")
        self.assertEqual(watcher.poll_once(), [])
        # Grow rec_d while rec_c stabilizes -> rec_c imports, rec_d still unstable -> must NOT emit usb_import_done yet
        rec_d.write_bytes(b"batch-file-d-part1-and-part2")
        self.assertEqual(len(watcher.poll_once()), 1)
        events_mid = self.conn.execute("SELECT id FROM events WHERE kind='usb_import_done'").fetchall()
        self.assertEqual(len(events_mid), 2)
        # Next poll: rec_d stabilizes and imports -> now all_resolved=True -> emits 3rd usb_import_done
        self.assertEqual(len(watcher.poll_once()), 1)
        events_end = self.conn.execute("SELECT id FROM events WHERE kind='usb_import_done'").fetchall()
        self.assertEqual(len(events_end), 3)

        # Unreadable subfolder sets last_scan_incomplete and suppresses usb_import_done
        locked_dir = sony / "REC_FILE" / "LOCKED_FOLDER"
        locked_dir.mkdir()
        (locked_dir / "hidden_inside.wav").write_bytes(b"locked-audio")
        os.chmod(locked_dir, 0o000)
        self.addCleanup(lambda: os.chmod(locked_dir, 0o755) if locked_dir.exists() else None)
        rec_e = sony / "REC_FILE" / "FOLDER01" / "261202_005.WAV"
        rec_e.write_bytes(b"batch-file-e")
        watcher.poll_once()
        watcher.poll_once()
        # Still 3 events (4th suppressed while LOCKED_FOLDER cannot be traversed)
        self.assertEqual(
            len(self.conn.execute("SELECT id FROM events WHERE kind='usb_import_done'").fetchall()),
            3,
        )
        os.chmod(locked_dir, 0o755)
        watcher.poll_once()
        watcher.poll_once()
        # Now full scan succeeded and all files settled -> 4th usb_import_done emitted
        self.assertEqual(
            len(self.conn.execute("SELECT id FROM events WHERE kind='usb_import_done'").fetchall()),
            4,
        )

        # Swapping configured USB subpath for a symlink pointing outside volume is blocked at root fd
        outside_dir = self.root / "outside_usb_escape"
        outside_dir.mkdir()
        (outside_dir / "secret.wav").write_bytes(b"escaped")
        symlink_sub = sony / "SYMLINK_SUB"
        symlink_sub.symlink_to(outside_dir)
        anchored = AudioTreeFolderSource(
            symlink_sub, self.staging, recursive=True, anchor_dir=sony, subpath="SYMLINK_SUB"
        )
        self.assertEqual(anchored.list_files(), [])
        self.assertTrue(anchored.last_scan_incomplete)
        self.assertIsNone(anchored.copy_to_temp("secret.wav"))

        # Mount swap guard: pinned_anchor rejects mismatched st_dev or failed UUID verification
        wrong_dev = AudioTreeFolderSource(
            sony / "REC_FILE", self.staging, recursive=True, anchor_dir=sony, subpath="REC_FILE", expected_dev=-999999
        )
        with wrong_dev.pinned_anchor() as ok_dev:
            self.assertFalse(ok_dev)
        self.assertTrue(wrong_dev.last_scan_incomplete)
        with anchored.pinned_anchor(verify=lambda _d: False) as ok_verify:
            self.assertFalse(ok_verify)

        # Direct import of usb_ingest first has no circular import
        import subprocess, sys
        proc = subprocess.run(
            [sys.executable, "-c", "import escuchito_core.capture.usb_ingest as m; print(m.UsbVolumeIngest.__name__)"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "UsbVolumeIngest")

    def test_resolve_volume_info_and_eject_and_usb_service(self):
        dji = self.volumes / "DJI_MIC2"
        (dji / "DJI_Audio_001").mkdir(parents=True)
        probe = lambda p: VolumeInfo("UUID-DJI-2", "DJI Mic 2", dji, is_removable=True) if p == dji.resolve() else None

        resolved = resolve_volume_info(dji / "DJI_Audio_001", volumes_root=self.volumes, volume_probe=probe)
        self.assertEqual(resolved["volume_uuid"], "UUID-DJI-2")
        self.assertEqual(resolved["label"], "DJI Mic 2")
        self.assertEqual(resolved["subpath"], "DJI_Audio_001")

        # Non-removable volume is refused
        internal_probe = lambda p: VolumeInfo("UUID-MAC", "Macintosh HD", dji, is_removable=False)
        with self.assertRaisesRegex(ValueError, "external or removable"):
            resolve_volume_info(dji, volumes_root=self.volumes, volume_probe=internal_probe)

        # Eject validates volume is under volumes_root, checks expected_uuid, and calls ejector
        ejected = []
        res = eject_volume(
            dji, volumes_root=self.volumes, ejector=lambda p: ejected.append(p),
            expected_uuid="UUID-DJI-2", volume_probe=probe,
        )
        self.assertTrue(res["ejected"])
        self.assertEqual(ejected, [dji.resolve()])
        with self.assertRaisesRegex(ValueError, "changed or disconnected"):
            eject_volume(
                dji, volumes_root=self.volumes, ejector=lambda p: ejected.append(p),
                expected_uuid="UUID-OTHER-DISK", volume_probe=probe,
            )
        with self.assertRaisesRegex(ValueError, "outside /Volumes"):
            eject_volume(self.root, volumes_root=self.volumes, ejector=lambda p: ejected.append(p))

        # usb_service handlers enforce registration before eject
        settings = Settings(usb_recorders=({"volume_uuid": "UUID-DJI-2", "label": "DJI Mic 2", "subpath": "", "enabled": True},))
        ctx = services.ServiceContext(
            conn=lambda: self.conn, paths=lambda: None, settings=lambda: settings,
            jobs=None, push=lambda *a: None, blocked_reason=lambda: None, stop=None,
        )
        h = usb_service.build_handlers(
            ctx,
            volume_probe=probe,
            list_mounted=lambda: [VolumeInfo("UUID-DJI-2", "DJI Mic 2", dji, is_removable=True)],
            ejector=lambda p: None,
        )
        status = h["usb.status"](None)
        self.assertEqual(len(status["recorders"]), 1)
        self.assertTrue(status["recorders"][0]["mounted"])
        with self.assertRaises(usb_service.UsbError):
            h["usb.eject"]({"volume_uuid": "UUID-UNKNOWN"})

    def test_settings_usb_recorders_roundtrip_and_validation(self):
        s = Settings(usb_recorders=[{"volume_uuid": "U1", "label": "DJI Mic 2", "subpath": "Audio/", "enabled": True}])
        save_settings(self.root, s)
        loaded = load_settings(self.root)
        self.assertEqual(loaded.usb_recorders, ({"volume_uuid": "U1", "label": "DJI Mic 2", "subpath": "Audio", "enabled": True},))
        with self.assertRaises(ValueError):
            validate({"usb_recorders": [{"volume_uuid": "U1", "label": "Bad", "subpath": "../etc"}]})
        with self.assertRaises(ValueError):
            validate({"usb_recorders": "not-a-list"})


class VaultSourceFrontmatterTests(unittest.TestCase):
    def test_frontmatter_backward_compatible_when_no_source_detail(self):
        before = build_frontmatter(
            "2026-12-03T10:00:00-07:00", 120.0, "en", "parakeet-ultra-Q8_0", "Sync", ["mic"], 1
        )
        after = build_frontmatter(
            "2026-12-03T10:00:00-07:00", 120.0, "en", "parakeet-ultra-Q8_0", "Sync", ["mic"], 1,
            source_details=(),
        )
        self.assertEqual(before, after)
        self.assertNotIn("source_detail:", after)
        self.assertNotIn("device:", after)

    def test_frontmatter_writes_device_and_source_detail_safely(self):
        fm = build_frontmatter(
            "2026-12-03T10:00:00-07:00", 120.0, "en", "parakeet-ultra-Q8_0", "Field Note",
            ["file"], 1, source_details=["usb:Sony ICD-TX660"],
        )
        self.assertIn("device: Sony ICD-TX660", fm)
        self.assertIn('source_detail: "usb:Sony ICD-TX660"', fm)
        self.assertNotIn("source_details:", fm)

        multi = build_frontmatter(
            "2026-12-03T10:00:00-07:00", 120.0, "en", "parakeet-ultra-Q8_0", "Mixed",
            ["omi", "file"], 2, source_details=["omi:Omi DevKit 2", "icloud:VoiceMemos"],
        )
        self.assertIn("device: Omi DevKit 2", multi)
        self.assertIn('source_detail: "omi:Omi DevKit 2"', multi)
        self.assertIn('source_details: ["omi:Omi DevKit 2", "icloud:VoiceMemos"]', multi)

    def test_publish_session_includes_segment_source_detail_in_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)
            now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
            iso = now.isoformat()
            sid = conn.execute(
                "INSERT INTO sessions(uuid, kind, status, started_at, ended_at, created_at, updated_at) "
                "VALUES ('u1','ingest','ended',?,?,?,?)",
                (iso, iso, iso, iso),
            ).lastrowid
            conn.execute(
                "INSERT INTO segments(session_id, seq, source, source_detail, status, started_at, ended_at, "
                "duration_s, start_reason, end_reason, asr_segments) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (sid, 0, "file", "usb:DJI Mic 2", "transcribed", iso, iso, 12.0, "ingest", "session_end",
                 json.dumps([[0.0, 5.0, "Testing field recorder audio", "en"]])),
            )
            res = publish_session(conn, sid, root / "vault", root / "staging", now=now)
            text = res.path.read_text(encoding="utf-8")
            self.assertIn("device: DJI Mic 2", text)
            self.assertIn('source_detail: "usb:DJI Mic 2"', text)
            self.assertIn("Testing field recorder audio", text)


if __name__ == "__main__":
    unittest.main()

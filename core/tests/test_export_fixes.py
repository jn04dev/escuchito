"""Fixes to ``export.write`` from lane L13's deferred rows (lane L31): each test names its row.

Every recording here is synthetic: made-up words, speakers by number, people by role.
"""
import dataclasses
import os
import threading
import time
from pathlib import Path
from unittest import mock

from escuchito_core import export_service, review
from escuchito_core.config import Paths
from escuchito_core.jobs import JobRunner

from tests._export_case import STARTED, ExportCase
from tests.test_export_markdown import NAMED_BODY, NamesOnCase


class NoSpeakersTests(ExportCase):
    def test_no_speakers_and_a_file_that_differs_is_not_names_left_out(self):
        # Row 17: no name line could have been placed, so none was left out.
        ident = self.session(STARTED, title="Weekly sync", title_source="user_start")
        self.segment(ident, [(0.0, 4.0, "alpha bravo")], duration_s=60.0)
        published = self.publish(ident)
        published.write_bytes(published.read_bytes().replace(b"alpha bravo", b"alpha bravo charlie"))
        done = self.write({"ids": [ident], "format": "markdown", "names": True})
        [entry] = done["result"]["files"]
        self.assertNotIn("names_left_out", entry)
        self.assertEqual(Path(entry["path"]).read_bytes(), published.read_bytes())


class LineEndingTests(NamesOnCase):
    def test_name_lines_take_the_crlf_endings_of_the_file(self):
        # Row 4: a published file with CRLF endings keeps them on every line.
        ident = self.two_speakers()
        published = self.publish(ident)
        header = published.read_text(encoding="utf-8").split("[0:00:00 - 0:00:04]", 1)[0]
        published.write_bytes(published.read_bytes().replace(b"\n", b"\r\n"))
        [exported] = self.export([ident], format="markdown", names=True)
        golden = header.rstrip("\n") + "\n" + NAMED_BODY
        self.assertEqual(exported.read_bytes(), golden.replace("\n", "\r\n").encode("utf-8"))


class FailureCodeTests(ExportCase):
    def test_each_failure_carries_a_code_beside_its_message(self):
        # Row 10: the reader shows the reason in the app's language from the code.
        deleted = self.recording("Deleted one")
        self.set_review(deleted, {"deleted": True})
        trashed = self.recording("Trashed one")
        self.set_review(trashed, {"deleted": True, "trashed_at": "2026-11-17T15:00:00-07:00"})
        waiting = self.session(STARTED, status="ended")
        gone = self.recording("Gone")
        Path(self.conn.execute("SELECT transcript_path FROM sessions WHERE id = ?", (gone,)).fetchone()[0]).unlink()
        with self.assertLogs("escuchito_core.export_service", "WARNING"):
            done = self.write({"ids": [deleted, trashed, 9999, waiting, gone], "format": "markdown"})
        self.assertEqual([(entry["id"], entry["code"]) for entry in done["result"]["failed"]],
                         [(deleted, "deleted"), (trashed, "not_found"), (9999, "not_found"),
                          (waiting, "no_transcript"), (gone, "unreadable")])
        self.assertTrue(all(entry["error"] for entry in done["result"]["failed"]))

    def test_a_file_that_cannot_be_written_has_its_own_code(self):
        ident = self.recording()
        with mock.patch.object(export_service, "atomic_publish", side_effect=OSError(28, "No space left")), \
                self.assertLogs("escuchito_core.export_service", "WARNING"):
            done = self.write({"ids": [ident], "format": "text"})
        self.assertEqual([(entry["id"], entry["code"]) for entry in done["result"]["failed"]],
                         [(ident, "write_failed")])


class FolderLockTests(ExportCase):
    def test_an_install_held_up_in_one_folder_does_not_hold_up_another_folder(self):
        # Row 15: one install lock per export folder, not one for the whole process.
        ident = self.recording()
        other = Paths(home=self.paths.home, transcripts_dir=self.root / "other-out")
        held, release, done = threading.Event(), threading.Event(), {}
        real_publish = export_service.atomic_publish

        def publish(src, dst, **kwargs):
            if Path(dst).parent == self.paths.transcripts_dir:
                held.set()
                release.wait(10)   # this folder's install hangs until the test lets it go
            return real_publish(src, dst, **kwargs)

        def push(_name, payload):
            if payload["state"] != "running":
                done[payload["job_id"]] = payload

        runner = JobRunner(push)
        first = dataclasses.replace(self.ctx, jobs=runner)
        second = dataclasses.replace(first, paths=lambda: other)
        try:
            with mock.patch.object(export_service, "atomic_publish", publish):
                hung = export_service.handlers(first)["export.write"]({"ids": [ident], "format": "text"})
                self.assertTrue(held.wait(10))
                free = export_service.handlers(second)["export.write"]({"ids": [ident], "format": "text"})
                deadline = time.monotonic() + 5
                while free["job_id"] not in done and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertIn(free["job_id"], done, "the other folder's export waited on the hung one")
                self.assertEqual(done[free["job_id"]]["result"]["failed"], [])
        finally:
            release.set()
        deadline = time.monotonic() + 10
        while hung["job_id"] not in done and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(done[hung["job_id"]]["result"]["failed"], [])


class StagedLeftoverTests(ExportCase):
    def test_an_export_first_removes_staged_exports_left_for_over_a_day(self):
        # Row 2: a crash between staging and install leaves ``staging/export-*.tmp``. The
        # start-up hooks are frozen or final, so each export job sweeps them first: those
        # older than a day, and only those.
        ident = self.recording()
        staging = self.paths.staging_dir
        old = time.time() - 2 * 24 * 3600
        for name in ("export-old.tmp", "export-fresh.tmp", "review-export-old", "export-old.wav", "pull-1.blocks"):
            (staging / name).write_bytes(b"leftover")
        (staging / "export-link.tmp").symlink_to(self.root / "elsewhere.tmp")
        (self.root / "elsewhere.tmp").write_bytes(b"not the app's")
        (staging / "export-folder.tmp").mkdir()
        for name in ("export-old.tmp", "review-export-old", "export-old.wav", "pull-1.blocks", "export-folder.tmp"):
            os.utime(staging / name, (old, old))
        os.utime(staging / "export-link.tmp", (old, old), follow_symlinks=False)
        self.export([ident], format="text")
        self.assertEqual(sorted(p.name for p in staging.iterdir()),
                         ["export-folder.tmp", "export-fresh.tmp", "export-link.tmp", "export-old.wav",
                          "pull-1.blocks", "review-export-old"])
        self.assertTrue((self.root / "elsewhere.tmp").exists())

    def test_a_sweep_that_fails_stops_no_export(self):
        ident = self.recording()
        with mock.patch.object(export_service.os, "scandir", side_effect=PermissionError(13, "denied")), \
                self.assertLogs("escuchito_core.export_service", "WARNING"):
            [path] = self.export([ident], format="text")
        self.assertTrue(path.exists())


class SendToVaultGoneTests(ExportCase):
    def test_review_has_no_send_to_vault_and_no_method_reaches_one(self):
        # Row 1: ``export.write`` replaced Send to vault; its old function is gone.
        self.assertFalse(hasattr(review, "export"))
        self.assertEqual([name for name in self.table if "vault" in name or name.startswith("review.")], [])

"""``export.write`` through the service list (UI-8, AUD-7, MIG-4, SAT-18, SAT-28): the file's
name, no overwrite, one file per recording of a selection, text only, and the job."""
import dataclasses
import errno
import os
import shutil
import threading
import time
from pathlib import Path
from unittest import mock

from escuchito_core import export_service
from escuchito_core.jobs import JobRunner

from tests._export_case import STARTED, ExportCase
from tests.test_export_markdown import NAMED_BODY, NamesOnCase


class NameTests(ExportCase):
    def test_named_as_send_to_vault_names_it_from_the_title_the_library_shows(self):
        users = self.recording(title="Weekly sync", title_source="user_start")
        models = self.recording(title="alpha bravo", title_source="heuristic", review={"title": "Budget: Q4?"})
        files = self.recording(title="alpha bravo", title_source="heuristic")
        names = [p.name for p in self.export([users, models, files], format="markdown", names=False)]
        self.assertEqual(names, ["2026-11-17 1405 - Weekly sync - u0001.md",
                                 "2026-11-17 1405 - Budget Q4 - u0002.md",
                                 "2026-11-17 1405 - alpha bravo - u0003.md"])

    def test_a_name_that_exists_takes_a_number_and_nothing_is_overwritten(self):
        ident = self.recording(title="Weekly sync", title_source="user_start")
        out = self.paths.transcripts_dir
        out.mkdir()
        sent = out / "2026-11-17 1405 - Weekly sync - u0001.md"   # as 0.2.10's Send to vault left it
        sent.write_bytes(b"sent by 0.2.10\n")
        (out / "2026-11-17 1405 - Weekly sync - u0001 (2).md").symlink_to(out / "gone.md")   # dangling
        first = self.export([ident], format="markdown", names=False)
        second = self.export([ident], format="markdown", names=False)
        self.assertEqual([p.name for p in first + second], ["2026-11-17 1405 - Weekly sync - u0001 (3).md",
                                                           "2026-11-17 1405 - Weekly sync - u0001 (4).md"])
        self.assertEqual(sent.read_bytes(), b"sent by 0.2.10\n")
        self.assertEqual(first[0].read_bytes(), second[0].read_bytes())

    def test_plain_text_takes_txt(self):
        ident = self.recording(title="Weekly sync", title_source="user_start")
        [path] = self.export([ident], format="text")
        self.assertEqual(path.name, "2026-11-17 1405 - Weekly sync - u0001.txt")


class ParameterTests(ExportCase):
    def test_a_bad_request_is_refused_on_the_call_and_starts_no_job(self):
        # Each request but the format cases carries a good format, so it is refused for its
        # own fault (L13 deferred row 6).
        bad = ({"ids": []}, {"ids": [1, 1]}, {"ids": [True]}, {"ids": ["1"]}, {"ids": 1}, {},
               {"ids": [1], "names": 1}, {"ids": [1], "timestamps": "yes"}, {"ids": [1], "folder": "/tmp"})
        for params in (None, [1], {"ids": [1]}, {"ids": [1], "format": "pdf"},
                       *({**params, "format": "markdown"} for params in bad)):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.table["export.write"](params)
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.folder(), [])


class SelectionTests(ExportCase):
    def test_one_file_per_recording_and_one_that_cannot_be_exported_stops_no_other(self):
        first = self.recording("First")
        deleted = self.recording("Deleted one")
        self.set_review(deleted, {"deleted": True})
        trashed = self.recording("Trashed one")
        self.set_review(trashed, {"deleted": True, "trashed_at": "2026-11-17T15:00:00-07:00"})
        waiting = self.session(STARTED, status="ended")
        last = self.recording("Last")
        for fmt, extension in (("markdown", "md"), ("text", "txt")):
            with self.subTest(format=fmt):
                with self.assertLogs("escuchito_core.export_service", "WARNING") as logged:
                    done = self.write({"ids": [first, deleted, trashed, 9999, waiting, last], "format": fmt})
                self.assertEqual(len(logged.records), 4)
                self.assertEqual(done["state"], "done")
                written = [Path(entry["path"]).name for entry in done["result"]["files"]]
                self.assertEqual(written, [f"2026-11-17 1405 - First - u0001.{extension}",
                                           f"2026-11-17 1405 - Last - u0005.{extension}"])
                failed = {entry["id"]: entry["error"] for entry in done["result"]["failed"]}
                self.assertEqual(list(failed), [deleted, trashed, 9999, waiting])
                self.assertIn("Restore", failed[deleted])
                self.assertEqual(done["result"]["folder"], str(self.paths.transcripts_dir))


class JobTests(ExportCase):
    def test_progress_arrives_by_job_progress_as_each_recording_is_done(self):
        ids = [self.recording(f"Part {n}") for n in range(3)]
        self.write({"ids": ids, "format": "text"})
        self.assertEqual([(name, p["kind"], p["state"], p.get("progress")) for name, p in self.pushes], [
            ("job_progress", "export", "running", {"done": 0, "total": 3}),
            ("job_progress", "export", "running", {"done": 1, "total": 3}),
            ("job_progress", "export", "running", {"done": 2, "total": 3}),
            ("job_progress", "export", "running", {"done": 3, "total": 3}),
            ("job_progress", "export", "done", None)])

    def test_a_cancel_or_the_app_stopping_ends_it_between_recordings(self):
        ids = [self.recording(f"Part {n}") for n in range(3)]
        for stop in ("cancel", "app_stops"):
            with self.subTest(stop=stop):
                self.pushes.clear()
                self.ctx.stop.clear()
                before = set(self.folder())

                def after_the_first(payload):
                    if payload.get("progress", {}).get("done") == 1:
                        self.runner.cancel(payload["job_id"]) if stop == "cancel" else self.ctx.stop.set()

                self.after_push = after_the_first
                self.table["export.write"]({"ids": ids, "format": "text"})
                self.assertEqual([p.get("progress", {}).get("done") for _n, p in self.pushes], [0, 1, None])
                self.assertEqual(self.pushes[-1][1]["state"], "cancelled" if stop == "cancel" else "done")
                self.assertEqual(len(set(self.folder()) - before), 1)


class TextOnlyTests(ExportCase):
    def test_the_export_folder_gets_text_files_only_and_nothing_is_left_behind(self):
        ident = self.recording()
        kept = self.paths.home / "kept"
        clips = self.paths.home / "clips"
        for folder, name in ((kept, "1.m4a"), (clips, "1-1.m4a")):
            folder.mkdir(exist_ok=True)
            (folder / name).write_bytes(b"synthetic audio")
        self.conn.execute("UPDATE segments SET kept_audio_state = 'kept', kept_audio_path = ? WHERE session_id = ?",
                          (str(kept / "1.m4a"), ident))
        self.speaker(ident, 1, clip=str(clips / "1-1.m4a"))
        for fmt in ("markdown", "text"):
            for names in (True, False):
                self.export([ident], format=fmt, names=names)
        self.assertEqual(len(self.folder()), 4)
        self.assertEqual([n for n in self.folder() if n.startswith(".") or not n.endswith((".md", ".txt"))], [])
        self.assertEqual(sorted(p.name for p in self.paths.staging_dir.iterdir()), [])


class ThreadTests(ExportCase):
    def test_the_call_returns_at_once_and_fifty_recordings_report_by_job_progress(self):
        ids = [self.recording(f"Part {n}") for n in range(50)]
        returned, finished, pushes = threading.Event(), threading.Event(), []

        def push(_name, payload):
            pushes.append(payload)
            if payload["state"] == "running" and payload["progress"]["done"] == 0:
                returned.wait(10)   # the job waits until the call has answered
            if payload["state"] != "running":
                finished.set()

        ctx = dataclasses.replace(self.ctx, jobs=JobRunner(push))   # a job on its own thread
        write = export_service.handlers(ctx)["export.write"]
        started = time.monotonic()
        answer = write({"ids": ids, "format": "markdown", "names": True})
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertFalse(finished.is_set())
        returned.set()
        self.assertTrue(finished.wait(60))
        self.assertEqual(pushes[-1]["state"], "done", pushes[-1])
        self.assertEqual(pushes[-1]["job_id"], answer["job_id"])
        self.assertEqual([p["progress"]["done"] for p in pushes[:-1]], list(range(51)))
        self.assertEqual(len(pushes[-1]["result"]["files"]), 50)


class TwoAtOnceTests(NamesOnCase):
    """Two exports of one recording in one format at once (names on, then names off), into an
    export folder that refuses a hard link from the home's staging (another volume, a share):
    ``atomic_publish`` then copies through ``<folder>/.tmp-<name>``, one hidden name per file
    name, so two installs of one name must not overlap."""
    WAIT = 1.0   # how long one install waits for the other to overlap it

    def test_each_job_reports_a_file_holding_its_own_bytes_under_a_name_of_its_own(self):
        ident = self.two_speakers()
        published = self.publish(ident).read_bytes()
        header = published.decode("utf-8").split("[0:00:00 - 0:00:04]", 1)[0]
        named = (header.rstrip("\n") + "\n" + NAMED_BODY).encode("utf-8")   # SAT-18's golden format
        holds = {named: "names on", published: "names off"}

        staging, real_link, real_copy = str(self.paths.staging_dir), os.link, shutil.copyfile
        both_copying = threading.Barrier(2, timeout=self.WAIT)
        first_copied, second_copied, linked = threading.Event(), threading.Event(), threading.Event()

        def link(src, dst, *args, **kwargs):
            if str(src).startswith(staging):
                raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))   # the folder is on another volume
            real_link(src, dst, *args, **kwargs)
            linked.set()

        def copyfile(src, dst, *args, **kwargs):
            """When both installs reach the copy, the overlap is forced: the second copy lands
            after the first and before the first install links the hidden file. When only one
            install can copy at a time, the barrier's one wait runs out and nothing waits."""
            try:
                second = both_copying.wait() == 1
            except threading.BrokenBarrierError:
                return real_copy(src, dst, *args, **kwargs)
            if second:
                first_copied.wait(self.WAIT)
                copied = real_copy(src, dst, *args, **kwargs)
                second_copied.set()
                linked.wait(self.WAIT)   # the first install links before this one goes on
            else:
                copied = real_copy(src, dst, *args, **kwargs)
                first_copied.set()
                second_copied.wait(self.WAIT)
            return copied

        finals, finished = {}, threading.Semaphore(0)

        def push(_name, payload):
            if payload["state"] != "running":
                finals[payload["job_id"]] = payload
                finished.release()

        write = export_service.handlers(dataclasses.replace(self.ctx, jobs=JobRunner(push)))["export.write"]
        with mock.patch("os.link", link), mock.patch("shutil.copyfile", copyfile):
            jobs = {write({"ids": [ident], "format": "markdown", "names": names})["job_id"]: names
                    for names in (True, False)}
            for _job in jobs:
                self.assertTrue(finished.acquire(timeout=30))

        reported = []
        for job_id, names in jobs.items():
            with self.subTest(names=names):
                done = finals[job_id]
                self.assertEqual((done["state"], done["result"]["failed"]), ("done", []), done)
                [entry] = done["result"]["files"]
                reported.append(Path(entry["path"]))
                data = reported[-1].read_bytes()
                self.assertEqual(holds.get(data, f"other bytes ({len(data)})"), "names on" if names else "names off")
        self.assertEqual(len(set(reported)), 2)
        self.assertEqual(self.folder(), sorted(p.name for p in reported))   # and no .tmp- file left

"""Downloads (MOD-4, MOD-5, MOD-7, NFR-5; SAT-7 at the core): into ``<home>/models/``,
from the catalogue's hosts only, resumed after an interruption, checked against the
catalogue's sha256, an archive extracted and its files checked. Stand-in files are served
from loopback; no real model and no other network.
"""
import errno
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.models import check_record, service, store

from tests.models_fixtures import ModelWorld, extract_list, make_archive, sha256

MODEL = os.urandom(200_000)


class DownloadTests(unittest.TestCase):
    def test_a_download_lands_in_the_home_checked_and_reports_its_progress(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            final = world.download("speech-1")
            path = world.paths.models_dir / "speech-1" / "speech-1.bin"
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(final["kind"], "models.download")
            self.assertEqual(final["result"], {"id": "speech-1", "installed": True, "where": "app",
                                               "path": str(path), "problem": None})
            self.assertEqual(path.read_bytes(), MODEL)
            self.assertEqual(sorted(p.name for p in path.parent.iterdir() if not p.name.startswith(".")),
                             ["checked.json", "speech-1.bin"])  # no partial left behind
            progress = [p["progress"] for p in world.pushes.of(final["job_id"]) if p["state"] == "running"]
            self.assertTrue(progress)
            self.assertEqual(progress[-1]["done"], len(MODEL))
            self.assertTrue(all(p["model"] == "speech-1" and p["total"] == len(MODEL) for p in progress))
            # Checked once, after the download: loading it does not hash it again (MOD-5), in
            # this process or a new one, which has only the record on disk.
            with mock.patch.object(check_record, "sha256_of", side_effect=AssertionError("hashed again")):
                self.assertEqual(store.resolve("speech-1", world.paths), path)
                with mock.patch.dict(check_record._KEPT, clear=True):
                    self.assertEqual(store.resolve("speech-1", world.paths), path)


ONNX, INT8, LICENCE = os.urandom(30_000), os.urandom(9_000), b"MIT License\n\nCopyright (c) test\n"
MEMBERS = {"pack/model.onnx": ONNX, "pack/model.int8.onnx": INT8, "pack/LICENSE": LICENCE,
           "pack/run.sh": b"#!/bin/sh\n"}
LISTED = {"pack/model.onnx": ONNX, "pack/LICENSE": LICENCE}


class ArchiveTests(unittest.TestCase):
    """MOD-7: an archive is extracted after its sha256 check, and the extracted files are
    checked against the catalogue's list; SPK-14 uses ``model.onnx``, not the 8-bit file."""

    def offer(self, world, archive, listed=LISTED):
        return world.offer("seg-1", archive, kind="segmentation", file="seg-1.tar.bz2", archive=True,
                           extract=extract_list("model.onnx", listed))

    def test_the_listed_files_are_extracted_and_checked_and_the_archive_removed(self):
        with ModelWorld() as world:
            self.offer(world, make_archive(MEMBERS))
            final = world.download("seg-1")
            folder = world.paths.models_dir / "seg-1"
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(final["result"]["path"], str(folder / "model.onnx"))
            self.assertEqual(sorted(p.name for p in folder.iterdir() if not p.name.startswith(".")),
                             ["LICENSE", "checked.json", "model.onnx"])
            self.assertEqual(((folder / "model.onnx").read_bytes(), (folder / "LICENSE").read_bytes()),
                             (ONNX, LICENCE))
            self.assertEqual(store.resolve("seg-1", world.paths), folder / "model.onnx")
            self.assertEqual(world.call("models.list")["models"][0]["installed"], True)

    def test_an_extracted_file_that_differs_from_the_list_is_refused_and_nothing_is_installed(self):
        with ModelWorld() as world:
            self.offer(world, make_archive(dict(MEMBERS, **{"pack/model.onnx": bytes([ONNX[0] ^ 0xFF]) + ONNX[1:]})))
            final = world.download("seg-1")
            self.assertEqual(final["state"], "failed")
            self.assertIn("pack/model.onnx in the archive of seg-1 failed its check: its sha256 differs "
                          "from the catalogue's", final["error"])
            folder = world.paths.models_dir / "seg-1"
            self.assertEqual(sorted(p.name for p in folder.iterdir() if not p.name.startswith(".")),
                             ["checked.json", "seg-1.tar.bz2"])  # nothing of it in place; the archive kept
            self.assertFalse(world.call("models.list")["models"][0]["installed"])

    def test_a_listed_file_missing_from_the_archive_or_not_a_plain_file_is_refused(self):
        for why, archive in (
                ("missing", make_archive({"pack/model.onnx": ONNX})),
                ("a link", make_archive({"pack/model.onnx": ONNX}, links={"pack/LICENSE": "/etc/passwd"}))):
            with self.subTest(why), ModelWorld() as world:
                self.offer(world, archive)
                final = world.download("seg-1")
                self.assertEqual(final["state"], "failed")
                self.assertIn("pack/LICENSE", final["error"])
                self.assertFalse((world.paths.models_dir / "seg-1" / "model.onnx").exists())

    def test_the_model_is_installed_only_once_every_listed_file_is_in_place(self):
        # M4: the files go in place together, so a failure part way leaves none of them, and
        # the archive stays for the next try. The failure is injected into every move that
        # would put model.onnx in place: moved itself, or inside the staging folder renamed
        # into the model's place.
        with ModelWorld() as world:
            self.offer(world, make_archive(MEMBERS))
            folder, failed = world.paths.models_dir / "seg-1", []

            def failing(move):
                def put(source, target, *args, **kwargs):
                    if Path(target) == folder / "model.onnx" or (
                            Path(target) == folder and (Path(source) / "model.onnx").exists()):
                        failed.append(target)
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return move(source, target, *args, **kwargs)
                return put

            with mock.patch("os.replace", failing(os.replace)), mock.patch("os.rename", failing(os.rename)):
                final = world.download("seg-1")
                listed = world.call("models.list")["models"][0]
            self.assertEqual(final["state"], "failed")
            self.assertIn("could not be extracted", final["error"])
            self.assertTrue(failed)
            self.assertEqual(sorted(p.name for p in folder.iterdir() if not p.name.startswith(".")),
                             ["checked.json", "seg-1.tar.bz2"])
            self.assertFalse(listed["installed"])
            world.server.requests.clear()
            final = world.download("seg-1")  # the next try extracts the kept archive
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(world.server.requests, [])
            self.assertEqual(store.resolve("seg-1", world.paths).read_bytes(), ONNX)

    def test_an_archive_left_checked_but_not_extracted_is_extracted_without_fetching_it(self):
        # A stop between the install of the archive and its extraction.
        with ModelWorld() as world:
            archive = make_archive(MEMBERS)
            self.offer(world, archive)
            world.install("seg-1", archive)
            final = world.download("seg-1")
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(world.server.requests, [])
            self.assertEqual(store.resolve("seg-1", world.paths).read_bytes(), ONNX)


class IntegrityTests(unittest.TestCase):
    """MOD-5 and SAT-7: the sha256 is checked when a download completes; a file whose
    sha256 differs is refused and removed, and a fresh download restores it."""

    def test_a_download_whose_sha256_differs_is_refused_and_removed(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            world.server.files["/files/speech-1.bin"] = b"!" + MODEL[1:]
            final = world.download("speech-1")
            self.assertEqual(final["state"], "failed")
            self.assertIn("the download of speech-1 failed its check: its sha256 differs from the "
                          "catalogue's, so it was removed", final["error"])
            listed = world.call("models.list")["models"][0]
            self.assertEqual((listed["installed"], listed["downloaded"]), (False, 0))
            self.assertEqual([p.name for p in (world.paths.models_dir / "speech-1").iterdir()
                              if not p.name.startswith(".")], [])

    def test_an_altered_model_is_refused_and_a_fresh_download_restores_it(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            self.assertEqual(world.download("speech-1")["state"], "done")
            path = store.resolve("speech-1", world.paths)
            path.write_bytes(b"#" + MODEL[1:])
            listed = world.call("models.list")["models"][0]
            self.assertFalse(listed["installed"])
            self.assertIn("sha256 differs", listed["problem"])
            self.assertIsNone(store.resolve("speech-1", world.paths))
            final = world.download("speech-1")
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(store.resolve("speech-1", world.paths), path)
            self.assertEqual(path.read_bytes(), MODEL)

    def test_a_download_longer_than_the_catalogue_says_is_stopped_and_removed(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            world.server.files["/files/speech-1.bin"] = MODEL + b"more"
            final = world.download("speech-1")
            self.assertEqual(final["state"], "failed")
            self.assertIn("longer than the catalogue's size", final["error"])
            self.assertEqual(world.call("models.list")["models"][0]["downloaded"], 0)
            self.assertFalse(store.partial_path(store.entry("speech-1"), world.paths).exists())


class ResumeTests(unittest.TestCase):
    """SAT-7: a download interrupted half way resumes and passes its sha256 check."""

    def setUp(self):
        patch = mock.patch("escuchito_core.models.downloader.RETRY_PAUSES", (0, 0, 0))
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_dropped_connection_is_resumed_within_the_job(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            world.server.cut["/files/speech-1.bin"] = [80_000]
            final = world.download("speech-1")
            self.assertEqual(final["state"], "done", final)
            self.assertEqual([r[2] for r in world.server.requests], [None, "bytes=80000-"])
            self.assertEqual(store.resolve("speech-1", world.paths).read_bytes(), MODEL)

    def test_a_download_that_stopped_half_way_is_resumed_by_the_next_one(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            world.server.cut["/files/speech-1.bin"] = [100_000] * 10  # no progress past half
            final = world.download("speech-1")
            self.assertEqual(final["state"], "failed")
            self.assertIn("download it again to resume", final["error"])
            self.assertEqual(world.call("models.list")["models"][0]["downloaded"], 100_000)
            self.assertFalse(world.call("models.list")["models"][0]["installed"])
            world.server.cut.clear()
            world.server.requests.clear()
            final = world.download("speech-1")
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(world.server.requests, [(f"127.0.0.1:{world.port}", "/files/speech-1.bin",
                                                      "bytes=100000-")])
            self.assertEqual(store.resolve("speech-1", world.paths).read_bytes(), MODEL)

    def test_a_server_that_ignores_the_range_is_read_again_from_the_start(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            world.server.cut["/files/speech-1.bin"] = [50_000]
            world.server.ignore_range.add("/files/speech-1.bin")
            final = world.download("speech-1")
            self.assertEqual(final["state"], "done", final)
            self.assertEqual(store.resolve("speech-1", world.paths).read_bytes(), MODEL)


class HostTests(unittest.TestCase):
    """NFR-5: a download reaches only the catalogue's host and the delivery hosts it lists."""

    def test_a_redirect_to_a_listed_delivery_host_is_followed(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)  # host 127.0.0.1, delivery host localhost
            world.server.redirects["/files/speech-1.bin"] = f"http://localhost:{world.port}/blob/1"
            world.server.files["/blob/1"] = MODEL
            final = world.download("speech-1")
            self.assertEqual(final["state"], "done", final)
            self.assertEqual([r[:2] for r in world.server.requests],
                             [(f"127.0.0.1:{world.port}", "/files/speech-1.bin"),
                              (f"localhost:{world.port}", "/blob/1")])

    def test_a_redirect_to_any_other_host_is_refused_before_it_is_contacted(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL, delivery_hosts=["cdn.invalid"])
            world.server.redirects["/files/speech-1.bin"] = f"http://localhost:{world.port}/blob/1"
            world.server.files["/blob/1"] = MODEL
            final = world.download("speech-1")
            self.assertEqual(final["state"], "failed")
            self.assertIn("localhost, which the catalogue does not list for speech-1", final["error"])
            self.assertEqual([r[1] for r in world.server.requests], ["/files/speech-1.bin"])  # once, no retry
            self.assertFalse(world.call("models.list")["models"][0]["installed"])

    def test_a_redirect_to_plain_http_off_loopback_is_refused(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL, delivery_hosts=["localhost", "cdn.invalid"])
            world.server.redirects["/files/speech-1.bin"] = "http://cdn.invalid/blob/1"
            with mock.patch("socket.create_connection", wraps=__import__("socket").create_connection) as dial:
                final = world.download("speech-1")
            self.assertEqual(final["state"], "failed")
            self.assertIn("plain http", final["error"])
            self.assertEqual([c.args[0][0] for c in dial.call_args_list], ["127.0.0.1"])


class ReclaimTests(unittest.TestCase):
    """Lesson L13, both halves: a partial download is resumed (ResumeTests), and one
    abandoned by a dead job is reclaimed, while one a running download holds is left."""

    EIGHT_DAYS = 8 * 24 * 3600

    def leave_partial(self, world, model_id, size, age, file=None):
        path = world.paths.models_dir / model_id / ((file or f"{model_id}.bin") + ".partial")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(MODEL[:size])
        old = time.time() - age
        os.utime(path, (old, old))
        return path

    def test_an_abandoned_partial_is_removed(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            partial = self.leave_partial(world, "speech-1", 50_000, self.EIGHT_DAYS)
            self.assertEqual(world.call("models.list")["models"][0]["downloaded"], 0)
            self.assertFalse(partial.exists())

    def test_a_partial_a_running_download_holds_is_left_however_old(self):
        with ModelWorld() as world:
            entry = world.offer("speech-1", MODEL)
            partial = self.leave_partial(world, "speech-1", 50_000, self.EIGHT_DAYS)
            with service.hold(entry, world.paths):
                self.assertEqual(world.call("models.list")["models"][0]["downloaded"], 50_000)
            self.assertTrue(partial.exists())

    def test_a_recent_partial_is_kept_for_the_next_download(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            self.leave_partial(world, "speech-1", 50_000, 3600)
            self.assertEqual(world.call("models.list")["models"][0]["downloaded"], 50_000)

    def test_a_partial_of_a_model_no_longer_listed_and_old_leftovers_are_removed(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            gone = self.leave_partial(world, "old-model", 10, 60)
            kept = world.install("speech-1", MODEL)
            leftover = kept.parent / ".model.onnx.abc.extracting"
            leftover.write_bytes(b"x")
            os.utime(leftover, (time.time() - 7200,) * 2)
            fresh = kept.parent / ".checked.json.def"
            fresh.write_bytes(b"{}")
            world.call("models.list")
            self.assertEqual((gone.exists(), leftover.exists(), fresh.exists(), kept.exists()),
                             (False, False, True, True))

    def test_a_staging_folder_left_by_a_dead_extraction_is_removed(self):
        # M4's staging folder, and the old folder set aside while the new one goes in,
        # beside the model's folder; left there only if the process died mid-install.
        with ModelWorld() as world:
            world.offer("seg-1", MODEL)
            models = world.paths.models_dir
            left = [models / ".seg-1~abc123.staging", models / ".seg-1~abc123.old"]
            fresh = models / ".seg-1~def456.staging"
            for folder in left + [fresh]:
                folder.mkdir(parents=True)
                (folder / "model.onnx").write_bytes(b"x")
            for folder in left:
                for path in (folder / "model.onnx", folder):
                    os.utime(path, (time.time() - 7200,) * 2)
            world.call("models.list")
            self.assertEqual([f.exists() for f in left + [fresh]], [False, False, True])


if __name__ == "__main__":
    unittest.main()

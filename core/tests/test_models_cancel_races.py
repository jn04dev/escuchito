"""Cancel and Download agree with what was installed at the end of a download (lane L33,
L06 row 2): the job decides once, after the fetch, whether it was cancelled; a cancel that
comes once the install has begun is refused; and a Download pressed right after a Cancel
starts a new job instead of joining the cancelled one."""
import threading
import unittest
from unittest import mock

from escuchito_core.models import downloader, installer, store

from tests.models_fixtures import ModelWorld

MODEL = bytes(range(256)) * 300


class CancelRaceTest(unittest.TestCase):
    def test_a_cancel_once_the_install_has_begun_is_refused_and_the_job_is_done(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            answers, real_install = [], installer.install

            def install(*args, **kwargs):
                answers.append(world.call("models.cancel", {"id": "speech-1"}))
                return real_install(*args, **kwargs)

            with mock.patch.object(installer, "install", side_effect=install):
                final = world.download("speech-1")
            self.assertEqual(answers, [{"cancelled": False}])
            self.assertEqual(final["state"], "done", final)
            self.assertTrue(store.status("speech-1", world.paths)["installed"])

    def test_a_cancel_during_the_fetch_removes_the_partial_and_installs_nothing(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            real_fetch = downloader.fetch

            def fetch(job, item, stream):
                real_fetch(job, item, stream)  # the whole file has arrived
                world.call("models.cancel", {"id": "speech-1"})

            with mock.patch.object(downloader, "fetch", side_effect=fetch):
                final = world.download("speech-1")
            self.assertEqual(final["state"], "cancelled", final)
            self.assertFalse(store.status("speech-1", world.paths)["installed"])
            self.assertFalse(store.partial_path(store.entry("speech-1"), world.paths).exists())

    def test_a_download_right_after_a_cancel_starts_a_new_job(self):
        with ModelWorld() as world:
            world.offer("speech-1", MODEL)
            release, started, real_fetch, calls = threading.Event(), threading.Event(), downloader.fetch, []

            def fetch(job, item, stream):
                calls.append(job.id)
                if len(calls) == 1:
                    started.set()
                    release.wait(10)  # the first job is still running when Download is pressed again
                    return
                real_fetch(job, item, stream)

            with mock.patch.object(downloader, "fetch", side_effect=fetch):
                first = world.call("models.download", {"id": "speech-1"})["job_id"]
                self.assertTrue(started.wait(10))
                self.assertEqual(world.call("models.cancel", {"id": "speech-1"}), {"cancelled": True})
                second = world.call("models.download", {"id": "speech-1"})["job_id"]
                release.set()
                self.assertNotEqual(second, first)
                self.assertEqual(world.pushes.final(first)["state"], "cancelled")
                self.assertEqual(world.pushes.final(second)["state"], "done")
            self.assertTrue(store.status("speech-1", world.paths)["installed"])


if __name__ == "__main__":
    unittest.main()

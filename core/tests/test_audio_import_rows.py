"""An import is finished once its copy is kept, or expired after a conversion that failed for good (lane L09, A4, A7).

At each worker start with a watch folder set, the frozen watcher
(``pipeline.ingest.WatchIngest.reconcile``) takes every ingest row still ``queued`` or
``copied`` for an import cut short, and repairs it from the app's copy in ``staging/``
or from the original. The keep step removes that copy once the checked ``.m4a`` is
recorded (AUD-2, AUD-9), and expiry removes it for an import whose conversion failed
for good (AUD-5). After either, the next start must not copy the import back into
``staging/``, nor call it an error (the CR gate's finding 1, written here from its report).
"""
import shutil
import unittest
from datetime import datetime, timedelta
from unittest import mock

from tests._audio_home import AudioHome, speech_wav
from tests.test_audio_crash import Crash
from tests.test_audio_sat8 import OneLineBackend, audio_left
from escuchito_core import audio_store
from escuchito_core.audio_store import convert, expire, guards
from escuchito_core.pipeline.decode import DecodingFolderSource
from escuchito_core.pipeline.ingest import PriorityWorkQueue, WatchIngest
from escuchito_core.worker import WorkerCoordinator


class FinishedImportTests(unittest.TestCase):
    def setUp(self):
        self.home = AudioHome(self)
        self.watch = self.home.root / "watch"
        self.watch.mkdir()
        shutil.copyfile(speech_wav(60), self.watch / "dropped.wav")
        self.watcher(self.watch).ingest_path("dropped.wav")
        self.worker = WorkerCoordinator(self.home.conn, self.home.paths, OneLineBackend())

    def watcher(self, folder):
        return WatchIngest(self.home.conn, PriorityWorkQueue(),
                           DecodingFolderSource(folder, self.home.paths.staging_dir))

    def repair_errors(self):
        return self.home.conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind = 'ingest_repair_errored'").fetchone()[0]

    def import_status(self):
        return self.home.conn.execute("SELECT status FROM ingest_files").fetchone()[0]

    def test_a_kept_import_is_not_copied_again_at_the_next_start(self):
        self.worker.tick()
        self.assertEqual(audio_left(self.home), [])   # kept, and its copy removed

        reenqueued = self.watcher(self.watch).reconcile()   # the next worker start

        self.assertEqual(reenqueued, [])
        self.assertEqual(audio_left(self.home), [])

    def test_a_kept_import_whose_original_is_elsewhere_is_no_error_at_the_next_start(self):
        self.worker.tick()
        elsewhere = self.home.root / "another-watch-folder"
        elsewhere.mkdir()

        self.watcher(elsewhere).reconcile()

        self.assertEqual(self.repair_errors(), 0)
        self.assertNotEqual(self.import_status(), "error")

    def test_an_import_whose_audio_could_not_be_kept_is_not_copied_again_once_expired(self):
        with mock.patch.object(convert, "AFCONVERT", ("/usr/bin/false",)):
            for _ in range(convert.KEEP_TRIES + 1):
                self.worker.tick()
        created = self.home.conn.execute("SELECT created_at FROM sessions").fetchone()[0]
        expire.expire(self.home.conn, self.home.paths, self.home.settings,
                      datetime.fromisoformat(created) + timedelta(days=31))
        self.assertEqual(audio_left(self.home), [])   # the copy went with the expiry

        reenqueued = self.watcher(self.watch).reconcile()

        self.assertEqual(reenqueued, [])
        self.assertEqual(audio_left(self.home), [])

    # -- kept inside the watcher's start-up pass (A7) --------------------------------------
    # The rg1 gate's interleaving at a worker start: the watcher reads the import's row
    # while it is ``copied``, and the keep step keeps the import before the watcher reaches
    # that row. The watcher then finds the copy gone, copies it back from the original and
    # sets the row ``copied`` again (frozen ``pipeline/ingest.py``). The next removal of
    # that copy, by the start-up clean-up or by expiry, must release the row first.

    def keep_inside_the_watchers_start_up_pass(self):
        with mock.patch.object(convert, "keep_one", lambda ctx: 0):
            self.worker.tick()   # transcribed and published, not kept yet
        reconcile_row = WatchIngest._reconcile_row

        def kept_first(watcher, row):
            self.worker.tick()   # the keep step, between the watcher's read and this row
            return reconcile_row(watcher, row)
        with mock.patch.object(WatchIngest, "_reconcile_row", kept_first):
            self.watcher(self.watch).reconcile()
        state = self.home.conn.execute("SELECT kept_audio_state FROM segments").fetchone()[0]
        self.assertEqual((state, self.import_status(), len(audio_left(self.home))),
                         ("kept", "copied", 1))

    def test_an_import_kept_inside_the_watchers_pass_is_released_by_the_next_starts_clean_up(self):
        self.keep_inside_the_watchers_start_up_pass()

        WorkerCoordinator(self.home.conn, self.home.paths, OneLineBackend()).tick()   # next start
        reenqueued = self.watcher(self.watch).reconcile()

        self.assertEqual(self.import_status(), "processed")
        self.assertEqual(reenqueued, [])
        self.assertEqual(audio_left(self.home), [])

    def expire_31_days_on(self):
        created = self.home.conn.execute("SELECT created_at FROM sessions").fetchone()[0]
        expire.expire(self.home.conn, self.home.paths, self.home.settings,
                      datetime.fromisoformat(created) + timedelta(days=31))

    def test_an_import_kept_inside_the_watchers_pass_is_released_by_its_expiry(self):
        self.keep_inside_the_watchers_start_up_pass()

        self.expire_31_days_on()   # before any worker start removes the copy
        reenqueued = self.watcher(self.watch).reconcile()

        self.assertEqual(self.import_status(), "processed")
        self.assertEqual(reenqueued, [])
        self.assertEqual(audio_left(self.home), [])

    def test_the_next_starts_clean_up_releases_the_import_before_its_copy_goes(self):
        self.keep_inside_the_watchers_start_up_pass()

        with mock.patch.object(guards, "remove_source", side_effect=Crash()), \
                self.assertRaises(Crash):   # the process dies as the copy goes
            audio_store.reconcile_step(self.home.reconcile_ctx(first_tick=True))

        self.assertEqual(self.import_status(), "processed")
        self.assertEqual(len(audio_left(self.home)), 1)

    def test_expiry_releases_the_import_before_its_copy_goes(self):
        self.keep_inside_the_watchers_start_up_pass()

        with mock.patch.object(guards, "remove_source", side_effect=Crash()), \
                self.assertRaises(Crash):
            self.expire_31_days_on()

        self.assertEqual(self.import_status(), "processed")
        self.assertEqual(len(audio_left(self.home)), 1)


if __name__ == "__main__":
    unittest.main()

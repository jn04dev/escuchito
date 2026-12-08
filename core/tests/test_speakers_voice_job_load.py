"""The voiceprint step while it loads its model (ruling F1-R): the unit is recorded as
under way before the model loads, so a worker that dies inside the load is counted at the
next start as a death inside the unit is (SPK-1, PD-4); a load that fails in Python, or
finds no model, holds the work back and leaves nothing to count. ``SystemExit`` raised
from the load stands for the worker dying in the model's native constructor."""
import json
import unittest
from unittest import mock

from escuchito_core.asr import attempts
from escuchito_core.speakers import voice_failures, voice_job, voiceprints

from tests._voices_fakes import VoiceJobTestCase


class LoadTests(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)
        self.sid, (self.one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})

    def count(self) -> int:
        """The recording's failures in a row, as the step keeps them in ``meta``."""
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (voice_failures.STATE,)).fetchone()
        entry = json.loads(row[0])["failures"].get(str(self.sid)) if row else None
        return entry["n"] if entry else 0

    def die_while_loading(self):
        """The worker dies inside the model's constructor."""
        def die(paths):
            raise SystemExit("the worker died while the model loaded")
        self.embedder.load = die
        try:
            with self.assertRaises(SystemExit):
                self.step()
        finally:
            del self.embedder.load

    def test_a_death_while_the_model_loads_counts_against_the_unit_until_it_is_passed_over(self):
        self.die_while_loading()
        self.step(first_tick=True)   # the worker's start
        self.assertEqual(self.count(), 1, "the death inside the load was not counted")
        self.die_while_loading()   # still due: tried again, and the worker dies again
        self.step(first_tick=True)
        self.assertEqual(self.count(), attempts.FAIL_AT)
        self.assertEqual(self.run_steps(), 0)   # passed over: no longer due
        self.assertEqual((self.embedder.loads, self.prints()), (0, []))
        self.assertEqual(self.store.status(self.sid), ("ready", 0))   # the speaker job's count untouched
        self.assertEqual(self.step(first_tick=True), 0)   # nothing is left running to count

    def test_a_python_error_from_the_load_counts_nothing_holds_and_leaves_nothing_running(self):
        loads = []

        def broken(paths):
            loads.append(1)
            raise RuntimeError("the model file is damaged")
        self.embedder.load = broken
        clock = [1000.0]
        with mock.patch.object(voice_job.time, "monotonic", lambda: clock[0]):
            with self.assertLogs("escuchito_core.speakers.voice_job", "ERROR"):
                self.assertEqual(self.step(), 0)
            self.assertEqual(self.step(first_tick=True), 0, "the unit was left recorded as under way")
            self.assertEqual(self.count(), 0)
            self.assertEqual((self.step(), len(loads)), (0, 1))   # held: not loaded again at once
            clock[0] += voice_job.SETUP_RETRY_S
            del self.embedder.load   # mended
            self.assertEqual(self.run_steps(), 1)
        self.assertEqual(len(self.prints()), 1)

    def test_with_the_model_not_installed_nothing_is_written_counted_or_left_running(self):
        self.embedder.present = False
        before = self.conn.total_changes
        for _ in range(3):   # a tick a second while the model is missing
            self.assertEqual(self.step(), 0)
        self.assertEqual(self.conn.total_changes, before, "the waiting step wrote to the store")
        self.assertEqual(self.step(first_tick=True), 0)
        self.assertEqual(self.count(), 0)
        self.embedder.present = True
        self.assertEqual(self.run_steps(), 1)

    def test_a_model_gone_between_the_check_and_the_load_leaves_nothing_running(self):
        self.embedder.load = lambda paths: False   # installed when looked at, gone at the load
        self.assertEqual(self.step(), 0)
        self.assertEqual(self.step(first_tick=True), 0, "the unit was left recorded as under way")
        self.assertEqual(self.count(), 0)
        del self.embedder.load
        self.assertEqual(self.run_steps(), 1)

    def test_a_temporary_folder_that_cannot_be_cleared_leaves_nothing_running_and_did_no_work(self):
        (self.paths.home / voice_job.TEMP_DIR / "left").mkdir(parents=True)
        clock = [1000.0]
        with mock.patch.object(voice_job.time, "monotonic", lambda: clock[0]):
            with mock.patch.object(voice_job.shutil, "rmtree", side_effect=PermissionError("in use")), \
                    self.assertLogs("escuchito_core.speakers.voice_job", "ERROR"):
                self.assertEqual(self.step(), 0, "a pass that ran no unit says it did work")   # row 16
            self.assertFalse(self.embedder.loaded)
            self.assertEqual(self.step(first_tick=True), 0, "the unit was left recorded as under way")
            self.assertEqual(self.count(), 0)
            clock[0] += voice_job.SETUP_RETRY_S   # mended
            self.assertEqual(self.run_steps(), 1)
        self.assertEqual(len(self.prints()), 1)

    def test_a_stop_the_app_made_while_the_model_loads_is_not_counted(self):
        """PD-4, with lane L04's marker: the app writes it, then stops the worker."""
        for _ in range(attempts.FAIL_AT):   # as many quits as would pass the unit over
            attempts.mark_deliberate_stop(self.paths)
            self.die_while_loading()
            self.assertEqual(self.step(first_tick=True), 1)   # found cut short ...
            self.assertEqual(self.count(), 0)                  # ... and not counted
            attempts.clear_stop_marker(self.paths)   # as the worker does after its first pass
        self.assertEqual(self.store.status(self.sid), ("ready", 0))   # the speaker job's count untouched
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual(len(self.prints()), 1)


class InstalledTests(VoiceJobTestCase):
    def test_the_real_model_is_installed_only_when_the_model_store_finds_it(self):
        embedder = voiceprints.Embedder()
        self.assertFalse(embedder.installed(self.paths))   # an empty home
        found = self.root / "campplus.onnx"
        with mock.patch("escuchito_core.models.store.resolve",
                        side_effect=lambda model_id, paths: found if model_id == embedder.model_id else None):
            self.assertTrue(embedder.installed(self.paths))
        self.assertFalse(embedder.loaded)   # looking loads nothing


if __name__ == "__main__":
    unittest.main()

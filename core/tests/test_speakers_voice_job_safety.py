"""The voiceprint step under change and failure: an edit or the switch turned off while
a recording is read, a stop, the step's turn after transcription and labelling, the
model not installed, crash counting (as SPK-1 counts the speaker job), and the clean-up."""
import json
from pathlib import Path
import unittest
from unittest import mock

from escuchito_core.asr import attempts
from escuchito_core.settings import Settings, save_settings
from escuchito_core.speakers import heard, voice_failures, voice_job

from tests._voices_fakes import VoiceJobTestCase


class Hooked:
    """Runs ``fn`` once, the first time the embedder reads speech: in the middle of a unit."""

    def __init__(self, embedder, fn):
        self.fn, self.real, self.done = fn, embedder.vec, False
        embedder.vec = self

    def __call__(self, samples):
        if not self.done:
            self.done = True
            self.fn()
        return self.real(samples)


def failures(case) -> dict:
    """The step's failure counts in ``meta``: none while it has written no state."""
    row = case.conn.execute("SELECT value FROM meta WHERE key = ?", (voice_failures.STATE,)).fetchone()
    return json.loads(row[0])["failures"] if row else {}


class OnLoad:
    """Runs ``fn`` once, while the step loads its model: after the unit chose its speakers
    and before it reads the recording."""

    def __init__(self, embedder, fn):
        self.fn, self.real, self.done = fn, embedder.load, False
        embedder.load = self

    def __call__(self, paths):
        if not self.done:
            self.done = True
            self.fn()
        return self.real(paths)


class ChangeMeanwhileTests(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)
        self.sid, (self.one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})

    def test_an_edit_while_the_recording_is_read_wins_and_the_work_is_done_again(self):
        def rename():   # the app, on its own connection, while the worker reads
            self.call("speakers.name", {"speaker_id": self.one, "name": "Person B"})
        Hooked(self.embedder, rename)
        self.assertEqual(self.step(), 1)
        self.assertEqual(self.prints(), [])
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual([p["person_id"] for p in self.prints()], [self.speaker(self.one)["person_id"]])

    def test_a_name_removed_after_the_unit_chose_the_speaker_gives_the_old_person_nothing(self):
        a = self.speaker(self.one)["person_id"]
        OnLoad(self.embedder, lambda: self.call("speakers.unname", {"speaker_id": self.one}))
        self.run_steps()
        self.assertNotIn(a, [p["person_id"] for p in self.prints()])
        self.assertEqual(self.suggestions(), [])   # its own voice is not offered the old name

    def test_a_name_changed_after_the_unit_chose_the_speaker_gives_the_new_person_its_voiceprint(self):
        a = self.speaker(self.one)["person_id"]
        OnLoad(self.embedder, lambda: self.call("speakers.name", {"speaker_id": self.one, "name": "Person B"}))
        self.assertEqual(self.step(), 1)
        self.assertEqual(self.prints(), [])   # nothing for the old person; the speaker is due again
        self.run_steps()
        b = self.speaker(self.one)["person_id"]
        self.assertEqual([p["person_id"] for p in self.prints()], [b])
        self.assertNotEqual(a, b)
        self.assertEqual(self.suggestions(), [])

    def test_the_switch_turned_off_while_the_recording_is_read_stores_nothing(self):
        Hooked(self.embedder, lambda: save_settings(self.paths.home, Settings(suggest_names=False)))
        self.step()
        self.assertEqual(self.prints(), [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'speakers.voice.%'")
                         .fetchone()[0], 0)

    def test_a_stop_stores_nothing_counts_nothing_and_the_work_waits(self):
        Hooked(self.embedder, self.stop.set)
        self.assertEqual(self.step(), 1)
        self.assertEqual(self.prints(), [])
        self.assertFalse(self.embedder.loaded)
        self.stop.clear()
        self.assertEqual(self.step(first_tick=True), 0)   # nothing was left running
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual(len(self.prints()), 1)


class TurnTests(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)
        self.sid, (self.one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})

    def test_nothing_runs_while_a_segment_waits_or_a_speaker_job_waits_or_runs(self):
        self.embedder.loaded = True
        self.assertEqual(self.step(waiting=True), 0)
        self.assertFalse(self.embedder.loaded)
        other = self.store.recording([(30.0, [(0, 30, 0)])], kept_state="expired")
        for status in ("pending", "running"):
            self.conn.execute("UPDATE sessions SET speakers_status = ? WHERE id = ?", (status, other))
            self.assertEqual(self.step(), 0)
        self.assertEqual((self.prints(), self.embedder.loads), ([], 0))
        self.conn.execute("UPDATE sessions SET speakers_status = 'ready' WHERE id = ?", (other,))
        self.assertEqual(self.step(), 1)

    def test_with_the_model_not_installed_the_work_waits(self):
        self.embedder.present = False
        self.assertEqual(self.step(), 0)
        self.assertEqual(self.prints(), [])
        self.embedder.present = True
        self.assertEqual(self.step(), 1)
        self.assertEqual(len(self.prints()), 1)

    def test_a_model_that_fails_to_load_is_tried_again_after_a_while_not_at_every_tick(self):
        loads = []

        def broken(paths):
            loads.append(1)
            raise RuntimeError("the model file is damaged")
        self.embedder.load = broken
        clock = [1000.0]
        with mock.patch.object(voice_job.time, "monotonic", lambda: clock[0]):
            with self.assertLogs("escuchito_core.speakers.voice_job", "ERROR"):
                self.assertEqual(self.step(), 0)
            for _ in range(5):
                self.assertEqual(self.step(), 0)
            self.assertEqual(len(loads), 1)
            clock[0] += voice_job.SETUP_RETRY_S
            del self.embedder.load   # mended
            self.assertEqual(self.step(), 1)
        self.assertEqual(len(self.prints()), 1)

    def test_the_model_is_released_when_there_is_no_work(self):
        self.run_steps()
        self.assertEqual((self.embedder.loads, self.embedder.releases, self.embedder.loaded), (1, 1, False))


class OwnFolderTests(VoiceJobTestCase):
    def test_a_link_in_place_of_the_temporary_folder_takes_no_audio_out_and_fails_no_recording(self):
        self.switch(True)
        _sid, (one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        outside = self.root / "elsewhere"
        outside.mkdir()
        link = self.paths.home / voice_job.TEMP_DIR
        link.symlink_to(outside, target_is_directory=True)
        clock = [1000.0]
        with mock.patch.object(voice_job.time, "monotonic", lambda: clock[0]):
            with self.assertLogs("escuchito_core.speakers.voice_job", "ERROR"):
                self.step()
            for _ in range(3):
                self.assertEqual(self.step(), 0)   # held off, not failing recording after recording
            self.assertEqual(list(outside.iterdir()), [])
            self.assertTrue(link.is_symlink())
            self.assertEqual(self.prints(), [])
            self.assertEqual(failures(self), {})
            link.unlink()   # mended
            clock[0] += voice_job.SETUP_RETRY_S
            self.assertEqual(self.run_steps(), 1)
        self.assertEqual(len(self.prints()), 1)


class LeftFolderTests(VoiceJobTestCase):
    """Ruling P4: a folder a failed clean-up left in the step's temporary folder is the
    step's own: it is removed before the next unit and counts against no recording."""

    def setUp(self):
        super().setUp()
        self.switch(True)
        self.sid, (one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        self.left = self.paths.home / voice_job.TEMP_DIR / str(self.sid)
        self.left.mkdir(parents=True)
        (self.left / "speaker-1.wav").write_bytes(b"RIFF")

    def test_it_is_removed_and_the_unit_runs(self):
        self.assertEqual(self.step(), 1)
        self.assertEqual(len(self.prints()), 1)
        self.assertEqual(failures(self), {})
        self.assertFalse((self.paths.home / voice_job.TEMP_DIR).exists())

    def test_one_that_cannot_be_removed_holds_the_step_back_and_fails_no_recording(self):
        clock = [1000.0]
        with mock.patch.object(voice_job.time, "monotonic", lambda: clock[0]):
            with mock.patch.object(voice_job.shutil, "rmtree", side_effect=PermissionError("in use")), \
                    self.assertLogs("escuchito_core.speakers.voice_job", "ERROR"):
                self.step()
            self.assertEqual(self.step(), 0)   # held off, not failing recording after recording
            self.assertEqual((self.prints(), failures(self)), ([], {}))
            clock[0] += voice_job.SETUP_RETRY_S   # mended
            self.assertEqual(self.run_steps(), 1)
        self.assertEqual(len(self.prints()), 1)


class CrashTests(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)
        self.sid, (self.one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})

    def crash(self):
        """A unit cut short by a native crash: the worker dies after marking it running."""
        def die():
            raise SystemExit("the worker died")
        Hooked(self.embedder, die)
        with self.assertRaises(SystemExit):
            self.step()
        self.embedder.vec = type(self.embedder).vec.__get__(self.embedder)

    def test_a_unit_cut_short_twice_is_passed_over(self):
        self.crash()
        (self.paths.home / voice_job.TEMP_DIR / "left").mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.step(first_tick=True), 1)
        self.assertFalse((self.paths.home / voice_job.TEMP_DIR).exists())
        self.crash()
        self.assertEqual(self.step(first_tick=True), 1)
        self.assertEqual(self.store.status(self.sid), ("ready", 0))   # PD-4's check counted nothing there
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual(self.prints(), [])
        self.assertEqual(self.step(first_tick=True), 0)   # nothing is left running to count

    def test_a_unit_cut_short_by_a_stop_the_app_made_is_not_counted(self):
        """PD-4: before the app stops the worker on purpose it writes a marker, read through
        ``asr.attempts`` (lane L04's real marker since the rebase onto main)."""
        for _ in range(2):   # two quits while the same recording is read
            self.crash()
            attempts.mark_deliberate_stop(self.paths)
            self.assertTrue((Path(self.paths.locks_dir) / attempts.STOP_MARKER).exists())
            self.assertEqual(self.step(first_tick=True), 1)
        self.assertEqual(self.store.status(self.sid), ("ready", 0))   # the speaker job's count untouched
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual(len(self.prints()), 1)

    def test_one_crash_is_tried_again(self):
        self.crash()
        self.step(first_tick=True)
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual(len(self.prints()), 1)

    def test_a_unit_that_raises_twice_is_passed_over_and_others_go_on(self):
        _other, (two,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": two, "name": "Person B"})
        first = self.conn.execute("SELECT id FROM segments WHERE session_id = ?", (self.sid,)).fetchone()[0]
        self.conn.execute("UPDATE segments SET kept_audio_path = ? WHERE id = ?",
                          (str(self.paths.kept_dir / "missing.m4a"), first))
        with self.assertLogs("escuchito_core.speakers.voice_job", "ERROR"):
            self.run_steps()
        self.assertEqual([p["source_speaker_id"] for p in self.prints()], [two])


class FailureCountTests(VoiceJobTestCase):
    """Ruling P4: a recording's count follows its unit of work. A unit that failed
    ``attempts.FAIL_AT`` times in a row is passed over; a new naming, a new stored voiceprint
    or an edit of the recording makes a new unit, due again; a unit that runs to its end
    ends the count. Speaker 1 is named, speaker 2 is checked against Person X's voiceprint."""

    def setUp(self):
        super().setUp()
        self.switch(True)
        _gone, (x,) = self.labelled([(3, [(0, 40)])])   # its audio expired: no work of its own
        self.stored_print(self.call("speakers.name", {"speaker_id": x, "name": "Person X"})["person_id"], x, voice=3)
        self.sid, (self.one, self.two) = self.labelled([[(0, 40)], [(40, 80)]], kept=True)
        self.a = self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})["person_id"]

    def break_units(self, times=1):
        """Units that raise (a passing decode fault, say): each counts against its recording."""
        for _ in range(times):
            def fault():
                raise RuntimeError("a passing fault")
            Hooked(self.embedder, fault)
            with self.assertLogs("escuchito_core.speakers.voice_job", "ERROR"):
                self.assertEqual(self.step(), 1)
            self.embedder.vec = type(self.embedder).vec.__get__(self.embedder)

    def taken_from(self):
        return sorted(p["source_speaker_id"] for p in self.prints() if p["source_session_id"] == self.sid)

    def test_a_new_naming_makes_a_recording_passed_over_due_again(self):
        self.break_units(2)
        self.assertEqual(self.run_steps(), 0)   # passed over
        self.call("speakers.name", {"speaker_id": self.two, "name": "Person B"})
        self.break_units()   # the new unit's first failure: tried again
        self.assertGreater(self.run_steps(), 0)
        self.assertEqual(self.taken_from(), [self.one, self.two])

    def test_a_new_stored_voiceprint_makes_a_recording_passed_over_due_again(self):
        self.break_units(2)
        self.assertEqual(self.run_steps(), 0)
        _other, (three,) = self.labelled([(2, [(0, 40)])], kept=True)
        self.call("speakers.name", {"speaker_id": three, "name": "Person C"})
        self.run_steps()   # Person C's voiceprint; then this recording's work, against it too
        self.assertEqual(self.taken_from(), [self.one])

    def test_an_edit_of_its_turns_makes_a_recording_passed_over_due_again(self):
        self.break_units(2)
        self.assertEqual(self.run_steps(), 0)
        self.call("speakers.move_turn", {"session_id": self.sid, "speaker_id": self.two, "start_s": 70,
                                         "end_s": 80, "to_speaker_id": self.one})   # 30 s left: checked still
        self.assertGreater(self.run_steps(), 0)
        self.assertEqual(self.taken_from(), [self.one])

    def test_a_unit_that_runs_to_its_end_ends_its_count(self):
        self.break_units()
        self.run_steps()   # tried again: Person A's voiceprint
        self.call("speakers.unname", {"speaker_id": self.one})
        self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})   # the same unit as before
        heard.drop_recording(self.conn, self.sid)   # and its voices to be heard again
        self.break_units()
        self.run_steps()
        self.assertEqual(self.taken_from(), [self.one])
        self.assertIn(self.a, [p["person_id"] for p in self.prints()])


if __name__ == "__main__":
    unittest.main()

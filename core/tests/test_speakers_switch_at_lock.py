"""The switch turned off while the worker's step waits for the store's write lock (SPK-9:
while ``suggest_names`` is off the app MUST NOT store a new voiceprint and MUST NOT
compare voices across recordings; final 4 adversarial gate, ADV4-1; ruling ADV4-R).

The step hears a recording's speakers, then stores what it found in one write
transaction. Another writer (the app, the drain) can hold the store's write lock when the
step asks for it, and the user can turn the switch off while it waits. ``AtTheLock`` turns
the switch off at that moment: on the worker's connection, at the first ``BEGIN
IMMEDIATE`` after the unit has heard its speakers. The real step runs on a real store,
with the tone embedder of ``tests._voices_fakes``."""
import threading
import time
import unittest
from unittest import mock

from escuchito_core import app_service
from escuchito_core.app_service import AppService
from escuchito_core.settings import Settings, load_settings, save_settings
from escuchito_core.speakers import suggest

from tests._voices_fakes import VoiceJobTestCase


class AtTheLock:
    """Runs ``fn`` once, when the worker's connection begins its first write transaction
    after the step has heard a speaker (``between_units``, which the step calls after each
    speaker it hears): the moment the step asks for the write lock to store its work."""

    def __init__(self, case, fn):
        self.fn, self.armed, self.fired = fn, False, False
        case.conn.set_trace_callback(self)
        case.addCleanup(case.conn.set_trace_callback, None)

    def arm(self):
        self.armed = True

    def __call__(self, sql):
        if self.armed and not self.fired and sql.strip().upper().startswith("BEGIN IMMEDIATE"):
            self.fired = True
            self.fn()


class SwitchOffAtTheLockTests(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)
        self.compared = []
        real = suggest.similarity

        def spy(a, b):   # every comparison of two voices goes through it (``suggest``)
            self.compared.append(1)
            return real(a, b)
        self.enterContext(mock.patch.object(suggest, "similarity", spy))

    def off(self):
        """The user turns the switch off: Settings writes ``settings.json``."""
        save_settings(self.paths.home, Settings(suggest_names=False))

    def step_with_the_switch_turned_off_at_the_lock(self) -> int:
        hook = AtTheLock(self, self.off)
        done = self.step(between_units=hook.arm)
        self.assertTrue(hook.fired, "the step never asked for the write lock after hearing a speaker")
        return done

    def person_with_a_voiceprint(self) -> int:
        """Person A, named in a first recording, with a voiceprint stored from it."""
        _sid, (source,) = self.labelled([[(0, 40)]], kept=True)
        a = self.call("speakers.name", {"speaker_id": source, "name": "Person A"})["person_id"]
        self.stored_print(a, source)
        return a

    def test_a_named_speaker_gets_no_voiceprint(self):
        _sid, (one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        self.step_with_the_switch_turned_off_at_the_lock()
        self.assertEqual(self.prints(), [], "a voiceprint was stored after the switch went off")

    def test_an_unnamed_speaker_is_compared_with_nobody_and_offered_nobody(self):
        self.person_with_a_voiceprint()
        self.labelled([[(0, 40)]], kept=True)   # the same voice, unnamed, in a second recording
        self.step_with_the_switch_turned_off_at_the_lock()
        self.assertEqual(self.compared, [], "voices were compared after the switch went off")
        self.assertEqual(self.suggestions(), [], "a name was offered after the switch went off")

    def recording_with_both(self) -> tuple:
        """A second recording: Person A's voice unnamed, and Person B named with no voiceprint."""
        _sid, (same, named) = self.labelled([[(0, 40)], (1, [(40, 80)])], kept=True)
        self.call("speakers.name", {"speaker_id": named, "name": "Person B"})
        return same, named

    def assert_both_done(self, a, same, named, source):
        self.assertEqual(sorted(p["source_speaker_id"] for p in self.prints()), sorted([source, named]))
        self.assertEqual(self.suggestions(), [(same, a, "offered")])

    def test_with_both_nothing_is_marked_done_so_the_work_is_done_when_the_switch_is_on_again(self):
        a = self.person_with_a_voiceprint()
        before = self.prints()
        same, named = self.recording_with_both()
        self.step_with_the_switch_turned_off_at_the_lock()
        self.assertEqual(self.prints(), before, "a voiceprint was stored after the switch went off")
        self.assertEqual((self.compared, self.suggestions()), ([], []))
        self.switch(True)
        self.run_steps()
        self.assert_both_done(a, same, named, before[0]["source_speaker_id"])

    # The guards: today's behaviour, with the switch turned off before the step stores, and
    # with the switch left on.

    def test_turned_off_while_the_recording_is_read_nothing_is_stored_compared_or_offered(self):
        a = self.person_with_a_voiceprint()
        before = self.prints()
        same, named = self.recording_with_both()
        self.step(between_units=self.off)   # off after the first speaker is heard
        self.assertEqual((self.prints(), self.compared, self.suggestions()), (before, [], []))
        self.switch(True)
        self.run_steps()
        self.assert_both_done(a, same, named, before[0]["source_speaker_id"])

    def test_left_on_the_step_stores_compares_and_offers_in_one_pass(self):
        a = self.person_with_a_voiceprint()
        before = self.prints()
        same, named = self.recording_with_both()
        hook = AtTheLock(self, lambda: None)
        self.assertEqual(self.step(between_units=hook.arm), 1)
        self.assertTrue(hook.fired)
        self.assertTrue(self.compared, "the spy saw no comparison with the switch on")
        self.assert_both_done(a, same, named, before[0]["source_speaker_id"])
        self.assertEqual(self.run_steps(), 0)


class TurningTheSwitchOffWaitsForTheStepTests(VoiceJobTestCase):
    """Ruling ADV4-R (2): once Settings has returned from turning the switch off, no
    transaction of the step acts on the switch it read on before. The app's real
    ``settings.set`` runs on its own thread and its own connections: while the step holds
    the store's write lock having read the switch on, and as the step asks for that lock."""

    def setUp(self):
        super().setUp()
        self.switch(True)
        self.app = AppService(home=self.paths.home, transcripts_dir=self.paths.transcripts_dir,
                              popen_factory=mock.Mock(),
                              settings=Settings(suggest_names=True, transcripts_dir=str(self.paths.transcripts_dir)))

    def test_it_returns_only_after_the_step_that_read_the_switch_on_has_committed(self):
        _sid, (one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        events = []

        def off():
            self.app._settings_set({"values": {"suggest_names": False}})
            events.append("switch-off returned")
        thread = threading.Thread(target=off, daemon=True)

        def trace(sql):
            if sql.startswith("INSERT INTO voiceprints") and thread.ident is None:
                thread.start()   # the user turns the switch off while the step stores
                thread.join(3.0)
            elif sql.strip().upper() == "COMMIT" and thread.ident is not None and "step committed" not in events:
                events.append("step committed")
        self.conn.set_trace_callback(trace)
        self.addCleanup(self.conn.set_trace_callback, None)
        self.assertEqual(self.step(), 1)
        thread.join(60.0)
        self.assertEqual(events, ["step committed", "switch-off returned"],
                         "the switch-off returned while a step that had read it on could still store")
        self.assertEqual(len(self.prints()), 1)   # stored before the switch-off returned
        self.assertFalse(self.app.settings.suggest_names)
        self.assertFalse(load_settings(self.paths.home).suggest_names)

    def test_a_step_that_asks_for_the_lock_while_the_switch_off_is_written_stores_nothing(self):
        _sid, (one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        writing, seen = threading.Event(), []
        real_save = app_service.save_settings

        def slow_save(home, settings):   # the file takes a second to write
            writing.set()
            time.sleep(1.0)
            return real_save(home, settings)
        self.enterContext(mock.patch.object(app_service, "save_settings", slow_save))
        thread = threading.Thread(target=self.app._settings_set, args=({"values": {"suggest_names": False}},),
                                  daemon=True)

        def turn_off():   # the user turns the switch off as the step asks for the lock
            thread.start()
            seen.append(writing.wait(30.0))
        hook = AtTheLock(self, turn_off)
        self.assertEqual(self.step(between_units=hook.arm), 1)
        thread.join(60.0)
        self.assertEqual((hook.fired, seen), (True, [True]))
        self.assertEqual(self.prints(), [], "a step that asked for the lock while the switch-off was "
                                            "being written read it on and stored a voiceprint")


if __name__ == "__main__":
    unittest.main()

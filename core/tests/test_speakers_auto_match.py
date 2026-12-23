"""Auto-matching a voice to a person (v1.3, ``speakers.auto_match``): the rule's gates, and
the voiceprint step, the edits and the reader on a real store, the kept audio decoded by
the real ``afconvert`` and a tone embedder that tells the stand-in voices apart.

What must hold: off by default; on, a voice is named by itself only when every gate
passes; an auto-matched voice never adds a voiceprint to its person (no drift) until the
user keeps it; Undo (and removing the name any other way) is remembered, so the step never
puts the name back; the one-step Undo reverts either answer."""
import json
import unittest

from escuchito_core.library import body
from escuchito_core.settings import Settings, save_settings, validate
from escuchito_core.speakers import auto_match, constants, people, profile, voice_job, voiceprints

from tests._voices_fakes import VoiceJobTestCase
from tests.test_speakers_voice_job_safety import OnLoad


def match(score=0.95, margin=0.5, sessions=3, runner_up=2, person=1):
    return profile.Match(person, score, margin, runner_up, None if runner_up is None else score - margin,
                         score, sessions, sessions, sessions)


def judge(m=None, **kw):
    args = {"talk_s": 120.0, "speech_s": 60.0, "rejected": False, "named_here": False, **kw}
    return auto_match.judge(m or match(), **args)


class RuleTests(unittest.TestCase):
    def test_the_measured_values(self):
        self.assertEqual((constants.AUTO_MIN_SCORE, constants.AUTO_MIN_MARGIN, constants.AUTO_MIN_SESSIONS,
                          constants.AUTO_MIN_TALK_S, constants.AUTO_MIN_SPEECH_S), (0.88, 0.15, 3, 60.0, 30.0))
        self.assertEqual((constants.AUTO_MIN_SCORE_MATURE, constants.MATURE_RECORDINGS), (0.86, 10))

    def test_the_score_needed_and_how_well_the_voice_is_known_are_weighed_together(self):
        self.assertEqual([auto_match.maturity(n) for n in (0, 1, 2, 3, 9, 10, 40)],
                         ["new", "new", "new", "growing", "growing", "mature", "mature"])
        for score, sessions, named in ((0.99, 1, False), (0.99, 2, False), (0.87, 9, False), (0.88, 9, True),
                                       (0.87, 10, True), (0.86, 10, True), (0.859, 10, False)):
            with self.subTest(score=score, sessions=sessions):
                self.assertIs(judge(match(score=score, sessions=sessions)).auto, named)
        # A mature profile lowers the score alone: every other gate stays.
        self.assertEqual(judge(match(score=0.87, sessions=10, margin=0.14)).failed, ("margin",))

    def test_every_gate_passing_is_an_auto_match(self):
        self.assertEqual(judge(), auto_match.Verdict(True, ()))

    def test_each_gate_fails_by_its_own_name(self):
        cases = {
            "score": judge(match(score=0.879)),
            "margin": judge(match(margin=0.149)),
            "sessions": judge(match(sessions=2)),
            "talk": judge(talk_s=59.9),
            "speech": judge(speech_s=29.9),
            "rejected": judge(rejected=True),
            "named_here": judge(named_here=True),
        }
        for gate, verdict in cases.items():
            with self.subTest(gate=gate):
                self.assertEqual(verdict, auto_match.Verdict(False, (gate,)))

    def test_the_gates_hold_at_their_exact_values(self):
        self.assertTrue(judge(match(score=0.88, margin=0.15, sessions=3), talk_s=60.0, speech_s=30.0).auto)

    def test_a_nan_or_missing_value_fails_closed(self):
        nan = float("nan")
        self.assertEqual(judge(match(score=nan, margin=nan)).failed, ("score", "margin"))
        self.assertEqual(judge(talk_s=None, speech_s=None).failed, ("talk", "speech"))

    def test_with_one_person_the_margin_gate_passes(self):
        self.assertTrue(judge(match(margin=0.0, runner_up=None)).auto)

    def test_two_speakers_matched_to_one_person_are_both_contested(self):
        matches = {10: match(person=1), 11: match(person=1), 12: match(person=2)}
        verdicts = auto_match.settle({k: judge(m) for k, m in matches.items()}, matches)
        self.assertEqual(verdicts[10], auto_match.Verdict(False, ("contested",)))
        self.assertEqual(verdicts[11], auto_match.Verdict(False, ("contested",)))
        self.assertTrue(verdicts[12].auto)

    def test_is_auto_needs_the_auto_outcome_for_the_speakers_own_person(self):
        mark = json.dumps({"person": 4, "model": "m", "outcome": "auto"})
        self.assertTrue(auto_match.is_auto(mark, 4))
        self.assertFalse(auto_match.is_auto(mark, 5))
        self.assertFalse(auto_match.is_auto(mark, None))
        self.assertFalse(auto_match.is_auto(json.dumps({"person": 4, "outcome": "taken"}), 4))
        self.assertFalse(auto_match.is_auto("not json", 4))
        self.assertFalse(auto_match.is_auto(None, 4))

    def test_the_setting_is_off_by_default_and_must_be_a_boolean(self):
        self.assertIs(Settings().auto_approve_speakers, False)
        self.assertIs(validate({"auto_approve_speakers": True})["auto_approve_speakers"], True)
        with self.assertRaises(ValueError):
            validate({"auto_approve_speakers": "yes"})


class AutoMatchTestCase(VoiceJobTestCase):
    """Person A, voice 0, enrolled from ``ENROLLED`` recordings; then ``probe`` adds a
    recording holding voice 0 (unnamed) and voice 1."""

    ENROLLED = 3

    def setUp(self):
        super().setUp()
        self.auto(True)
        self.enrolled = []
        for _ in range(self.ENROLLED):
            _sid, (k,) = self.labelled([[(0, 40)]], kept=True)
            self.a = self.call("speakers.name", {"speaker_id": k, "name": "Person A"})["person_id"]
            self.enrolled.append(k)
        self.run_steps()
        self.assertEqual(len(self.prints()), self.ENROLLED)

    def auto(self, on: bool, *, suggest: bool = True) -> None:
        self.settings = Settings(suggest_names=suggest, auto_approve_speakers=on)
        save_settings(self.paths.home, self.settings)

    def probe(self, talk=70.0):
        self.sid, (self.same, self.other) = self.labelled([[(0, talk)], (1, [(talk, talk + 40)])], kept=True)
        return self.run_steps()

    def mark(self, speaker_id) -> dict:
        return json.loads(voiceprints.marks(self.conn, [speaker_id]).get(speaker_id) or "{}")

    def shown_auto(self) -> dict:
        return {s["id"]: s["auto"] for s in body.speakers_of(self.conn, [self.sid])[self.sid].listed}


class EditedMeanwhileTests(AutoMatchTestCase):
    """The user edits an unnamed voice after the step chose it and before the step reads the
    recording: the edit stands, though the voice is a sure match for Person A."""

    def edited(self, method, params=lambda case: {}):
        self.sid, (self.same, self.other) = self.labelled([[(0, 70)], (1, [(70, 110)])], kept=True)
        hook = OnLoad(self.embedder, lambda: self.call(method, {"speaker_id": self.same, **params(self)}))
        self.assertEqual(self.step(), 1)
        self.assertTrue(hook.done)
        self.assertNotIn(self.same, [k for k, _person, _state in self.suggestions()])
        self.assertEqual(self.mark(self.same), {})
        self.assertEqual(self.kept(self.same), 0)
        self.assertEqual(self.kept(self.other), 1)   # the voice nobody touched is still looked at

    def kept(self, speaker_id) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM speaker_prints WHERE speaker_id = ?",
                                 (speaker_id,)).fetchone()[0]

    def test_a_name_the_user_gives_is_not_overwritten(self):
        self.edited("speakers.name", lambda case: {"name": "Person B"})
        b = self.speaker(self.same)["person_id"]
        self.assertNotIn(b, (None, self.a))
        self.run_steps()   # it is due again, as a named one
        self.assertEqual(self.speaker(self.same)["person_id"], b)
        self.assertIn((b, self.same), [(p["person_id"], p["source_speaker_id"]) for p in self.prints()])

    def test_a_dismissed_voice_stays_dismissed_and_unnamed(self):
        self.edited("speakers.dismiss")
        self.run_steps()
        row = self.speaker(self.same)
        self.assertEqual((row["person_id"], row["dismissed"]), (None, 1))
        self.assertEqual(self.kept(self.same), 0)

    def test_a_voice_merged_into_another_is_not_looked_at_by_itself(self):
        self.edited("speakers.merge", lambda case: {"into_speaker_id": case.other})
        self.run_steps()
        row, into = self.speaker(self.same), self.speaker(self.other)
        self.assertEqual((row["person_id"], row["merged_into"]), (into["person_id"], self.other))
        self.assertEqual((self.mark(self.same), self.kept(self.same)), ({}, 0))


class AutoMatchTests(AutoMatchTestCase):
    def test_a_sure_match_names_the_voice_by_itself_and_feeds_no_voiceprint(self):
        self.probe()
        self.assertEqual(self.speaker(self.same)["person_id"], self.a)
        self.assertIsNone(self.speaker(self.other)["person_id"])
        self.assertIn((self.same, self.a, "accepted"), self.suggestions())
        mark = self.mark(self.same)
        self.assertEqual((mark["outcome"], mark["person"]), ("auto", self.a))
        self.assertEqual((mark["match"]["person"], mark["match"]["sessions"]), (self.a, 3))
        self.assertGreaterEqual(mark["match"]["score"], constants.AUTO_MIN_SCORE)
        self.assertEqual(self.shown_auto(), {self.same: True, self.other: False})
        # No drift: the step never takes a voiceprint from an auto-matched speaker.
        self.assertEqual(self.run_steps(), 0)
        self.assertNotIn(self.same, [p["source_speaker_id"] for p in self.prints()])
        self.assertEqual(len(self.prints()), 3)

    def test_off_by_default_the_voice_is_only_offered(self):
        self.auto(False)
        self.probe()
        self.assertIsNone(self.speaker(self.same)["person_id"])
        self.assertIn((self.same, self.a, "offered"), self.suggestions())
        mark = self.mark(self.same)
        self.assertEqual(mark["outcome"], "checked")
        self.assertEqual(mark["match"]["person"], self.a)   # diagnostics are kept whatever the setting
        self.assertNotIn("not_auto", mark)
        offer = self.call("speakers.suggestion", {"session_id": self.sid})["suggestions"]
        self.assertEqual([(o["speaker_id"], o["person_id"]) for o in offer], [(self.same, self.a)])
        self.assertAlmostEqual(offer[0]["margin"], mark["match"]["margin"], places=4)

    def test_auto_match_needs_suggestions_on(self):
        self.auto(True, suggest=False)
        loads = self.embedder.loads
        self.assertEqual(self.probe(), 0)
        self.assertIsNone(self.speaker(self.same)["person_id"])
        self.assertEqual(self.embedder.loads, loads)   # no voice work at all

    def test_under_a_minute_of_talk_is_only_offered(self):
        self.probe(talk=45.0)
        self.assertIsNone(self.speaker(self.same)["person_id"])
        self.assertIn((self.same, self.a, "offered"), self.suggestions())
        self.assertEqual(self.mark(self.same)["not_auto"], ["talk"])

    def test_undo_removes_the_name_for_good_and_the_recordings_undo_brings_it_back(self):
        self.probe()
        got = self.call("speakers.auto", {"speaker_id": self.same, "answer": "undo"})
        self.assertEqual((got["undo"], got["person_id"], got["answer"]), ("auto_undo", self.a, "undo"))
        self.assertIsNone(self.speaker(self.same)["person_id"])
        self.assertIn((self.same, self.a, "rejected"), self.suggestions())
        self.run_steps()   # looked at again: neither named again nor offered
        self.assertIsNone(self.speaker(self.same)["person_id"])
        self.assertEqual(self.mark(self.same)["not_auto"], ["rejected"])
        self.assertNotIn((self.same, self.a, "offered"), self.suggestions())

    def test_the_one_step_undo_reverts_an_undo_answer(self):
        self.probe()
        self.call("speakers.auto", {"speaker_id": self.same, "answer": "undo"})
        self.assertEqual(self.call("speakers.undo", {"session_id": self.sid})["undone"], "auto_undo")
        self.assertEqual(self.speaker(self.same)["person_id"], self.a)
        self.assertEqual(self.shown_auto()[self.same], True)
        self.assertIn((self.same, self.a, "accepted"), self.suggestions())

    def test_keep_confirms_and_only_then_the_voice_feeds_the_profile(self):
        self.probe()
        got = self.call("speakers.auto", {"speaker_id": self.same, "answer": "keep"})
        self.assertEqual(got["undo"], "auto_keep")
        self.assertEqual(self.speaker(self.same)["person_id"], self.a)
        self.assertEqual(self.shown_auto()[self.same], False)
        self.run_steps()
        self.assertIn(self.same, [p["source_speaker_id"] for p in self.prints()])

    def test_removing_an_auto_matched_name_is_never_put_back(self):
        self.probe()
        self.call("speakers.unname", {"speaker_id": self.same})
        self.run_steps()
        self.assertIsNone(self.speaker(self.same)["person_id"])
        self.assertIn((self.same, self.a, "rejected"), self.suggestions())

    def test_auto_is_refused_for_a_speaker_not_auto_matched_and_for_a_wrong_answer(self):
        self.probe()
        with self.assertRaises(people.Refused):
            self.call("speakers.auto", {"speaker_id": self.other, "answer": "undo"})
        with self.assertRaises(people.Refused):
            self.call("speakers.auto", {"speaker_id": self.enrolled[0], "answer": "keep"})   # named by the user
        with self.assertRaises(people.Refused):
            self.call("speakers.auto", {"speaker_id": self.same, "answer": "yes"})

    def test_auto_can_be_answered_with_the_setting_off(self):
        self.probe()
        self.auto(False, suggest=False)
        self.call("speakers.auto", {"speaker_id": self.same, "answer": "undo"})
        self.assertIsNone(self.speaker(self.same)["person_id"])

    def test_turned_on_later_a_voice_is_matched_at_its_next_check(self):
        self.auto(False)
        self.probe()
        self.assertIsNone(self.speaker(self.same)["person_id"])
        self.auto(True)
        _sid, (k,) = self.labelled([[(0, 40)]], kept=True)   # a fourth recording of A: the voices are checked again
        self.call("speakers.name", {"speaker_id": k, "name": "Person A"})
        self.run_steps()
        self.assertEqual(self.speaker(self.same)["person_id"], self.a)
        self.assertEqual(self.mark(self.same)["outcome"], "auto")

    def test_undo_of_keep_gives_back_the_voiceprint_taken_since(self):
        self.probe()
        self.call("speakers.auto", {"speaker_id": self.same, "answer": "keep"})
        self.run_steps()
        self.assertIn(self.same, [p["source_speaker_id"] for p in self.prints()])
        self.assertEqual(self.call("speakers.undo", {"session_id": self.sid})["undone"], "auto_keep")
        self.assertNotIn(self.same, [p["source_speaker_id"] for p in self.prints()])
        self.assertEqual(self.shown_auto()[self.same], True)
        self.assertEqual(self.run_steps(), 0)   # auto-matched again: still feeds nothing
        self.assertNotIn(self.same, [p["source_speaker_id"] for p in self.prints()])

    def test_moving_a_turn_keeps_the_match_auto_and_feeds_nothing(self):
        self.probe()
        self.call("speakers.move_turn", {"to_speaker_id": self.other, "session_id": self.sid,
                                         "speaker_id": self.same, "start_s": 60.0, "end_s": 70.0})
        self.assertEqual(self.speaker(self.same)["person_id"], self.a)
        self.assertEqual(self.shown_auto()[self.same], True)
        self.run_steps()
        self.assertNotIn(self.same, [p["source_speaker_id"] for p in self.prints()])


class PersonAlreadyHereTests(AutoMatchTestCase):
    def test_a_person_already_named_in_the_recording_is_only_offered(self):
        sid, (named, unnamed) = self.labelled([(0, [(0, 40)]), (0, [(40, 110)])], kept=True)
        self.call("speakers.name", {"speaker_id": named, "name": "Person A"})
        self.run_steps()
        self.assertIsNone(self.speaker(unnamed)["person_id"])
        self.assertIn("named_here", self.mark(unnamed)["not_auto"])
        self.assertIn((unnamed, self.a, "offered"), self.suggestions())

    def test_two_voices_matched_to_one_person_are_contested_and_only_offered(self):
        _sid, (one, two) = self.labelled([(0, [(0, 70)]), (0, [(70, 140)])], kept=True)
        self.run_steps()
        for k in (one, two):
            self.assertIsNone(self.speaker(k)["person_id"])
            self.assertEqual(self.mark(k)["not_auto"], ["contested"])


class FewRecordingsTests(AutoMatchTestCase):
    ENROLLED = 2

    def test_a_person_from_two_recordings_is_only_offered(self):
        self.probe()
        self.assertIsNone(self.speaker(self.same)["person_id"])
        self.assertEqual(self.mark(self.same)["not_auto"], ["sessions"])
        self.assertIn((self.same, self.a, "offered"), self.suggestions())


if __name__ == "__main__":
    unittest.main()

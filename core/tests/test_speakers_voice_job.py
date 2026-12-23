"""The worker's voiceprint step, the reconciler's fourth (SPK-9, SPK-10, SPK-15, SPK-16;
spec section 2): ``voice_job.reconcile_step`` on a real store, the kept audio decoded by
the real ``afconvert``, and a tone embedder that tells the stand-in voices apart."""
import unittest
from unittest import mock

import numpy as np

from escuchito_core import review
from escuchito_core.speakers import voice_job

from tests._voices_fakes import VoiceJobTestCase


class TakeTests(VoiceJobTestCase):
    def test_a_named_speaker_with_enough_speech_alone_gives_its_person_a_voiceprint(self):
        self.switch(True)
        sid, (one, two) = self.labelled([[(0, 35)], [(35, 70)]], kept=True)
        a = self.call("speakers.name", {"speaker_id": one, "name": "Person A"})["person_id"]
        self.assertEqual(self.run_steps(), 2)   # the voiceprint; then speaker 2 compared with it
        self.assertEqual(self.suggestions(), [])   # another voice
        self.assertEqual([(p["person_id"], p["model"], p["source_session_id"], p["source_speaker_id"])
                          for p in self.prints()],
                         [(a, self.embedder.model_id, sid, one)])
        vector = np.frombuffer(self.conn.execute("SELECT vector FROM voiceprints").fetchone()[0], "<f4")
        self.assertEqual(int(np.argmax(vector)), 0)   # speaker 1's tone
        self.assertAlmostEqual(float(np.linalg.norm(vector)), 1.0, places=5)
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual(len(self.prints()), 1)

    def test_turning_the_switch_on_takes_voiceprints_for_the_people_already_named(self):
        _sid, (one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual(self.embedder.loads, 0)
        self.switch(True)
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual(len(self.prints()), 1)

    def test_delete_all_saved_voices_is_not_undone_by_taking_them_again(self):
        self.switch(True)
        _sid, (one,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        self.run_steps()
        self.call("people.delete_voiceprints", {"confirm": True})
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual(self.prints(), [])
        # A new naming is a new confirmation, even with the same name: its voiceprint is taken.
        self.call("speakers.unname", {"speaker_id": one})
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual([p["person_id"] for p in self.prints()], [self.speaker(one)["person_id"]])

    def test_a_recording_in_deleted_or_whose_audio_expired_gives_nothing(self):
        self.switch(True)
        gone, (one,) = self.labelled([[(0, 40)]], kept=True)
        expired, (two,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        self.call("speakers.name", {"speaker_id": two, "name": "Person A"})
        review.update(self.conn, gone, {"deleted": True})
        self.conn.execute("UPDATE segments SET kept_audio_state = 'expired', kept_audio_path = NULL "
                          "WHERE session_id = ?", (expired,))
        self.assertEqual(self.run_steps(), 0)
        self.assertEqual((self.prints(), self.embedder.loads), ([], 0))


class Sat29Tests(VoiceJobTestCase):
    """SAT-29's last part at the core: with the switch on, name a speaker with 30 s or more
    alone; its voiceprint is stored; remove its name: gone, and Undo brings it back; the
    same with a change of name."""

    def setUp(self):
        super().setUp()
        self.switch(True)
        self.sid, (self.one, self.two) = self.labelled([[(0, 40)], [(40, 60)]], kept=True)
        self.a = self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})["person_id"]
        self.run_steps()
        self.taken = [p["id"] for p in self.prints()]
        self.assertEqual(len(self.taken), 1)

    def test_removing_the_name_removes_the_voiceprint_and_undo_brings_it_back(self):
        self.call("speakers.unname", {"speaker_id": self.one})
        self.assertEqual(self.prints(), [])
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual([p["id"] for p in self.prints()], self.taken)
        self.assertEqual(self.run_steps(), 0)   # brought back, not taken again
        self.assertEqual([p["id"] for p in self.prints()], self.taken)

    def test_a_change_of_name_removes_the_voiceprint_stored_under_the_first(self):
        self.call("speakers.name", {"speaker_id": self.one, "name": "Person B"})
        self.assertEqual(self.prints(), [])
        self.run_steps()
        b = self.speaker(self.one)["person_id"]
        self.assertEqual([p["person_id"] for p in self.prints()], [b])
        self.assertNotIn(self.a, [p["person_id"] for p in self.prints()])


class MovedSpeechTests(VoiceJobTestCase):
    """Ruling P3 (section 2, C2b): a move that takes turns out of a named speaker drops the
    voiceprint taken from it, held for Undo as a rename's is; the step takes a new one from
    the speech that remains. Here the engine gave speaker 1 as much of voice 1 as of its own
    (less than half would be left out of the voiceprint: ``embed._agreeing``)."""

    def setUp(self):
        super().setUp()
        self.switch(True)
        audio = [(66.0, [(0, 30, 0), (30, 60, 1), (60, 66, 1)])]
        self.sid, (self.one, self.two) = self.labelled([(0, [(0, 30), (30, 60)]), (1, [(60, 66)])],
                                                       kept=True, segments=audio)
        self.a = self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})["person_id"]
        self.run_steps()
        (self.first,) = [p["id"] for p in self.prints()]
        self.assertGreater(self.vector(self.first)[1], 0)   # voice 1 is in it
        self.turn = self.conn.execute("SELECT id FROM speaker_turns WHERE speaker_id = ? AND start_s = 30",
                                      (self.one,)).fetchone()[0]

    def vector(self, print_id):
        return np.frombuffer(self.conn.execute("SELECT vector FROM voiceprints WHERE id = ?",
                                               (print_id,)).fetchone()[0], "<f4")

    def move(self):
        return self.call("speakers.move_turn", {"turn_id": self.turn, "to_speaker_id": self.two})

    def test_moving_a_turn_out_of_a_named_speaker_drops_its_voiceprint(self):
        self.assertEqual(self.move()["undo"], "move_turn")
        self.assertEqual(self.prints(), [])
        self.assertEqual(self.speaker(self.one)["person_id"], self.a)   # the name stays

    def test_the_step_takes_a_new_voiceprint_from_the_speech_that_remains(self):
        self.move()
        self.run_steps()   # speaker 1's new voiceprint; then speaker 2 is checked against it
        (new,) = self.prints()
        self.assertNotEqual(new["id"], self.first)
        self.assertEqual((new["person_id"], new["source_speaker_id"]), (self.a, self.one))
        self.assertEqual(self.vector(new["id"]).tolist(), [1.0] + [0.0] * (len(self.vector(new["id"])) - 1))

    def test_undo_of_the_move_restores_the_held_voiceprint_and_removes_the_new_one(self):
        self.move()
        self.run_steps()
        self.assertNotIn(self.first, [p["id"] for p in self.prints()])   # held for Undo; a new one taken
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual([p["id"] for p in self.prints()], [self.first])
        self.assertEqual(self.run_steps(), 0)   # brought back, not taken again


class SuggestTests(VoiceJobTestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)
        _first, (self.source,) = self.labelled([[(0, 40)]], kept=True)
        self.a = self.call("speakers.name", {"speaker_id": self.source, "name": "Person A"})["person_id"]
        self.sid, (self.same, self.other) = self.labelled([[(0, 40)], ((1, [(40, 80)]))], kept=True)

    def test_the_same_voice_elsewhere_is_offered_and_nothing_is_named_by_it(self):
        self.run_steps()
        self.assertEqual(self.suggestions(), [(self.same, self.a, "offered")])
        score = self.conn.execute("SELECT score FROM speaker_suggestions").fetchone()[0]
        self.assertAlmostEqual(score, 1.0, places=3)
        self.assertIsNone(self.speaker(self.same)["person_id"])
        self.assertEqual([p["source_speaker_id"] for p in self.prints()], [self.source])
        offer = self.call("speakers.queue")["voices"]
        self.assertEqual({v["speaker_id"]: (v["suggestion"] or {}).get("name") for v in offer},
                         {self.same: "Person A", self.other: None})

    def test_not_them_is_not_offered_again_when_the_voiceprints_change(self):
        self.run_steps()
        self.call("speakers.suggestion", {"speaker_id": self.same, "person_id": self.a, "answer": "not_them"})
        _third, (elsewhere,) = self.labelled([(1, [(0, 40)])], kept=True)
        self.call("speakers.name", {"speaker_id": elsewhere, "name": "Person B"})
        self.assertGreater(self.run_steps(), 0)   # B's voiceprint, then every voice checked again
        self.assertEqual(self.suggestions(), [(self.same, self.a, "rejected"),
                                              (self.other, self.speaker(elsewhere)["person_id"], "offered")])

    def test_an_offer_whose_voiceprint_went_is_withdrawn_when_checked_again(self):
        self.run_steps()
        self.call("speakers.unname", {"speaker_id": self.source})   # Person A's only voiceprint goes
        self.call("speakers.name", {"speaker_id": self.other, "name": "Person B"})
        self.run_steps()
        b = self.speaker(self.other)["person_id"]
        self.assertEqual(self.suggestions(), [])
        self.assertEqual([p["person_id"] for p in self.prints()], [b])

    def test_yes_names_the_voice_and_then_its_voiceprint_is_taken_too(self):
        self.run_steps()
        self.call("speakers.suggestion", {"speaker_id": self.same, "person_id": self.a, "answer": "yes"})
        self.run_steps()
        self.assertEqual(sorted(p["source_speaker_id"] for p in self.prints()), [self.source, self.same])


class SpeechTests(VoiceJobTestCase):
    """20 to 60 seconds of the speaker's speech with nobody else speaking (30 at least before
    2026-12-23)."""

    def setUp(self):
        super().setUp()
        self.switch(True)

    def test_under_twenty_seconds_alone_gives_no_voiceprint_and_is_not_tried_again(self):
        # 40 s of talk, 25 s of it over speaker 2: 15 s alone.
        sid, (one, two) = self.labelled([[(0, 40)], [(15, 70)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        self.assertEqual(self.run_steps(), 1)
        self.assertEqual(self.prints(), [])
        self.assertEqual(self.run_steps(), 0)
        # A turn moved to it gives it enough: the edit makes the step look again.
        self.call("speakers.move_turn", {"session_id": sid, "speaker_id": two, "start_s": 60, "end_s": 70,
                                         "to_speaker_id": one})
        self.assertGreater(self.run_steps(), 0)
        self.assertEqual([p["source_speaker_id"] for p in self.prints()], [one])

    def test_an_unnamed_voice_under_twenty_seconds_alone_gets_no_suggestion(self):
        _first, (source,) = self.labelled([[(0, 40)]], kept=True)
        self.call("speakers.name", {"speaker_id": source, "name": "Person A"})
        _sid, (short, _two) = self.labelled([[(0, 40)], [(15, 50)]], kept=True)   # 15 s and 10 s alone
        self.run_steps()
        self.assertEqual(self.suggestions(), [])
        self.assertEqual(self.embedder.vecs, 4)   # Person A's 40 s only: 10-second windows

    def test_at_most_sixty_seconds_are_used(self):
        _sid, (one,) = self.labelled([[(0, 100)]], kept=True)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        self.run_steps()
        self.assertEqual(len(self.prints()), 1)
        self.assertEqual(self.embedder.vecs, 6)   # 60 s in 10-second windows

    def test_only_the_segments_holding_the_chosen_speech_are_decoded(self):
        # Three 50 s segments; speaker 1 speaks alone only in the second.
        segments = [(50.0, [(0, 50, 1)]), (50.0, [(0, 45, 0)]), (50.0, [(0, 50, 1)])]
        sid, (one, two) = self.labelled([((0, [(50, 95)])), ((1, [(0, 50), (100, 150)]))], kept=True,
                                        segments=segments)
        self.call("speakers.name", {"speaker_id": one, "name": "Person A"})
        seen = []
        real = voice_job.SessionAudio.decode.__func__

        def spy(cls, segs, folder):
            seen.extend(s.segment_id for s in segs)
            return real(cls, segs, folder)
        with mock.patch.object(voice_job.SessionAudio, "decode", classmethod(spy)):
            self.assertEqual(self.step(), 1)   # Person A's voiceprint (speaker 2 is checked next)
        second = self.conn.execute("SELECT id FROM segments WHERE session_id = ? AND seq = 2", (sid,)).fetchone()[0]
        self.assertEqual(seen, [second])
        vector = np.frombuffer(self.conn.execute("SELECT vector FROM voiceprints").fetchone()[0], "<f4")
        self.assertEqual(int(np.argmax(vector)), 0)
        self.assertFalse((self.paths.home / voice_job.TEMP_DIR).exists())


if __name__ == "__main__":
    unittest.main()

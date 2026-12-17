"""Suggestions as the app shows and answers them (SPK-10; SAT-12's offer, Yes, Not them
and switch parts at the core), through ``speakers.suggestion`` and ``speakers.queue``.
The rows here are written as the worker's voiceprint step writes them."""
import unittest

from tests._voices_fakes import ToneEmbedder, VoicesTestCase


class SuggestionTests(VoicesTestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)
        _named, (self.source,) = self.labelled([[(0, 40)]])
        self.a = self.call("speakers.name", {"speaker_id": self.source, "name": "Person A"})["person_id"]
        self.stored_print(self.a, self.source)
        self.sid, (self.voice, self.other) = self.labelled([[(0, 40)], [(40, 80)]])
        self.offer(self.voice, self.a, 0.91)

    def offer(self, speaker_id, person_id, score, state="offered"):
        self.conn.execute("INSERT INTO speaker_suggestions(speaker_id, person_id, score, state, created_at) "
                          "VALUES (?, ?, ?, ?, 'now')", (speaker_id, person_id, score, state))

    def shown(self):
        return self.call("speakers.suggestion", {"session_id": self.sid})["suggestions"]

    def in_queue(self):
        return {v["speaker_id"]: v["suggestion"] for v in self.call("speakers.queue")["voices"]}

    def state(self, speaker_id, person_id):
        row = self.conn.execute("SELECT state FROM speaker_suggestions WHERE speaker_id = ? AND person_id = ?",
                                (speaker_id, person_id)).fetchone()
        return None if row is None else row[0]

    def test_an_offered_suggestion_is_shown_with_the_name_and_names_nobody(self):
        # ``margin``: the v1.3 diagnostics, None here (no voiceprint-step mark holds it).
        want = {"speaker_id": self.voice, "person_id": self.a, "name": "Person A", "score": 0.91, "margin": None}
        self.assertEqual(self.shown(), [want])
        self.assertEqual(self.in_queue()[self.voice], {k: want[k] for k in ("person_id", "name", "score", "margin")})
        self.assertIsNone(self.in_queue()[self.other])
        self.assertIsNone(self.speaker(self.voice)["person_id"])

    def test_with_the_switch_off_nothing_is_shown_or_answered_and_on_again_it_is_back(self):
        self.switch(False)
        self.assertEqual(self.shown(), [])
        self.assertIsNone(self.in_queue()[self.voice])
        for answer in ("yes", "not_them"):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                self.call("speakers.suggestion", {"speaker_id": self.voice, "person_id": self.a, "answer": answer})
        self.assertEqual(self.state(self.voice, self.a), "offered")
        self.switch(True)
        self.assertEqual([s["person_id"] for s in self.shown()], [self.a])

    def test_yes_names_the_speaker_and_undo_offers_it_again(self):
        result = self.call("speakers.suggestion", {"speaker_id": self.voice, "person_id": self.a, "answer": "yes"})
        self.assertEqual((result["undo"], result["person_id"]), ("suggestion", self.a))
        self.assertEqual(self.speaker(self.voice)["person_id"], self.a)
        self.assertEqual(self.state(self.voice, self.a), "accepted")
        self.assertEqual(self.shown(), [])
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertIsNone(self.speaker(self.voice)["person_id"])
        self.assertEqual(self.state(self.voice, self.a), "offered")

    def test_not_them_is_remembered_and_names_nobody(self):
        self.call("speakers.suggestion", {"speaker_id": self.voice, "person_id": self.a, "answer": "not_them"})
        self.assertEqual(self.state(self.voice, self.a), "rejected")
        self.assertEqual(self.shown(), [])
        self.assertIsNone(self.speaker(self.voice)["person_id"])
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.state(self.voice, self.a), "offered")

    def test_a_suggestion_whose_person_has_no_voiceprint_of_the_current_model_is_not_shown(self):
        self.conn.execute("UPDATE voiceprints SET model = 'an-older-model'")
        self.assertEqual(self.shown(), [])
        self.conn.execute("UPDATE voiceprints SET model = ?", (ToneEmbedder.model_id,))
        self.assertEqual(len(self.shown()), 1)

    def test_answers_that_do_not_fit_an_offer_are_refused(self):
        b = self.call("speakers.name", {"speaker_id": self.other, "name": "Person B"})["person_id"]
        for params in ({"speaker_id": self.voice, "person_id": b, "answer": "yes"},
                       {"speaker_id": self.voice, "person_id": self.a, "answer": "maybe"},
                       {"speaker_id": self.voice, "answer": "yes"},
                       {"speaker_id": self.other, "person_id": self.a, "answer": "yes"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("speakers.suggestion", params)
        self.assertEqual(self.state(self.voice, self.a), "offered")
        self.assertIsNone(self.speaker(self.voice)["person_id"])


if __name__ == "__main__":
    unittest.main()

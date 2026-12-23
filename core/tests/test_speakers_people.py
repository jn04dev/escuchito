"""People: rename, delete, "Delete all saved voices", and what deleting a recording
leaves (SPK-8, SPK-16; SAT-29 at the core), through the ``people.*`` handlers."""
import shutil
import unittest
from pathlib import Path

from escuchito_core import review, trash

from tests._voices_fakes import VoicesTestCase


NO_PROFILE = {"maturity": None, "profile_recordings": None}   # no name is suggested: none is made


class PeopleTests(VoicesTestCase):
    def setUp(self):
        super().setUp()
        self.sid, (self.one, self.two, self.three) = self.labelled([[(0, 40)], [(40, 80)], [(80, 90)]])
        self.a = self.call("speakers.name", {"speaker_id": self.one, "name": "Person A"})["person_id"]
        self.b = self.call("speakers.name", {"speaker_id": self.two, "name": "Person B"})["person_id"]
        self.from_a = self.stored_print(self.a, self.one)
        self.from_b = self.stored_print(self.b, self.two, voice=1)

    def suggestion(self, speaker_id, person_id, state):
        self.conn.execute("INSERT INTO speaker_suggestions(speaker_id, person_id, score, state, created_at) "
                          "VALUES (?, ?, 0.9, ?, 'now')", (speaker_id, person_id, state))

    def test_the_list_counts_recordings_and_voiceprints(self):
        _other, (elsewhere,) = self.labelled([[(0, 10)]])
        self.call("speakers.name", {"speaker_id": elsewhere, "person_id": self.a})
        self.assertEqual(self.people(), [
            {"id": self.a, "name": "Person A", "recordings": 2, "voiceprints": 1, **NO_PROFILE},
            {"id": self.b, "name": "Person B", "recordings": 1, "voiceprints": 1, **NO_PROFILE}])

    def test_the_list_says_how_well_each_voice_is_known_while_names_are_suggested(self):
        self.switch(True)
        for n in range(9):
            _sid, (again,) = self.labelled([[(0, 40)]])
            self.stored_print(self.a, again)
        got = {p["name"]: (p["maturity"], p["profile_recordings"]) for p in self.people()}
        self.assertEqual(got, {"Person A": ("mature", 10), "Person B": ("new", 1)})

    def test_renaming_a_person_renames_their_speakers_and_keeps_their_voiceprints(self):
        self.assertEqual(self.call("people.rename", {"person_id": self.a, "name": "Person C"}),
                         {"person_id": self.a})
        self.assertEqual([p["name"] for p in self.people()], ["Person B", "Person C"])
        self.assertEqual(self.speaker(self.one)["person_id"], self.a)
        self.assertEqual([p["id"] for p in self.prints()], [self.from_a, self.from_b])
        self.call("people.rename", {"person_id": self.a, "name": "PERSON c"})   # its own name, new case
        self.assertEqual([p["name"] for p in self.people()], ["Person B", "PERSON c"])

    def test_a_rename_to_another_persons_name_is_refused(self):
        for params in ({"person_id": self.a, "name": "person b"}, {"person_id": self.a, "name": " "},
                       {"person_id": 999, "name": "Person D"}, {"person_id": self.a}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("people.rename", params)
        self.assertEqual([p["name"] for p in self.people()], ["Person A", "Person B"])

    def test_deleting_a_person_deletes_their_voiceprints_and_numbers_their_speakers_again(self):
        self.call("speakers.merge", {"speaker_id": self.three, "into_speaker_id": self.one})
        self.suggestion(self.three, self.a, "rejected")
        self.suggestion(self.two, self.a, "offered")
        self.assertEqual(self.call("people.delete", {"person_id": self.a}),
                         {"person_id": self.a, "speakers": 2, "voiceprints": 1})
        self.assertEqual([p["id"] for p in self.people()], [self.b])
        self.assertEqual([p["id"] for p in self.prints()], [self.from_b])
        self.assertEqual((self.speaker(self.one)["person_id"], self.speaker(self.three)["person_id"]), (None, None))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM speaker_suggestions").fetchone()[0], 0)
        with self.assertRaises(ValueError):   # the merge's Undo would name a deleted person
            self.call("speakers.undo", {"session_id": self.sid})
        with self.assertRaises(ValueError):
            self.call("people.delete", {"person_id": self.a})

    def test_delete_all_saved_voices_needs_a_confirm_and_keeps_what_not_them_said(self):
        self.call("speakers.unname", {"speaker_id": self.two})   # Person B's voiceprint held for Undo
        self.suggestion(self.three, self.a, "rejected")
        self.suggestion(self.two, self.a, "offered")
        for params in (None, {}, {"confirm": False}, {"confirm": "yes"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("people.delete_voiceprints", params)
        self.assertEqual([p["id"] for p in self.prints()], [self.from_a])
        self.assertEqual(self.call("people.delete_voiceprints", {"confirm": True}), {"voiceprints": 1})
        self.assertEqual(self.prints(), [])
        self.assertEqual([tuple(r) for r in self.conn.execute(
            "SELECT speaker_id, state FROM speaker_suggestions")], [(self.three, "rejected")])
        with self.assertRaises(ValueError):   # Undo can no longer bring Person B's back
            self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.prints(), [])
        self.assertEqual([p["id"] for p in self.people()], [self.a, self.b])


class DeletedRecordingTests(VoicesTestCase):
    def test_a_voiceprint_outlives_the_recording_it_was_taken_from(self):
        sid, (one,) = self.labelled([[(0, 40)]])
        a = self.call("speakers.name", {"speaker_id": one, "name": "Person A"})["person_id"]
        taken = self.stored_print(a, one)
        review.update(self.conn, sid, {"deleted": True})
        self.assertEqual(self.people()[0]["recordings"], 0)
        bin_ = self.root / "Trash"
        bin_.mkdir()
        result = trash.empty_deleted(self.conn, self.paths, mover=lambda p: shutil.move(str(p), bin_ / Path(p).name))
        self.assertEqual((result["trashed"], result["failed"]), (1, 0))
        self.assertTrue(review.metadata(self.conn, sid).get("trashed_at"))
        self.assertEqual([(p["id"], p["person_id"]) for p in self.prints()], [(taken, a)])
        with self.assertRaises(ValueError):
            self.call("speakers.unname", {"speaker_id": one})
        self.assertEqual(len(self.prints()), 1)


if __name__ == "__main__":
    unittest.main()

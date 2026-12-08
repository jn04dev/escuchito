"""Un-name, merge, move a turn, dismiss, and the one-step Undo (SPK-7, SPK-12; SAT-10's
naming, merge, move and Undo parts at the core), through the ``speakers.*`` handlers."""
import unittest

from tests._voices_fakes import VoicesTestCase


class UnnameTests(VoicesTestCase):
    def test_unnaming_numbers_the_speaker_again_and_keeps_the_person(self):
        _sid, (first,) = self.labelled([[(0, 10)]])
        made = self.call("speakers.name", {"speaker_id": first, "name": "Person A"})
        self.call("speakers.unname", {"speaker_id": first})
        self.assertIsNone(self.speaker(first)["person_id"])
        self.assertEqual([(p["id"], p["recordings"]) for p in self.people()], [(made["person_id"], 0)])

    def test_unnaming_a_speaker_with_no_name_is_refused(self):
        _sid, (first,) = self.labelled([[(0, 10)]])
        with self.assertRaises(ValueError):
            self.call("speakers.unname", {"speaker_id": first})


class MergeTests(VoicesTestCase):
    def setUp(self):
        super().setUp()
        self.sid, (self.one, self.two, self.three) = self.labelled(
            [[(0, 10), (30, 40)], [(10, 20)], [(20, 30)]])

    def test_merging_gives_one_speaker_every_turn_and_undo_splits_them_again(self):
        result = self.call("speakers.merge", {"speaker_id": self.two, "into_speaker_id": self.one})
        self.assertEqual((result["speaker_id"], result["into_speaker_id"]), (self.two, self.one))
        self.assertEqual(self.turns(self.one), [(0, 10), (10, 20), (30, 40)])
        self.assertEqual(self.turns(self.two), [])
        merged = self.speaker(self.two)
        self.assertEqual((merged["merged_into"], merged["label"]), (self.one, 2))
        self.assertAlmostEqual(self.speaker(self.one)["talk_s"], 30.0)
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.turns(self.one), [(0, 10), (30, 40)])
        self.assertEqual(self.turns(self.two), [(10, 20)])
        self.assertIsNone(self.speaker(self.two)["merged_into"])
        self.assertAlmostEqual(self.speaker(self.one)["talk_s"], 20.0)

    def test_a_named_speaker_merged_into_one_with_another_name_changes_name_and_loses_its_voiceprint(self):
        a = self.call("speakers.name", {"speaker_id": self.two, "name": "Person A"})["person_id"]
        b = self.call("speakers.name", {"speaker_id": self.one, "name": "Person B"})["person_id"]
        from_a, from_b = self.stored_print(a, self.two), self.stored_print(b, self.one, voice=1)
        self.call("speakers.merge", {"speaker_id": self.two, "into_speaker_id": self.one})
        self.assertEqual([p["id"] for p in self.prints()], [from_b])
        self.assertEqual((self.speaker(self.two)["person_id"], self.speaker(self.one)["person_id"]), (b, b))
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual([p["id"] for p in self.prints()], [from_a, from_b])
        self.assertEqual(self.speaker(self.two)["person_id"], a)

    def test_merging_into_a_speaker_with_no_name_keeps_the_name_and_its_voiceprint(self):
        a = self.call("speakers.name", {"speaker_id": self.two, "name": "Person A"})["person_id"]
        from_a = self.stored_print(a, self.two)
        self.call("speakers.merge", {"speaker_id": self.two, "into_speaker_id": self.one})
        self.assertEqual(self.speaker(self.one)["person_id"], a)
        self.assertEqual([p["id"] for p in self.prints()], [from_a])
        # The merged speakers share their name: changing it removes what either gave.
        self.call("speakers.unname", {"speaker_id": self.one})
        self.assertEqual(self.prints(), [])
        self.assertEqual((self.speaker(self.one)["person_id"], self.speaker(self.two)["person_id"]), (None, None))

    def test_a_merge_that_cannot_be_is_refused(self):
        _other, (elsewhere,) = self.labelled([[(0, 10)]])
        self.call("speakers.merge", {"speaker_id": self.three, "into_speaker_id": self.one})
        for params in ({"speaker_id": self.two, "into_speaker_id": self.two},
                       {"speaker_id": self.two, "into_speaker_id": elsewhere},
                       {"speaker_id": self.two, "into_speaker_id": self.three},
                       {"speaker_id": self.three, "into_speaker_id": self.two},
                       {"speaker_id": self.two}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("speakers.merge", params)
        self.assertEqual(self.turns(self.two), [(10, 20)])


class MoveTurnTests(VoicesTestCase):
    def setUp(self):
        super().setUp()
        self.sid, (self.one, self.two) = self.labelled([[(0, 40)], [(40, 50), (60, 70)]])
        self.turn = self.conn.execute("SELECT id FROM speaker_turns WHERE speaker_id = ? AND start_s = 60",
                                      (self.two,)).fetchone()[0]

    def sources(self, speaker_id):
        return [r[0] for r in self.conn.execute(
            "SELECT source FROM speaker_turns WHERE speaker_id = ? ORDER BY start_s", (speaker_id,))]

    def test_a_turn_moves_by_its_id_and_undo_moves_it_back(self):
        self.call("speakers.move_turn", {"turn_id": self.turn, "to_speaker_id": self.one})
        self.assertEqual(self.turns(self.one), [(0, 40), (60, 70)])
        self.assertEqual(self.sources(self.one), ["engine", "user"])
        self.assertEqual(self.turns(self.two), [(40, 50)])
        self.assertAlmostEqual(self.speaker(self.one)["talk_s"], 50.0)
        self.assertAlmostEqual(self.speaker(self.two)["talk_s"], 10.0)
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.turns(self.two), [(40, 50), (60, 70)])
        self.assertEqual(self.sources(self.two), ["engine", "engine"])
        self.assertAlmostEqual(self.speaker(self.one)["talk_s"], 40.0)

    def test_a_stretch_of_a_turn_moves_by_its_times_and_undo_makes_the_turn_whole_again(self):
        self.call("speakers.move_turn", {"session_id": self.sid, "speaker_id": self.one,
                                         "start_s": 10, "end_s": 20, "to_speaker_id": self.two})
        self.assertEqual(self.turns(self.one), [(0, 10), (20, 40)])
        self.assertEqual(self.turns(self.two), [(10, 20), (40, 50), (60, 70)])
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.turns(self.one), [(0, 40)])
        self.assertEqual(self.turns(self.two), [(40, 50), (60, 70)])

    def test_a_move_that_cannot_be_is_refused(self):
        _other, (elsewhere,) = self.labelled([[(0, 10)]])
        three = self.conn.execute(
            "INSERT INTO speakers(session_id, label, talk_s, created_at) VALUES (?, 3, 0, 'now')",
            (self.sid,)).lastrowid
        self.call("speakers.merge", {"speaker_id": three, "into_speaker_id": self.one})
        for params in ({"turn_id": self.turn, "to_speaker_id": self.two},
                       {"turn_id": self.turn, "to_speaker_id": elsewhere},
                       {"turn_id": self.turn, "to_speaker_id": three},
                       {"turn_id": 9999, "to_speaker_id": self.one},
                       {"turn_id": self.turn},
                       {"session_id": self.sid, "speaker_id": self.one, "start_s": 45, "end_s": 55,
                        "to_speaker_id": self.two},
                       {"session_id": self.sid, "speaker_id": self.one, "start_s": 20, "end_s": 10,
                        "to_speaker_id": self.two},
                       {"session_id": self.sid, "speaker_id": self.one, "start_s": "10", "end_s": 20,
                        "to_speaker_id": self.two},
                       {"turn_id": self.turn, "session_id": self.sid, "speaker_id": self.two,
                        "start_s": 60, "end_s": 70, "to_speaker_id": self.one}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("speakers.move_turn", params)
        self.assertEqual(self.turns(self.two), [(40, 50), (60, 70)])


class UndoTests(VoicesTestCase):
    def test_undo_of_a_naming_numbers_the_speaker_again_and_forgets_the_person_it_made(self):
        sid, (first,) = self.labelled([[(0, 10)]])
        self.call("speakers.name", {"speaker_id": first, "name": "Person A"})
        self.assertEqual(self.call("speakers.undo", {"session_id": sid})["undone"], "name")
        self.assertIsNone(self.speaker(first)["person_id"])
        self.assertEqual(self.people(), [])

    def test_undo_of_a_naming_keeps_a_person_who_existed_before(self):
        sid, (first, second) = self.labelled([[(0, 10)], [(10, 20)]])
        made = self.call("speakers.name", {"speaker_id": first, "name": "Person A"})
        self.call("speakers.name", {"speaker_id": second, "name": "person a"})
        self.call("speakers.undo", {"session_id": sid})
        self.assertIsNone(self.speaker(second)["person_id"])
        self.assertEqual(self.speaker(first)["person_id"], made["person_id"])
        self.assertEqual([p["id"] for p in self.people()], [made["person_id"]])

    def test_undo_of_an_unnaming_names_the_speaker_again(self):
        sid, (first,) = self.labelled([[(0, 10)]])
        made = self.call("speakers.name", {"speaker_id": first, "name": "Person A"})
        self.call("speakers.unname", {"speaker_id": first})
        self.call("speakers.undo", {"session_id": sid})
        self.assertEqual(self.speaker(first)["person_id"], made["person_id"])

    def test_undo_reverts_only_the_last_edit_once(self):
        sid, (first, second) = self.labelled([[(0, 10)], [(10, 20)]])
        made = self.call("speakers.name", {"speaker_id": first, "name": "Person A"})
        self.call("speakers.name", {"speaker_id": second, "name": "Person B"})
        self.call("speakers.undo", {"session_id": sid})
        with self.assertRaises(ValueError):
            self.call("speakers.undo", {"session_id": sid})
        self.assertEqual(self.speaker(first)["person_id"], made["person_id"])
        self.assertIsNone(self.speaker(second)["person_id"])

    def test_undo_ends_when_the_recording_closes_or_another_is_edited(self):
        sid, (first,) = self.labelled([[(0, 10)]])
        other, (elsewhere,) = self.labelled([[(0, 10)]])
        self.call("speakers.name", {"speaker_id": first, "name": "Person A"})
        self.assertEqual(self.call("speakers.undo", {"session_id": sid, "closed": True}), {"closed": True})
        with self.assertRaises(ValueError):
            self.call("speakers.undo", {"session_id": sid})
        self.call("speakers.unname", {"speaker_id": first})
        self.call("speakers.name", {"speaker_id": elsewhere, "name": "Person B"})
        with self.assertRaises(ValueError):
            self.call("speakers.undo", {"session_id": sid})
        self.assertIsNone(self.speaker(first)["person_id"])
        self.assertEqual(self.call("speakers.undo", {"session_id": other})["undone"], "name")

    def test_undo_does_not_survive_a_restart(self):
        sid, (first,) = self.labelled([[(0, 10)]])
        self.call("speakers.name", {"speaker_id": first, "name": "Person A"})
        self.setUpHandlers()   # a new app: a new service context
        with self.assertRaises(ValueError):
            self.call("speakers.undo", {"session_id": sid})
        self.assertIsNotNone(self.speaker(first)["person_id"])


class VoiceprintsFollowNamesTests(VoicesTestCase):
    """SPK-16's second way (C2b): removing or changing the name of the speaker a
    voiceprint was taken from removes it; Undo restores it."""

    def setUp(self):
        super().setUp()
        self.sid, (self.first, self.second) = self.labelled([[(0, 40)], [(40, 80)]])
        self.a = self.call("speakers.name", {"speaker_id": self.first, "name": "Person A"})["person_id"]
        self.kept = self.stored_print(self.a, self.first)
        _other, (elsewhere,) = self.labelled([[(0, 40)]])
        self.call("speakers.name", {"speaker_id": elsewhere, "person_id": self.a})
        self.elsewhere = self.stored_print(self.a, elsewhere)
        self.blob = self.conn.execute("SELECT vector FROM voiceprints WHERE id = ?", (self.kept,)).fetchone()[0]

    def ids(self):
        return [p["id"] for p in self.prints()]

    def test_unnaming_removes_the_voiceprint_taken_from_that_speaker_and_undo_restores_it(self):
        self.call("speakers.unname", {"speaker_id": self.first})
        self.assertEqual(self.ids(), [self.elsewhere])
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.ids(), [self.kept, self.elsewhere])
        row = self.conn.execute("SELECT person_id, vector, source_speaker_id FROM voiceprints WHERE id = ?",
                                (self.kept,)).fetchone()
        self.assertEqual(tuple(row), (self.a, self.blob, self.first))

    def test_changing_the_name_removes_it_too_and_undo_restores_it(self):
        self.call("speakers.name", {"speaker_id": self.first, "name": "Person B"})
        self.assertEqual(self.ids(), [self.elsewhere])
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.ids(), [self.kept, self.elsewhere])
        self.assertEqual(self.speaker(self.first)["person_id"], self.a)

    def test_naming_again_with_the_same_person_keeps_it(self):
        self.call("speakers.name", {"speaker_id": self.first, "name": "PERSON A"})
        self.assertEqual(self.ids(), [self.kept, self.elsewhere])

    def test_undoing_a_naming_removes_the_voiceprint_taken_under_it_for_good(self):
        self.call("speakers.name", {"speaker_id": self.second, "name": "Person B"})
        b = self.speaker(self.second)["person_id"]
        taken = self.stored_print(b, self.second, voice=1)   # the worker took it after the naming
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertNotIn(taken, self.ids())
        self.assertEqual(self.ids(), [self.kept, self.elsewhere])
        self.assertEqual([p["id"] for p in self.people()], [self.a])

    def test_undo_removes_a_voiceprint_taken_from_turns_the_edit_gave_and_keeps_older_ones(self):
        three = self.conn.execute("INSERT INTO speakers(session_id, label, talk_s, created_at) "
                                  "VALUES (?, 3, 10, 'now')", (self.sid,)).lastrowid
        self.conn.execute("INSERT INTO speaker_turns(session_id, speaker_id, start_s, end_s, source) "
                          "VALUES (?, ?, 80, 90, 'engine')", (self.sid, three))
        self.call("speakers.merge", {"speaker_id": three, "into_speaker_id": self.first})
        since = self.stored_print(self.a, self.first)   # taken by the worker after the merge
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.ids(), [self.kept, self.elsewhere])
        self.assertNotIn(since, self.ids())

    def test_once_undo_is_no_longer_possible_the_removed_voiceprint_is_gone(self):
        self.call("speakers.unname", {"speaker_id": self.first})
        self.call("speakers.name", {"speaker_id": self.second, "name": "Person B"})
        self.call("speakers.undo", {"session_id": self.sid})
        self.assertEqual(self.ids(), [self.elsewhere])
        self.assertIsNone(self.speaker(self.first)["person_id"])


if __name__ == "__main__":
    unittest.main()

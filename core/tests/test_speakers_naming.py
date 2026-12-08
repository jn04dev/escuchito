"""Naming speakers and the people list (SPK-6, SPK-8; spec section 2's entity rules),
through the ``speakers.*`` and ``people.*`` handlers on a real version 6 store."""
import logging
import unittest

from escuchito_core.db import open_db

from tests._voices_fakes import VoicesTestCase


class NamingTests(VoicesTestCase):
    def test_naming_a_speaker_names_all_its_turns_creates_the_person_and_survives_a_restart(self):
        sid, (first, second) = self.labelled([[(0, 10), (20, 30)], [(10, 20)]])
        result = self.call("speakers.name", {"speaker_id": first, "name": "Person A"})
        self.assertTrue(result["created"])
        reopened = open_db(self.paths.store)
        self.addCleanup(reopened.close)
        named = reopened.execute(
            "SELECT t.start_s, p.name FROM speaker_turns t JOIN speakers k ON k.id = t.speaker_id "
            "LEFT JOIN people p ON p.id = k.person_id WHERE t.session_id = ? ORDER BY t.start_s",
            (sid,)).fetchall()
        self.assertEqual([tuple(r) for r in named], [(0, "Person A"), (10, None), (20, "Person A")])
        self.assertEqual([(p["name"], p["recordings"]) for p in self.people()], [("Person A", 1)])

    def test_names_are_one_person_without_regard_to_case_or_unicode_form(self):
        _sid, (first,) = self.labelled([[(0, 10)]])
        _sid, (second,) = self.labelled([[(0, 10)]])
        _sid, (third,) = self.labelled([[(0, 10)]])
        made = self.call("speakers.name", {"speaker_id": first, "name": "Person \u00c9"})
        upper = self.call("speakers.name", {"speaker_id": second, "name": "PERSON \u00e9"})
        decomposed = self.call("speakers.name", {"speaker_id": third, "name": "  person   E\u0301 "})
        self.assertEqual((upper["person_id"], upper["created"]), (made["person_id"], False))
        self.assertEqual((decomposed["person_id"], decomposed["created"]), (made["person_id"], False))
        self.assertEqual([(p["name"], p["recordings"]) for p in self.people()], [("Person \u00c9", 3)])

    def test_a_known_person_is_chosen_by_id(self):
        _sid, (first, second) = self.labelled([[(0, 10)], [(10, 20)]])
        made = self.call("speakers.name", {"speaker_id": first, "name": "Person A"})
        chosen = self.call("speakers.name", {"speaker_id": second, "person_id": made["person_id"]})
        self.assertEqual((chosen["person_id"], chosen["created"]), (made["person_id"], False))
        self.assertEqual(self.speaker(second)["person_id"], made["person_id"])

    def test_bad_requests_are_refused_and_change_nothing(self):
        _sid, (first,) = self.labelled([[(0, 10)]])
        for params in ({"speaker_id": first, "name": "   "}, {"speaker_id": first, "name": 7},
                       {"speaker_id": first}, {"speaker_id": first, "name": "A", "person_id": 1},
                       {"speaker_id": first, "person_id": 999}, {"speaker_id": 999, "name": "A"},
                       {"speaker_id": "1", "name": "A"}, {"speaker_id": first, "name": "A\x00B"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("speakers.name", params)
        self.assertEqual(self.people(), [])
        self.assertIsNone(self.speaker(first)["person_id"])


class NoNameInLogsTests(VoicesTestCase):
    def test_no_name_reaches_a_log_line(self):
        names = ("Person Q", "Person R", "Person S")
        sid, (one, two, three) = self.labelled([[(0, 40)], [(40, 80)], [(80, 90)]])
        root = logging.getLogger()
        records = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = records.append
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, old_level)
        q = self.call("speakers.name", {"speaker_id": one, "name": names[0]})["person_id"]
        self.call("speakers.name", {"speaker_id": two, "name": names[1]})
        self.call("speakers.name", {"speaker_id": one, "name": names[1]})
        self.call("speakers.undo", {"session_id": sid})
        self.call("speakers.merge", {"speaker_id": three, "into_speaker_id": one})
        self.call("people.rename", {"person_id": q, "name": names[2]})
        for refused in ({"speaker_id": two, "name": names[2]}, {"speaker_id": 999, "name": names[0]}):
            try:
                self.call("speakers.name", refused)
            except ValueError as exc:
                self.assertFalse([n for n in names if n in str(exc)], str(exc))
        try:
            self.call("people.rename", {"person_id": q, "name": names[1]})
        except ValueError as exc:
            self.assertFalse([n for n in names if n in str(exc)], str(exc))
        self.call("speakers.unname", {"speaker_id": two})
        self.call("people.delete", {"person_id": q})
        self.assertTrue(records, "the edits log what they do")
        for record in records:
            text = record.getMessage() + (logging.Formatter().formatException(record.exc_info)
                                          if record.exc_info else "")
            for name in names:
                self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()

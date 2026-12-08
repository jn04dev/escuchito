"""Assertions about behaviour that stays, moved out of test files lane L03 removed.

From ``test_jev_lifecycle.py``: a participant's evidence keeps the real speaker, not a person
the speaker mentions (``review.analyze``). From ``test_decisions.py``: a recording whose
transcript file is unavailable can still be deleted (``transcripts.review``). The names in
the first test are placeholders, not people's names.
"""
import unittest

from escuchito_core import review
from tests import test_review  # the module, so its tests are not collected twice


class KeptAnalysisTests(unittest.TestCase):
    def test_label_evidence_preserves_real_speaker_not_mentioned_person(self):
        text = "Alpha: I will call Bravo tomorrow.\nDelta: The work is not approved."
        result = review.analyze(text, invoke=lambda *args: {
            "title": "Repair", "summary": "Alpha will call Bravo.", "topics": ["Repair"],
            "participants": [{"name": "Alpha", "evidence": "I will call Bravo tomorrow."},
                             {"name": "Bravo", "evidence": "I will call Bravo tomorrow."}]})
        self.assertEqual([p["name"] for p in result["participants"]], ["Alpha"])
        self.assertEqual(result["participants"][0]["evidence"], "Alpha: I will call Bravo tomorrow.")


class KeptDeleteTests(unittest.TestCase):
    setUp = test_review.ReviewLibraryTests.setUp
    session = test_review.ReviewLibraryTests.session

    def test_unavailable_file_can_be_deleted(self):
        ident = self.session()
        path = review.transcript_path(self.conn, self.paths, ident)
        path.rename(path.with_suffix(".preserved"))
        self.app._review_update({"id": ident, "action": "delete"})
        self.assertTrue(review.metadata(self.conn, ident)["deleted"])


if __name__ == "__main__":
    unittest.main()

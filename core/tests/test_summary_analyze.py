"""``review.analyze`` with pieces that fail (SUM-5), through the stand-in helper.

A piece the model filters or that is not summarised is skipped and the rest is
summarised; the record's ``analysis_status`` says which: ``ready``, ``filtered``,
``incomplete`` or ``refused``. Synthetic text only (``tests/summary_standin.py``).
"""
import functools
import re
import tempfile
import unittest
from pathlib import Path

from escuchito_core import review, summary_helper
from tests.summary_standin import Standin, transcript


class StandinCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="escuchito-summary-analyze-")
        self.addCleanup(folder.cleanup)
        self.standin = Standin(Path(folder.name))
        self.invoke = functools.partial(summary_helper.call, helper=self.standin.path, timeout=3)

    def analyze(self, *tags, **kwargs):
        return review.analyze(transcript(*tags), "en", invoke=self.invoke, **kwargs)


class PieceOutcomeTests(StandinCase):
    def test_a_filtered_piece_is_skipped_and_the_rest_summarised(self):
        self.standin.rules(PIECE2="filter")
        result = self.analyze("PIECE1", "PIECE2", "PIECE3")
        self.assertEqual(result["analysis_chunks"], 3)
        self.assertEqual(result["analysis_status"], "filtered")
        self.assertEqual(result["summary"], "Summary PIECE1+PIECE3")

    def test_a_piece_not_summarised_makes_the_summary_incomplete(self):
        for rule in ("hang", "fail", "crash"):
            with self.subTest(rule=rule):
                self.standin.rules(PIECE1=rule)
                result = self.analyze("PIECE1", "PIECE2", "PIECE3")
                self.assertEqual((result["analysis_status"], result["summary"]),
                                 ("incomplete", "Summary PIECE2+PIECE3"))

    def test_every_piece_filtered_is_refused_with_a_first_words_title(self):
        self.standin.rules(PIECE1="filter", PIECE2="refuse")
        result = self.analyze("PIECE1", "PIECE2")
        self.assertEqual({k: result[k] for k in ("analysis_status", "title", "summary", "topics", "participants")},
                         {"analysis_status": "refused", "title": "a synthetic line about the garden a synthetic…",
                          "summary": "", "topics": [], "participants": []})

    def test_no_piece_summarised_and_one_not_answered_is_incomplete_with_no_text(self):
        for tags, rules in ((("PIECE1",), {"PIECE1": "hang"}),
                            (("PIECE1", "PIECE2"), {"PIECE1": "filter", "PIECE2": "fail"})):
            with self.subTest(rules=rules):
                self.standin.rules(**rules)
                result = self.analyze(*tags)
                self.assertEqual((result["analysis_status"], result["title"], result["summary"]),
                                 ("incomplete", "a synthetic line about the garden a synthetic…", ""))

    def test_a_failed_merge_joins_the_piece_summaries_without_a_flag(self):
        for rule in ("fail", "filter", "off", "hang"):
            with self.subTest(rule=rule):
                self.standin.rules(merge=rule)
                result = self.analyze("PIECE1", "PIECE2", "PIECE3")
                self.assertEqual((result["analysis_status"], result["title"], result["summary"]),
                                 ("ready", "Title PIECE1", "Summary PIECE1\nSummary PIECE2\nSummary PIECE3"))

    def test_a_failed_merge_keeps_the_flag_of_a_skipped_piece(self):
        self.standin.rules(merge="fail", PIECE2="filter")
        result = self.analyze("PIECE1", "PIECE2", "PIECE3")
        self.assertEqual((result["analysis_status"], result["summary"]),
                         ("filtered", "Summary PIECE1\nSummary PIECE3"))

    def test_an_unavailable_model_is_raised_not_counted_as_a_skipped_piece(self):
        self.standin.rules(PIECE2="off")
        with self.assertRaises(summary_helper.Unavailable):
            self.analyze("PIECE1", "PIECE2", "PIECE3")

    def test_a_malformed_reply_leaves_only_its_piece_not_summarised(self):  # S5
        for change in ({"title": None}, {"topics": [3]}, {"participants": ["Alpha"]},
                       {"participants": [{"name": "Alpha"}]}):
            with self.subTest(change=change):
                def invoke(chunk, language):
                    reply = self.invoke(chunk, language)
                    return {**reply, **change} if "PIECE2" in chunk and not chunk.startswith(review.MERGE_PROMPT) else reply
                result = review.analyze(transcript("PIECE1", "PIECE2", "PIECE3"), "en", invoke=invoke)
                self.assertEqual((result["analysis_status"], result["summary"]), ("incomplete", "Summary PIECE1+PIECE3"))

    def test_a_filtered_piece_outranks_one_not_summarised(self):
        self.standin.rules(PIECE1="fail", PIECE3="refuse")
        result = self.analyze("PIECE1", "PIECE2", "PIECE3")
        self.assertEqual((result["analysis_status"], result["summary"]), ("filtered", "Summary PIECE2"))


class MergeTests(unittest.TestCase):
    """SUM-5: when a merging call fails, the piece summaries are joined without it."""

    def test_every_piece_summary_reaches_the_summary_when_a_merge_fails(self):  # S2
        tags = [f"PIECE{n}" for n in range(1, 32)]
        for failing in ("the first merge", "every merge"):
            with self.subTest(failing=failing):
                merges = []

                def invoke(chunk, language):
                    found = " ".join(sorted(set(re.findall(r"PIECE\d+", chunk)), key=lambda t: int(t[5:])))
                    if not chunk.startswith(review.MERGE_PROMPT):  # a piece: two sentences, about 300 characters
                        return {"title": f"Title {found}", "summary": f"Summary {found}. " + "a synthetic sentence " * 14,
                                "topics": [], "participants": []}
                    merges.append(found)
                    if failing == "every merge" or len(merges) == 1:
                        raise summary_helper.NotSummarised("no answer within 60 seconds")
                    return {"title": "Merged", "summary": f"Merged {found}", "topics": [], "participants": []}

                result = review.analyze(transcript(*tags), "en", invoke=invoke)
                self.assertEqual(result["analysis_status"], "ready")
                self.assertEqual([t for t in tags if not re.search(rf"\b{t}\b", result["summary"])], [])


class RetryTests(StandinCase):
    """A retry passes the last attempt's ``analysis_pieces`` and the states to send again;
    every other piece keeps its last outcome, and a summarised one is never sent again."""

    def first(self, **rules):
        self.standin.rules(**rules)
        result = self.analyze("PIECE1", "PIECE2", "PIECE3")
        self.standin.log.unlink()
        return result["analysis_pieces"]

    def test_only_the_pieces_not_summarised_are_sent_again(self):
        pieces = self.first(PIECE2="fail")
        self.standin.rules()
        result = self.analyze("PIECE1", "PIECE2", "PIECE3", previous=pieces, resend=("failed",))
        self.assertEqual([(c["tags"], c["merge"]) for c in self.standin.calls()][0], (["PIECE2"], False))
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [0, 1, 0])
        self.assertEqual((result["analysis_status"], result["summary"]), ("ready", "Summary PIECE1+PIECE2+PIECE3"))

    def test_a_filtered_piece_is_kept_unless_filtered_pieces_are_sent_again(self):
        pieces = self.first(PIECE1="fail", PIECE2="filter")
        self.standin.rules()
        result = self.analyze("PIECE1", "PIECE2", "PIECE3", previous=pieces, resend=("failed",))
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [1, 0, 0])
        self.assertEqual((result["analysis_status"], result["summary"]), ("filtered", "Summary PIECE1+PIECE3"))
        result = self.analyze("PIECE1", "PIECE2", "PIECE3", previous=result["analysis_pieces"],
                              resend=("filtered", "failed"))
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [1, 1, 0])
        self.assertEqual(result["analysis_status"], "ready")

    def test_a_change_of_language_sends_every_piece_again(self):
        pieces = self.first(PIECE2="fail")
        review.analyze(transcript("PIECE1", "PIECE2", "PIECE3"), "es", invoke=self.invoke,
                       previous=pieces, resend=("failed",))
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [1, 1, 1])

    def test_a_ready_summary_keeps_no_pieces(self):
        self.assertEqual(self.first(), [])


if __name__ == "__main__":
    unittest.main()

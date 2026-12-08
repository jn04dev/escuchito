"""One call of the summary helper (SUM-1, SUM-5), through a stand-in script.

``summary_helper.call`` runs the helper once on one piece, within a time limit, and sorts
a failure into filtered, not summarised or unavailable. The stand-in answers as
``build/summarize.swift`` does (``tests/summary_standin.py``). Synthetic text only.
"""
import os
import tempfile
import time
import unittest
from pathlib import Path

from escuchito_core import summary_helper
from tests.summary_standin import Standin


class HelperCallTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="escuchito-summary-helper-")
        self.addCleanup(folder.cleanup)
        self.standin = Standin(Path(folder.name))

    def call(self, text="the PIECE1 part", **kwargs):
        return summary_helper.call(text, "es", helper=self.standin.path, **kwargs)

    def test_an_answer_is_returned_with_the_language_passed(self):
        result = self.call()
        self.assertEqual(result["title"], "Title PIECE1")
        self.assertEqual(result["summary"], "Summary PIECE1")
        self.assertEqual([c["language"] for c in self.standin.calls()], ["es"])

    def test_a_blocked_or_refused_piece_is_filtered(self):
        for rule in ("filter", "refuse"):
            with self.subTest(rule=rule):
                self.standin.rules(star=rule)
                with self.assertRaises(summary_helper.Filtered):
                    self.call()

    def test_any_other_failure_is_not_summarised_and_not_filtered(self):
        for rule in ("fail", "crash", "garble", "blank"):
            with self.subTest(rule=rule):
                self.standin.rules(star=rule)
                with self.assertRaises(summary_helper.NotSummarised) as caught:
                    self.call()
                self.assertNotIsInstance(caught.exception, summary_helper.Filtered)

    def test_an_unavailable_model_is_neither_filtered_nor_not_summarised(self):
        self.standin.rules(star="off")
        with self.assertRaises(summary_helper.Unavailable) as caught:
            self.call()
        self.assertEqual(caught.exception.reason, "appleIntelligenceNotEnabled")
        self.assertNotIsInstance(caught.exception, (summary_helper.Filtered, summary_helper.NotSummarised))

    def test_a_helper_that_cannot_start_is_unavailable(self):
        for helper in (self.standin.path.with_name("absent"), self.standin.log.parent):
            with self.subTest(helper=helper.name), self.assertRaises(summary_helper.Unavailable) as caught:
                summary_helper.call("the PIECE1 part", "en", helper=helper)
            self.assertEqual(caught.exception.reason, "helperMissing")

    def test_a_hung_call_ends_at_the_limit_and_leaves_nothing_running(self):
        self.standin.rules(star="hang")
        started = time.monotonic()
        with self.assertRaises(summary_helper.NotSummarised):
            self.call(timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        pids = [c["pid"] for c in self.standin.calls()] + self.standin.children()
        self.assertEqual(len(pids), 2)
        deadline = time.monotonic() + 5
        while any(_running(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual([pid for pid in pids if _running(pid)], [])

    def test_the_limit_is_60_seconds_by_default(self):
        self.assertEqual(summary_helper.TIME_LIMIT_S, 60)  # SUM-5; today's 300 at review.py:231


ABSENT = object()


class ReplyCheckTests(unittest.TestCase):
    """``summary_helper.checked`` takes a reply only when it is whole (S5): ``title`` a
    string, ``topics`` a list of strings, and each participant an object with a string
    ``name`` and ``evidence``. A malformed reply is not summarised."""

    REPLY = {"title": "Title", "summary": "Summary", "topics": ["Topic"],
             "participants": [{"name": "Alpha", "evidence": "Alpha: a synthetic line."}]}

    def assert_not_summarised(self, field, *values):
        for value in values:
            reply = {key: (value if key == field else kept) for key, kept in self.REPLY.items()}
            reply = {key: kept for key, kept in reply.items() if kept is not ABSENT}
            with self.subTest(**{field: "absent" if value is ABSENT else repr(value)}):
                with self.assertRaises(summary_helper.NotSummarised):
                    summary_helper.checked(reply)

    def test_a_reply_without_a_string_title_is_not_summarised(self):
        self.assert_not_summarised("title", ABSENT, None, 3, ["Title"])

    def test_a_topic_that_is_not_a_string_is_not_summarised(self):
        self.assert_not_summarised("topics", ["Topic", 3], [None], [["Topic"]])

    def test_a_participant_without_a_string_name_is_not_summarised(self):
        self.assert_not_summarised("participants", ["Alpha"], [None], [{"evidence": "Alpha: a line."}],
                                   [{"name": None, "evidence": "Alpha: a line."}], [{"name": 3, "evidence": "Alpha: a line."}])

    def test_a_participant_without_string_evidence_is_not_summarised(self):
        self.assert_not_summarised("participants", [{"name": "Alpha"}], [{"name": "Alpha", "evidence": None}],
                                   [{"name": "Alpha", "evidence": ["Alpha: a line."]}])


def _running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


if __name__ == "__main__":
    unittest.main()

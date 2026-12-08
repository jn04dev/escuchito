"""``library.retry_summary`` (SUM-5: a retry action exists for a filtered, incomplete or
refused summary), through ``summary_service.handlers`` and the summary loop.

Synthetic transcripts only; every store and folder is made by the test.
"""
import threading
import unittest

from escuchito_core import review, services, summary_service
from escuchito_core.db import open_db
from escuchito_core.library import change_mark
from tests.test_summary_loop import HOUR, LoopCase


class RetrySummaryTests(LoopCase):
    def setUp(self):
        super().setUp()
        ctx = services.ServiceContext(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                      settings=self.ctx.settings, jobs=None, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=threading.Event())
        self.retry = summary_service.handlers(ctx)["library.retry_summary"]

    def test_a_filtered_summary_is_retried_at_once_with_its_filtered_piece(self):
        self.standin.rules(PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2")
        self.step_at(0)
        mark = change_mark.current(self.conn)[0]
        self.assertEqual(self.retry({"id": ident}), {"id": ident, "analysis_status": "pending"})
        self.assertGreater(int(change_mark.current(self.conn)[0]), int(mark))  # library_changed
        self.standin.rules()
        self.assertEqual(self.step_at(10), ident)
        self.assertEqual(self.standin.piece_calls("PIECE2"), 2)
        self.assertEqual(self.standin.piece_calls("PIECE1"), 1)
        self.assertEqual(self.record(ident)["analysis_status"], "ready")

    def test_a_retry_that_meets_an_unavailable_model_still_sends_the_filtered_piece(self):  # S1
        self.standin.rules(PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.retry({"id": ident})
        self.standin.rules(star="off")
        self.assertEqual(self.step_at(10), ident)
        self.assertEqual(self.record(ident)["analysis_status"], "unavailable")
        self.standin.rules()
        self.assertEqual(self.step_at(10 + HOUR), ident)
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"]), ("ready", "Summary PIECE1+PIECE2+PIECE3"))
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [1, 3, 1])

    def test_each_state_with_a_retry_action_goes_back_to_pending(self):
        for status in ("filtered", "incomplete", "refused", "unavailable", "error", "pending"):
            with self.subTest(status=status):
                ident = self.recording("PIECE1", meta={"analysis_status": status, "summary": "Kept"})
                self.assertEqual(self.retry({"id": ident})["analysis_status"], "pending")
                self.assertEqual((self.record(ident)["analysis_status"], self.record(ident)["summary"]),
                                 ("pending", "Kept"))

    def test_a_summary_with_nothing_to_retry_is_refused_and_left_alone(self):
        for meta in ({"analysis_status": "ready"}, {"analysis_status": "no_conversation"},
                     {"analysis_status": "analyzing"}, {},
                     {"analysis_status": "filtered", "deleted": True},
                     {"analysis_status": "filtered", "trashed_at": "2026-11-20T12:00:00+00:00"}):
            with self.subTest(meta=meta):
                ident = self.recording("PIECE1", meta=meta)
                with self.assertRaises(ValueError):
                    self.retry({"id": ident})
                self.assertEqual(self.record(ident), meta)

    def test_a_bad_or_unknown_id_is_refused(self):
        for params in (None, {}, {"id": "1"}, {"id": True}, {"id": 999}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.retry(params)


if __name__ == "__main__":
    unittest.main()

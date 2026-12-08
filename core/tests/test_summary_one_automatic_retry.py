"""SUM-5's one automatic retry of an ``incomplete`` summary stays one past an unavailable model.

The retry that meets an unavailable model records ``unavailable``; SUM-2's hourly try that
follows is the retry it owed, so it carries the retry's automatic flag, and a summary
still ``incomplete`` after it is not retried by itself again. Synthetic transcripts only.
"""
import unittest

from tests import test_summary_loop

HOUR = test_summary_loop.HOUR


class OneAutomaticRetryTests(test_summary_loop.LoopCase):
    def test_an_automatic_retry_that_meets_an_unavailable_model_is_still_the_one(self):
        self.standin.rules(PIECE2="fail")
        ident = self.recording("PIECE1", "PIECE2")
        self.step_at(0)
        self.assertEqual(self.record(ident)["analysis_status"], "incomplete")
        self.standin.rules(star="off")
        self.assertEqual(self.step_at(HOUR), ident)   # SUM-5's one automatic retry
        self.assertEqual(self.record(ident)["analysis_status"], "unavailable")
        self.standin.rules(PIECE2="fail")
        self.assertEqual(self.step_at(2 * HOUR), ident)   # SUM-2's hourly try: the retry owed
        self.assertEqual(self.record(ident)["analysis_status"], "incomplete")
        calls = self.standin.piece_calls("PIECE2")
        for hours in (3, 4, 72):
            self.summariser = self.make()
            self.assertIsNone(self.step_at(hours * HOUR))
        self.assertEqual(self.standin.piece_calls("PIECE2"), calls)


if __name__ == "__main__":
    unittest.main()

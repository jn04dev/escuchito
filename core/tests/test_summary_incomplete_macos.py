"""An ``incomplete`` summary holding a filtered piece is retried once after a macOS change.

SUM-5's version-change retry applies to a filtered piece in any record, as its hourly
retry applies to the pieces not summarised in a ``filtered`` one (the coordinator's ruling
on L08's deferred row 10). A summary with no piece summarised, one filtered and one not,
is ``incomplete``, so ``due`` gives it the same retry. Synthetic transcripts only.
"""
import unittest

from tests import test_summary_loop


class IncompleteMacosChangeTests(test_summary_loop.LoopCase):
    def test_an_incomplete_summary_with_a_filtered_piece_is_retried_once_after_a_macos_change(self):
        self.standin.rules(PIECE1="fail", PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2")
        self.step_at(0)
        self.assertEqual(self.record(ident)["analysis_status"], "incomplete")
        self.standin.rules()
        self.summariser = self.make()
        self.assertEqual(self.step_at(10, macos="27.3"), ident)
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2")], [2, 2])
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["analysis_macos"]), ("ready", "27.3"))

    def test_an_incomplete_summary_with_no_filtered_piece_still_waits_its_hour(self):
        self.standin.rules(PIECE1="fail")
        self.recording("PIECE1", "PIECE2")
        self.step_at(0)
        self.summariser = self.make()
        self.assertIsNone(self.step_at(10, macos="27.3"))


if __name__ == "__main__":
    unittest.main()

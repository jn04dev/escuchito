"""``library.retry_summary``'s refusals and its one pre-upgrade case (SUM-3, SUM-5).

A summary edited by hand is never made again by the loop, so its retry action is refused
rather than left ``pending`` for good. A summary made before the upgrade and left
``analyzing`` is never made again by itself (SUM-3) and would show as still working for
good, so its retry action is taken. Synthetic transcripts only.
"""
import unittest

from escuchito_core import summary_service
from tests import test_summary_loop


class RetryActionCase(test_summary_loop.LoopCase):
    def retry(self, ident):
        return summary_service.handlers(self.ctx)["library.retry_summary"]({"id": ident})


class EditedRetryTests(RetryActionCase):
    def test_a_summary_edited_by_hand_is_refused_in_every_state(self):
        for status in ("filtered", "incomplete", "refused", "unavailable", "error", "pending", "analyzing", None):
            with self.subTest(status=status):
                meta = {"title": "Mine", "summary": "Mine.", "edited": True, "analysis_attempted_at": 1,
                        **({"analysis_status": status} if status else {})}
                ident = self.recording("PIECE1", meta=meta)
                with self.assertRaisesRegex(ValueError, "edited"):
                    self.retry(ident)
                self.assertEqual(self.record(ident), meta)



class PreUpgradeAnalyzingTests(RetryActionCase):
    def test_a_summary_made_before_the_upgrade_and_left_analyzing_can_be_retried(self):
        old = {"analysis_status": "analyzing", "title": "Old title", "summary": "Old summary.",
               "topics": [], "participants": []}
        ident = self.recording("PIECE1", meta=old)
        self.assertEqual(self.retry(ident), {"id": ident, "analysis_status": "pending"})
        self.assertEqual(self.make().step(), ident)
        self.assertEqual(self.record(ident)["summary"], "Summary PIECE1")

    def test_an_analyzing_summary_this_build_is_making_is_still_refused(self):
        for meta in ({"analysis_status": "analyzing", "summary": "S.", "title": "T", "analysis_attempted_at": 1},
                     {"analysis_status": "analyzing", "summary": "", "title": ""}):
            with self.subTest(meta=meta):
                ident = self.recording("PIECE1", meta=meta)
                with self.assertRaises(ValueError):
                    self.retry(ident)


if __name__ == "__main__":
    unittest.main()

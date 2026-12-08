"""``library.recording`` says why a summary is unavailable (SUM-2; L08 deferred row 5).

The reader words SUM-2's "why there is no summary" from ``summary.reason``. Each record
here is written by the core's own writer of the unavailable state
(``summary_analysis.unavailable``), fed the exception the helper's call raises, so the
reason read back is the one the core stores, never one the test placed. Synthetic store.
"""
import unittest
from pathlib import Path

from escuchito_core import summary_analysis, summary_helper
from escuchito_core.library import query

from tests._library_store import StoreCase

T0 = "2026-11-17T10:00:00-07:00"


class SummaryReasonTests(StoreCase):
    def reason_of(self, review):
        return query.recording_view(self.conn, self.session(T0, review=review))["summary"]["reason"]

    def unavailable(self, exc):
        return self.reason_of({"summary": "", **summary_analysis.unavailable(exc)})

    def from_helper(self, reason):
        """The helper's envelope: exit 1, ``kind: unavailable`` and its reason code."""
        return self.unavailable(summary_helper.Unavailable(reason, "Apple Intelligence is unavailable."))

    # The four codes the helper maps from macOS (build/summarize.swift), and its ``other``.
    def test_device_not_eligible(self):
        self.assertEqual(self.from_helper("deviceNotEligible"), "deviceNotEligible")

    def test_apple_intelligence_not_enabled(self):
        self.assertEqual(self.from_helper("appleIntelligenceNotEnabled"), "appleIntelligenceNotEnabled")

    def test_model_not_ready(self):
        self.assertEqual(self.from_helper("modelNotReady"), "modelNotReady")

    def test_assets_unavailable(self):
        self.assertEqual(self.from_helper("assetsUnavailable"), "assetsUnavailable")

    def test_other(self):
        self.assertEqual(self.from_helper("other"), "other")

    def test_helper_missing_from_a_helper_that_cannot_start(self):
        with self.assertRaises(summary_helper.Unavailable) as raised:
            summary_helper.call("PIECE1", "en", helper=Path(self.root) / "no-such-helper")
        self.assertEqual(self.unavailable(raised.exception), "helperMissing")

    def test_an_envelope_with_no_reason_is_null(self):
        # ``summary_helper.call`` stores "" when the helper names no reason: no code to word.
        self.assertIsNone(self.from_helper(""))

    def stored(self, reason):
        """An unavailable record whose stored reason is ``reason``, as only a hand edit leaves it."""
        return self.reason_of({"summary": "", "analysis_status": "unavailable", "analysis_unavailable_reason": reason})

    def test_a_stored_reason_that_is_not_a_code_is_null(self):
        # Every writer stores a string; summary.reason stays a string or null whatever the store holds.
        for reason in (123, True, [], {}, "", ["modelNotReady"], {"code": "modelNotReady"}):
            with self.subTest(reason=reason):
                self.assertIsNone(self.stored(reason))

    def test_a_stored_code_is_the_reason(self):
        self.assertEqual(self.stored("modelNotReady"), "modelNotReady")

    def test_null_when_the_summary_is_not_unavailable(self):
        self.assertIsNone(self.reason_of({"summary": "A short summary.", "analysis_status": "ready",
                                          "analysis_unavailable_reason": ""}))
        # A reason left from an earlier attempt does not outlive its state.
        self.assertIsNone(self.reason_of({"summary": "", "analysis_status": "pending",
                                          "analysis_unavailable_reason": "modelNotReady"}))
        self.assertIsNone(self.reason_of({"summary": "A summary from before 1.0.0."}))
        self.assertIsNone(self.reason_of(None))


if __name__ == "__main__":
    unittest.main()

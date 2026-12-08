"""A helper failure is filtered or unavailable only in its failure envelope (SUM-2, SUM-5).

``build/summarize.swift`` fails with exit 1, a non-empty string ``error`` and a ``kind``.
Only that envelope is sorted by its ``kind``; any other reply that is not a summary (an
``error`` key at exit 0, a ``null`` error, an unknown kind, another exit code) is not
summarised, so a broken helper is never taken for a filter. The rule is swept over
generated replies through a stand-in for the process. Synthetic text only.
"""
import itertools
import json
import unittest
from unittest import mock

from escuchito_core import summary_helper

GOOD = {"title": "T", "summary": "S", "topics": [], "participants": []}
ABSENT = object()


class FakeProcess:
    def __init__(self, out, returncode):
        self.out, self.returncode, self.pid = out, returncode, 0

    def communicate(self, data=None, timeout=None):
        return self.out, None


def expected(reply, code):
    """The class ``call`` must give ``reply`` at exit ``code``, or None for a summary."""
    error, kind = reply.get("error", ABSENT), reply.get("kind", ABSENT)
    envelope = code == 1 and isinstance(error, str) and error.strip() != ""
    if envelope and kind == "filtered":
        return summary_helper.Filtered
    if envelope and kind == "unavailable":
        return summary_helper.Unavailable
    if "error" in reply or code:
        return summary_helper.NotSummarised
    return None


class EnvelopeSweepTests(unittest.TestCase):
    def call(self, out, code):
        with mock.patch.object(summary_helper.subprocess, "Popen", return_value=FakeProcess(out, code)):
            return summary_helper.call("the PIECE1 part", "en", helper="/nonexistent/helper")

    def test_every_generated_reply_is_sorted_by_the_failure_envelope_alone(self):
        errors = (ABSENT, None, "", "  ", "blocked", 5, ["x"], {"a": 1})
        kinds = (ABSENT, None, "filtered", "unavailable", "failed", "other", "", 3)
        reasons = (ABSENT, "appleIntelligenceNotEnabled")
        for error, kind, reason, body, code in itertools.product(
                errors, kinds, reasons, ({}, GOOD), (0, 1, 2, 3, -9)):
            reply = dict(body)
            for key, value in (("error", error), ("kind", kind), ("reason", reason)):
                if value is not ABSENT:
                    reply[key] = value
            want = expected(reply, code)
            out = json.dumps(reply).encode("utf-8")
            with self.subTest(reply=reply, code=code):
                if want is None:
                    if body:
                        self.assertEqual(self.call(out, code), reply)
                    else:
                        with self.assertRaises(summary_helper.NotSummarised):
                            self.call(out, code)   # no summary: ``checked`` refuses it
                    continue
                with self.assertRaises(summary_helper.Failure) as caught:
                    self.call(out, code)
                self.assertIs(type(caught.exception), want)

    def test_a_null_error_at_exit_0_is_not_taken_for_a_filter(self):
        with self.assertRaises(summary_helper.NotSummarised):
            self.call(json.dumps({"error": None, "kind": "filtered"}).encode(), 0)


if __name__ == "__main__":
    unittest.main()

"""An attempt a quit interrupts is made again at the next launch as it was owed (SUM-5).

The attempt's record says ``analyzing`` once it starts. At the next launch it used to be
made again as a first attempt, sending every piece not summarised: a retry of a
``filtered`` summary's missing piece then sent its filtered piece again on the same macOS
version. The record now keeps the outcomes the attempt sends again
(``analysis_resend``), and the attempt is made again with them and with its automatic
flag; a macOS version changed in between adds the filtered pieces, as SUM-5's version
retry does. A record from before that field (or with it unreadable) keeps its automatic
flag, and an automatic attempt sends again the pieces not summarised only (ADV-1).
Synthetic transcripts only (``tests/summary_standin.py``).
"""
import json
import unittest

from escuchito_core import summary_loop, summary_service
from tests import test_summary_loop

HOUR = test_summary_loop.HOUR


class Quit(BaseException):
    """The app quitting mid-attempt: nothing below the loop catches it."""


class QuitCase(test_summary_loop.LoopCase):
    def quit_during_the_attempt(self, seconds, **kwargs):
        """One pass at ``seconds`` whose first helper call is cut short by a quit."""
        def invoke(text, language):
            raise Quit()
        summariser = summary_loop.Summariser(self.ctx, invoke=invoke, clock=lambda: self.now,
                                             macos=lambda: self.macos)
        self.now = test_summary_loop.T0 + seconds
        self.macos = kwargs.get("macos", self.macos)
        with self.assertRaises(Quit):
            summariser.step()

    def calls(self):
        return [self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")]


class InterruptedAttemptTests(QuitCase):
    def test_an_interrupted_retry_of_a_missing_piece_does_not_send_the_filtered_piece(self):
        self.standin.rules(PIECE1="fail", PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.assertEqual(self.record(ident)["analysis_status"], "filtered")
        self.quit_during_the_attempt(HOUR)   # its one automatic retry, cut short
        self.assertEqual(self.record(ident)["analysis_status"], "analyzing")
        self.standin.rules(PIECE2="filter")
        self.summariser = self.make()        # the next launch, the same macOS version
        self.assertEqual(self.step_at(HOUR + 10), ident)
        self.assertEqual(self.calls(), [2, 1, 1])
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"]), ("filtered", "Summary PIECE1+PIECE3"))
        self.assertTrue(data["analysis_auto_retried"])
        self.summariser = self.make()
        self.assertIsNone(self.step_at(72 * HOUR))   # still SUM-5's one automatic retry

    def test_an_interrupted_retry_action_still_sends_every_piece_not_summarised(self):
        self.standin.rules(PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2")
        self.step_at(0)
        summary_service.handlers(self.ctx)["library.retry_summary"]({"id": ident})
        self.quit_during_the_attempt(10)
        self.standin.rules()
        self.summariser = self.make()
        self.assertEqual(self.step_at(20), ident)
        self.assertEqual(self.calls()[:2], [1, 2])
        self.assertEqual(self.record(ident)["analysis_status"], "ready")

    def test_an_interrupted_retry_sends_the_filtered_piece_once_macos_has_changed(self):
        self.standin.rules(PIECE1="fail", PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.quit_during_the_attempt(HOUR)
        self.standin.rules()
        self.summariser = self.make()
        self.assertEqual(self.step_at(HOUR + 10, macos="27.3"), ident)
        self.assertEqual(self.calls(), [2, 2, 1])
        self.assertEqual(self.record(ident)["analysis_status"], "ready")


class OlderRecordTests(QuitCase):
    """The record an interrupted attempt leaves, as a build before ``analysis_resend``
    wrote it (the same fields without it), or with the field of another type."""

    def interrupted_retry(self, **resend):
        """A ``filtered`` summary (PIECE1 not summarised, PIECE2 filtered) whose automatic
        retry a quit cut short; its ``analysis_resend`` dropped, or set to ``resend``."""
        self.standin.rules(PIECE1="fail", PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.quit_during_the_attempt(HOUR)
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["analysis_auto_retried"]), ("analyzing", True))
        del data["analysis_resend"]
        data.update(resend)
        self.conn.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(data), f"review.{ident}"))
        self.conn.commit()
        self.summariser = self.make()        # the next launch
        return ident

    def test_an_older_interrupted_retry_does_not_send_the_filtered_piece(self):
        ident = self.interrupted_retry()
        self.standin.rules(PIECE1="fail", PIECE2="filter")
        self.assertEqual(self.step_at(HOUR + 10), ident)
        self.assertEqual(self.calls(), [2, 1, 1])
        data = self.record(ident)
        self.assertEqual(data["analysis_status"], "filtered")
        self.assertTrue(data["analysis_auto_retried"])
        self.summariser = self.make()
        self.assertIsNone(self.step_at(72 * HOUR))   # still SUM-5's one automatic retry

    def test_an_older_interrupted_retry_keeps_its_flag_once_macos_has_changed(self):
        ident = self.interrupted_retry()
        self.standin.rules(PIECE1="fail")
        self.assertEqual(self.step_at(HOUR + 10, macos="27.3"), ident)
        self.assertEqual(self.calls(), [2, 2, 1])   # SUM-5's version retry
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["analysis_auto_retried"]), ("incomplete", True))
        self.summariser = self.make()
        self.assertIsNone(self.step_at(72 * HOUR))

    def test_an_interrupted_retry_with_an_unreadable_field_does_not_send_the_filtered_piece(self):
        for value in (None, "failed", "", {"failed": True}, {"filtered": True}, 1, 0.5, True, ["bogus"], [None], [["failed"]]):
            with self.subTest(analysis_resend=value):
                before = self.calls()
                ident = self.interrupted_retry(analysis_resend=value)
                self.standin.rules(PIECE1="fail", PIECE2="filter")
                self.assertEqual(self.step_at(HOUR + 10), ident)
                self.assertEqual([a - b for a, b in zip(self.calls(), before)], [2, 1, 1])
                self.assertTrue(self.record(ident)["analysis_auto_retried"])
                self.summariser = self.make()
                self.assertIsNone(self.step_at(72 * HOUR))

    def test_an_older_interrupted_retry_action_still_sends_every_piece_not_summarised(self):
        self.standin.rules(PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2")
        self.step_at(0)
        summary_service.handlers(self.ctx)["library.retry_summary"]({"id": ident})
        self.quit_during_the_attempt(10)
        data = self.record(ident)
        del data["analysis_resend"]
        self.conn.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(data), f"review.{ident}"))
        self.conn.commit()
        self.standin.rules()
        self.summariser = self.make()
        self.assertEqual(self.step_at(20), ident)
        self.assertEqual(self.calls()[:2], [1, 2])
        self.assertEqual(self.record(ident)["analysis_status"], "ready")


if __name__ == "__main__":
    unittest.main()

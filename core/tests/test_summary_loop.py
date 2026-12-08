"""The summary loop's retry rules (SUM-2, SUM-5) through the stand-in helper.

``summary_loop.Summariser.step`` is one pass of the app task, with the clock, the macOS
version and the helper call injected. Synthetic transcripts only
(``tests/summary_standin.py``); every store and folder is made by the test.
"""
import functools
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from escuchito_core import review, summary_helper, summary_loop
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.settings import Settings
from tests.summary_standin import Standin, transcript

NOW = "2026-11-20T12:00:00+00:00"
T0 = 1_800_000_000
HOUR = 3600


class LoopCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="escuchito-summary-loop-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = Paths(home=root / "home", transcripts_dir=root / "out")
        self.paths.ensure_dirs()
        self.paths.library_dir.mkdir(parents=True, exist_ok=True)
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        (root / "helper").mkdir()
        self.standin = Standin(root / "helper")
        self.now, self.macos = T0, "27.2.1"
        self.ctx = SimpleNamespace(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                   settings=lambda: Settings(consent_accepted=True))
        self.summariser = self.make()

    def make(self):
        """A new ``Summariser``, as after an app restart."""
        return summary_loop.Summariser(
            self.ctx, invoke=functools.partial(summary_helper.call, helper=self.standin.path, timeout=2),
            clock=lambda: self.now, macos=lambda: self.macos)

    def recording(self, *tags, meta=None):
        n = self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] + 1
        path = self.paths.library_dir / f"recording-{n}.md"
        path.write_text(transcript(*tags) + "\n", encoding="utf-8")
        ident = self.conn.execute(
            "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at,transcript_path) "
            "VALUES (?,?,?,?,?,?,?)", (f"synthetic-{n}", "ingest", "published", NOW, NOW, NOW, str(path))).lastrowid
        if meta is not None:
            self.conn.execute("INSERT INTO meta(key,value) VALUES (?,?)", (f"review.{ident}", json.dumps(meta)))
        self.conn.commit()
        return ident

    def record(self, ident):
        return review.metadata(self.conn, ident)

    def step_at(self, seconds_after_t0, *, macos=None):
        self.now = T0 + seconds_after_t0
        self.macos = macos or self.macos
        return self.summariser.step()


class FirstAttemptTests(LoopCase):
    def test_a_recording_is_summarised_and_the_attempt_noted(self):
        ident = self.recording("PIECE1", "PIECE2")
        self.assertEqual(self.step_at(0), ident)
        data = self.record(ident)
        self.assertEqual({k: data[k] for k in ("analysis_status", "summary", "analysis_macos", "analysis_attempted_at")},
                         {"analysis_status": "ready", "summary": "Summary PIECE1+PIECE2",
                          "analysis_macos": "27.2.1", "analysis_attempted_at": T0})

    def test_a_summary_made_before_the_upgrade_is_kept(self):  # SUM-3
        for old in ({"analysis_status": "ready", "title": "Old title", "summary": "Old summary.",
                     "topics": ["Old"], "participants": [], "analysis_chunks": 1},
                    {"analysis_status": "error", "title": "Mine", "summary": "Mine.", "edited": True}):
            with self.subTest(status=old["analysis_status"]):
                ident = self.recording("PIECE1", meta=old)
                self.assertIsNone(self.step_at(0))
                self.assertEqual(self.record(ident), old)
        self.assertEqual(self.standin.calls(), [])

    def test_a_summary_made_before_the_upgrade_is_kept_in_any_state_until_a_retry_is_asked(self):  # SUM-3
        old = {"title": "Old title", "summary": "Old summary.", "topics": ["Old"], "participants": []}
        for status in ("error", "analyzing", None):
            with self.subTest(status=status):
                meta = {**old, **({"analysis_status": status} if status else {})}
                ident = self.recording("PIECE1", meta=meta)
                self.assertIsNone(self.make().step())
                self.assertEqual(self.record(ident), meta)
        self.assertEqual(self.standin.calls(), [])
        ident = self.recording("PIECE1", meta={**old, "analysis_status": "pending"})  # a retry action
        self.assertEqual(self.make().step(), ident)
        self.assertEqual(self.record(ident)["summary"], "Summary PIECE1")

    def test_the_summary_is_asked_for_in_the_apps_language(self):  # SUM-1
        self.ctx.settings = lambda: Settings(consent_accepted=True, language="es")
        self.recording("PIECE1", "PIECE2")
        self.step_at(0)
        self.assertEqual({c["language"] for c in self.standin.calls()}, {"es"})

    def test_the_transcript_is_unaffected_in_every_case(self):  # SAT-22
        cases = ({}, {"PIECE2": "filter"}, {"star": "refuse"}, {"PIECE2": "hang"}, {"star": "off"},
                 {"star": "crash"}, {"merge": "fail"})
        for n, rules in enumerate(cases):
            with self.subTest(rules=rules):
                self.standin.rules(**rules)
                ident = self.recording("PIECE1", "PIECE2")
                path = review.transcript_path(self.conn, self.paths, ident)
                before = (path.read_bytes(), tuple(self.conn.execute("SELECT * FROM sessions WHERE id=?", (ident,)).fetchone()))
                self.step_at(n * 10 * HOUR)
                self.step_at(n * 10 * HOUR + HOUR, macos="99.0")
                after = (path.read_bytes(), tuple(self.conn.execute("SELECT * FROM sessions WHERE id=?", (ident,)).fetchone()))
                self.assertEqual(after, before)


class FilteredRetryTests(LoopCase):
    def no_retry_until(self, ident, hours):
        for later in (HOUR, hours * HOUR):
            self.summariser = self.make()
            self.assertIsNone(self.step_at(later))

    def test_a_filtered_or_refused_summary_is_not_retried_by_itself(self):
        for rules, status in (({"PIECE2": "filter"}, "filtered"), ({"star": "refuse"}, "refused")):
            with self.subTest(status=status):
                self.standin.rules(**rules)
                ident = self.recording("PIECE1", "PIECE2", "PIECE3")
                self.step_at(0)
                self.assertEqual(self.record(ident)["analysis_status"], status)
                calls = len(self.standin.calls())
                self.no_retry_until(ident, 72)
                self.assertEqual(len(self.standin.calls()), calls)

    def test_the_missing_piece_of_a_filtered_summary_is_retried_once_after_an_hour(self):
        self.standin.rules(PIECE1="fail", PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.standin.rules()
        self.assertIsNone(self.step_at(HOUR - 1))
        self.assertEqual(self.step_at(HOUR), ident)
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [2, 1, 1])
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"]), ("filtered", "Summary PIECE1+PIECE3"))
        self.no_retry_until(ident, 72)
        self.assertEqual(self.standin.piece_calls("PIECE1"), 2)


class MacosChangeTests(LoopCase):
    def test_a_new_macos_version_retries_a_filtered_or_refused_summary_once(self):
        for rules, status in (({"PIECE2": "filter"}, "filtered"), ({"star": "refuse"}, "refused")):
            with self.subTest(status=status):
                self.macos = "27.2.1"
                self.standin.rules(**rules)
                ident = self.recording("PIECE1", "PIECE2")
                self.step_at(0)
                self.assertEqual(self.record(ident)["analysis_status"], status)
                before = self.standin.piece_calls("PIECE2")
                self.summariser = self.make()
                self.assertEqual(self.step_at(10, macos="27.3"), ident)
                self.assertEqual(self.standin.piece_calls("PIECE2"), before + 1)
                self.assertEqual(self.record(ident)["analysis_macos"], "27.3")
                self.summariser = self.make()
                self.assertIsNone(self.step_at(72 * HOUR))

    def test_a_macos_change_retry_that_meets_an_unavailable_model_still_sends_the_filtered_piece(self):  # S1
        self.standin.rules(PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.standin.rules(star="off")                    # just after the update, the model is not ready
        self.summariser = self.make()
        self.assertEqual(self.step_at(10, macos="27.3"), ident)
        self.assertEqual(self.record(ident)["analysis_status"], "unavailable")
        self.standin.rules()
        self.assertEqual(self.step_at(10 + HOUR), ident)
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"]), ("ready", "Summary PIECE1+PIECE2+PIECE3"))
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [1, 3, 1])

    def test_a_piece_filtered_before_an_unavailable_stop_is_sent_again_after_a_macos_change(self):  # S6
        self.standin.rules(PIECE2="filter", PIECE3="off")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.assertEqual(self.record(ident)["analysis_status"], "unavailable")
        self.standin.rules()
        self.summariser = self.make()
        self.assertIsNone(self.step_at(10, macos="27.3"))  # still at most once an hour
        self.assertEqual(self.step_at(HOUR), ident)
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"]), ("ready", "Summary PIECE1+PIECE2+PIECE3"))
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [1, 2, 2])

    def test_a_filtered_summarys_unavailable_retry_is_retried_in_full_after_a_macos_change(self):  # S6
        self.standin.rules(PIECE1="fail", PIECE2="filter")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.assertEqual(self.record(ident)["analysis_status"], "filtered")
        self.standin.rules(star="off")
        self.assertEqual(self.step_at(HOUR), ident)        # its one automatic retry
        self.assertEqual(self.record(ident)["analysis_status"], "unavailable")
        self.standin.rules()
        self.summariser = self.make()
        self.assertIsNone(self.step_at(HOUR + 10, macos="27.3"))  # still at most once an hour
        self.assertEqual(self.step_at(2 * HOUR), ident)
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"]), ("ready", "Summary PIECE1+PIECE2+PIECE3"))
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [3, 2, 1])


class UnavailableTests(LoopCase):
    def test_an_unavailable_model_is_noted_and_retried_at_most_once_an_hour(self):
        self.standin.rules(star="off")
        ident = self.recording("PIECE1")
        self.step_at(0)
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["analysis_unavailable_reason"]),
                         ("unavailable", "appleIntelligenceNotEnabled"))
        attempts = []
        for seconds in (60, HOUR - 1, HOUR, HOUR + 60, 2 * HOUR - 1, 2 * HOUR):
            self.summariser = self.make()
            attempts.append(self.step_at(seconds) is not None)
        self.assertEqual(attempts, [False, False, True, False, False, True])
        self.standin.rules()
        self.step_at(3 * HOUR)
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"], data["analysis_unavailable_reason"]),
                         ("ready", "Summary PIECE1", ""))

    def test_an_unavailable_model_partway_keeps_the_outcomes_already_recorded(self):  # S3
        self.standin.rules(PIECE2="filter", PIECE3="off")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.assertEqual(self.record(ident)["analysis_status"], "unavailable")
        self.standin.rules(PIECE2="filter")
        self.summariser = self.make()
        self.assertEqual(self.step_at(HOUR), ident)       # the same macOS version
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [1, 1, 2])
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"]), ("filtered", "Summary PIECE1+PIECE3"))

    def test_an_unavailable_model_on_a_retry_keeps_the_partial_summary(self):
        self.standin.rules(PIECE2="fail")
        ident = self.recording("PIECE1", "PIECE2")
        self.step_at(0)
        self.standin.rules(star="off")
        self.step_at(HOUR)
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"]), ("unavailable", "Summary PIECE1"))


class IncompleteRetryTests(LoopCase):
    def test_one_automatic_retry_after_an_hour_sends_only_the_missing_piece(self):
        self.standin.rules(PIECE2="hang")
        ident = self.recording("PIECE1", "PIECE2", "PIECE3")
        self.step_at(0)
        self.assertEqual(self.record(ident)["analysis_status"], "incomplete")
        self.summariser = self.make()                      # an app restart does not retry it
        self.assertIsNone(self.step_at(HOUR - 1))
        self.assertEqual(self.step_at(HOUR), ident)
        self.assertEqual([self.standin.piece_calls(t) for t in ("PIECE1", "PIECE2", "PIECE3")], [1, 2, 1])
        self.assertEqual(self.record(ident)["analysis_status"], "incomplete")
        for later in (2 * HOUR, 30 * HOUR):
            self.summariser = self.make()
            self.assertIsNone(self.step_at(later))
        self.assertEqual(self.standin.piece_calls("PIECE2"), 2)

    def test_a_retry_that_succeeds_makes_the_summary_whole(self):
        self.standin.rules(PIECE1="fail")
        ident = self.recording("PIECE1", "PIECE2")
        self.step_at(0)
        self.standin.rules()
        self.step_at(HOUR)
        data = self.record(ident)
        self.assertEqual((data["analysis_status"], data["summary"], data["analysis_pieces"]),
                         ("ready", "Summary PIECE1+PIECE2", []))


if __name__ == "__main__":
    unittest.main()

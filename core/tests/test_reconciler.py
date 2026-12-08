"""The worker's reconciler (LIB-9, NFR-6; part of SAT-13 in the lane)."""
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from escuchito_core import reconciler
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.settings import Settings, load_settings, save_settings, settings_path

NOW = "2026-11-19T12:00:00+00:00"


class ConnProxy:
    """The worker's connection with one part replaced: ``execute`` raises its first
    ``fail_executes`` calls (a busy store), and ``rollback`` raises when ``bad_rollback``."""

    def __init__(self, conn, *, fail_executes=0, bad_rollback=False):
        self._conn, self.fail_executes, self.bad_rollback = conn, fail_executes, bad_rollback

    def execute(self, *args):
        if self.fail_executes:
            self.fail_executes -= 1
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(*args)

    def rollback(self):
        if self.bad_rollback:
            raise sqlite3.OperationalError("synthetic rollback failure")
        self._conn.rollback()

    def __getattr__(self, name):
        return getattr(self._conn, name)


class ReconcilerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = Paths(home=Path(tmp.name) / "home", transcripts_dir=Path(tmp.name) / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        self.calls = []
        self.stop = threading.Event()

    def recorder(self, name, result=1, error=None):
        def step(ctx):
            self.calls.append((name, ctx))
            if error is not None:
                raise error
            return result
        return step

    def make(self, steps, **kwargs):
        self.enterContext(mock.patch.object(reconciler, "STEPS", tuple(steps)))
        kwargs.setdefault("settings", Settings())
        kwargs.setdefault("stop", self.stop)
        return reconciler.Reconciler(self.conn, self.paths, **kwargs)

    def segment(self, status):
        sid = self.conn.execute(
            "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            (f"s-{status}-{len(self.calls)}", "live", "ended", NOW, NOW, NOW)).lastrowid
        self.conn.execute("INSERT INTO segments(session_id,seq,source,status,started_at,start_reason) VALUES (?,1,'mic',?,?,'user_start')",
                          (sid, status, NOW))

    def test_steps_run_in_order_once_per_tick_with_the_context(self):
        clock = lambda: datetime(2026, 11, 19, tzinfo=timezone.utc)
        between = mock.Mock()
        rec = self.make([("a", self.recorder("a")), ("b", self.recorder("b", 2))],
                        clock=clock, between_units=between)
        self.assertEqual(rec.tick(), {"a": 1, "b": 2})
        self.assertEqual([name for name, _ in self.calls], ["a", "b"])
        ctx = self.calls[0][1]
        self.assertIs(ctx.conn, self.conn)
        self.assertIs(ctx.paths, self.paths)
        self.assertEqual(ctx.settings, Settings())
        self.assertEqual(ctx.clock(), clock())
        self.assertIs(ctx.stop, self.stop)
        ctx.between_units()
        between.assert_called_once_with()

    def test_a_raising_step_does_not_stop_the_next_step_or_the_next_tick(self):
        rec = self.make([("bad", self.recorder("bad", error=RuntimeError("synthetic"))),
                         ("good", self.recorder("good"))])
        with self.assertLogs("escuchito_core.reconciler", "ERROR"):
            first = rec.tick()
        with self.assertLogs("escuchito_core.reconciler", "ERROR"):
            second = rec.tick()
        self.assertEqual(first, {"bad": 0, "good": 1})
        self.assertEqual(second, first)
        self.assertEqual([name for name, _ in self.calls], ["bad", "good", "bad", "good"])

    def test_a_step_that_raises_inside_a_transaction_leaves_none_open(self):
        def opens(ctx):
            ctx.conn.execute("BEGIN IMMEDIATE")
            raise RuntimeError("synthetic")
        rec = self.make([("opens", opens), ("next", self.recorder("next"))])
        with self.assertLogs("escuchito_core.reconciler", "ERROR"):
            self.assertEqual(rec.tick(), {"opens": 0, "next": 1})
        self.assertFalse(self.conn.in_transaction)

    def test_first_tick_is_true_only_on_the_first_call(self):
        rec = self.make([("a", self.recorder("a"))])
        rec.tick()
        rec.tick()
        self.assertEqual([ctx.first_tick for _, ctx in self.calls], [True, False])

    def test_transcription_waiting_follows_queued_segments(self):
        rec = self.make([("a", self.recorder("a"))])
        rec.tick()
        self.segment("transcribed")
        rec.tick()
        self.segment("captured")
        rec.tick()
        self.assertEqual([ctx.transcription_waiting for _, ctx in self.calls], [False, False, True])

    def test_no_step_starts_once_stop_is_set(self):
        def stopping(ctx):
            self.calls.append(("stopping", ctx))
            ctx.stop.set()
            return 1
        rec = self.make([("stopping", stopping), ("after", self.recorder("after"))])
        self.assertEqual(rec.tick(), {"stopping": 1})
        self.assertEqual([name for name, _ in self.calls], ["stopping"])

    def test_steps_see_a_settings_change_without_a_worker_restart(self):
        save_settings(self.paths.home, Settings())
        rec = self.make([("a", self.recorder("a"))], settings=None)
        rec.tick()
        save_settings(self.paths.home, Settings(suggest_names=True, language="es"))
        rec.tick()
        settings_path(self.paths.home).write_text("{not json", encoding="utf-8")
        with self.assertLogs("escuchito_core.reconciler", "WARNING"):
            rec.tick()
        seen = [ctx.settings for _, ctx in self.calls]
        self.assertFalse(seen[0].suggest_names)
        self.assertTrue(seen[1].suggest_names)
        self.assertEqual(seen[2], seen[1])   # a broken file keeps the last good settings

    def test_a_failed_first_pass_leaves_first_tick_for_the_next_pass(self):
        # C5: a busy store at the first pass's query must not spend the start-up clean-ups.
        self.enterContext(mock.patch.object(reconciler.log, "exception"))
        rec = self.make([("a", self.recorder("a"))])
        rec.conn = ConnProxy(self.conn, fail_executes=1)
        self.assertEqual(rec.tick(), {})
        rec.tick()
        rec.tick()
        self.assertEqual([ctx.first_tick for _, ctx in self.calls], [True, False])

    def test_a_raising_first_step_still_completes_the_first_pass(self):
        rec = self.make([("bad", self.recorder("bad", error=RuntimeError("synthetic"))),
                         ("good", self.recorder("good"))])
        with self.assertLogs("escuchito_core.reconciler", "ERROR"):
            rec.tick()
            rec.tick()
        self.assertEqual([ctx.first_tick for _, ctx in self.calls], [True, True, False, False])

    def test_the_first_pass_runs_its_steps_with_first_tick_even_while_a_segment_waits(self):
        # C10: a first-tick reclaim runs whatever transcription_waiting says; a step idles
        # for a waiting segment only after that.
        self.segment("captured")
        rec = self.make([("a", self.recorder("a")), ("b", self.recorder("b"))])
        rec.tick()
        rec.tick()
        self.assertEqual([(name, ctx.first_tick, ctx.transcription_waiting) for name, ctx in self.calls],
                         [("a", True, True), ("b", True, True), ("a", False, True), ("b", False, True)])

    def test_the_stop_marker_is_noted_and_cleared_once_before_any_step_runs(self):
        # C1 (plan 6.2, PD-4): the steps count against the marker as the start found it
        # (``stop_marker_at_start``), on every pass; it is cleared before the first step,
        # also when that pass's setup fails, and no later pass clears it again.
        marker = {"present": True}
        clear = mock.Mock(side_effect=lambda paths: marker.update(present=False))
        self.enterContext(mock.patch("escuchito_core.asr.attempts.stop_marker_present",
                                     lambda paths: marker["present"]))
        self.enterContext(mock.patch("escuchito_core.asr.attempts.clear_stop_marker", clear))
        self.enterContext(mock.patch.object(reconciler.log, "exception"))
        seen = []
        step = lambda ctx: seen.append((ctx.first_tick, ctx.stop_marker_at_start, marker["present"])) or 0
        rec = self.make([("a", step), ("b", step)])
        rec.conn = ConnProxy(self.conn, fail_executes=1)
        rec.tick()                       # the setup fails: no step ran, the marker is cleared
        clear.assert_called_once_with(self.paths)
        rec.tick()
        rec.tick()
        self.assertEqual(seen, [(True, True, False)] * 2 + [(False, True, False)] * 2)
        clear.assert_called_once_with(self.paths)

    def test_a_save_between_the_workers_load_and_the_reconciler_reaches_the_first_tick(self):
        # C3: run_worker loads settings before role_startup; the app may save in between.
        save_settings(self.paths.home, Settings())
        loaded = load_settings(self.paths.home)
        save_settings(self.paths.home, Settings(suggest_names=True))
        rec = self.make([("a", self.recorder("a"))], settings=loaded)
        rec.tick()
        self.assertTrue(self.calls[0][1].settings.suggest_names)

    def test_with_no_file_the_first_tick_keeps_the_settings_it_was_given(self):
        rec = self.make([("a", self.recorder("a"))], settings=Settings(language="es"))
        rec.tick()
        self.assertEqual(self.calls[0][1].settings, Settings(language="es"))

    def test_a_settings_file_that_goes_missing_keeps_the_last_settings(self):
        # C6: a reload that finds no file keeps the last good settings, as an unreadable one does.
        save_settings(self.paths.home, Settings(suggest_names=True, audio_retention_days=90))
        rec = self.make([("a", self.recorder("a"))], settings=None)
        rec.tick()
        settings_path(self.paths.home).unlink()
        with mock.patch.object(reconciler.log, "warning") as warning:
            rec.tick()
        seen = [ctx.settings for _, ctx in self.calls]
        self.assertEqual(seen[1], seen[0])
        self.assertEqual((seen[1].audio_retention_days, seen[1].suggest_names), (90, True))
        warning.assert_called_once()

    def test_a_step_that_returns_with_a_transaction_open_is_rolled_back(self):
        # C8, NFR-6: the drain's next BEGIN IMMEDIATE must not fail on a step's leftover.
        def leaks(ctx):
            ctx.conn.execute("BEGIN IMMEDIATE")
            ctx.conn.execute("INSERT INTO meta(key,value) VALUES ('synthetic.leak','1')")
            return 1
        inside = []
        rec = self.make([("leaks", leaks), ("next", lambda ctx: inside.append(ctx.conn.in_transaction) or 0)])
        with mock.patch.object(reconciler.log, "warning") as warning:
            self.assertEqual(rec.tick(), {"leaks": 1, "next": 0})
        self.assertEqual(inside, [False])
        warning.assert_called_once()
        self.assertFalse(self.conn.in_transaction)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM meta WHERE key='synthetic.leak'").fetchone())
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.rollback()

    def test_a_raising_rollback_stops_no_later_step(self):
        def opens(ctx):
            ctx.conn.execute("BEGIN IMMEDIATE")
            raise RuntimeError("synthetic")
        rec = self.make([("opens", opens), ("next", self.recorder("next"))])
        rec.conn = ConnProxy(self.conn, bad_rollback=True)
        self.addCleanup(lambda: self.conn.in_transaction and self.conn.rollback())
        with self.assertLogs("escuchito_core.reconciler", "ERROR"):
            self.assertEqual(rec.tick(), {"opens": 0, "next": 1})

    def test_a_pass_is_skipped_while_the_caller_holds_a_transaction(self):
        # C8: a raising step must not roll back writes its caller has not committed.
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute("INSERT INTO meta(key,value) VALUES ('synthetic.caller','1')")
        rec = self.make([("bad", self.recorder("bad", error=RuntimeError("synthetic"))),
                         ("good", self.recorder("good"))])
        with self.assertLogs("escuchito_core.reconciler", "WARNING"):
            self.assertEqual(rec.tick(), {})
        self.assertEqual(self.calls, [])
        self.assertTrue(self.conn.in_transaction)
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM meta WHERE key='synthetic.caller'").fetchone())
        self.conn.commit()
        with self.assertLogs("escuchito_core.reconciler", "ERROR"):
            rec.tick()                   # the next pass, with none open, runs as the first
            rec.tick()
        self.assertEqual([ctx.first_tick for _, ctx in self.calls], [True, True, False, False])

    def test_the_real_steps_are_stubs_that_do_nothing(self):
        rec = reconciler.Reconciler(self.conn, self.paths, settings=Settings(), stop=self.stop)
        self.assertEqual(rec.tick(), {"index": 0, "keep_audio": 0, "speakers": 0, "voiceprints": 0})


if __name__ == "__main__":
    unittest.main()

"""An idle worker ends itself to give its engine's memory back (``worker_idle``), and the
app starts a fresh one without counting a crash (``worker_restart``)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core import commands, worker, worker_idle
from escuchito_core.db import open_db
from escuchito_core.worker_idle import IDLE_S, MIN_UPTIME_S, RECYCLE_EXIT, IdleRecycle

from tests.test_worker_restart import GuardCase

NOW = "2026-11-20T10:00:00+00:00"
CORE = Path(__file__).resolve().parents[1]


class DueTests(unittest.TestCase):
    def setUp(self):
        self.conn = open_db(":memory:")
        self.addCleanup(self.conn.close)
        self.now, self.loaded = 0.0, True
        self.idle = self.recycle()

    def recycle(self, enabled=True):
        return IdleRecycle(self.conn, enabled=enabled, clock=lambda: self.now, loaded=lambda: self.loaded)

    def session(self, status):
        return self.conn.execute("INSERT INTO sessions(uuid, kind, status, started_at, created_at, updated_at) "
                                 "VALUES (?, 'live', ?, ?, ?, ?)", (status, status, NOW, NOW, NOW)).lastrowid

    def test_due_after_the_idle_spell_and_not_before(self):
        self.now = MIN_UPTIME_S
        self.idle.worked()
        self.now += IDLE_S - 1
        self.assertFalse(self.idle.due())
        self.now += 1
        self.assertTrue(self.idle.due())
        self.assertTrue(self.idle.fired)

    def test_a_young_worker_waits_for_its_minimum_age(self):
        self.now = IDLE_S * 2
        self.assertFalse(self.idle.due())
        self.now = MIN_UPTIME_S
        self.assertTrue(self.idle.due())

    def test_a_worker_that_loaded_no_engine_is_left_alone(self):
        self.now, self.loaded = MIN_UPTIME_S * 10, False
        self.assertFalse(self.idle.due())

    def test_a_worker_no_app_started_never_ends_itself(self):
        self.now = MIN_UPTIME_S * 10
        self.assertFalse(self.recycle(enabled=False).due())
        with mock.patch.dict(os.environ):
            os.environ.pop(worker_idle.ENV, None)
            self.assertFalse(IdleRecycle(self.conn)._enabled)
            os.environ[worker_idle.ENV] = "1"
            self.assertTrue(IdleRecycle(self.conn)._enabled)

    def test_anything_under_way_or_waiting_keeps_the_worker(self):
        busy = {
            "a recording": lambda: self.session("open"),
            "a captured segment": lambda: self.conn.execute(
                "INSERT INTO segments(session_id, seq, source, status, started_at, start_reason) "
                "VALUES (?, 1, 'mic', 'captured', ?, 'user_start')", (self.session("ended"), NOW)),
            "an import": lambda: self.conn.execute(
                "INSERT INTO ingest_files(sha256, size_bytes, original_path, original_name, source_kind, "
                "first_seen_at, status) VALUES ('a', 1, '/a', 'a', 'watch', ?, 'queued')", (NOW,)),
            "a command": lambda: commands.enqueue(self.conn, "shutdown_for_update"),
        }
        for what, start in busy.items():
            with self.subTest(what):
                self.conn.execute("SAVEPOINT quiet")
                start()
                self.now += MIN_UPTIME_S
                self.assertFalse(self.idle.due())
                self.conn.execute("ROLLBACK TO quiet")
                self.conn.execute("RELEASE quiet")
                self.assertFalse(self.idle.due())   # the idle spell starts again
                self.now += IDLE_S
                self.assertTrue(self.idle.due())


class LoopTests(unittest.TestCase):
    def test_work_of_any_kind_restarts_the_spell_and_a_due_worker_ends_between_ticks(self):
        seen = []
        ticks = iter([(1, [], {}), (0, [3], {}), (0, [], {"speakers": 1}), (0, [], {"speakers": 0})])

        class Coordinator:
            _shutdown_requested, reconciled = False, {}

            def dispatch_commands(self):
                self.now = next(ticks)
                return self.now[0]

            def tick(self):
                self.reconciled = self.now[2]
                return worker.WorkerTickResult(transcribed=self.now[1], published=[])

        idle = SimpleNamespace(worked=lambda: seen.append("worked"), due=lambda: seen.append("due") or True)
        stop = threading.Event()
        self.assertEqual(worker.run_loop(None, Coordinator(), stop=stop, interval_s=0, idle=idle), 4)
        self.assertEqual(seen, ["worked", "worked", "worked", "due"])
        self.assertFalse(stop.is_set())


class GuardTests(GuardCase):
    def test_an_idle_exit_is_restarted_at_once_and_never_counted(self):
        for n in range(1, 8):
            self.exit(code=RECYCLE_EXIT)
            self.assertEqual((len(self.children), self.guard.restarts, self.guard.stopped), (n + 1, 0, False))
        self.exit()   # a crash still counts
        self.assertEqual((len(self.children), self.guard.restarts), (9, 1))

    def test_an_update_asked_for_as_the_worker_ended_is_left_to_its_successor(self):
        self.guard.stop_by_request(lambda: None)
        self.exit(code=RECYCLE_EXIT)
        self.assertEqual(len(self.children), 2)
        self.exit(code=0)   # the new worker answers the request and ends: expected
        self.assertEqual((len(self.children), self.guard.restarts, self.guard.stopped), (2, 0, False))

    def test_a_stop_the_app_makes_is_not_undone(self):
        self.stop.set()
        self.exit(code=RECYCLE_EXIT)
        self.assertEqual(len(self.children), 1)

    def test_between_the_exit_and_the_restart_the_worker_does_not_read_as_dead(self):
        child = self.children[-1]
        self.assertFalse(self.guard.recycling(child))
        child.returncode = RECYCLE_EXIT
        self.assertTrue(self.guard.recycling(child))
        child.returncode = -9
        self.assertFalse(self.guard.recycling(child))


class RealWorkerTests(unittest.TestCase):
    def test_the_worker_role_ends_with_the_recycle_code_and_releases_its_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            env = {**os.environ, "ESCUCHITO_HOME": str(home), "ESCUCHITO_TRANSCRIPTS_DIR": str(Path(tmp) / "out"),
                   "PYTHONPATH": str(CORE), worker_idle.ENV: "1"}
            code = ("import sys, types\n"
                    "from escuchito_core import worker, worker_idle\n"
                    "worker_idle.IDLE_S = worker_idle.MIN_UPTIME_S = 0.0\n"
                    "sys.modules['sherpa_onnx'] = types.ModuleType('sherpa_onnx')\n"
                    "sys.exit(worker.run_worker([]))\n")
            for _ in range(2):   # the second start finds no lock held and nothing to recover
                done = subprocess.run([sys.executable, "-B", "-c", code], env=env, cwd=tmp,
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, RECYCLE_EXIT, done.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()

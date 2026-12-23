"""The monitor loop reads the store only when something moved (``app_monitor``), and misses
nothing the old loop, which read it all every half second, would have pushed."""
from __future__ import annotations

import os
import unittest
from unittest import mock

from escuchito_core import app_monitor
from escuchito_core.db import open_db
from escuchito_core.settings import Settings

from tests.test_app_service import AppServiceTests, FakeProcess, FakeServer

NOW = "2026-11-20T10:00:00+00:00"


class MonitorTests(unittest.TestCase):
    make_app = AppServiceTests.make_app

    def setUp(self):
        self.app = self.make_app()
        self.app._register(FakeServer())
        open_db(self.app.paths.store).close()
        self.now, self.builds = 0.0, 0
        real = self.app._snapshot

        def counted():
            self.builds += 1
            return real()
        self.app._snapshot = counted
        self.monitor = app_monitor.Monitor(self.app, clock=lambda: self.now)
        self.addCleanup(self.monitor.close)
        self.look()
        self.assertEqual(self.pushed(), ["status"])

    def look(self):
        """One look; returns whether it built the snapshot."""
        before = self.builds
        self.monitor.look()
        return self.builds > before

    def pushed(self):
        names = [name for name, _p in self.app.server.events]
        self.app.server.events.clear()
        return names

    def commit(self, sql, params=()):
        conn = open_db(self.app.paths.store)
        try:
            conn.execute(sql, params)
        finally:
            conn.close()

    def test_a_quiet_app_reads_nothing(self):
        for _ in range(9):
            self.now += 0.5
            self.assertFalse(self.look())
        self.assertEqual(self.pushed(), [])

    def test_the_clock_alone_builds_the_status_every_five_seconds(self):
        self.now += app_monitor.CLOCK_S
        self.assertTrue(self.look())
        self.assertFalse(self.look())

    def test_a_commit_by_any_connection_is_seen_at_the_next_look(self):
        self.commit("INSERT INTO sessions(uuid, kind, status, started_at, created_at, updated_at) "
                    "VALUES ('n', 'live', 'published', ?, ?, ?)", (NOW, NOW, NOW))
        self.commit("INSERT INTO events(kind, payload, created_at) VALUES ('hello', '{\"a\": 1}', ?)", (NOW,))
        self.look()
        self.assertEqual(self.pushed(), ["event", "library_changed"])
        self.look()
        self.assertEqual(self.pushed(), [])
        self.commit("INSERT INTO commands(kind, created_at, done_at, result) VALUES ('stop_capture', ?, ?, 'ok')", (NOW, NOW))
        self.look()
        self.assertEqual(self.pushed(), ["command_result"])

    def test_every_change_in_memory_that_the_status_shows_is_seen(self):
        app = self.app
        changes = {
            "settings": lambda: setattr(app, "settings", Settings(consent_accepted=True)),
            "pairing": lambda: setattr(app, "_pairing_state", {"phase": "scanning"}),
            "claim": lambda: setattr(app, "_claiming", True),
            "trash": lambda: setattr(app, "_trash_error", "no room"),
            "recognition, in place": lambda: app.recognition._state.update(phase="scanning"),
            "radio": lambda: app.recognition.radio.take("recognise"),
            "empty session, in place": lambda: app.empty._session.update(phase="holding"),
            "empty request": lambda: setattr(app.empty, "_paired_request", {"command_id": 1, "confirmed_at": 1.0}),
            "child": lambda: app.children.update(worker=FakeProcess([])),
            "child exit": lambda: setattr(app.children["worker"], "returncode", 1),
        }
        for what, change in changes.items():
            with self.subTest(what):
                change()
                self.assertTrue(self.look())
                self.assertFalse(self.look())

    def test_a_failed_look_is_made_again_in_full(self):
        self.commit("INSERT INTO events(kind, created_at) VALUES ('hello', ?)", (NOW,))
        with mock.patch.object(self.app, "_snapshot", side_effect=RuntimeError("busy")):
            with self.assertRaises(RuntimeError):
                self.monitor.look()
        self.assertTrue(self.look())
        self.assertIn("event", self.pushed())

    def test_a_store_put_back_in_its_place_is_opened_again(self):
        store = self.app.paths.store
        other = store.with_name("other.sqlite")
        conn = open_db(other)
        conn.execute("INSERT INTO events(kind, created_at) VALUES ('from the other store', ?)", (NOW,))
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.close()
        self.monitor._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        os.replace(other, store)
        self.look()
        self.assertIn("event", self.pushed())


if __name__ == "__main__":
    unittest.main()

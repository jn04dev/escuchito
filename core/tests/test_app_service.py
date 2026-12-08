import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
from pathlib import Path

from escuchito_core.app_service import AppError, AppService, _session_times
from escuchito_core.settings import Settings
from escuchito_core.db import open_db


class FakeProcess:
    def __init__(self, argv, **kwargs):
        self.argv, self.kwargs, self.returncode, self.terminated = argv, kwargs, None, False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


class FakeServer:
    def __init__(self):
        self.handlers = {}
        self.events = []
        self.stopped = False

    def register(self, name, fn):
        self.handlers[name] = fn

    def push_event(self, name, payload=None):
        self.events.append((name, payload))

    def stop(self):
        self.stopped = True


class AppServiceTests(unittest.TestCase):
    def make_app(self, consent=False):
        tmp = tempfile.TemporaryDirectory()
        procs = []

        def spawn(argv, **kwargs):
            proc = FakeProcess(argv, **kwargs)
            procs.append(proc)
            return proc

        service = AppService(home=Path(tmp.name) / "state", transcripts_dir=Path(tmp.name) / "tx",
                             popen_factory=spawn, settings=Settings(consent_accepted=consent))
        self.addCleanup(tmp.cleanup)
        service._test_tmp = tmp
        service._test_procs = procs
        return service

    def test_start_capture_requires_explicit_source_and_consent(self):
        app = self.make_app()
        with self.assertRaises(AppError):
            app._command({"kind": "start_capture", "payload": {}})
        with self.assertRaises(AppError):
            app._command({"kind": "start_capture", "payload": {"source": "mic"}})
        app.settings = Settings(consent_accepted=True)
        self.assertIn("command_id", app._command({"kind": "start_capture", "payload": {"source": "mic"}}))

    def test_supervisor_is_withheld_until_consent(self):
        app = self.make_app(consent=False)
        app._start_children()
        self.assertEqual([p.argv[-1] for p in app._test_procs], [])
        app.settings = Settings(consent_accepted=True)
        app._start_children()
        self.assertEqual([p.argv[-1] for p in app._test_procs], ["worker", "supervisor"])

    def test_settings_set_persists_and_updates_child_environment(self):
        app = self.make_app()
        result = app._settings_set({"values": {"language": "es"}})
        self.assertEqual(result["language"], "es")
        app._spawn_child("worker")
        env = app._test_procs[0].kwargs["env"]
        self.assertEqual(env["ESCUCHITO_LANGUAGE"], "es")
        self.assertEqual(env["ESCUCHITO_MODEL"], "parakeet-ultra-Q8_0")

    def test_language_save_while_transcribing_preserves_other_settings_and_processes(self):
        app = self.make_app(consent=True)
        app._start_children()
        children = dict(app.children)
        before = app.settings.to_dict()
        with patch.object(app, "_snapshot", return_value={"state": "transcribing"}):
            result = app._settings_set({"values": {"language": "es", "model": before["model"],
                "standby_enabled": before["standby_enabled"], "transcripts_dir": before["transcripts_dir"]}})
            self.assertEqual(result, {**before, "language": "es"})
            self.assertEqual(app.children, children)
            self.assertTrue(all(not p.terminated for p in children.values()))
            with self.assertRaises(AppError):
                app._settings_set({"values": {"standby_enabled": not before["standby_enabled"]}})
        self.assertEqual(app._settings_get(None)["language"], "es")

    def test_appearance_save_does_not_restart_busy_children(self):
        app = self.make_app(consent=True)
        app._start_children()
        children = dict(app.children)
        before = app.settings.to_dict()
        for state in ("idle", "recording", "paused", "transcribing"):
            with patch.object(app, "_snapshot", return_value={"state": state}):
                for appearance in ("light", "dark", "system"):
                    result = app._settings_set({"values": {"appearance": appearance}})
                    self.assertEqual(result, {**before, "appearance": appearance})
                    self.assertEqual(app.children, children)
                    self.assertTrue(all(not p.terminated for p in children.values()))

    def test_unchanged_settings_do_not_restart_children(self):
        app = self.make_app(consent=True)
        app._start_children()
        children = dict(app.children)
        with patch.object(app, "_snapshot", return_value={"state": "idle"}):
            app._settings_set({"values": {"model": app.settings.model}})
        self.assertEqual(app.children, children)
        self.assertTrue(all(not p.terminated for p in children.values()))

    def test_invalid_settings_set_does_not_persist(self):
        app = self.make_app()
        before = app.settings
        with self.assertRaises((ValueError, AppError)):
            app._settings_set({"values": {"standby_enabled": "yes"}})
        self.assertEqual(app.settings, before)
        self.assertEqual(app.settings.to_dict(), app._settings_get(None))

    def test_transcript_dir_setting_changes_paths_and_child_environment(self):
        app = self.make_app(consent=True)
        new_dir = Path(app.paths.home).parent / "published"
        app._settings_set({"values": {"transcripts_dir": str(new_dir)}})
        self.assertEqual(app.paths.transcripts_dir, new_dir)
        app._start_child("worker")
        self.assertEqual(app._test_procs[-1].kwargs["env"]["ESCUCHITO_TRANSCRIPTS_DIR"], str(new_dir))

    def test_snapshot_recording_wins_over_transcribing_queue(self):
        app = self.make_app(consent=True)
        conn = open_db(app.paths.store)
        try:
            now = "2026-01-01T00:00:00+00:00"
            conn.execute("INSERT INTO sessions(uuid,kind,status,live_state,started_at,created_at,updated_at) VALUES (?,?,?,?,?,?,?)", ("s", "live", "open", "capturing", now, now, now))
            sid = conn.execute("SELECT id FROM sessions WHERE uuid='s'").fetchone()[0]
            conn.execute("INSERT INTO segments(session_id,seq,source,status,started_at,start_reason) VALUES (?,?,?,?,?,?)", (sid, 1, "mic", "recording", now, "user_start"))
            conn.execute("INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) VALUES (?,?,?,?,?,?)", ("s2", "ingest", "ended", now, now, now))
            sid2 = conn.execute("SELECT id FROM sessions WHERE uuid='s2'").fetchone()[0]
            conn.execute("INSERT INTO segments(session_id,seq,source,status,started_at,start_reason) VALUES (?,?,?,?,?,?)", (sid2, 1, "file", "transcribing", now, "ingest"))
        finally:
            conn.close()
        self.assertEqual(app._snapshot()["state"], "recording")

    def test_processing_stays_visible_until_publication(self):
        app = self.make_app()
        conn = app._conn()
        self.addCleanup(conn.close)
        now = "2026-09-11T00:00:00+00:00"
        sid = conn.execute("INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            ("processing", "offline", "ended", now, now, now)).lastrowid
        conn.execute("INSERT INTO segments(session_id,seq,source,status,started_at,start_reason) VALUES (?,?,?,?,?,?)",
            (sid, 1, "omi_offline", "transcribed", now, "offline_drain"))
        self.assertEqual([r["id"] for r in app._snapshot()["processing"]], [sid])
        conn.execute("UPDATE segments SET status='transcribing' WHERE session_id=?", (sid,))
        self.assertEqual(app._snapshot()["processing"], [])
        self.assertEqual(len(app._snapshot()["queue"]), 1)
        conn.execute("UPDATE segments SET status='transcribed' WHERE session_id=?", (sid,))
        conn.execute("UPDATE sessions SET status='published' WHERE id=?", (sid,))
        self.assertEqual(app._snapshot()["processing"], [])
        self.assertEqual(app._snapshot()["queue"], [])

    def test_session_times_distinguish_device_recorded_imported_and_unknown_file_time(self):
        # LIB-7's rule; the list that carried it (status.recent) is gone from status (LIB-3).
        recorded, imported = '2026-08-27T20:08:54-07:00', '2026-09-11T13:05:19-07:00'
        rows = {k: _session_times({"kind": k, "started_at": recorded, "created_at": imported})
                for k in ('offline', 'ingest', 'live')}
        self.assertEqual(rows['offline'], {'recorded_at': recorded, 'imported_at': imported,
                                           'recorded_time_source': 'device'})
        self.assertEqual(rows['ingest'], {'recorded_at': None, 'imported_at': imported,
                                          'recorded_time_source': 'unknown'})
        self.assertEqual(rows['live'], {'recorded_at': recorded, 'imported_at': None,
                                        'recorded_time_source': 'mac'})
        self.assertNotIn('recent', self.make_app()._snapshot())

    def test_live_device_metadata_uses_standby_keys(self):
        app = self.make_app()
        app.children["supervisor"] = FakeProcess(["supervisor"])
        now = datetime.now(timezone.utc).isoformat()
        conn = app._conn()
        try:
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('standby.presence','connected')")
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", ("device.last_seen_at", str(datetime.now(timezone.utc).timestamp())))
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('standby.battery','72')")
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('device.battery_updated_at',?)", (now,))
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('device.last_seen_at',?)", (str(datetime.now(timezone.utc).timestamp()),))
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('device.claimed_address','6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00')")
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('device.claimed_name','Omi')")
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('device.claimed_at','1')")
        finally:
            conn.close()
        app.children["supervisor"] = FakeProcess(["supervisor"])
        device = app._snapshot()["device"]
        self.assertEqual(device["presence"], "connected")
        self.assertEqual(device["battery"], 72)

    def _claim_and_meta(self, app, **values):
        conn = app._conn()
        try:
            rows = {
                "device.claimed_address": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00",
                "device.claimed_name": "Omi",
                "device.claimed_at": "1",
                "standby.presence": "standby",
            }
            rows.update(values)
            conn.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", rows.items())
        finally:
            conn.close()

    def test_device_versions_require_matching_claim_and_current_observation(self):
        app = self.make_app()
        now = datetime.now(timezone.utc).isoformat()
        info = {"address": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00", "firmware_revision": "3.0.19",
                "hardware_revision": "5.0", "checked_at": now}
        self._claim_and_meta(app, **{"device.info": json.dumps(info)})
        self.assertEqual(app._snapshot()["device"]["info"]["firmware_revision"], "3.0.19")
        for bad in [dict(info, address="other-device"), dict(info, checked_at="invalid"),
                    dict(info, checked_at="1970-01-01T00:00:00+00:00"),
                    dict(info, checked_at="2999-01-01T00:00:00+00:00"), [], None]:
            self._claim_and_meta(app, **{"device.info": json.dumps(bad)})
            self.assertIsNone(app._snapshot()["device"]["info"])
        self._claim_and_meta(app, **{"device.info": "broken"})
        self.assertIsNone(app._snapshot()["device"]["info"])

    def test_snapshot_exposes_zero_metrics_and_success_timestamps(self):
        app = self.make_app()
        now = datetime.now(timezone.utc).isoformat()
        self._claim_and_meta(app, **{
            "standby.battery": "0", "device.storage_used": "0",
            "device.storage_files": "0", "device.battery_updated_at": now,
            "device.storage_updated_at": now,
            "device.last_seen_at": str(datetime.now(timezone.utc).timestamp()),
        })
        app.children["supervisor"] = FakeProcess(["supervisor"])
        device = app._snapshot()["device"]
        self.assertEqual(device["battery"], 0)
        self.assertEqual(device["storage_bytes"], 0)
        self.assertEqual(device["storage_files"], 0)
        self.assertFalse(device["battery_stale"])
        self.assertFalse(device["storage_stale"])

    def test_fresh_values_are_stale_when_disconnected_or_supervisor_dead(self):
        app = self.make_app()
        now = datetime.now(timezone.utc).isoformat()
        self._claim_and_meta(app, **{
            "standby.battery": "50", "device.storage_used": "10",
            "device.storage_files": "1", "device.battery_updated_at": now,
            "device.storage_updated_at": now, "device.last_seen_at": str(datetime.now(timezone.utc).timestamp()),
            "standby.presence": "out_of_range",
        })
        app.children["supervisor"] = FakeProcess(["supervisor"])
        disconnected = app._snapshot()["device"]
        self.assertTrue(disconnected["battery_stale"])
        self.assertTrue(disconnected["storage_stale"])
        app.children["supervisor"].returncode = 1
        dead = app._snapshot()["device"]
        self.assertEqual(dead["presence"], "unknown")

    def test_owner_without_supervisor_does_not_report_durable_connection(self):
        app = self.make_app()
        now = datetime.now(timezone.utc).isoformat()
        self._claim_and_meta(app, **{
            "standby.battery": "50", "device.battery_updated_at": now,
            "device.last_seen_at": now,
        })
        device = app._snapshot()["device"]
        self.assertEqual(device["presence"], "unknown")
        self.assertTrue(device["battery_stale"])
        app.children["supervisor"] = FakeProcess(["supervisor"])
        self.assertEqual(app._snapshot()["device"]["presence"], "standby")
        conn = app._conn()
        try:
            conn.execute("DELETE FROM meta WHERE key='device.last_seen_at'")
        finally:
            conn.close()
        self.assertEqual(app._snapshot()["device"]["presence"], "unknown")

    def test_snapshot_marks_old_or_disconnected_metrics_stale(self):
        app = self.make_app()
        old = (datetime.now(timezone.utc) - timedelta(seconds=61)).isoformat()
        self._claim_and_meta(app, **{
            "standby.battery": "88", "device.storage_used": "42",
            "device.battery_updated_at": old, "device.storage_updated_at": old,
            "standby.presence": "out_of_range",
        })
        device = app._snapshot()["device"]
        self.assertTrue(device["battery_stale"])
        self.assertTrue(device["storage_stale"])

    def test_snapshot_rejects_malformed_metrics_and_hides_unclaimed_values(self):
        app = self.make_app()
        self._claim_and_meta(app, **{
            "standby.battery": "nan", "device.storage_used": "-1",
            "device.storage_files": "3.5", "device.battery_updated_at": "future",
        })
        device = app._snapshot()["device"]
        self.assertIsNone(device["battery"])
        self.assertIsNone(device["storage_bytes"])
        self.assertIsNone(device["storage_files"])
        self.assertTrue(device["battery_stale"])
        app2 = self.make_app()
        now = datetime.now(timezone.utc).isoformat()
        self._claim_and_meta(app2, **{
            "standby.battery": "77", "device.storage_used": "12", "device.storage_files": "1",
            "device.battery_updated_at": now, "device.storage_updated_at": now,
        })
        conn = app2._conn()
        try:
            conn.execute("DELETE FROM meta WHERE key IN ('device.claimed_address','device.claimed_name','device.claimed_at')")
        finally:
            conn.close()
        self.assertIsNone(app2._snapshot()["device"]["battery"])

    def test_future_valid_timestamp_is_stale(self):
        app = self.make_app()
        future = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
        self._claim_and_meta(app, **{
            "standby.battery": "77", "device.battery_updated_at": future,
        })
        app.children["supervisor"] = FakeProcess(["supervisor"])
        self.assertTrue(app._snapshot()["device"]["battery_stale"])

    def test_device_rename_is_local_persistent_and_keeps_advertised_identity(self):
        app = self.make_app()
        self._claim_and_meta(app)
        settings_before = app._settings_get(None)
        self.assertEqual(app._device_rename({"device_id": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00", "name": "  My Omi  "}),
                         {"name": "My Omi", "nickname": "My Omi"})
        device = app._snapshot()["device"]
        self.assertEqual(device["id"], "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00")
        self.assertEqual(device["name"], "My Omi")
        self.assertEqual(device["advertised_name"], "Omi")
        self.assertEqual(app._test_procs, [])
        self.assertEqual(app._settings_get(None), settings_before)
        reopened = AppService(home=app.paths.home, transcripts_dir=app.paths.transcripts_dir)
        self.assertEqual(reopened._snapshot()["device"]["nickname"], "My Omi")
        self.assertEqual(app._device_rename({"device_id": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00", "name": ""}),
                         {"name": "Omi", "nickname": None})
        self.assertEqual(app._snapshot()["device"]["name"], "Omi")

    def test_device_rename_rejects_stale_dialog_and_invalid_name(self):
        app = self.make_app()
        self._claim_and_meta(app)
        app._device_rename({"device_id": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00", "name": "Keep me"})
        for params in ({"device_id": "different-device", "name": "Wrong"},
                       {"device_id": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00", "name": "x" * 65},
                       {"device_id": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00", "name": "bad\nname"},
                       {"device_id": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00", "name": None}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                app._device_rename(params)
        self.assertEqual(app._snapshot()["device"]["nickname"], "Keep me")
        app._claiming = True
        with self.assertRaises(AppError):
            app._device_rename({"device_id": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00", "name": "Busy"})
        app._claiming = False
        app._client_mode = True
        with self.assertRaises(AppError):
            app._device_rename({"device_id": "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00", "name": "Client"})

    def test_pairing_progress_is_in_snapshot_and_rpc_event(self):
        app = self.make_app()
        server = FakeServer()
        app._register(server)
        self.assertIn("device.rename", server.handlers)
        self.assertEqual(app._snapshot()["device"]["pairing"], {"phase": "idle"})
        state = {"phase": "confirming", "candidate_name": "Omi", "timeout_s": 30}
        app._pairing_progress(state)
        state["phase"] = "changed outside"
        self.assertEqual(app._snapshot()["device"]["pairing"]["phase"], "confirming")
        self.assertEqual(server.events[-1][0], "claim_progress")
        self.assertEqual(server.events[-1][1]["phase"], "confirming")
        with patch.object(server, "push_event", side_effect=BrokenPipeError):
            app._pairing_progress({"phase": "paired"})
        self.assertEqual(app._snapshot()["device"]["pairing"]["phase"], "paired")

    def test_command_notifications_survive_out_of_order_completion(self):
        from escuchito_core import commands
        app = self.make_app()
        server = FakeServer()
        app._register(server)
        conn = app._conn()
        try:
            first = commands.enqueue(conn, "stop_capture")
            second = commands.enqueue(conn, "ingest_paths", {"paths": []})
            conn.execute("UPDATE commands SET done_at='now',result='ok' WHERE id=?", (second,))
        finally:
            conn.close()
        with patch.object(app._stop, "wait", side_effect=[False, True]):
            app._monitor_loop()
        conn = app._conn()
        try:
            conn.execute("UPDATE commands SET done_at='later',result='error: stopped' WHERE id=?", (first,))
        finally:
            conn.close()
        with patch.object(app._stop, "wait", side_effect=[False, True]):
            app._monitor_loop()
        results = [payload["id"] for name, payload in server.events if name == "command_result"]
        self.assertEqual(results, [second, first])

    def test_cli_client_cannot_overwrite_native_settings(self):
        app = self.make_app()
        app._client_mode = True
        with self.assertRaises(AppError):
            app._settings_set({"values": {"source": "omi"}})
        self.assertEqual(app.settings.source, "mic")

    def test_shutdown_stops_children_and_server(self):
        app = self.make_app(consent=True)
        server = FakeServer()
        app._register(server)
        app._start_children()
        self.assertEqual(app._shutdown(None), {"ok": True})
        self.assertTrue(server.stopped)
        self.assertTrue(all(p.terminated for p in app._test_procs))


if __name__ == "__main__":
    unittest.main()

"""The app process after lane L03: its method list, version, health, pushes and start-up.

Includes the core of SAT-28 in the lane: ``status`` and a device method answer within
1 second while a job sleeps for 10.
"""
import fcntl
import itertools
import json
import os
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import escuchito_core
from escuchito_core import app_service, config, runtime, services
from escuchito_core.app_service import AppService
from escuchito_core.db import migrations
from escuchito_core.rpc.client import RpcClient
from escuchito_core.rpc.server import RpcServer
from escuchito_core.settings import Settings, load_settings, save_settings, settings_path
from tests import test_real_home_nested_links as nested
from tests.test_seams import CHANGED, FILLED, KEPT, REMOVED


class FakeServer:
    def __init__(self):
        self.handlers, self.events = {}, []

    def register(self, name, fn):
        self.handlers[name] = fn

    def push_event(self, name, payload=None):
        self.events.append((name, payload))

    def serve_forever(self):
        pass


def tree(root: Path) -> set:
    return {str(p.relative_to(root)) + ("/" if p.is_dir() else "") for p in root.rglob("*")}


class AppCase(unittest.TestCase):
    def make_app(self, **settings):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        return AppService(home=self.root / "home", transcripts_dir=self.root / "out",
                          popen_factory=mock.Mock(), settings=Settings(**settings))


class MethodListTests(AppCase):
    def test_the_app_serves_exactly_the_kept_changed_and_filled_methods(self):
        server = FakeServer()
        self.make_app()._register(server)
        self.assertEqual(set(server.handlers), KEPT | CHANGED | FILLED)
        self.assertFalse(set(server.handlers) & REMOVED)

    def test_pushes_outside_appendix_b_are_refused(self):
        app = self.make_app()
        app.server = FakeServer()
        app._push("job_progress", {"job_id": 1})
        with self.assertRaises(ValueError):
            app._push("naming_prompt", {})
        self.assertEqual(app.server.events, [("job_progress", {"job_id": 1})])

    def test_ping_status_and_log_report_the_package_version(self):
        server = FakeServer()
        app = self.make_app()
        app._register(server)
        self.assertEqual(escuchito_core.__version__, "1.3.4")
        self.assertEqual(server.handlers["ping"](None), {"version": "1.3.4", "ok": True})
        with mock.patch.object(escuchito_core, "__version__", "9.9.9-test"):
            self.assertEqual(server.handlers["ping"](None)["version"], "9.9.9-test")
            self.assertEqual(app._snapshot()["version"], "9.9.9-test")

    def test_status_has_no_recent_list_and_counts_deleted_from_the_store(self):
        app = self.make_app()
        conn = app._conn()
        self.addCleanup(conn.close)
        now = "2026-11-19T12:00:00+00:00"
        for n, deleted in enumerate((True, True, False)):
            ident = conn.execute("INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                                 (f"s{n}", "live", "published", now, now, now)).lastrowid
            conn.execute("INSERT INTO meta(key,value) VALUES (?,?)", (f"review.{ident}", json.dumps({"deleted": deleted})))
        snap = app._snapshot()
        self.assertNotIn("recent", snap)
        self.assertEqual(snap["trash"]["deleted_count"], 2)

    def test_health_checks_the_model_through_the_store(self):
        app = self.make_app()
        row = {"id": "model", "status": "warning", "detail": "synthetic"}
        with mock.patch("escuchito_core.models.store.health_check", return_value=row) as check:
            checks = app._health(None)["checks"]
        check.assert_called_once_with(app.paths, app.settings)
        self.assertIn(row, checks)
        self.assertFalse([c for c in checks if c["id"] == "model-cache"])

    def test_restart_keys_no_longer_include_model_or_retain_audio(self):
        app = self.make_app(consent_accepted=True)
        with mock.patch.object(app, "_snapshot", return_value={"state": "idle"}), \
                mock.patch.object(app, "_restart_children") as restart:
            for values in ({"model": "parakeet-ultra-Q8_0"}, {"audio_retention_days": 90},
                           {"suggest_names": True}, {"day_parts": ["05:00", "12:00", "17:00", "22:00"]}):
                app._settings_set({"values": values})
            restart.assert_not_called()
            app._settings_set({"values": {"standby_enabled": False}})
            restart.assert_called_once_with()

    def test_settings_set_refuses_removed_keys(self):
        app = self.make_app()
        before = app.settings
        for key in ("retain_audio", "taxonomy", "jev_enabled", "naming_prompt", "key"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "unknown setting"):
                app._settings_set({"values": {key: True}})
        self.assertEqual(app.settings, before)


class LibraryChangedTests(AppCase):
    def test_the_monitor_pushes_library_changed_when_the_mark_moves(self):
        app = self.make_app()
        app._register(FakeServer())
        with mock.patch.object(app._stop, "wait", side_effect=[False, True]):
            app._monitor_loop()
        conn = app._conn()
        self.addCleanup(conn.close)
        now = "2026-11-19T12:00:00+00:00"
        conn.execute("INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) VALUES ('n','live','published',?,?,?)",
                     (now, now, now))
        with mock.patch.object(app._stop, "wait", side_effect=[False, False, True]):
            app._monitor_loop()
        pushed = [name for name, _p in app.server.events if name == "library_changed"]
        self.assertEqual(pushed, ["library_changed"])


def lock_held(path: Path) -> bool:
    with path.open("a+") as probe:
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
        return False


class StartupWritesTests(unittest.TestCase):
    """Plan review D3 and C2: constructing AppService writes no file before run() takes the
    app lock (only ensure_dirs' three folders). The export folder it resolves when none is
    set is saved by run(), once it holds the lock and has opened the store, so MIG-1's
    backup holds the settings file as it was."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_an_empty_scratch_home_gets_only_the_three_folders(self):
        AppService(home=self.root / "home", transcripts_dir=self.root / "out")
        self.assertEqual(tree(self.root), {"home/", "home/staging/", "home/locks/"})

    def test_a_0_2_10_file_with_no_export_folder_keeps_its_bytes_until_the_backup(self):
        home, out = self.root / "home", self.root / "out"
        home.mkdir()
        with mock.patch.object(migrations, "SCHEMA_VERSION", 5):
            migrations.open_db(home / config.STORE_FILENAME).close()
        old = {"language": "en", "appearance": "system", "onboarding_step": 0,
               "onboarding_complete": False, "consent_accepted": False, "source": "mic",
               "transcripts_dir": "", "retain_audio": False, "deleted_retention_days": 30,
               "model": "mlx-community/whisper-large-v3-turbo", "standby_enabled": True,
               "taxonomy": {"synthetic": []}, "jev_enabled": False, "jev_key_source": "app",
               "jev_key_account": "synthetic", "naming_prompt": True, "watch_folders": []}
        settings_path(home).write_text(json.dumps(old, indent=2) + "\n", encoding="utf-8")
        original = settings_path(home).read_bytes()
        app = AppService(home=home, transcripts_dir=out, popen_factory=mock.Mock())
        self.assertEqual(settings_path(home).read_bytes(), original)    # construction
        self.assertEqual(app.settings.transcripts_dir, str(out))         # resolved, in memory
        lock = app.paths.lock_file("app")
        with lock.open("a+") as holder:                                   # another app runs
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(runtime.AlreadyRunningError):
                app.run(FakeServer())
        self.assertEqual(settings_path(home).read_bytes(), original)    # a lock refusal
        self.assertFalse((home / "backups").exists())
        backup = home / "backups" / "before-1.0.0" / "settings.json"
        at_save, real_save = [], app_service.save_settings

        def save(where, settings):
            at_save.append((settings_path(home).read_bytes(),
                            backup.read_bytes() if backup.exists() else None, lock_held(lock)))
            return real_save(where, settings)
        with mock.patch.object(app_service, "save_settings", side_effect=save), \
                mock.patch.object(app, "_monitor_loop"), mock.patch.object(app, "_trash_loop"), \
                mock.patch("escuchito_core.app_tasks.start"):
            app.run(FakeServer())
        self.assertEqual(at_save, [(original, original, True)])          # until the backup
        saved = load_settings(home)
        self.assertEqual((saved.transcripts_dir, saved.model), (str(out), "parakeet-ultra-Q8_0"))
        self.assertNotIn("retain_audio", json.loads(settings_path(home).read_text(encoding="utf-8")))

    def test_a_home_whose_settings_name_the_export_folder_is_not_written(self):
        home = self.root / "home"
        for folder in ("", "staging", "locks"):
            (home / folder).mkdir(parents=True, exist_ok=True)
        save_settings(home, Settings(transcripts_dir=str(self.root / "out")))
        before = settings_path(home).read_bytes()
        stamp = settings_path(home).stat().st_mtime_ns
        AppService(home=home, transcripts_dir=self.root / "out")
        self.assertEqual(tree(self.root), {"home/", "home/settings.json", "home/staging/", "home/locks/"})
        self.assertEqual(settings_path(home).read_bytes(), before)
        self.assertEqual(settings_path(home).stat().st_mtime_ns, stamp)


class ChildLogLinkTests(nested.NestedLinkCase):
    """Row 18 of L02's deferred list: a ``logs/<role>.log`` link into a protected home, made
    after the service is built, is refused at ``_start_child`` before the child gets a handle.
    The stand-in child writes a line to the stderr it is given, as a real child would."""

    def test_a_log_link_made_after_construction_is_refused_at_each_spawn(self):
        cases = itertools.product(("worker", "supervisor"), (config.STORE_FILENAME, "logs/app.log"))
        for i, (role, name) in enumerate(cases):
            with self.subTest(role=role, target=name):
                self.fresh_home(i)
                popen = mock.Mock(side_effect=nested.child_writes)
                service = AppService(popen_factory=popen)
                target = self.default_home / name
                before = target.read_bytes()
                self.nested(service.paths.home, "logs", f"{role}.log", target)
                caught = nested.attempt(lambda: service._spawn_child(role))
                self.assertRefusedBeforeAnyWrite(target, before, caught)
                self.assertEqual(popen.call_count, 0)
                self.assertNotIn(role, service.children)


class LongCallTests(AppCase):
    """SAT-28's core: the read loop answers while a job sleeps."""

    def test_status_and_a_device_method_answer_within_a_second_while_a_job_sleeps(self):
        app = self.make_app(consent_accepted=True)
        c2s_r, c2s_w = os.pipe()
        s2c_r, s2c_w = os.pipe()
        server = RpcServer(os.fdopen(c2s_r, "rb", buffering=0), s2c_w)
        app._register(server)
        sleeping = threading.Event()

        def sleep(job):
            sleeping.set()
            job.cancelled.wait(10)
            return {"slept": True}
        server.register("test.sleep", lambda params: {"job_id": app.jobs.submit("test.sleep", sleep)})
        client = RpcClient(os.fdopen(c2s_w, "wb", buffering=0), os.fdopen(s2c_r, "rb", buffering=0))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            job_id = client.call("test.sleep", None, timeout=1)["job_id"]
            self.assertTrue(sleeping.wait(1))
            for method in ("status", "device.recognise.dismiss", "ping"):
                started = time.monotonic()
                client.call(method, None, timeout=1)
                self.assertLess(time.monotonic() - started, 1.0, method)
            self.assertTrue(sleeping.is_set())
            app.jobs.cancel(job_id)
            deadline = time.monotonic() + 5
            states = []
            while "cancelled" not in states and time.monotonic() < deadline:
                try:
                    event = client.next_event(timeout=0.5)
                except queue.Empty:
                    continue
                if event.get("event") == "job_progress":
                    states.append(event["payload"]["state"])
            self.assertEqual(states[-1], "cancelled")
        finally:
            client.close()
            thread.join(timeout=5)
            os.close(s2c_w)
            client.join(timeout=5)


if __name__ == "__main__":
    unittest.main()

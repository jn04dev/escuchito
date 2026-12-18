"""The idle auto-updater through the real updater service (``updater/service.py``).

The scheduler drives the same handlers the Settings buttons call: a signed manifest from a
fake feed, a fake download and verification, a fake swap helper, a synchronous job runner.
These tests check the shared code path end to end: the daily throttle (a check the user asks
for is never throttled) and the wake-ups the service gives the sleeping engine, the stricter guard
re-checked right before the swap (a deferral keeps the bundle and shows no error), quiet
failures, no retry after a verification failure, the watchdog's quiet recovery, the
``installing`` record and the "Updated to version X" notice it gives at the next start,
and that the manual install still behaves as before.
"""
from __future__ import annotations

import json
import plistlib
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core import jobs, services
from escuchito_core.settings import Settings
from escuchito_core.updater import (
    UpdateError, UpdaterHooks, auto, installer, parse_and_verify_manifest, pipeline, state_file,
    service as updater_service,
)
from tests.test_updater import _make_signed_manifest

SEED = bytes(range(50, 82))


class FakeTimer:
    """Stands in for the watchdog's ``threading.Timer``: the test fires it by hand."""

    made: list["FakeTimer"] = []

    def __init__(self, interval, fn):
        self.interval, self.fn, self.daemon = interval, fn, False
        FakeTimer.made.append(self)

    def start(self):
        pass


class Harness:
    """One app process's updater: handlers, a bound engine, and fakes for every outside step."""

    def __init__(self, test: unittest.TestCase, root: Path, *, current: str = "1.2.0",
                 settings: Settings | None = Settings(), record: Path | None = None) -> None:
        self.manifest = test.manifest
        self.offline = False
        self.fetches = 0
        self.downloads = 0
        self.wrong_sha = False
        self.verify_error: Exception | None = None
        self.spawned: list[dict] = []
        self.idle_answers: list = []
        self.manual_busy = None
        self.pushes: list[dict] = []
        self.bundle = root / "Applications" / "Escuchito.app"
        if not self.bundle.exists():
            (self.bundle / "Contents").mkdir(parents=True)
            (self.bundle / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": "com.escuchito.desktop", "CFBundleExecutable": "escuchito"}))
        self.record = record if record is not None else root / "home" / "updater.json"
        self.record.parent.mkdir(exist_ok=True)
        self.settings = settings
        self.runner = jobs.JobRunner(lambda ev, payload: self.pushes.append(payload), start=lambda fn, name: fn())
        self.ctx = services.ServiceContext(
            conn=lambda: None, paths=lambda: None, settings=lambda: self.settings, jobs=self.runner,
            push=lambda ev, payload: None, blocked_reason=lambda: None, stop=threading.Event())
        test.addCleanup(self.ctx.stop.set)
        updater_service.bind(self.ctx, UpdaterHooks(
            install_blocked_reason=lambda: self.manual_busy,
            current_version=lambda: current,
            app_bundle_path=lambda: self.bundle,
            feed_url=lambda: ("https://github.com/example/escuchito-latest.json", False),
            trusted_keys=lambda: test.keys,
            host_os=lambda: "26.1",
            fetch_manifest_fn=self.fetch,
            stream_download_fn=self.stream,
            verify_extract_fn=self.verify,
            spawn_swapper_fn=lambda **kw: self.spawned.append(kw) or 0,
            relaunch_after_swap=False,
            idle_blocked_reason=self.idle,
            record_path=lambda: self.record,
        ))
        self.h = updater_service.handlers(self.ctx)
        self.engine = auto.engine_for(self.ctx)

    def fetch(self, feed_url, *, trusted_keys, allow_loopback):
        self.fetches += 1
        if self.offline:
            raise UpdateError("Network error while fetching update manifest: offline")
        return self.manifest

    def stream(self, url, dest, *, expected_size, allow_loopback, on_progress, is_cancelled):
        self.downloads += 1
        Path(dest).write_bytes(b"z" * expected_size)
        return "0" * 64 if self.wrong_sha else self.manifest.sha256

    def verify(self, zip_path, staging_dir, manifest, *, target_app, host_os):
        if self.verify_error is not None:
            raise self.verify_error
        app = Path(staging_dir) / "extract" / "Escuchito.app"
        app.mkdir(parents=True)
        return app

    def idle(self):
        return self.idle_answers.pop(0) if self.idle_answers else None

    def status(self) -> dict:
        return self.h["updater.status"](None)

    def states(self, kind: str) -> list[str]:
        return [p["state"] for p in self.pushes if p.get("kind") == kind and p["state"] != "running"]


class ServiceCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw, cls.keys, _ = _make_signed_manifest(SEED, version="1.3.0", size_bytes=32)
        cls.manifest = parse_and_verify_manifest(raw, trusted_keys=cls.keys)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.staging_root = self.root / "tmp"
        self.staging_root.mkdir()
        for patcher in (
            mock.patch.object(installer, "create_private_staging_dir",
                              side_effect=lambda *a, **k: Path(tempfile.mkdtemp(prefix=installer.STAGING_PREFIX,
                                                                                dir=str(self.staging_root)))),
            mock.patch.object(auto, "QUIET_PERIOD_S", 0.0),
            mock.patch.object(updater_service.threading, "Timer", FakeTimer),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        FakeTimer.made = []

    def harness(self, **kw) -> Harness:
        return Harness(self, self.root, **kw)

    def to_hand_off(self, app: Harness) -> None:
        app.engine.tick()  # the throttled quiet check
        app.engine.tick()  # download and verify in the background
        app.engine.tick()  # install: idle, and the quiet period (0 here) has passed


class EndToEndTests(ServiceCase):
    def test_check_download_and_swap_through_the_shared_code_then_the_next_start_says_updated(self):
        app = self.harness()
        app.engine.tick()
        self.assertEqual(app.fetches, 1)
        self.assertEqual(app.status()["state"], "available")
        app.engine.tick()
        self.assertEqual(app.downloads, 1)
        self.assertEqual(app.status()["auto"]["state"], "ready")
        self.assertEqual(app.status()["state"], "available", "a background download stays quiet")
        app.engine.tick()
        self.assertEqual(len(app.spawned), 1)
        spawned = app.spawned[0]
        self.assertEqual(spawned["target_app"], app.bundle)
        self.assertTrue(spawned["staged_app"].is_dir())
        self.assertTrue(spawned["staging_dir"].name.startswith(installer.STAGING_PREFIX))
        self.assertEqual(app.states("updater.auto_download"), ["done"])
        done = [p for p in app.pushes if p.get("kind") == "updater.install" and p["state"] == "done"]
        self.assertEqual(done[-1]["result"], {"ready_to_quit": True, "version": "1.3.0"},
                         "the window quits on this, as after the button")
        status = app.status()
        self.assertEqual((status["state"], status["auto"]["state"]), ("installing", "installing"))
        self.assertTrue(updater_service.is_swapping(app.ctx))
        with self.assertRaises(UpdateError):
            app.h["updater.install"](None)
        installing = state_file.read(app.record)["installing"]
        self.assertEqual((installing["from"], installing["to"]), ("1.2.0", "1.3.0"))

        relaunched = self.harness(current="1.3.0")
        self.assertEqual(relaunched.status()["completed"], {"from_version": "1.2.0", "version": "1.3.0"})
        self.assertNotIn("installing", state_file.read(app.record))
        self.assertIsNone(self.harness(current="1.3.0").status()["completed"], "shown after one start only")

    def test_quiet_checks_respect_the_daily_throttle(self):
        app = self.harness(current="1.3.0")  # up to date
        for _ in range(6):
            app.engine.tick()
        self.assertEqual(app.fetches, 1)
        self.assertEqual((app.status()["state"], app.status()["auto"]["state"]), ("idle", "idle"))

    def test_quiet_checks_are_daily_and_one_the_user_asks_for_is_never_throttled(self):
        day = 24 * 3600.0
        clock = [5000.0]
        with mock.patch.object(updater_service, "time", SimpleNamespace(monotonic=lambda: clock[0])):
            app = self.harness(current="1.3.0")  # up to date
            app.engine.tick()  # the quiet check
            self.assertAlmostEqual(app.engine.tick(), day, delta=0.01, msg="asleep until the next day's check")
            clock[0] += day - 1
            self.assertAlmostEqual(app.engine.tick(), 1.0, delta=0.01)
            self.assertEqual(app.fetches, 1)
            app.h["updater.check"]({"user_initiated": True})
            self.assertEqual(app.fetches, 2, "Check for Updates runs at once")
            app.h["updater.check"]({"user_initiated": True})
            self.assertEqual(app.fetches, 3)
            self.assertAlmostEqual(app.engine.tick(), day, delta=0.01, msg="the next quiet check counts from the last check")
            clock[0] += day
            app.engine.tick()
            self.assertEqual(app.fetches, 4)

    def test_offline_is_quiet_and_never_loops_hot(self):
        app = self.harness()
        app.offline = True
        for _ in range(10):
            app.engine.tick()
        self.assertEqual(app.fetches, 1)
        status = app.status()
        self.assertEqual((status["state"], status["error"]), ("idle", None), "no error shown for a quiet check")
        self.assertEqual(status["auto"]["last_error"], "Could not reach the update feed.")
        self.assertIsNotNone(status["auto"]["retry_at"])
        self.assertNotIn("failed", app.states("updater.check"))


class WakeTests(ServiceCase):
    def test_a_check_the_user_asks_for_wakes_the_engine_which_then_downloads(self):
        app = self.harness()
        with mock.patch.object(app.engine, "wake", wraps=app.engine.wake) as wake:
            app.h["updater.check"]({"user_initiated": True})
            self.assertEqual(wake.call_count, 1)
            self.assertEqual(app.downloads, 0)
            app.engine.tick()
            self.assertEqual(app.downloads, 1, "no quiet check of its own: the update is fetched")
            self.assertEqual(app.fetches, 1)

    def test_a_manual_install_wakes_the_engine_when_it_starts_and_ends(self):
        app = self.harness()
        app.h["updater.check"]({"user_initiated": True})
        with mock.patch.object(app.engine, "wake", wraps=app.engine.wake) as wake:
            app.h["updater.install"](None)  # the job runs inside submit here: its end, then its start
            self.assertEqual(len(app.spawned), 1)
            self.assertEqual(wake.call_count, 2)
            FakeTimer.made[-1].fn()  # the watchdog: the app did not quit
            self.assertEqual(wake.call_count, 3)


class DeferralTests(ServiceCase):
    def test_work_that_starts_before_the_swap_defers_it_and_the_bundle_is_kept(self):
        app = self.harness()
        # The engine's own reads say idle (the download's step and the install's; the check's
        # step reads none, nothing being on offer yet); the re-check right before the swap says busy.
        app.idle_answers = [None, None, "Waiting for queued recordings to be transcribed."]
        self.to_hand_off(app)
        self.assertEqual(app.spawned, [])
        status = app.status()
        self.assertEqual((status["state"], status["error"], status["install_job_id"]), ("available", None, None))
        self.assertEqual(status["auto"]["state"], "ready")
        self.assertIsNone(status["auto"]["last_error"])
        self.assertFalse(updater_service.is_swapping(app.ctx))
        with updater_service.command_guard(app.ctx, UpdateError):
            pass  # the gate is released
        app.runner.submit("models.download", lambda job: None)  # the job kinds are unblocked
        self.assertEqual(len(list(self.staging_root.iterdir())), 1)
        self.assertNotIn("installing", state_file.read(app.record))
        app.engine.tick()
        self.assertEqual(len(app.spawned), 1)
        self.assertEqual(app.downloads, 1)

    def test_without_a_stricter_guard_the_manual_guard_holds_the_automatic_path(self):
        app = self.harness()
        hooks = updater_service._HOOKS[app.ctx]
        updater_service.bind(app.ctx, UpdaterHooks(**{**hooks.__dict__, "idle_blocked_reason": None}))
        app.manual_busy = "Finish active recording before installing update."
        for _ in range(4):
            app.engine.tick()
        self.assertEqual((app.downloads, app.spawned), (0, []))
        self.assertEqual(app.status()["auto"]["state"], "waiting")

    def test_an_in_flight_command_defers_the_swap(self):
        app = self.harness()
        app.engine.tick()
        app.engine.tick()
        entered, release = threading.Event(), threading.Event()

        def command():
            with updater_service.command_guard(app.ctx, UpdateError):
                entered.set()
                release.wait(5)

        worker = threading.Thread(target=command)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(release.set)
        entered.wait(5)
        app.engine.tick()
        self.assertEqual(app.spawned, [])
        self.assertEqual(app.status()["auto"]["state"], "ready")
        release.set()
        worker.join()
        app.engine.tick()
        self.assertEqual(len(app.spawned), 1)


class QuietFailureTests(ServiceCase):
    def test_a_verification_failure_is_quiet_recorded_and_not_retried(self):
        app = self.harness()
        app.verify_error = UpdateError("Update code signature verification failed: a sealed resource is missing")
        for _ in range(6):
            app.engine.tick()
        self.assertEqual(app.downloads, 1)
        status = app.status()
        self.assertEqual((status["state"], status["error"]), ("available", None), "the manual button stays offered")
        self.assertEqual(status["auto"]["rejected_version"], "1.3.0")
        self.assertEqual(app.states("updater.auto_download"), ["done"], "no failed job to report")
        self.assertEqual(state_file.read(app.record)["rejected"]["version"], "1.3.0")
        self.assertEqual(list(self.staging_root.iterdir()), [])

    def test_the_watchdog_recovery_of_an_automatic_install_is_quiet(self):
        app = self.harness()
        self.to_hand_off(app)
        self.assertEqual(len(FakeTimer.made), 1)
        FakeTimer.made[0].fn()  # the window did not quit in 35 s
        status = app.status()
        self.assertEqual((status["state"], status["error"]), ("available", None))
        self.assertFalse(updater_service.is_swapping(app.ctx))
        self.assertEqual(status["auto"]["last_error"], "Escuchito did not quit in time to apply the update.")
        self.assertNotIn("installing", state_file.read(app.record))


class ManualPathTests(ServiceCase):
    def test_a_manual_verification_failure_still_shows_its_words(self):
        for setup, words in (
            (lambda app: setattr(app, "verify_error", UpdateError("Update binary does not contain the required arm64 architecture.")),
             "Update binary does not contain the required arm64 architecture."),
            (lambda app: setattr(app, "wrong_sha", True), pipeline.SHA_MISMATCH),
        ):
            with self.subTest(words=words):
                app = self.harness(settings=Settings(auto_update_when_idle=False))
                setup(app)
                app.h["updater.check"]({"user_initiated": True})
                app.h["updater.install"]({"version": "1.3.0"})
                status = app.status()
                self.assertEqual((status["state"], status["error"]), ("failed", words))
                self.assertEqual(app.states("updater.install"), ["failed"])
                self.assertEqual(list(self.staging_root.iterdir()), [])
                self.assertIsNone(status["auto"]["rejected_version"], "a manual failure is not recorded")

    def test_a_manual_install_writes_the_record_for_the_updated_notice(self):
        app = self.harness(settings=Settings(auto_update_when_idle=False))
        app.h["updater.check"]({"user_initiated": True})
        app.h["updater.install"]({"version": "1.3.0"})
        self.assertEqual(len(app.spawned), 1)
        self.assertEqual(state_file.read(app.record)["installing"]["to"], "1.3.0")
        FakeTimer.made[-1].fn()
        status = app.status()
        self.assertEqual(status["state"], "failed", "the manual path still says so")
        self.assertNotIn("installing", state_file.read(app.record))

    def test_a_manual_install_refused_at_the_last_check_reads_as_before(self):
        app = self.harness(settings=Settings(auto_update_when_idle=False))
        app.h["updater.check"]({"user_initiated": True})
        calls = []

        def guard():
            calls.append(1)
            return None if len(calls) == 1 else "Finish active recording before installing update."

        hooks = updater_service._HOOKS[app.ctx]
        updater_service.bind(app.ctx, UpdaterHooks(**{**hooks.__dict__, "install_blocked_reason": guard}))
        app.h["updater.install"]({"version": "1.3.0"})
        status = app.status()
        self.assertEqual((status["state"], status["error"]), ("failed", "Finish active recording before installing update."))
        self.assertEqual(app.spawned, [])
        self.assertFalse(updater_service.is_swapping(app.ctx))


class StatusTests(ServiceCase):
    def test_status_carries_the_auto_block_and_follows_the_setting(self):
        for settings, enabled, state in ((Settings(), True, "idle"),
                                         (Settings(auto_update_when_idle=False), False, "off"),
                                         (None, False, "off")):
            with self.subTest(settings=settings is not None and settings.auto_update_when_idle):
                status = self.harness(settings=settings).status()
                self.assertEqual(set(status["auto"]), {"enabled", "state", "version", "last_error",
                                                       "retry_at", "rejected_version"})
                self.assertEqual((status["auto"]["enabled"], status["auto"]["state"]), (enabled, state))
                self.assertIsNone(status["completed"])

    def test_the_check_reply_carries_the_same_blocks(self):
        app = self.harness(current="1.3.0")
        app.engine.tick()
        reply = app.h["updater.check"]({"user_initiated": False})
        self.assertTrue(reply["throttled"])
        self.assertIn("auto", reply["status"])
        self.assertIn("completed", reply["status"])

    def test_the_setting_off_means_no_check_and_no_download(self):
        app = self.harness(settings=Settings(auto_update_when_idle=False))
        for _ in range(4):
            app.engine.tick()
        self.assertEqual((app.fetches, app.downloads, app.spawned), (0, 0, []))

    def test_an_unreadable_record_does_not_stop_the_service(self):
        record = self.root / "home" / "updater.json"
        record.parent.mkdir(exist_ok=True)
        record.write_text("[1, 2", encoding="utf-8")
        app = self.harness(record=record)
        self.assertIsNone(app.status()["completed"])
        json.dumps(app.status())


if __name__ == "__main__":
    unittest.main()

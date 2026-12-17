"""The idle auto-updater's scheduler (``updater/auto.py``) against a fake service port.

Covers the trigger (check, then background download and verify, then install only after the
quiet period), deferral while busy, the backoff of checks and of work (offline, transient
failures), no retry of a version that failed verification, the persisted record of a swap,
and the app task loop. Time is a fake clock; jobs run synchronously; nothing touches the
network or a real app bundle.
"""
from __future__ import annotations

import json
import plistlib
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core import jobs
from escuchito_core.updater import UpdateError, UpdateManifest, auto, installer, pipeline, state_file
from escuchito_core.updater.service import AUTO_CHECK_INTERVAL_S


def make_manifest(version: str = "1.3.0", sha: str = "b" * 64) -> UpdateManifest:
    return UpdateManifest(
        bundle_id="com.escuchito.desktop", version=version, build=10300, min_os_version="26.0",
        arch=("arm64",), filename=f"Escuchito-v{version}-arm64.zip",
        url=f"https://github.com/example/releases/download/v{version}/Escuchito-v{version}-arm64.zip",
        sha256=sha, size_bytes=16, release_notes="notes", published_at="2026-12-08T19:00:00Z",
        key_id="ed25519-test", signature="sig",
    )


def make_bundle(root: Path) -> Path:
    app = root / "Applications" / "Escuchito.app"
    (app / "Contents").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "com.escuchito.desktop", "CFBundleExecutable": "escuchito"}))
    return app


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakePort:
    """The service as the auto-updater sees it, with every outcome under the test's control."""

    def __init__(self, root: Path, clock) -> None:
        self.root = root
        self.clock = clock
        self.last_ok: float | None = None
        self.enabled = True
        self.eligible = True
        self.busy: str | None = None
        self.feed: UpdateManifest | None = make_manifest()
        self.offline = False
        self.manifest: UpdateManifest | None = None
        self.check_job_id = None
        self.install_job_id = None
        self.swapping = False
        self.check_seq = 0
        self.check_ok = None
        self.checks = 0
        self.downloads: list[str] = []
        self.download_error: Exception | None = None
        self.wrong_sha = False
        self.verify_error: Exception | None = None
        self.installs: list[tuple] = []
        self.install_mode = "handoff"  # handoff | defer_now | defer_job | fail_now | fail_job
        self.record = root / "home" / "updater.json"
        self.record.parent.mkdir()
        self.bundle = make_bundle(root)
        self.runner = jobs.JobRunner(lambda *_: None, start=lambda fn, name: fn())
        self.hooks = SimpleNamespace(
            app_bundle_path=lambda: self.bundle,
            feed_url=lambda: ("https://github.com/example/feed.json", False),
            stream_download_fn=self._stream,
            verify_extract_fn=self._verify,
            host_os=lambda: "26.1",
        )

    def _stream(self, url, dest, *, expected_size, allow_loopback, on_progress, is_cancelled):
        self.downloads.append(url)
        if self.download_error is not None:
            raise self.download_error
        Path(dest).write_bytes(b"x" * expected_size)
        return "0" * 64 if self.wrong_sha else self.manifest.sha256

    def _verify(self, zip_path, staging_dir, manifest, *, target_app, host_os):
        if self.verify_error is not None:
            raise self.verify_error
        app = Path(staging_dir) / "extract" / "Escuchito.app"
        app.mkdir(parents=True)
        return app

    def request_check(self) -> dict:
        # The service's throttle: a quiet check at most every 6 h after one that succeeded.
        if self.last_ok is not None and self.clock() - self.last_ok < AUTO_CHECK_INTERVAL_S:
            return {"started": False, "throttled": True}
        self.checks += 1
        self.check_seq += 1
        self.check_ok = not self.offline
        if not self.offline:
            self.manifest = self.feed
            self.last_ok = self.clock()
        return {"started": True, "job_id": self.checks}

    def view(self) -> dict:
        return {"manifest": self.manifest, "check_job_id": self.check_job_id,
                "install_job_id": self.install_job_id, "swapping": self.swapping,
                "check_seq": self.check_seq, "check_ok": self.check_ok}

    def start_staged_install(self, staged, on_done) -> int:
        self.installs.append((staged, on_done))
        mode = self.install_mode
        if mode == "defer_now":
            raise pipeline.SwapDeferred("Finish active recording before installing update.")
        if mode == "fail_now":
            raise UpdateError("Escuchito.app moved since the update was downloaded.")
        if mode == "defer_job":
            on_done({"deferred": True, "reason": "busy", "version": staged.version})
        elif mode == "fail_job":
            on_done({"failed": True, "error": "Failed to launch update swap helper", "version": staged.version})
        else:
            on_done({"ready_to_quit": True, "version": staged.version})
        return len(self.installs)

    def port(self) -> auto.Port:
        return auto.Port(
            hooks=lambda: self.hooks, view=self.view, request_check=self.request_check,
            start_staged_install=self.start_staged_install, jobs=self.runner,
            enabled=lambda: self.enabled, eligible=lambda: self.eligible,
            idle_blocked_reason=lambda: self.busy, record_path=lambda: self.record)


class AutoCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        staging_root = self.root / "tmp"
        staging_root.mkdir()
        patcher = mock.patch.object(
            installer, "create_private_staging_dir",
            side_effect=lambda *a, **k: Path(tempfile.mkdtemp(prefix=installer.STAGING_PREFIX, dir=str(staging_root))))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.staging_root = staging_root
        self.clock = Clock()
        self.fake = FakePort(self.root, self.clock)
        self.engine = auto.AutoUpdater(self.fake.port(), clock=self.clock, wall=lambda: 1_800_000_000.0)

    def status(self) -> dict:
        return self.engine.public_status(self.fake.enabled)

    def staging_dirs(self) -> list[Path]:
        return sorted(self.staging_root.iterdir())

    def tick(self, times: int = 1) -> None:
        for _ in range(times):
            self.engine.tick()

    def bring_to_ready(self) -> None:
        """Check, then download and verify: the update is staged and waits for the quiet period."""
        self.tick()  # check
        self.tick()  # download and verify
        self.assertEqual(self.status()["state"], "ready")
        self.assertEqual(len(self.fake.downloads), 1)


class TriggerTests(AutoCase):
    def test_checks_downloads_in_the_background_and_installs_only_after_the_quiet_period(self):
        self.tick()
        self.assertEqual(self.fake.checks, 1)
        self.assertEqual(self.fake.downloads, [])
        self.tick()
        self.assertEqual(len(self.fake.downloads), 1)
        self.assertEqual(self.status()["state"], "ready")
        self.assertEqual(self.status()["version"], "1.3.0")
        self.assertEqual(len(self.staging_dirs()), 1, "the verified bundle stays staged")
        # Idle since start-up, but not for the whole quiet period yet.
        self.clock.advance(auto.QUIET_PERIOD_S - 1)
        self.tick()
        self.assertEqual(self.fake.installs, [])
        self.clock.advance(1)
        self.tick()
        self.assertEqual(len(self.fake.installs), 1)
        staged = self.fake.installs[0][0]
        self.assertEqual((staged.version, staged.target_app), ("1.3.0", self.fake.bundle))
        self.assertTrue(staged.staged_app.is_dir())
        self.assertEqual(self.status()["state"], "installing")
        # Handed off: the app is quitting; nothing more is started.
        self.clock.advance(auto.QUIET_PERIOD_S * 3)
        self.tick(3)
        self.assertEqual((len(self.fake.installs), len(self.fake.downloads)), (1, 1))

    def test_up_to_date_does_nothing_but_check(self):
        self.fake.feed = None
        self.tick(3)
        self.assertEqual(self.fake.downloads, [])
        self.assertEqual(self.status()["state"], "idle")

    def test_setting_off_neither_checks_nor_downloads(self):
        self.fake.enabled = False
        self.clock.advance(auto.QUIET_PERIOD_S * 2)
        self.tick(3)
        self.assertEqual((self.fake.checks, self.fake.downloads, self.fake.installs), (0, [], []))
        self.assertEqual(self.status()["state"], "off")
        self.assertFalse(self.status()["enabled"])

    def test_not_an_installed_bundle_does_nothing(self):
        self.fake.eligible = False
        self.tick(3)
        self.assertEqual((self.fake.checks, self.fake.downloads), (0, []))
        self.assertEqual(self.status()["state"], "unavailable")

    def test_turning_the_setting_off_drops_the_staged_bundle(self):
        self.bring_to_ready()
        self.fake.enabled = False
        self.tick()
        self.assertEqual(self.staging_dirs(), [])
        self.clock.advance(auto.QUIET_PERIOD_S * 2)
        self.tick()
        self.assertEqual(self.fake.installs, [])
        self.fake.enabled = True
        self.tick()
        self.assertEqual(len(self.fake.downloads), 2, "turned on again, it downloads afresh")

    def test_a_newer_release_replaces_the_staged_one(self):
        self.bring_to_ready()
        old = self.staging_dirs()
        self.fake.manifest = make_manifest("1.3.1", sha="c" * 64)
        self.tick()
        self.assertEqual(len(self.fake.downloads), 2)
        self.assertNotEqual(self.staging_dirs(), old)
        self.assertEqual(self.status()["version"], "1.3.1")

    def test_a_staged_bundle_that_disappeared_or_is_too_old_is_downloaded_again(self):
        self.bring_to_ready()
        shutil.rmtree(self.staging_dirs()[0])
        self.tick()
        self.assertEqual(len(self.fake.downloads), 2)
        self.clock.advance(auto.STAGED_MAX_AGE_S + 1)
        self.fake.busy = "recording"  # too old is dropped even while busy; no download while busy
        self.tick()
        self.assertEqual(self.staging_dirs(), [])
        self.assertEqual(len(self.fake.downloads), 2)

    def test_a_manual_install_in_progress_is_left_alone(self):
        self.fake.manifest = self.fake.feed
        self.fake.install_job_id = 7
        self.tick(3)
        self.assertEqual((self.fake.checks, self.fake.downloads), (0, []))


class IdleGateTests(AutoCase):
    def test_never_downloads_while_busy(self):
        self.fake.busy = "Finish active recording before installing update."
        self.tick(4)
        self.assertEqual(self.fake.downloads, [])
        self.assertEqual(self.status()["state"], "waiting")
        self.fake.busy = None
        self.tick()
        self.assertEqual(len(self.fake.downloads), 1)

    def test_every_busy_moment_restarts_the_quiet_period(self):
        self.bring_to_ready()
        self.clock.advance(500)
        self.fake.busy = "Wait for pendant sync to finish before installing update."
        self.tick()
        self.fake.busy = None
        self.clock.advance(auto.QUIET_PERIOD_S - 1)
        self.tick()
        self.assertEqual(self.fake.installs, [], "a short gap between recordings is not a quiet period")
        self.clock.advance(1)
        self.tick()
        self.assertEqual(len(self.fake.installs), 1)

    def test_busy_at_the_end_of_the_quiet_period_still_waits(self):
        self.bring_to_ready()
        self.clock.advance(auto.QUIET_PERIOD_S * 2)
        self.fake.busy = "Waiting for speaker labelling to finish."
        self.tick()
        self.assertEqual(self.fake.installs, [])
        self.assertEqual(self.status()["state"], "ready")

    def test_a_swap_refused_by_the_final_check_is_deferred_and_keeps_the_bundle(self):
        for mode in ("defer_now", "defer_job"):
            with self.subTest(mode=mode):
                self.setUp()
                self.bring_to_ready()
                self.fake.install_mode = mode
                self.clock.advance(auto.QUIET_PERIOD_S)
                self.tick()
                self.assertEqual(len(self.fake.installs), 1)
                self.assertEqual(self.status()["state"], "ready")
                self.assertIsNone(self.status()["last_error"], "a deferral is not a failure")
                self.assertEqual(len(self.staging_dirs()), 1)
                self.fake.install_mode = "handoff"
                self.clock.advance(auto.QUIET_PERIOD_S - 1)
                self.tick()
                self.assertEqual(len(self.fake.installs), 1, "the quiet period starts again")
                self.clock.advance(1)
                self.tick()
                self.assertEqual(len(self.fake.installs), 2)
                self.assertEqual(len(self.fake.downloads), 1, "no second download")


class BackoffTests(AutoCase):
    def test_offline_checks_back_off_from_30_minutes_doubling_to_a_day_and_reset_on_success(self):
        self.fake.offline = True
        self.tick()  # first attempt fails at once
        expected = [1800, 3600, 7200, 14400, 28800, 57600, 86400, 86400]
        for delay in expected:
            self.tick()  # counts the failure and waits
            checks = self.fake.checks
            self.clock.advance(delay - 1)
            self.tick()
            self.assertEqual(self.fake.checks, checks, f"no check before {delay} s")
            self.assertIsNotNone(self.status()["retry_at"])
            self.assertEqual(self.status()["last_error"], "Could not reach the update feed.")
            self.clock.advance(1)
            self.tick()
            self.assertEqual(self.fake.checks, checks + 1, f"a check after {delay} s")
        self.fake.offline = False
        self.fake.feed = None
        self.tick()  # counts the last failure: one more day
        self.clock.advance(auto.BACKOFF_MAX_S)
        self.tick()  # this check succeeds
        self.tick()  # and is counted: the backoff resets
        self.assertIsNone(self.status()["last_error"])
        self.assertIsNone(self.status()["retry_at"])
        self.fake.offline = True
        self.clock.advance(AUTO_CHECK_INTERVAL_S)  # past the 6 h throttle
        self.tick()  # fails again
        self.tick()  # counted: back to 30 minutes
        checks = self.fake.checks
        self.clock.advance(1799)
        self.tick()
        self.assertEqual(self.fake.checks, checks)
        self.clock.advance(1)
        self.tick()
        self.assertEqual(self.fake.checks, checks + 1)

    def test_a_failed_download_backs_off_and_retries_then_succeeds(self):
        self.fake.download_error = UpdateError("Network error while downloading update: timed out")
        self.tick(2)
        self.assertEqual(len(self.fake.downloads), 1)
        self.assertIn("timed out", self.status()["last_error"])
        self.assertEqual(self.staging_dirs(), [], "a failed download leaves nothing staged")
        self.clock.advance(1799)
        self.tick(3)
        self.assertEqual(len(self.fake.downloads), 1, "no hot retry")
        self.fake.download_error = None
        self.clock.advance(1)
        self.tick()
        self.assertEqual(len(self.fake.downloads), 2)
        self.assertEqual(self.status()["state"], "ready")
        self.assertIsNone(self.status()["last_error"])

    def test_a_failed_install_drops_the_bundle_backs_off_and_downloads_again(self):
        for mode in ("fail_now", "fail_job"):
            with self.subTest(mode=mode):
                self.setUp()
                self.bring_to_ready()
                self.fake.install_mode = mode
                self.clock.advance(auto.QUIET_PERIOD_S)
                self.tick()
                self.assertEqual(self.staging_dirs(), [])
                self.assertIsNotNone(self.status()["last_error"])
                self.fake.install_mode = "handoff"
                self.clock.advance(auto.BACKOFF_BASE_S - 1)
                self.tick()
                self.assertEqual(len(self.fake.downloads), 1)
                self.clock.advance(1)
                self.tick()
                self.assertEqual(len(self.fake.downloads), 2)

    def test_the_watchdog_recovery_counts_as_a_failure(self):
        self.bring_to_ready()
        self.clock.advance(auto.QUIET_PERIOD_S)
        self.tick()
        on_done = self.fake.installs[0][1]
        on_done({"recovered": True, "version": "1.3.0"})
        self.assertEqual(self.status()["last_error"], "Escuchito did not quit in time to apply the update.")
        self.clock.advance(auto.BACKOFF_BASE_S - 1)
        self.tick()
        self.assertEqual(len(self.fake.downloads), 1)
        self.clock.advance(1)
        self.tick()
        self.assertEqual(len(self.fake.downloads), 2)

    def test_backoff_numbers(self):
        self.assertEqual([auto.backoff_delay(n) for n in range(0, 9)],
                         [0.0, 1800.0, 3600.0, 7200.0, 14400.0, 28800.0, 57600.0, 86400.0, 86400.0])
        self.assertEqual(auto.backoff_delay(10_000), 86400.0)


class VerificationTests(AutoCase):
    def assert_never_retried(self, version: str = "1.3.0") -> None:
        self.assertEqual(self.status()["rejected_version"], version)
        self.assertIn("failed verification", self.status()["last_error"])
        self.assertEqual(self.staging_dirs(), [])
        record = json.loads(self.fake.record.read_text())
        self.assertEqual(record["rejected"]["version"], version)
        downloads = len(self.fake.downloads)
        for _ in range(6):
            self.clock.advance(auto.BACKOFF_MAX_S)
            self.tick()
        self.assertEqual(len(self.fake.downloads), downloads, "the same version is never retried")
        # A restart reads the record and still skips it.
        engine = auto.AutoUpdater(self.fake.port(), clock=self.clock)
        for _ in range(3):
            self.clock.advance(auto.BACKOFF_MAX_S)
            engine.tick()
        self.assertEqual(len(self.fake.downloads), downloads)

    def test_a_code_signature_failure_is_recorded_and_not_retried(self):
        self.fake.verify_error = UpdateError("Update code signature verification failed: invalid signature")
        self.tick(2)
        self.assertEqual(len(self.fake.downloads), 1)
        self.assert_never_retried()

    def test_a_sha256_mismatch_is_recorded_and_not_retried(self):
        self.fake.wrong_sha = True
        self.tick(2)
        self.assert_never_retried()
        self.assertEqual(json.loads(self.fake.record.read_text())["rejected"]["reason"], pipeline.SHA_MISMATCH)

    def test_a_newer_release_after_a_rejected_one_is_tried(self):
        self.fake.verify_error = UpdateError("Update signing certificate does not match the installed Escuchito app.")
        self.tick(2)
        self.fake.verify_error = None
        self.fake.manifest = make_manifest("1.3.1", sha="d" * 64)
        self.tick()
        self.assertEqual(len(self.fake.downloads), 2)
        self.assertEqual(self.status()["state"], "ready")

    def test_a_transient_verify_step_error_that_is_not_a_check_is_retried(self):
        self.fake.verify_error = OSError(28, "No space left on device")
        self.tick(2)
        self.assertIsNone(self.status()["rejected_version"])
        self.clock.advance(auto.BACKOFF_BASE_S)
        self.fake.verify_error = None
        self.tick()
        self.assertEqual(len(self.fake.downloads), 2)


class RecordTests(AutoCase):
    def write_installing(self, frm="1.2.0", to="1.3.0") -> None:
        state_file.update(self.fake.record, installing={"from": frm, "to": to, "at": "2026-12-16T03:00:00Z"})

    def test_a_swap_that_landed_reports_the_new_version_once(self):
        self.write_installing()
        self.assertEqual(self.engine.consume_install_record("1.3.0"), {"from_version": "1.2.0", "version": "1.3.0"})
        self.assertNotIn("installing", state_file.read(self.fake.record))
        self.assertIsNone(self.engine.consume_install_record("1.3.0"))

    def test_a_swap_that_did_not_land_backs_off_and_stops_after_three(self):
        self.fake.feed = make_manifest("1.3.0")
        for count in range(1, auto.MAX_UNFINISHED + 1):
            self.write_installing()
            engine = auto.AutoUpdater(self.fake.port(), clock=self.clock)
            self.assertIsNone(engine.consume_install_record("1.2.0"))
            self.assertEqual(state_file.read(self.fake.record)["unfinished"], {"version": "1.3.0", "count": count})
            status = engine.public_status(True)
            self.assertEqual(status["last_error"], "The update to version 1.3.0 did not finish installing.")
            self.assertIsNotNone(status["retry_at"])
        downloads = len(self.fake.downloads)
        for _ in range(4):
            self.clock.advance(auto.BACKOFF_MAX_S)
            engine.tick()
        self.assertEqual(len(self.fake.downloads), downloads, "after three swaps that did not land, it stops")
        self.fake.manifest = make_manifest("1.3.1", sha="e" * 64)
        engine.tick()
        self.assertEqual(len(self.fake.downloads), downloads + 1)

    def test_no_record_and_an_unrelated_version_are_quiet(self):
        self.assertIsNone(self.engine.consume_install_record("1.2.0"))
        self.write_installing()
        self.assertIsNone(self.engine.consume_install_record("1.4.0"))
        self.assertEqual(state_file.read(self.fake.record), {})

    def test_an_unreadable_record_reads_as_empty(self):
        self.fake.record.write_text("{not json", encoding="utf-8")
        engine = auto.AutoUpdater(self.fake.port(), clock=self.clock)
        self.assertIsNone(engine.consume_install_record("1.3.0"))
        self.assertIsNone(engine.public_status(True)["rejected_version"])

    def test_status_names_the_retry_time_in_utc(self):
        self.fake.offline = True
        self.tick(2)
        self.assertEqual(self.status()["retry_at"], "2027-01-15T08:30:00Z")


class Ctx:
    """A stand-in for ``ServiceContext``: hashable and weakly referenceable, with ``stop``."""

    def __init__(self, stop: threading.Event) -> None:
        self.stop = stop


class RunLoopTests(unittest.TestCase):
    def test_the_task_ticks_until_stopped_and_survives_a_failing_step(self):
        stop = threading.Event()
        ctx = Ctx(stop)
        calls = []

        class Engine:
            def tick(self):
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("one bad step")
                if len(calls) == 3:
                    stop.set()

        auto.attach(ctx, Engine())
        with mock.patch.object(auto, "STARTUP_DELAY_S", 0.0), mock.patch.object(auto, "POLL_S", 0.0):
            with self.assertLogs(auto.log, "ERROR"):
                auto.run(ctx)
        self.assertEqual(len(calls), 3)

    def test_a_stop_during_start_up_ticks_nothing(self):
        stop = threading.Event()
        stop.set()
        ctx = Ctx(stop)
        engine = mock.Mock()
        auto.attach(ctx, engine)
        auto.run(ctx)
        engine.tick.assert_not_called()


if __name__ == "__main__":
    unittest.main()

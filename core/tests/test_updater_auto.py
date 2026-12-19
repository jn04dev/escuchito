"""The idle auto-updater's scheduler (``updater/auto.py``) against a fake service port.

Covers the trigger (check, then background download and verify, then install only after the
quiet period), deferral while busy, the backoff of checks and of work (offline, transient
failures), no retry of a version that failed verification, the persisted record of a swap,
the lean cadence (with nothing on offer: no gate read, a sleep to the daily check) and the
app task loop (sleeps what a step returns, wakes at once). Time is a fake clock; jobs run
synchronously; nothing touches the network or a real app bundle.
"""
from __future__ import annotations

import dataclasses
import json
import plistlib
import shutil
import tempfile
import threading
import time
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
        self.gate_reads = 0
        self.gate_error: Exception | None = None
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
        # The service's throttle: a quiet check at most once a day after one that succeeded.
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
        due_in = 0.0 if self.last_ok is None else max(0.0, self.last_ok + AUTO_CHECK_INTERVAL_S - self.clock())
        return {"manifest": self.manifest, "check_job_id": self.check_job_id,
                "install_job_id": self.install_job_id, "swapping": self.swapping,
                "check_seq": self.check_seq, "check_ok": self.check_ok, "check_due_in": due_in}

    def gate(self) -> str | None:
        self.gate_reads += 1
        if self.gate_error is not None:
            raise self.gate_error
        return self.busy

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
            idle_blocked_reason=self.gate, record_path=lambda: self.record)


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

    def tick(self, times: int = 1):
        delay = None
        for _ in range(times):
            delay = self.engine.tick()
        return delay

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
        self.clock.advance(AUTO_CHECK_INTERVAL_S)  # past the daily throttle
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


class LeanCadenceTests(AutoCase):
    """With nothing on offer the engine reads no idle gate and sleeps to the daily check."""

    DAY = 24 * 3600.0

    def test_the_quiet_check_is_daily(self):
        self.assertEqual(AUTO_CHECK_INTERVAL_S, self.DAY)

    def test_up_to_date_it_sleeps_until_the_next_daily_check_and_never_reads_the_gate(self):
        self.fake.feed = None
        self.assertEqual(self.tick(), auto.STAGED_POLL_S, "a check in flight: a short fallback sleep")
        self.assertEqual(self.tick(), self.DAY)
        self.assertEqual(self.status()["state"], "idle")
        self.clock.advance(self.DAY - 30)
        self.assertEqual(self.tick(), 30.0, "an early wake sleeps out the rest of the day")
        self.assertEqual(self.fake.checks, 1)
        self.clock.advance(30)
        self.tick()
        self.assertEqual(self.fake.checks, 2, "the next check, a day after the last")
        self.assertEqual(self.tick(), self.DAY)
        self.assertEqual(self.fake.gate_reads, 0, "the store is not read while nothing is on offer")

    def test_off_or_not_installable_it_sleeps_until_woken(self):
        for attr in ("enabled", "eligible"):
            with self.subTest(attr=attr):
                self.setUp()
                setattr(self.fake, attr, False)
                self.assertIsNone(self.tick())
                self.assertEqual((self.fake.checks, self.fake.gate_reads), (0, 0))

    def test_only_an_update_on_offer_reads_the_gate_every_step(self):
        self.tick()  # check: 1.3.0 is on offer
        self.assertEqual(self.fake.gate_reads, 0)
        self.assertEqual(self.tick(), auto.STAGED_POLL_S)  # download and verify
        self.assertEqual(self.fake.gate_reads, 1)
        for reads in (2, 3):
            self.assertEqual(self.tick(), auto.STAGED_POLL_S)
            self.assertEqual(self.fake.gate_reads, reads)
        self.assertEqual(self.status()["state"], "ready")

    def test_a_version_it_will_not_install_puts_it_back_to_sleep(self):
        self.fake.verify_error = UpdateError("Update code signature verification failed: invalid signature")
        self.tick(2)
        reads = self.fake.gate_reads
        self.assertEqual(self.tick(), self.DAY)
        self.assertEqual(self.fake.gate_reads, reads)

    def test_a_failed_download_sleeps_out_its_backoff_without_reading_the_gate(self):
        self.fake.download_error = UpdateError("Network error while downloading update: timed out")
        self.tick(2)
        reads = self.fake.gate_reads
        self.assertEqual(self.tick(), auto.BACKOFF_BASE_S)
        self.clock.advance(auto.BACKOFF_BASE_S - 10)
        self.assertEqual(self.tick(), 10.0)
        self.assertEqual(self.fake.gate_reads, reads)

    def test_an_offline_check_sleeps_out_its_backoff(self):
        self.fake.offline = True
        self.tick()
        self.assertEqual(self.tick(), auto.BACKOFF_BASE_S)
        self.assertEqual(self.fake.gate_reads, 0)

    def test_the_quiet_period_counts_from_the_first_gate_read_not_from_start_up(self):
        # A day up to date, then a release: what happened while the gate went unread is
        # unknown, so the install still waits a whole quiet period after the download.
        self.fake.feed = None
        self.tick(2)
        self.clock.advance(self.DAY)
        self.fake.feed = make_manifest()
        self.tick()  # check
        self.tick()  # first gate read, download and verify
        self.assertEqual(self.status()["state"], "ready")
        self.tick()
        self.assertEqual(self.fake.installs, [])
        self.clock.advance(auto.QUIET_PERIOD_S - 1)
        self.tick()
        self.assertEqual(self.fake.installs, [])
        self.clock.advance(1)
        self.tick()
        self.assertEqual(len(self.fake.installs), 1)

    def assert_waits_a_whole_quiet_period(self) -> None:
        """Staged now; the install still waits QUIET_PERIOD_S of steps that read the gate."""
        self.tick()
        self.assertEqual(self.status()["state"], "ready")
        self.assertEqual(self.fake.installs, [], "no install right after a gap in the gate reads")
        self.clock.advance(auto.QUIET_PERIOD_S - 1)
        self.tick()
        self.assertEqual(self.fake.installs, [])
        self.clock.advance(1)
        self.tick()
        self.assertEqual(len(self.fake.installs), 1)

    def test_turned_off_and_on_again_the_quiet_period_starts_again(self):
        self.bring_to_ready()
        self.clock.advance(300)
        self.fake.enabled = False
        self.assertIsNone(self.tick())
        self.clock.advance(auto.QUIET_PERIOD_S * 2)
        self.fake.enabled = True
        self.tick()  # downloads again
        self.assert_waits_a_whole_quiet_period()

    def test_a_staged_bundle_dropped_before_a_long_sleep_leaves_no_watched_time(self):
        self.bring_to_ready()
        self.fake.manifest = None  # the release was withdrawn: the bundle is dropped, then a long sleep
        self.assertEqual(self.tick(), self.DAY)
        self.assertEqual(self.staging_dirs(), [])
        self.clock.advance(self.DAY / 2)
        self.fake.manifest = make_manifest("1.3.1", sha="c" * 64)  # a manual check finds a new one
        self.tick()
        self.assert_waits_a_whole_quiet_period()

    def test_a_gate_that_cannot_be_read_counts_as_unwatched_time(self):
        self.bring_to_ready()
        self.fake.gate_error = RuntimeError("database is locked")
        with self.assertRaises(RuntimeError):
            self.tick()
        self.clock.advance(auto.QUIET_PERIOD_S * 2)
        self.fake.gate_error = None
        self.assert_waits_a_whole_quiet_period()

    def test_a_step_that_fails_before_the_gate_read_also_counts_as_unwatched_time(self):
        self.bring_to_ready()  # its last step read the gate and asked for a short step
        port = self.engine._port
        self.engine._port = dataclasses.replace(port, view=mock.Mock(side_effect=RuntimeError("store unreadable")))
        with self.assertRaises(RuntimeError):
            self.tick()
        self.engine._port = port
        self.clock.advance(auto.QUIET_PERIOD_S * 2)
        self.assert_waits_a_whole_quiet_period()

    def test_a_staged_bundle_under_a_backoff_is_not_watched_and_then_waits(self):
        self.bring_to_ready()
        with self.engine._lock:  # a backoff while staged (a swap that did not land, say)
            self.engine._work_retry_at = self.clock() + auto.BACKOFF_BASE_S
        reads = self.fake.gate_reads
        self.assertEqual(self.tick(), auto.BACKOFF_BASE_S)
        self.assertEqual(self.fake.gate_reads, reads, "no gate read during the backoff")
        self.clock.advance(auto.BACKOFF_BASE_S)
        self.assert_waits_a_whole_quiet_period()

    def test_the_end_of_its_own_download_or_install_wakes_the_loop(self):
        with mock.patch.object(self.engine, "wake", wraps=self.engine.wake) as wake:
            self.tick(2)  # check, then download and verify
            self.assertEqual(wake.call_count, 1, "the download's end")
            self.clock.advance(auto.QUIET_PERIOD_S)
            self.tick()  # install: handed off
            self.assertEqual(wake.call_count, 2, "the install's end")
            self.fake.installs[0][1]({"recovered": True, "version": "1.3.0"})
            self.assertEqual(wake.call_count, 3, "the watchdog's recovery")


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
    """The app task on a real thread and real time, with the real engine."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stop = threading.Event()
        self.addCleanup(self.stop.set)
        self.ctx = Ctx(self.stop)
        self.fake = FakePort(Path(tmp.name), time.monotonic)
        self.fake.feed = None  # up to date
        check = self.fake.request_check

        def check_then_wake():  # as the service does when a check job ends
            reply = check()
            self.engine.wake()
            return reply
        self.fake.request_check = check_then_wake
        self.engine = auto.AutoUpdater(self.fake.port())
        auto.attach(self.ctx, self.engine)
        self.delays: list = []
        self.stepped = threading.Condition()
        real_tick = self.engine.tick

        def tick():
            delay = real_tick()
            with self.stepped:
                self.delays.append(delay)
                self.stepped.notify_all()
            return delay
        self.engine.tick = tick

    def start(self) -> threading.Thread:
        patcher = mock.patch.object(auto, "STARTUP_DELAY_S", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        thread = threading.Thread(target=auto.run, args=(self.ctx,), daemon=True)
        thread.start()
        return thread

    def steps_reach(self, count: int) -> None:
        with self.stepped:
            self.assertTrue(self.stepped.wait_for(lambda: len(self.delays) >= count, timeout=5),
                            f"{len(self.delays)} steps, not {count}")

    def test_idle_it_sleeps_to_the_daily_check_and_wakes_or_stops_at_once(self):
        thread = self.start()
        self.steps_reach(2)  # the check, then idle
        self.assertGreater(self.delays[1], AUTO_CHECK_INTERVAL_S - 60)
        time.sleep(0.3)
        self.assertEqual(len(self.delays), 2, "asleep: no step, no gate read")
        self.assertEqual((self.fake.checks, self.fake.gate_reads), (1, 0))
        auto.wake(self.ctx)  # a setting changed
        self.steps_reach(3)
        self.fake.enabled = False
        auto.wake(self.ctx)
        self.steps_reach(4)
        self.assertIsNone(self.delays[3], "off: asleep until woken")
        started = time.monotonic()
        self.stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 2.0, "a stop ends the task at once")
        self.assertEqual(len(self.delays), 4)

    def test_a_failing_step_is_logged_and_the_task_goes_on(self):
        calls = []

        def tick():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("one bad step")
            if len(calls) == 3:
                self.stop.set()
            return 0.0
        self.engine.tick = tick
        with mock.patch.object(auto, "STAGED_POLL_S", 0.0), self.assertLogs(auto.log, "ERROR"):
            thread = self.start()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(calls), 3)

    def test_a_stop_during_start_up_ticks_nothing(self):
        self.stop.set()
        engine = mock.Mock()
        auto.attach(self.ctx, engine)
        auto.run(self.ctx)
        engine.tick.assert_not_called()

    def test_without_an_engine_the_task_ends(self):
        ctx = Ctx(threading.Event())
        self.addCleanup(ctx.stop.set)
        with mock.patch.object(auto, "STARTUP_DELAY_S", 0.0):
            auto.run(ctx)  # returns: nothing to step

    def test_wake_without_an_engine_or_a_context_is_harmless(self):
        auto.wake(Ctx(threading.Event()))
        auto.wake(None)


if __name__ == "__main__":
    unittest.main()

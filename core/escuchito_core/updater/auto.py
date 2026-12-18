"""Install updates automatically when idle (setting ``auto_update_when_idle``).

Colleagues who never open Settings still get updates: the app process checks the signed feed,
downloads and verifies an update in the background, and installs it and relaunches only in a
clean idle window. It adds no trust path. Every step is the manual button's own code, reached
through the ``Port`` the updater service builds:

* the check is ``updater.check`` with ``user_initiated: false``, so the service's daily
  throttle (``AUTO_CHECK_INTERVAL_S``) and its fail-silent handling apply unchanged;
* the download is ``pipeline.download_and_verify``, the same Ed25519-manifest-pinned URL,
  size cap, SHA-256 and ``verify_and_extract`` (codesign, bundle id, certificate) the manual
  install runs;
* the swap is the service's own hand-off (``_SwapGate`` reservation, job-kind block, the
  active-work check right before the helper is spawned, the detached helper, the watchdog),
  run as an ``updater.install`` job so the window quits exactly as after a manual install. Its
  final check is the stricter ``guards.idle_blocked_reason``.

THE LOOP (``run``, one app task). It calls ``tick``, which does at most one step, never waits
on the network itself, and returns how long nothing can be due; the task then sleeps that
long, or until ``wake`` (the setting changed, a check, download or install ended, the app is
stopping). With no update on offer it sleeps until the next daily check, reading neither the
store nor the bundle in between; only while an update waits to download or install does it
step every ``STAGED_POLL_S``, the only time the idle gate is read.

1. The setting off, or the app not an installable bundle: cancel our download, drop what was
   staged, and sleep until woken.
2. An update staged, or on offer and not held back: read the idle gate. Any reason resets the
   quiet clock (``_last_busy``), and so does any read that does not follow a read made one
   short step (``STAGED_POLL_S``) earlier: across a longer sleep, the setting off, or a read
   that failed, work could have come and gone unseen, so the quiet period starts again.
3. A job of ours or the user's running, or the app already handing off: wait.
4. Ask for a throttled check once one is due (daily; after a failure, per the check backoff).
5. An update available that was not rejected: while the gate is idle, download and verify it
   in the background (``updater.auto_download``) and keep the staged bundle.
6. Staged, and the gate idle for ``QUIET_PERIOD_S`` without a break: install it. A swap the
   final check refuses is a deferral, not a failure: the bundle stays staged.

FAILURES never raise a dialog: they go to the log and to ``last_error`` in ``updater.status``.
Checks and work back off separately, ``BACKOFF_BASE_S`` doubling to ``BACKOFF_MAX_S``, reset
by the next success. A verification failure (``pipeline.VerificationError``) is never retried:
the version is recorded in ``updater.json`` and skipped until a newer manifest arrives. A swap
that did not land (found at the next start) counts too, persisted, and after
``MAX_UNFINISHED`` tries that version is skipped the same way, so a helper that cannot swap
never makes the app quit and relaunch forever.
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import installer, pipeline, state_file
from .manifest import UpdateError, UpdateManifest

log = logging.getLogger(__name__)

STAGED_POLL_S = 60.0  # the step interval while an update waits to download or install
MIN_WAIT_S = 1.0  # the shortest sleep, so a deadline already past never spins the loop
STARTUP_DELAY_S = 60.0
QUIET_PERIOD_S = 10 * 60.0
BACKOFF_BASE_S = 30 * 60.0
BACKOFF_MAX_S = 24 * 3600.0
STAGED_MAX_AGE_S = 24 * 3600.0
MAX_UNFINISHED = 3
DOWNLOAD_JOB = "updater.auto_download"

_ENGINES: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def backoff_delay(failures: int) -> float:
    """Seconds to wait after ``failures`` failures in a row: 30 min, 1 h, 2 h ... capped at 24 h."""
    if failures <= 0:
        return 0.0
    return min(BACKOFF_BASE_S * (2 ** min(failures - 1, 16)), BACKOFF_MAX_S)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Port:
    """What the auto-updater may use of the updater service (built in ``service.handlers``)."""

    hooks: Callable[[], Any]
    view: Callable[[], dict]
    request_check: Callable[[], dict]
    start_staged_install: Callable[[pipeline.Staged, Callable[[dict], None]], int]
    jobs: Any
    enabled: Callable[[], bool]
    eligible: Callable[[], bool]
    idle_blocked_reason: Callable[[], Optional[str]]
    record_path: Callable[[], Optional[Path]]


class AutoUpdater:
    """The scheduler's state. ``tick`` runs on the app task's thread; job callbacks on theirs.

    The lock guards only this object's fields; no ``Port`` call is made while holding it, so
    it never nests inside the service's lock the other way round.
    """

    def __init__(self, port: Port, *, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time) -> None:
        self._port = port
        self._clock = clock
        self._wall = wall
        self._lock = threading.Lock()
        self._phase = "idle"
        self._last_busy = clock()  # the quiet period also counts from start-up
        self._busy_reason: Optional[str] = None
        self._pending_check: Optional[int] = None
        self._check_failures = 0
        self._check_retry_at = 0.0
        self._check_error: Optional[str] = None
        self._work_failures = 0
        self._work_retry_at = 0.0
        self._work_error: Optional[str] = None
        self._job: Optional[list] = None  # [kind, job id or None until submit returns]
        self._staged: Optional[pipeline.Staged] = None
        self._target: Optional[str] = None
        self._handing_off = False
        self._watching = False  # the last step read the idle gate and stepped again within STAGED_POLL_S
        self._read_gate = False  # this step read it
        self._wake = threading.Event()
        record = state_file.read(port.record_path())
        self._rejected = _valid_entry(record.get("rejected"), "version")
        self._unfinished = _valid_entry(record.get("unfinished"), "version", "count")

    # -- start-up ---------------------------------------------------------------------------

    def consume_install_record(self, current_version: str) -> Optional[dict]:
        """Read and clear the ``installing`` record; returns ``{"from_version", "version"}``
        when the swap landed, else None (a swap that did not land is counted and logged)."""
        path = self._port.record_path()
        installing = _valid_entry(state_file.read(path).get("installing"), "from", "to")
        if installing is None:
            return None
        if current_version == installing["to"]:
            state_file.update(path, installing=None, unfinished=None)
            with self._lock:
                self._unfinished = None
            log.info("updated from %s to %s", installing["from"], installing["to"])
            return {"from_version": installing["from"], "version": installing["to"]}
        if current_version != installing["from"]:
            state_file.update(path, installing=None)
            return None
        with self._lock:
            same = self._unfinished is not None and self._unfinished["version"] == installing["to"]
            count = (self._unfinished["count"] + 1) if same else 1
            self._unfinished = {"version": installing["to"], "count": count}
            self._work_failures = count
            self._work_retry_at = self._clock() + backoff_delay(count)
            self._work_error = f"The update to version {installing['to']} did not finish installing."
        state_file.update(path, installing=None, unfinished={"version": installing["to"], "count": count})
        log.warning("update to %s did not land (still %s); unfinished %d time(s)",
                    installing["to"], current_version, count)
        return None

    # -- status -----------------------------------------------------------------------------

    def public_status(self, enabled: bool) -> dict:
        now, wall = self._clock(), self._wall()
        with self._lock:
            retry_at = max(self._check_retry_at, self._work_retry_at)
            return {
                "enabled": enabled,
                "state": self._phase if enabled or self._phase == "unavailable" else "off",
                "version": self._target,
                "last_error": self._work_error or self._check_error,
                "retry_at": _iso(wall + (retry_at - now)) if retry_at > now else None,
                "rejected_version": self._rejected["version"] if self._rejected else None,
            }

    # -- the loop ---------------------------------------------------------------------------

    def wake(self) -> None:
        """Make the task step now rather than at the end of its sleep (any thread)."""
        self._wake.set()

    def wait(self, timeout: Optional[float]) -> None:
        """The task's sleep: ``timeout`` seconds (None: until woken), or less if woken."""
        self._wake.wait(timeout)
        self._wake.clear()  # before the next step, so a wake during it is not lost

    def tick(self) -> Optional[float]:
        """One scheduling step (see the module docstring for the order). Returns the seconds
        until the next step can have something to do, or None when only ``wake`` can."""
        with self._lock:
            self._read_gate = False
        delay = self._step()
        with self._lock:
            # Whatever ended the step (a long sleep, the setting off, an exception that skips
            # this line), the next read counts as watched only after a read and a short step.
            self._watching = self._read_gate and delay is not None and delay <= STAGED_POLL_S
        return delay

    def _step(self) -> Optional[float]:
        port = self._port
        now = self._clock()
        if not port.enabled():
            self._stand_down("off")
            return None
        if not port.eligible():
            self._stand_down("unavailable")
            return None
        view = port.view()
        manifest: Optional[UpdateManifest] = view["manifest"]
        with self._lock:
            self._settle_check(view, now)
            watch = now >= self._work_retry_at and (self._staged is not None or (
                manifest is not None and not self._skipped(manifest)))
            watched = self._watching
            self._watching = False  # until this step has read the gate and ends short
        busy = port.idle_blocked_reason() if watch else None
        with self._lock:
            if busy and busy != self._busy_reason:
                log.debug("automatic update waiting: %s", busy)
            if watch and (busy or not watched):
                self._last_busy = now
            self._read_gate = watch
            self._busy_reason = busy
            job = list(self._job) if self._job else None
            handing_off = self._handing_off
        if job is not None:
            if job[0] == "download" and job[1] is not None and view["install_job_id"] is not None:
                port.jobs.cancel(job[1])  # the user's own install took over
            return STAGED_POLL_S
        if handing_off or view["swapping"] or view["install_job_id"] is not None or view["check_job_id"] is not None:
            return STAGED_POLL_S

        self._drop_stale(manifest, now)
        with self._lock:
            check_due = self._check_due(view, now)
        if now >= check_due and self._request_check(view, now):
            return STAGED_POLL_S
        with self._lock:
            check_due = self._check_due(view, now)
            if manifest is None or self._skipped(manifest):
                self._set_phase("idle", None)
                return _until(check_due, now)
            if now < self._work_retry_at:
                self._set_phase("waiting", manifest.version)
                return _until(min(self._work_retry_at, check_due), now)
            staged = self._staged
            if staged is None and busy:
                self._set_phase("waiting", manifest.version)
                return STAGED_POLL_S
            if staged is not None and (busy or now - self._last_busy < QUIET_PERIOD_S):
                self._set_phase("ready", staged.version)
                return STAGED_POLL_S
        if staged is None:
            self._start_download(manifest, now)
        else:
            self._start_install(staged, now)
        return STAGED_POLL_S

    # -- checks -----------------------------------------------------------------------------

    def _request_check(self, view: dict, now: float) -> bool:
        try:
            reply = self._port.request_check()
        except Exception as exc:  # noqa: BLE001 - a refused check backs off like a failed one
            with self._lock:
                self._check_failed(now, str(exc))
            return True
        if not reply.get("started"):
            return False
        with self._lock:
            self._pending_check = view["check_seq"]
            if self._staged is None:
                self._set_phase("checking", None)
        return True

    def _check_due(self, view: dict, now: float) -> float:
        """Under the lock: when the next quiet check may start, on this clock (the service's
        daily throttle, and after a failure the check backoff)."""
        return max(now + view["check_due_in"], self._check_retry_at)

    def _settle_check(self, view: dict, now: float) -> None:
        """Under the lock: once the check we asked for has ended, count its outcome."""
        if self._pending_check is None or view["check_job_id"] is not None:
            return
        if view["check_seq"] <= self._pending_check:
            return
        self._pending_check = None
        if view["check_ok"]:
            self._check_failures = 0
            self._check_retry_at = 0.0
            self._check_error = None
        else:
            self._check_failed(now, "Could not reach the update feed.")

    def _check_failed(self, now: float, message: str) -> None:
        """Under the lock: count a failed check and back off."""
        self._check_failures += 1
        delay = backoff_delay(self._check_failures)
        self._check_retry_at = now + delay
        self._check_error = message
        log.info("automatic update check failed (%d in a row): %s; next try in %d min",
                 self._check_failures, message, delay // 60)

    # -- download ---------------------------------------------------------------------------

    def _start_download(self, manifest: UpdateManifest, now: float) -> None:
        hooks = self._port.hooks()
        try:
            target_app = installer.validate_target_bundle(hooks.app_bundle_path())
        except UpdateError as exc:
            with self._lock:
                self._work_failed(now, str(exc))
            return
        with self._lock:
            self._job = ["download", None]
            self._set_phase("downloading", manifest.version)
        try:
            job_id = self._port.jobs.submit(
                DOWNLOAD_JOB, lambda job: self._download(job, hooks, manifest, target_app))
        except Exception as exc:  # noqa: BLE001 - a refused submit is a transient failure
            with self._lock:
                self._job = None
                self._work_failed(now, str(exc))
            return
        with self._lock:
            if self._job is not None and self._job[0] == "download" and self._job[1] is None:
                self._job[1] = job_id

    def _download(self, job, hooks, manifest: UpdateManifest, target_app: Path) -> dict:
        staging_dir: Optional[Path] = None
        kept = False
        try:
            staging_dir = installer.create_private_staging_dir()
            staged_app = pipeline.download_and_verify(job, hooks, manifest, target_app, staging_dir)
            if staged_app is None:
                with self._lock:
                    self._set_phase("waiting", manifest.version)
                return {"cancelled": True, "version": manifest.version}
            staged = pipeline.Staged(manifest, staging_dir, staged_app, target_app, self._clock())
            with self._lock:
                self._staged = staged
                self._work_failures = 0
                self._work_retry_at = 0.0
                self._work_error = None
                self._set_phase("ready", manifest.version)
            kept = True
            log.info("update %s downloaded and verified; it installs when Escuchito is idle", manifest.version)
            return {"ready": True, "version": manifest.version}
        except pipeline.VerificationError as exc:
            self._reject(manifest, str(exc))
            return {"rejected": True, "version": manifest.version}
        except Exception as exc:  # noqa: BLE001 - transient: backed off, never raised to the UI
            with self._lock:
                self._work_failed(self._clock(), f"Download of version {manifest.version} failed: {exc}")
            return {"failed": True, "version": manifest.version}
        finally:
            if not kept and staging_dir is not None:
                shutil.rmtree(staging_dir, ignore_errors=True)
            with self._lock:
                if self._job is not None and self._job[0] == "download":
                    self._job = None
            self.wake()

    def _reject(self, manifest: UpdateManifest, reason: str) -> None:
        entry = {"version": manifest.version, "sha256": manifest.sha256, "reason": reason,
                 "at": _iso(self._wall())}
        with self._lock:
            self._rejected = entry
            self._work_error = f"Version {manifest.version} failed verification and will not be installed automatically."
            self._set_phase("idle", None)
        state_file.update(self._port.record_path(), rejected=entry)
        log.warning("automatic update: version %s failed verification (%s); not retried until a newer release",
                    manifest.version, reason)

    # -- install ----------------------------------------------------------------------------

    def _start_install(self, staged: pipeline.Staged, now: float) -> None:
        with self._lock:
            self._job = ["install", None]
            self._set_phase("installing", staged.version)
        try:
            job_id = self._port.start_staged_install(staged, self._install_done)
        except pipeline.SwapDeferred as exc:
            with self._lock:
                self._job = None
                self._last_busy = self._clock()
                self._set_phase("ready", staged.version)
            log.info("automatic install of %s deferred: %s", staged.version, exc)
            return
        except Exception as exc:  # noqa: BLE001 - the staged bundle is no longer usable
            with self._lock:
                self._job = None
                self._work_failed(now, str(exc))
            self._drop_staged()
            return
        with self._lock:
            if self._job is not None and self._job[0] == "install" and self._job[1] is None:
                self._job[1] = job_id

    def _install_done(self, outcome: dict) -> None:
        """The staged install's end (job thread), or the watchdog's recovery (``recovered``)."""
        try:
            self._settle_install(outcome)
        finally:
            self.wake()

    def _settle_install(self, outcome: dict) -> None:
        now = self._clock()
        drop = False
        with self._lock:
            if outcome.get("recovered"):
                # The window did not quit: the helper was stopped and owned the staging folder.
                self._handing_off = False
                self._staged = None
                self._work_failed(now, "Escuchito did not quit in time to apply the update.")
                return
            self._job = None
            if outcome.get("ready_to_quit"):
                self._handing_off = True
                self._staged = None  # the swap helper owns the staging folder now
                self._work_failures = 0
                self._work_retry_at = 0.0
                self._work_error = None
                self._set_phase("installing", outcome.get("version"))
                log.info("automatic install of %s handed to the swap helper", outcome.get("version"))
            elif outcome.get("deferred") or outcome.get("cancelled"):
                self._last_busy = now
                if self._staged is not None:
                    self._set_phase("ready", self._staged.version)
                log.info("automatic install deferred: %s", outcome.get("reason") or "cancelled")
            else:
                drop = True
                self._work_failed(now, outcome.get("error") or "The update could not be installed.")
        if drop:
            self._drop_staged()

    # -- helpers (a docstring saying "Under the lock" means the caller holds it) -----------

    def _work_failed(self, now: float, message: str) -> None:
        """Under the lock: count a transient failure and back off."""
        self._work_failures += 1
        delay = backoff_delay(self._work_failures)
        self._work_retry_at = now + delay
        self._work_error = message
        log.warning("automatic update failed (%d in a row): %s; next try in %d min",
                    self._work_failures, message, delay // 60)

    def _skipped(self, manifest: UpdateManifest) -> bool:
        """Under the lock: a version that failed verification, or that did not land too often."""
        if self._rejected is not None and self._rejected["version"] == manifest.version:
            return True
        return (self._unfinished is not None and self._unfinished["version"] == manifest.version
                and self._unfinished["count"] >= MAX_UNFINISHED)

    def _set_phase(self, phase: str, version: Optional[str]) -> None:
        """Under the lock."""
        self._phase = phase
        self._target = version

    def _drop_stale(self, manifest: Optional[UpdateManifest], now: float) -> None:
        with self._lock:
            staged = self._staged
        if staged is None:
            return
        stale = (not staged.matches(manifest)
                 or now - staged.prepared_at > STAGED_MAX_AGE_S
                 or not staged.staged_app.is_dir() or staged.staged_app.is_symlink())
        if stale:
            log.info("dropping staged update %s (superseded, too old or gone)", staged.version)
            self._drop_staged()

    def _drop_staged(self) -> None:
        with self._lock:
            staged, self._staged = self._staged, None
        if staged is not None:
            shutil.rmtree(staged.staging_dir, ignore_errors=True)

    def _stand_down(self, phase: str) -> None:
        with self._lock:
            job = list(self._job) if self._job else None
            self._set_phase(phase, None)
        if job is not None and job[0] == "download" and job[1] is not None:
            self._port.jobs.cancel(job[1])
        self._drop_staged()


def _until(deadline: float, now: float) -> float:
    return max(deadline - now, MIN_WAIT_S)


def _valid_entry(value: Any, *keys: str) -> Optional[dict]:
    """``value`` when it is a dict holding ``keys`` (strings, or an int ``count``)."""
    if not isinstance(value, dict):
        return None
    for key in keys:
        item = value.get(key)
        ok = (type(item) is int and item >= 0) if key == "count" else isinstance(item, str) and item != ""
        if not ok:
            return None
    return dict(value)


def attach(ctx, engine: AutoUpdater) -> None:
    _ENGINES[ctx] = engine


def engine_for(ctx) -> Optional[AutoUpdater]:
    return _ENGINES.get(ctx)


def wake(ctx) -> None:
    """Make ``ctx``'s auto-updater step now (the setting changed); a no-op without one."""
    engine = engine_for(ctx) if ctx is not None else None
    if engine is not None:
        engine.wake()


def _wake_on_stop(stop: threading.Event, engine: AutoUpdater) -> None:
    stop.wait()
    engine.wake()


def run(ctx) -> None:
    """The ``auto-update`` app task: wait out start-up, then step whenever the engine says a
    step is due or something wakes it. ``ctx.stop`` ends it at once, whatever the sleep: a
    helper thread, blocked on the stop with no timeout, wakes the engine when it is set."""
    if ctx.stop.wait(STARTUP_DELAY_S):
        return
    engine = engine_for(ctx)
    if engine is None:
        return
    threading.Thread(target=_wake_on_stop, args=(ctx.stop, engine), name="auto-update-stop",
                     daemon=True).start()
    while not ctx.stop.is_set():
        try:
            delay = engine.tick()
        except Exception:  # noqa: BLE001 - one bad step must not end the task; the next retries
            log.exception("automatic update step failed")
            delay = STAGED_POLL_S
        engine.wait(delay)

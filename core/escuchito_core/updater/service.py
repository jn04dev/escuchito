"""In-app updater RPC service (``updater.status``, ``updater.check``, ``updater.install``, ``updater.cancel``).

Follows ``services.py`` / ``pendant_service.py`` / ``models/service.py`` contracts:
* ``updater.status``: synchronous snapshot of current version, cached update state, and live active-work guard.
* ``updater.check``: checks signed manifest off the RPC read loop via ``JobRunner``; quiet (background)
  checks are throttled to one a day (``AUTO_CHECK_INTERVAL_S``) and fail silently when offline; a
  check the user asks for is never throttled.
* ``updater.install``: fails closed if recording, sync, transcription, pairing, model download, or export
  is active (checked BOTH before download AND again right before spawning the atomic swapper).
* ``updater.cancel``: cancels an active download before swap handoff.

The download-and-verify half lives in ``pipeline`` and the swap hand-off in ``_hand_off``
below, so the idle auto-updater (``auto``) runs exactly this code through its ``Port``; it
adds an ``auto`` block (its quiet status) and ``completed`` (the version a swap just
installed, read once at start-up from ``updater.json``) to ``updater.status``. The engine sleeps
between steps: every check, install or watchdog recovery that ends here wakes it.
"""
from __future__ import annotations

import logging
import os
import shutil
import signal
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import escuchito_core

from . import auto, installer, pipeline, state_file
from .guards import BLOCKING_JOB_KINDS, update_blocked_from_app  # noqa: F401 - re-exported
from .manifest import (
    TRUSTED_PUBLIC_KEYS,
    UpdateError,
    UpdateManifest,
    fetch_manifest,
    is_os_compatible,
    is_strictly_newer,
    resolved_feed_url,
    verify_manifest_signature,
)

log = logging.getLogger(__name__)

AUTO_CHECK_INTERVAL_S = 24 * 3600.0


@dataclass
class UpdaterHooks:
    """App-process callbacks bound weakly to ``ServiceContext``."""

    install_blocked_reason: Callable[[], Optional[str]]
    current_version: Callable[[], str] = lambda: escuchito_core.__version__
    app_bundle_path: Callable[[], Optional[Path]] = installer.resolve_running_app_bundle
    app_pid: Callable[[], int] = lambda: _env_int("ESCUCHITO_APP_PID", 0)
    core_pid: Callable[[], int] = os.getpid
    feed_url: Callable[[], tuple[str, bool]] = resolved_feed_url
    trusted_keys: Callable[[], Mapping[str, str]] = lambda: TRUSTED_PUBLIC_KEYS
    host_os: Callable[[], str] = installer.host_macos_version
    fetch_manifest_fn: Callable[..., UpdateManifest] = fetch_manifest
    stream_download_fn: Callable[..., str] = installer.stream_download
    verify_extract_fn: Callable[..., Path] = installer.verify_and_extract
    spawn_swapper_fn: Callable[..., int] = installer.spawn_detached_swap_helper
    relaunch_after_swap: bool = True
    # The automatic install's stricter guard (``guards.idle_blocked_reason``, which includes
    # everything ``update_blocked_from_app`` refuses); None uses ``install_blocked_reason``.
    idle_blocked_reason: Optional[Callable[[], Optional[str]]] = None
    # ``<home>/updater.json`` in the desktop app; None (a client, a test) keeps no record.
    record_path: Callable[[], Optional[Path]] = lambda: None


class _SwapGate:
    """Synchronizes command admission with update shutdown reservation (zero in-flight race)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._swapping = False
        self._in_flight = 0

    @property
    def swapping(self) -> bool:
        with self._lock:
            return self._swapping

    @contextmanager
    def enter_command(self, refused_exc: type[Exception]):
        with self._lock:
            if self._swapping:
                raise refused_exc("Escuchito is restarting to install an update")
            self._in_flight += 1
        try:
            yield
        finally:
            with self._lock:
                self._in_flight -= 1

    def reserve_shutdown(self) -> None:
        with self._lock:
            if self._in_flight > 0:
                raise UpdateError("Wait for active command to finish before installing update.")
            self._swapping = True

    def release_shutdown(self) -> None:
        with self._lock:
            self._swapping = False


_HOOKS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_GATES: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def bind(ctx, hooks: UpdaterHooks) -> None:
    """Bind app-process lifecycle hooks to ``ctx`` before registering services."""
    _HOOKS[ctx] = hooks


def is_swapping(ctx) -> bool:
    """True once ``updater.install`` has reserved shutdown for an atomic app swap."""
    if ctx is None:
        return False
    gate = _GATES.get(ctx)
    return bool(gate is not None and gate.swapping)


@contextmanager
def command_guard(ctx, refused_exc: type[Exception] = UpdateError):
    """Hold an in-flight command slot until the command is committed in SQLite."""
    gate = _GATES.get(ctx) if ctx is not None else None
    if gate is None:
        yield
        return
    with gate.enter_command(refused_exc):
        yield


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw.isdigit():
        return int(raw)
    return default


def handlers(ctx) -> dict[str, Callable[[Any], dict[str, Any]]]:
    """Service list entry point: strictly ``handlers(ctx)`` per ``services.py`` contract."""
    lock = threading.RLock()
    gate = _SwapGate()
    _GATES[ctx] = gate
    state: dict[str, Any] = {
        "phase": "idle",  # idle | checking | up_to_date | available | downloading | verifying | installing | failed
        "manifest": None,
        "last_checked_at": None,
        "last_checked_mono": 0.0,
        "error": None,
        "check_job_id": None,
        "install_job_id": None,
        "swapping": False,
        "progress": None,
        "check_seq": 0,  # checks finished, so the auto-updater can tell when its own has ended
        "check_ok": None,
        "completed": None,  # {"from_version", "version"} when this start follows a swap
    }
    installer.cleanup_stale_staging_dirs()

    def _hooks() -> UpdaterHooks:
        bound = _HOOKS.get(ctx)
        if bound is not None:
            return bound
        return UpdaterHooks(install_blocked_reason=lambda: "Install updates from the desktop app.")

    def _eligibility(hooks: UpdaterHooks) -> tuple[bool, Optional[str]]:
        try:
            installer.validate_target_bundle(hooks.app_bundle_path())
            return True, None
        except UpdateError as exc:
            return False, str(exc)

    def _auto_enabled() -> bool:
        try:
            return getattr(ctx.settings(), "auto_update_when_idle", False) is True
        except Exception:  # noqa: BLE001 - unreadable settings: the automatic path stays off
            return False

    def _snapshot() -> dict[str, Any]:
        hooks = _hooks()
        blocked = hooks.install_blocked_reason()
        eligible, ineligible_reason = _eligibility(hooks)
        with lock:
            snap = _snapshot_locked(hooks)
        snap.update(blocked_reason=blocked, install_eligible=eligible, install_ineligible_reason=ineligible_reason)
        return snap

    def _snapshot_locked(hooks: UpdaterHooks) -> dict[str, Any]:
        manifest: Optional[UpdateManifest] = state["manifest"]
        return {
            "current_version": hooks.current_version(),
            "state": state["phase"],
            "last_checked_at": state["last_checked_at"],
            "available": manifest.to_public_dict() if manifest is not None else None,
            "error": state["error"],
            "check_job_id": state["check_job_id"],
            "install_job_id": state["install_job_id"],
            "progress": dict(state["progress"]) if state["progress"] else None,
            "auto": engine.public_status(_auto_enabled()),
            "completed": dict(state["completed"]) if state["completed"] else None,
        }

    def status(_params: Any) -> dict[str, Any]:
        return _snapshot()

    def check(params: Any) -> dict[str, Any]:
        if params is not None and not isinstance(params, dict):
            raise UpdateError("updater.check params must be an object or null")
        user_initiated = bool((params or {}).get("user_initiated", True))
        hooks = _hooks()

        with lock:
            if state["install_job_id"] is not None or state["swapping"]:
                return {"started": False, "reason": "installing", "status": _snapshot_locked(hooks)}
            if state["check_job_id"] is not None:
                return {"started": True, "job_id": state["check_job_id"]}
            if (
                not user_initiated
                and state["last_checked_mono"] > 0
                and (time.monotonic() - state["last_checked_mono"]) < AUTO_CHECK_INTERVAL_S
            ):
                return {"started": False, "throttled": True, "status": _snapshot_locked(hooks)}
            if user_initiated:
                state["phase"] = "checking"
                state["error"] = None
            state["check_job_id"] = -1
        try:
            job_id = ctx.jobs.submit("updater.check", lambda job: _run_check(job, hooks, user_initiated))
        except Exception:
            with lock:
                if state["check_job_id"] == -1:
                    state["check_job_id"] = None
            raise
        with lock:
            if state["check_job_id"] == -1:
                state["check_job_id"] = job_id
        return {"started": True, "job_id": job_id}

    def _run_check(job, hooks: UpdaterHooks, user_initiated: bool) -> dict[str, Any]:
        ok = False
        try:
            feed_url, allow_loopback = hooks.feed_url()
            manifest = hooks.fetch_manifest_fn(
                feed_url,
                trusted_keys=hooks.trusted_keys(),
                allow_loopback=allow_loopback,
            )
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            now_mono = time.monotonic()
            current = hooks.current_version()
            newer = is_strictly_newer(manifest.version, current)
            os_ok = is_os_compatible(hooks.host_os(), manifest.min_os_version)

            with lock:
                ok = True
                state["last_checked_at"] = now_iso
                state["last_checked_mono"] = now_mono
                if state["install_job_id"] is not None or state["swapping"]:
                    return _snapshot_locked(hooks)
                state["error"] = None
                if newer and os_ok:
                    state["manifest"] = manifest
                    state["phase"] = "available"
                else:
                    state["manifest"] = None
                    state["phase"] = "up_to_date" if user_initiated else "idle"
            return _snapshot()
        except Exception as exc:  # noqa: BLE001 - quiet auto-check fails silently; manual surfaces reason
            log.info("update check failed (user_initiated=%s): %s", user_initiated, exc)
            with lock:
                if state["install_job_id"] is None and not state["swapping"]:
                    if user_initiated:
                        state["phase"] = "failed"
                        state["error"] = str(exc)
                    elif state["phase"] == "checking":
                        state["phase"] = "idle"
            if user_initiated:
                raise UpdateError(str(exc)) from exc
            return _snapshot()
        finally:
            with lock:
                if state["check_job_id"] in (job.id, -1):
                    state["check_job_id"] = None
                state["check_seq"] += 1
                state["check_ok"] = ok
            engine.wake()  # a manual check may have found an update for it to fetch

    def install(params: Any) -> dict[str, Any]:
        if params is not None and not isinstance(params, dict):
            raise UpdateError("updater.install params must be an object or null")
        hooks = _hooks()

        blocked = hooks.install_blocked_reason()
        if blocked:
            raise UpdateError(blocked)

        target_app = installer.validate_target_bundle(hooks.app_bundle_path())

        with lock:
            if state["swapping"] or state["install_job_id"] is not None:
                raise UpdateError("An update is already being downloaded or installed.")
            manifest: Optional[UpdateManifest] = state["manifest"]
            if manifest is None:
                raise UpdateError("No verified update is available. Check for updates first.")
            expected_version = (params or {}).get("version")
            if expected_version is not None and expected_version != manifest.version:
                raise UpdateError("Available update version changed; refresh and try again.")
            if not is_strictly_newer(manifest.version, hooks.current_version()):
                raise UpdateError("Update version is not newer than the installed version.")
            if not is_os_compatible(hooks.host_os(), manifest.min_os_version):
                raise UpdateError(f"Update requires macOS {manifest.min_os_version} or newer.")
            verify_manifest_signature(manifest, trusted_keys=hooks.trusted_keys())
            state["phase"] = "downloading"
            state["error"] = None
            state["progress"] = {"stage": "downloading", "done": 0, "total": manifest.size_bytes}
            state["install_job_id"] = -1
        try:
            job_id = ctx.jobs.submit(
                "updater.install",
                lambda job: _run_install(job, hooks, manifest, target_app),
            )
        except Exception:
            with lock:
                if state["install_job_id"] == -1:
                    state["install_job_id"] = None
                    state["phase"] = "available"
                    state["progress"] = None
            raise
        with lock:
            if state["install_job_id"] == -1:
                state["install_job_id"] = job_id
        engine.wake()  # a background download of its own gives way at once
        return {"job_id": job_id, "version": manifest.version}

    def _run_install(job, hooks: UpdaterHooks, manifest: UpdateManifest, target_app: Path) -> dict[str, Any]:
        staging_dir: Optional[Path] = None
        handed_off = False
        try:
            staging_dir = installer.create_private_staging_dir()

            def _report(done: int, total: int) -> None:
                with lock:
                    state["progress"] = {"stage": "downloading", "done": done, "total": total}
                job.progress(stage="downloading", version=manifest.version, done=done, total=total)

            def _verifying() -> None:
                with lock:
                    state["phase"] = "verifying"
                    state["progress"] = {"stage": "verifying", "done": manifest.size_bytes, "total": manifest.size_bytes}
                job.progress(stage="verifying", version=manifest.version, done=manifest.size_bytes, total=manifest.size_bytes)

            staged_app = pipeline.download_and_verify(
                job, hooks, manifest, target_app, staging_dir, on_progress=_report, on_verifying=_verifying)
            if staged_app is None:
                with lock:
                    state["phase"] = "available"
                    state["progress"] = None
                return {"cancelled": True, "version": manifest.version}
            staged = pipeline.Staged(manifest, staging_dir, staged_app, target_app, time.monotonic())
            result = _hand_off(job, hooks, staged, hooks.install_blocked_reason)
            handed_off = result.get("ready_to_quit") is True
            return result
        except Exception as exc:  # noqa: BLE001 - surface fail-closed error cleanly
            if hasattr(ctx.jobs, "block_kinds"):
                ctx.jobs.block_kinds(frozenset())
            with lock:
                state["swapping"] = False
                gate.release_shutdown()
                state["phase"] = "failed"
                state["error"] = str(exc)
                state["progress"] = None
            raise UpdateError(str(exc)) from exc
        finally:
            if not handed_off and staging_dir is not None:
                shutil.rmtree(staging_dir, ignore_errors=True)
            if not handed_off and hasattr(ctx.jobs, "block_kinds"):
                ctx.jobs.block_kinds(frozenset())
            with lock:
                if state["install_job_id"] in (job.id, -1):
                    state["install_job_id"] = None
                if not handed_off:
                    state["swapping"] = False
                    gate.release_shutdown()
            engine.wake()

    def _hand_off(
        job,
        hooks: UpdaterHooks,
        staged: pipeline.Staged,
        blocked_reason: Callable[[], Optional[str]],
        *,
        quiet: bool = False,
        on_recovered: Optional[Callable[[], None]] = None,
    ) -> dict[str, Any]:
        """Reserve shutdown, re-check active work, record the install, spawn the swap helper.

        Shared by the manual install and the automatic one (``quiet``: a watchdog recovery
        leaves the update ``available`` with no error shown, and calls ``on_recovered``).
        A refusal by the gate or by ``blocked_reason`` raises ``pipeline.SwapDeferred``.
        """
        manifest = staged.manifest
        # Reserve shutdown BEFORE final active-work check: SwapGate refuses if any command
        # is currently in flight, and blocks new commands/jobs from entering until release.
        with lock:
            if job.cancelled.is_set():
                state["phase"] = "available"
                state["progress"] = None
                return {"cancelled": True, "version": manifest.version}
            try:
                gate.reserve_shutdown()
            except UpdateError as exc:
                raise pipeline.SwapDeferred(str(exc)) from exc
            state["swapping"] = True
        record = hooks.record_path()
        recorded = False
        try:
            if hasattr(ctx.jobs, "block_kinds"):
                ctx.jobs.block_kinds(BLOCKING_JOB_KINDS)

            blocked_now = blocked_reason()
            if blocked_now:
                raise pipeline.SwapDeferred(blocked_now)

            with lock:
                state["phase"] = "installing"
                state["progress"] = {"stage": "installing", "done": manifest.size_bytes, "total": manifest.size_bytes}
            job.progress(stage="installing", version=manifest.version, done=manifest.size_bytes, total=manifest.size_bytes)

            # Before the helper exists, so the next start can say whether the swap landed.
            recorded = state_file.update(record, installing={
                "from": hooks.current_version(),
                "to": manifest.version,
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
            swapper_pid = hooks.spawn_swapper_fn(
                app_pid=hooks.app_pid(),
                core_pid=hooks.core_pid(),
                staged_app=staged.staged_app,
                target_app=staged.target_app,
                staging_dir=staged.staging_dir,
                relaunch=hooks.relaunch_after_swap,
            )
        except BaseException:
            if recorded:
                state_file.update(record, installing=None)
            if hasattr(ctx.jobs, "block_kinds"):
                ctx.jobs.block_kinds(frozenset())
            with lock:
                state["swapping"] = False
                gate.release_shutdown()
            raise

        def _recover_if_still_alive() -> None:
            if ctx.stop.is_set():
                return
            if isinstance(swapper_pid, int) and swapper_pid > 1:
                try:
                    os.kill(swapper_pid, signal.SIGTERM)
                except OSError:
                    pass
            if hasattr(ctx.jobs, "block_kinds"):
                ctx.jobs.block_kinds(frozenset())
            recovered = False
            with lock:
                if state["swapping"]:
                    state["swapping"] = False
                    gate.release_shutdown()
                    recovered = True
                    state["progress"] = None
                    if quiet:
                        state["phase"] = "available" if state["manifest"] is not None else "idle"
                        state["error"] = None
                    else:
                        state["phase"] = "failed"
                        state["error"] = "Escuchito did not quit in time to apply the update. Try again."
            if recovered:
                if recorded:
                    state_file.update(record, installing=None)
                if on_recovered is not None:
                    on_recovered()
                engine.wake()

        watchdog = threading.Timer(35.0, _recover_if_still_alive)
        watchdog.daemon = True
        watchdog.start()
        return {"ready_to_quit": True, "version": manifest.version}

    def _start_staged_install(staged: pipeline.Staged, on_done: Callable[[dict], None]) -> int:
        """Submit the automatic install of an already verified bundle (``auto``'s last step).

        Repeats the manual install's admission checks on the manifest the bundle came from,
        then runs ``_hand_off`` with the stricter idle guard as an ``updater.install`` job, so
        the window quits on ``ready_to_quit`` as it does after the button.
        """
        hooks = _hooks()
        target_app = installer.validate_target_bundle(hooks.app_bundle_path())
        if target_app != staged.target_app:
            raise UpdateError("Escuchito.app moved since the update was downloaded.")
        with lock:
            if state["swapping"] or state["install_job_id"] is not None or state["check_job_id"] is not None:
                raise pipeline.SwapDeferred("An update check or install is already running.")
            if not staged.matches(state["manifest"]):
                raise UpdateError("The downloaded update is no longer the available one.")
            if not is_strictly_newer(staged.manifest.version, hooks.current_version()):
                raise UpdateError("Update version is not newer than the installed version.")
            if not is_os_compatible(hooks.host_os(), staged.manifest.min_os_version):
                raise UpdateError(f"Update requires macOS {staged.manifest.min_os_version} or newer.")
            verify_manifest_signature(staged.manifest, trusted_keys=hooks.trusted_keys())
            state["error"] = None
            state["install_job_id"] = -1
        try:
            job_id = ctx.jobs.submit("updater.install", lambda job: _run_staged_install(job, hooks, staged, on_done))
        except Exception:
            with lock:
                if state["install_job_id"] == -1:
                    state["install_job_id"] = None
            raise
        with lock:
            if state["install_job_id"] == -1:
                state["install_job_id"] = job_id
        return job_id

    def _run_staged_install(job, hooks: UpdaterHooks, staged: pipeline.Staged,
                            on_done: Callable[[dict], None]) -> dict[str, Any]:
        """Never raises: a deferral or failure is reported to ``on_done`` and in the result."""
        guard = hooks.idle_blocked_reason or hooks.install_blocked_reason
        handed_off = False
        try:
            outcome = _hand_off(job, hooks, staged, guard, quiet=True,
                                on_recovered=lambda: on_done({"recovered": True, "version": staged.version}))
            handed_off = outcome.get("ready_to_quit") is True
        except pipeline.SwapDeferred as exc:
            outcome = {"deferred": True, "reason": str(exc), "version": staged.version}
        except Exception as exc:  # noqa: BLE001 - quiet: logged and shown in the auto status only
            log.warning("automatic install of %s failed: %s", staged.version, exc)
            outcome = {"failed": True, "error": str(exc), "version": staged.version}
        finally:
            with lock:
                if state["install_job_id"] in (job.id, -1):
                    state["install_job_id"] = None
                if not handed_off:
                    state["progress"] = None
                    if state["phase"] == "installing":
                        state["phase"] = "available" if state["manifest"] is not None else "idle"
        on_done(outcome)
        return outcome

    def cancel(_params: Any) -> dict[str, Any]:
        with lock:
            if state["swapping"]:
                return {"cancelled": False}
            job_id = state["install_job_id"]
            if job_id is None or job_id <= 0:
                return {"cancelled": False}
            ok = ctx.jobs.cancel(job_id)
            return {"cancelled": ok}

    def _view() -> dict[str, Any]:
        with lock:
            last = state["last_checked_mono"]
            return {
                "manifest": state["manifest"],
                "check_job_id": state["check_job_id"],
                "install_job_id": state["install_job_id"],
                "swapping": state["swapping"],
                "check_seq": state["check_seq"],
                "check_ok": state["check_ok"],
                # Seconds until the daily throttle lets a quiet check start (0: now).
                "check_due_in": (max(0.0, last + AUTO_CHECK_INTERVAL_S - time.monotonic())
                                 if last > 0 else 0.0),
            }

    def _idle_reason() -> Optional[str]:
        hooks = _hooks()
        return (hooks.idle_blocked_reason or hooks.install_blocked_reason)()

    engine = auto.AutoUpdater(auto.Port(
        hooks=_hooks,
        view=_view,
        request_check=lambda: check({"user_initiated": False}),
        start_staged_install=_start_staged_install,
        jobs=ctx.jobs,
        enabled=_auto_enabled,
        eligible=lambda: _eligibility(_hooks())[0],
        idle_blocked_reason=_idle_reason,
        record_path=lambda: _hooks().record_path(),
    ))
    auto.attach(ctx, engine)
    state["completed"] = engine.consume_install_record(_hooks().current_version())

    return {
        "updater.status": status,
        "updater.check": check,
        "updater.install": install,
        "updater.cancel": cancel,
    }

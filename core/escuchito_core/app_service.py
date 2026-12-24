"""Desktop application RPC service.

The service is the only owner of the shell-facing JSON-RPC endpoint.  Supervisor
and worker remain the audited SQLite consumers; this process opens a fresh DB
connection for each operation and never hands a connection across threads.
"""
from __future__ import annotations

import asyncio
import json
import importlib.util
import logging
import math
import os
import signal
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Optional

from . import app_monitor, app_tasks, commands, pendant_service, runtime, review, services, supervisor_restart, trash, updater, worker_idle, worker_restart, worker_restart_service
from .updater import auto as auto_update
from .app_metrics import (_iso_timestamp, _metric_number, _parse_timestamp,
                          _stale_metric, _storage_percent, build_health_checks)
from .jobs import JobRunner
from .library import change_mark, counts
from .models import store as model_store
from .capture.claim import ClaimAborted, M_CLAIMED_AT, claim_device, read_claim
from .capture.device_address import same_address
from .capture.device_names import get_display_name, set_display_name
from .capture.device_meta import (M_BATTERY_UPDATED_AT, M_LAST_SEEN_AT,
                                   M_STORAGE_FILES, M_STORAGE_UPDATED_AT, M_STORAGE_USED, M_DEVICE_INFO)
from .capture.standby import _M_BATTERY, _M_PRESENCE
from .pipeline.storage_guard import M_HEALTH, M_PRESSURE_TIER, M_STALENESS
from .recognition_service import RecognitionService
from .empty_service import EmptyPendantService
from .capture.device_sync.protocol import MAX_STORAGE_BYTES
from .config import load as load_paths
from .db import open_db
from .db.tx import immediate_transaction
from .rpc.server import RpcServer
from .settings import Settings, load_settings, save_settings, settings_env, validate as validate_settings

log = logging.getLogger(__name__)


def _version() -> str:
    """The core's one version, ``escuchito_core.__version__`` (MIG-5), read at call time."""
    return sys.modules[__package__].__version__


def _session_times(row) -> dict:
    return {"recorded_at": None if row["kind"] == "ingest" else row["started_at"],
            "imported_at": row["created_at"] if row["kind"] in ("offline", "ingest") else None,
            "recorded_time_source": "device" if row["kind"] == "offline" else "unknown" if row["kind"] == "ingest" else "mac"}


@contextmanager
def _app_lock(path: Path):
    """Hold an app-process lock independently of worker/supervisor locks."""
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise runtime.AlreadyRunningError(f"another app instance holds {path}") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        yield
    finally:
        try: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally: handle.close()


class AppError(ValueError):
    pass


class AppService:
    def __init__(self, *, home=None, transcripts_dir=None, child_cmd=None,
                 popen_factory=subprocess.Popen, settings=None):
        initial_paths = load_paths(home=home, transcripts_dir=transcripts_dir)
        self.settings = settings or load_settings(initial_paths.home)
        persisted_dir = self.settings.transcripts_dir or None
        self.paths = load_paths(home=home, transcripts_dir=transcripts_dir or persisted_dir)
        self.paths.ensure_dirs()
        # An unset export folder is resolved here and saved by run() once it holds the app
        # lock and has opened the store, MIG-1's backup first: a 0.2.10 file keeps its bytes
        # until then, and a launch the lock refuses writes no file (C2).
        self._save_resolved = not self.settings.transcripts_dir
        if self._save_resolved:
            self.settings = Settings(**{**self.settings.to_dict(), "transcripts_dir": str(self.paths.transcripts_dir)})
        self.child_cmd = child_cmd
        self._popen = popen_factory
        self.children: dict[str, Any] = {}
        self.server: Optional[RpcServer] = None
        self._stop = threading.Event()
        self._claiming = False
        self._pairing_state: dict[str, Any] = {"phase": "idle"}
        self._claim_thread: Optional[threading.Thread] = None
        self._last_snapshot: Optional[dict] = None
        self._last_event_id = 0
        self._command_start_id = 0
        self._emitted_commands: set[int] = set()
        self._monitor: Optional[threading.Thread] = None
        self._client_mode = False
        self._settings_lock = threading.RLock()
        self._review_lock = threading.RLock()
        self._pendant_handoff = pendant_service.PendantHandoffGate()
        self._trash_error = ""
        self._library_marks = change_mark.Watcher()
        # Nothing here writes: a stray launch must stop at run()'s app lock having
        # written nothing beyond ensure_dirs' folders (plan review, D3).
        self.jobs = JobRunner(self._push)
        self.ctx = services.ServiceContext(conn=self._conn, paths=lambda: self.paths,
                                           settings=lambda: self.settings, jobs=self.jobs,
                                           push=self._push, blocked_reason=self._recognition_blocked,
                                           stop=self._stop)
        # ENG-12's restart guard; it writes PD-4's marker.
        self.restarts = worker_restart.WorkerRestarts(
            start=lambda: self._start_child("worker"), current=lambda: self.children.get("worker"),
            paths=lambda: self.paths, stop=self._stop, client=lambda: self._client_mode,
            consent=lambda: self.settings.consent_accepted)
        worker_restart_service.bind(self.ctx, self.restarts)
        self.recorder_restarts = supervisor_restart.SupervisorRestarts(
            start=lambda: self._start_child("supervisor"), current=lambda: self.children.get("supervisor"),
            lock=self.restarts.lock, stop=self._stop, client=lambda: self._client_mode)
        updater.bind(self.ctx, updater.UpdaterHooks(
            install_blocked_reason=lambda: updater.update_blocked_from_app(self),
            current_version=_version,
            idle_blocked_reason=lambda: updater.idle_blocked_reason(self),
            record_path=lambda: None if self._client_mode else updater.state_file.path_for(self.paths.home),
        ))
        self._claim_confirm = pendant_service.ClaimConfirmWaiter()
        pendant_service.bind(self.ctx, pendant_service.PendantHooks(
            restart_supervisor=self._restart_supervisor,
            switch_blocked_reason=self._pendant_switch_blocked,
            confirm_claim=self._claim_confirm.submit,
            handoff_active=self._handoff_active_pendant,
        ))
        self.recognition = RecognitionService(self._conn, blocked_reason=self._recognition_blocked)
        self.empty = EmptyPendantService(self._conn, blocked_reason=self._recognition_blocked, radio=self.recognition.radio, status=self._snapshot, claiming=lambda: self._claiming, staging_dir=self.paths.staging_dir)

    def _conn(self):
        return open_db(self.paths.store)

    def _push(self, event: str, payload: Optional[dict] = None) -> None:
        """Send one of appendix B's pushes; ``services.PUSHES`` names every one."""
        if event not in services.PUSHES:
            raise ValueError(f"not a push of spec appendix B: {event!r}")
        if self.server:
            self.server.push_event(event, payload)

    def _running(self, proc) -> bool:
        """Running, or ended by itself while idle with its successor about to start."""
        return proc.poll() is None or self.restarts.recycling(proc)

    def _child_argv(self, role: str) -> list[str]:
        if getattr(sys, "frozen", False) and self.child_cmd is None:
            return [sys.executable, role]
        if self.child_cmd is None:
            return [sys.executable, "-m", "escuchito_core", role]
        if callable(self.child_cmd):
            return list(self.child_cmd(role))
        if isinstance(self.child_cmd, dict):
            return list(self.child_cmd[role])
        return list(self.child_cmd) + [role]

    def _start_child(self, role: str) -> None:
        with self.restarts.lock:   # one start or stop of a child at a time (ENG-12)
            # C5: consent is read under the lock, so a start that waited behind a
            # consent-off's stops starts nothing after them.
            if self.settings.consent_accepted:
                self._spawn_child(role)

    def _spawn_child(self, role: str) -> None:
        proc = self.children.get(role)
        if proc is not None and proc.poll() is None:
            return
        env = os.environ.copy()
        env.update(settings_env(self.paths.home, self.settings))
        env["ESCUCHITO_HOME"] = str(self.paths.home)
        env["ESCUCHITO_TRANSCRIPTS_DIR"] = str(self.paths.transcripts_dir)
        env["ESCUCHITO_PARENT_PID"] = str(os.getpid())
        if role == "worker":
            env[worker_idle.ENV] = "1"   # this app starts a worker that ends itself while idle
        # PD-5's guard checks the log file at each spawn, so a link made after construction
        # is refused before the child gets a handle.
        log_path = self.paths.log_file(role)
        self.paths.logs_dir.mkdir(exist_ok=True)
        # No size check here: the child's own handler rotates this file (``logsetup``),
        # and a second rule here overwrote its own earlier backup (LOGADV-02, 2026-10-14).
        fd =os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as log_file:
            self.children[role] = self._popen(
                self._child_argv(role), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=log_file, env=env,
            )

    def _start_children(self) -> None:
        # No child role starts before consent. The worker can ingest watched folders,
        # so starting it early would create an indirect pre-consent capture path.
        if not self.settings.consent_accepted:
            return
        self._start_child("worker")
        self._start_child("supervisor")

    def _stop_child(self, role: str, timeout: float = 5.0) -> None:
        with self.restarts.lock:
            self._end_child(role, timeout)

    def _end_child(self, role: str, timeout: float) -> None:
        proc = self.children.pop(role, None)
        if proc is None:
            return
        if proc.poll() is None:
            if role == "worker":
                self.restarts.stopping(proc)   # PD-4's marker before the stop
            try:
                proc.terminate()
                proc.wait(timeout=timeout)
            except Exception:
                try:
                    proc.kill()
                finally:
                    try:
                        proc.wait(timeout=timeout)
                    except Exception:
                        pass

    def _shutdown_children(self, *, final: bool = True) -> None:
        if final:   # a quit: marked before the session's end
            self.restarts.stopping(self.children.get("worker"))
            self._stop.set()
        try:   # the children stop even when the session's end raises (C5)
            conn = self._conn()
            try:
                row = conn.execute("SELECT id FROM sessions WHERE status='open'").fetchone()
                if row is not None:
                    stop_id = commands.enqueue(conn, "stop_capture")
                    end_id = commands.enqueue(conn, "end_session")
                    deadline = time.monotonic() + 15.0
                    while time.monotonic() < deadline:
                        done = conn.execute("SELECT COUNT(*) FROM commands WHERE id IN (?,?) AND done_at IS NOT NULL", (stop_id, end_id)).fetchone()[0]
                        if done == 2:
                            break
                        time.sleep(0.05)
            finally:
                conn.close()
            if final and self._claim_thread and self._claim_thread.is_alive():
                self._claim_thread.join(timeout=15.0)
        finally:
            self._stop_child("supervisor")
            self._stop_child("worker")

    def _require_params(self, params: Any) -> dict:
        if params is None:
            return {}
        if not isinstance(params, dict):
            raise AppError("params must be an object or null")
        return params

    def _snapshot(self) -> dict:
        conn = self._conn()
        try:
            session = conn.execute("SELECT * FROM sessions WHERE status='open' ORDER BY id DESC LIMIT 1").fetchone()
            if session:
                session = dict(session)
                live = conn.execute("SELECT source,started_at FROM segments WHERE session_id=? ORDER BY seq DESC LIMIT 1", (session["id"],)).fetchone()
                session["source"] = live["source"] if live else self.settings.source
                session["capture_started_at"] = live["started_at"] if live else None
                session["duration_s"] = conn.execute("SELECT COALESCE(SUM(duration_s),0) FROM segments WHERE session_id=?", (session["id"],)).fetchone()[0]
            segs = conn.execute("SELECT id,session_id,status,source,duration_s,error FROM segments WHERE status IN ('captured','transcribing','failed') ORDER BY id DESC LIMIT 50").fetchall()
            # A transcribed recording remains pending until its transcript is published.
            processing = conn.execute("SELECT s.id, s.error FROM sessions s WHERE s.status='ended' "
                "AND EXISTS (SELECT 1 FROM segments g WHERE g.session_id=s.id AND +g.status='transcribed') "
                "AND NOT EXISTS (SELECT 1 FROM segments g WHERE g.session_id=s.id "
                "AND +g.status IN ('captured','transcribing','recording','failed','gated')) "
                "ORDER BY s.id DESC LIMIT 50").fetchall()
            # The last recording ended because the mic stopped delivering audio and could not be
            # reopened (capture/controller.py `_recover_stalled_mic`). The next one clears it.
            last = conn.execute("SELECT s.status, g.source, g.end_reason FROM sessions s JOIN segments g ON g.session_id=s.id "
                "WHERE s.kind='live' ORDER BY s.id DESC, g.seq DESC LIMIT 1").fetchone()
            mic_stopped = last is not None and last["status"] != "open" and (last["source"], last["end_reason"]) == ("mic", "source_failed")
            claim = read_claim(conn)
            nickname = get_display_name(conn, claim.address) if claim else None
            meta = dict(conn.execute("SELECT key,value FROM meta WHERE key IN (?,?,?,?,?,?,?,?,?,?,?)", (
                _M_PRESENCE, _M_BATTERY, M_STORAGE_USED, M_STORAGE_FILES,
                M_LAST_SEEN_AT, M_BATTERY_UPDATED_AT, M_STORAGE_UPDATED_AT,
                M_CLAIMED_AT, M_HEALTH, M_STALENESS, M_PRESSURE_TIER,
            )).fetchall())
            state = "idle"
            if session:
                if session["live_state"] == "capturing": state = "recording"
                elif session["live_state"] == "waiting_source": state = "paused"
                else: state = "paused"
            if state not in ("recording", "paused") and any(x["status"] == "transcribing" for x in segs): state = "transcribing"
            errors = []
            for role, proc in self.children.items():
                if not self._running(proc): errors.append(f"{role} exited ({proc.returncode})")
            if self._claiming: errors.append("device claim in progress")
            if mic_stopped: errors.append("Microphone stopped")
            presence = meta.get(_M_PRESENCE, "unknown")
            claimed_at = _parse_timestamp(meta.get(M_CLAIMED_AT))
            battery_at = _parse_timestamp(meta.get(M_BATTERY_UPDATED_AT))
            storage_at = _parse_timestamp(meta.get(M_STORAGE_UPDATED_AT))
            last_seen_at = _parse_timestamp(meta.get(M_LAST_SEEN_AT))
            battery = _metric_number(meta.get(_M_BATTERY), upper=100.0)
            storage_bytes = _metric_number(meta.get(M_STORAGE_USED))
            storage_files = _metric_number(meta.get(M_STORAGE_FILES), integer=True)
            if claim is None:
                battery = storage_bytes = storage_files = None
                battery_at = storage_at = last_seen_at = None
            elif claimed_at is not None:
                if battery_at is None or battery_at < claimed_at: battery = battery_at = None
                if storage_at is None or storage_at < claimed_at: storage_bytes = storage_files = storage_at = None
                if last_seen_at is not None and last_seen_at < claimed_at: last_seen_at = None
            supervisor = self.children.get("supervisor")
            supervisor_dead = (supervisor.poll() is not None if supervisor is not None
                               else not self._client_mode)
            connected = presence in {"connected", "standby", "capturing"} and not supervisor_dead
            if supervisor_dead:
                presence = "unknown"
            if connected and (last_seen_at is None or not 0 <=
                              (datetime.now(timezone.utc) - last_seen_at).total_seconds() <= 60):
                presence = "unknown"
                connected = False
            sync_row = conn.execute("SELECT value FROM meta WHERE key='device.sync_status'").fetchone()
            try:
                sync_status = json.loads(sync_row[0]) if sync_row else None
                if not isinstance(sync_status, dict): sync_status = None
            except (ValueError, TypeError):
                sync_status = None
            if sync_status:
                stamp = _parse_timestamp(sync_status.get("updated_at"))
                sync_status["stale"] = _stale_metric(1, stamp, connected, claimed_at)
            clock_row = conn.execute("SELECT value FROM meta WHERE key='device.clock_status'").fetchone()
            try:
                clock_status = json.loads(clock_row[0]) if clock_row and claim else None
                stamp = _parse_timestamp(clock_status.get("checked_at")) if isinstance(clock_status, dict) else None
                if stamp is None or (claimed_at is not None and stamp < claimed_at):
                    clock_status = None
            except (ValueError, TypeError):
                clock_status = None
            info_row = conn.execute("SELECT value FROM meta WHERE key=?", (M_DEVICE_INFO,)).fetchone()
            try:
                device_info = json.loads(info_row[0]) if info_row and claim else None
                stamp = _parse_timestamp(device_info.get("checked_at")) if isinstance(device_info, dict) else None
                if (stamp is None or stamp > datetime.now(timezone.utc)
                        or not same_address(device_info.get("address"), claim.address)
                        or (claimed_at is not None and stamp < claimed_at)):
                    device_info = None
                elif device_info is not None:
                    device_info = {key: value for key, value in device_info.items()
                                   if key in {"firmware_revision", "hardware_revision", "model_number", "checked_at"}
                                   and isinstance(value, str)}
            except (ValueError, TypeError):
                device_info = None
            snap = {"version": _version(), "state": state, "session": dict(session) if session else None,
                    "queue": [dict(x) for x in segs], "processing": [dict(x) for x in processing],
                    "device": {"claimed": claim is not None,
                               "id": claim.address if claim else None,
                               "name": (nickname or claim.name) if claim else None,
                               "advertised_name": claim.name if claim else None,
                               "nickname": nickname, "pairing": dict(self._pairing_state),
                               "presence": presence, "sync": sync_status, "clock": clock_status, "info": device_info,
                               "battery": battery,
                               "storage_percent": _storage_percent(storage_bytes),
                               "storage_bytes": storage_bytes,
                               "storage_files": storage_files,
                               "last_seen_at": _iso_timestamp(last_seen_at),
                               "battery_updated_at": _iso_timestamp(battery_at),
                               "storage_updated_at": _iso_timestamp(storage_at),
                               "battery_stale": _stale_metric(battery, battery_at, connected, claimed_at),
                               "storage_stale": _stale_metric(storage_bytes if storage_files is not None else None, storage_at, connected, claimed_at),
                               # The guard's last verdicts, shown with or without a claim so a
                               # warning survives a restart (plan T0-2); None until it has run.
                               "storage_pressure_tier": meta.get(M_PRESSURE_TIER),
                               "storage_health": meta.get(M_HEALTH),
                               "storage_staleness": meta.get(M_STALENESS)},
                    "processes": {k: self._running(v) for k, v in self.children.items()},
                    "transcription_stopped": self.restarts.stopped, "mic_stopped": mic_stopped,
                    "settings": self.settings.to_dict(), "errors": errors,
                    "trash": {"deleted_count": counts.deleted_count(conn),
                              "last_error": self._trash_error}, **self.recognition.snapshot(conn)}
            return {**snap, **self.empty.snapshot(conn, snap)}
        finally:
            conn.close()

    def _settings_get(self, _params):
        return self.settings.to_dict()

    def _settings_set(self, params):
        with self._settings_lock:
            return self._settings_set_once(params)

    def _settings_set_once(self, params):
        if self._client_mode:
            raise AppError("change settings in the desktop app")
        values = self._require_params(params).get("values")
        if not isinstance(values, dict): raise AppError("settings.set requires values object")
        candidate = Settings(**validate_settings({**self.settings.to_dict(), **values}))
        snap = self._snapshot()
        busy = snap["state"] in ("recording", "paused", "transcribing")
        changed = {key for key in values if getattr(candidate, key) != getattr(self.settings, key)}
        sensitive = changed & {"source", "transcripts_dir", "model", "standby_enabled", "watch_folders", "usb_recorders"}
        if busy and sensitive:
            raise AppError("settings change is unavailable while capture or transcription is active")
        old_paths = self.paths
        old_settings = self.settings
        new_paths = old_paths
        try:
            if candidate.transcripts_dir and candidate.transcripts_dir != self.settings.transcripts_dir:
                new_paths = load_paths(home=old_paths.home, transcripts_dir=candidate.transcripts_dir)
                new_paths.ensure_dirs()
                conn = self._conn()
                try: review.remember_output_root(conn, old_paths.transcripts_dir)
                finally: conn.close()
            if ((old_settings.suggest_names and not candidate.suggest_names)
                    or (old_settings.auto_approve_speakers and not candidate.auto_approve_speakers)):
                # SPK-9: written under the store's write lock, under which the voiceprint
                # step reads the switch, so no step acts on "on" once this has returned
                # (and, from v1.3, no step auto-matches once auto-matching is off).
                conn = self._conn()
                try:
                    with immediate_transaction(conn): save_settings(old_paths.home, candidate)
                finally: conn.close()
            else:
                save_settings(old_paths.home, candidate)
        except Exception:
            self.paths = old_paths
            self.settings = old_settings
            raise
        self.paths = new_paths
        self.settings = candidate
        if "auto_update_when_idle" in changed:
            auto_update.wake(getattr(self, "ctx", None))   # it sleeps until woken or a check is due
        if old_settings.consent_accepted and not candidate.consent_accepted:
            self._shutdown_children(final=False)
        restart_keys = {"standby_enabled", "watch_folders", "usb_recorders", "transcripts_dir"}
        if (not self._client_mode and candidate.consent_accepted and not busy
                and bool(changed & restart_keys)):
            self._restart_children()
        elif candidate.consent_accepted and not old_settings.consent_accepted and not self._client_mode:
            self._start_children()
        return self.settings.to_dict()

    def _restart_children(self):
        self._stop_child("supervisor")
        self._stop_child("worker")
        self._start_children()

    def _restart_supervisor(self):
        self._stop_child("supervisor")
        if self.settings.consent_accepted and not self._client_mode and not self._stop.is_set():
            self._start_child("supervisor")

    def _handoff_active_pendant(self, commit_fn):
        return self._pendant_handoff.run(self, commit_fn)

    def _pendant_switch_blocked(self):
        return pendant_service.switch_blocked_from_app(self)

    def _command(self, params):
        p = self._require_params(params)
        kind = p.get("kind")
        guard = __import__("contextlib").nullcontext() if kind == "shutdown_for_update" else updater.command_guard(getattr(self, "ctx", None), AppError)
        with guard:
            if not isinstance(kind, str) or kind not in commands.ALL_COMMANDS: raise AppError("unknown command kind")
            if kind in commands.EMPTY_PENDANT_KINDS: raise AppError("use Empty pendant in Settings")
            payload = p.get("payload")
            if payload is not None and not isinstance(payload, dict): raise AppError("payload must be an object or null")
            if kind in ("start_capture", "ingest_paths"):
                if not self.settings.consent_accepted: raise AppError("consent must be accepted before capture or ingest")
            if kind == "start_capture":
                source = payload.get("source") if payload else None
                if source not in ("mic", "omi"): raise AppError("start_capture requires source 'mic' or 'omi'")
            handoff = getattr(self, "_pendant_handoff", None)
            def _run_enqueue():
                conn = self._conn()
                def _do():
                    try:
                        return {"command_id": commands.enqueue(conn, kind, payload)}
                    except commands.WearableHandoffActiveError as exc:
                        raise AppError(str(exc)) from exc
                try: return self.restarts.stop_by_request(_do) if kind == "shutdown_for_update" else _do()
                finally: conn.close()
            return handoff.enqueue_guarded(kind, _run_enqueue, AppError) if handoff is not None else _run_enqueue()

    def _command_result(self, params):
        p = self._require_params(params); ident = p.get("id")
        if not isinstance(ident, int): raise AppError("command.result requires integer id")
        conn = self._conn()
        try:
            row = conn.execute("SELECT id,done_at,result FROM commands WHERE id=?", (ident,)).fetchone()
            if row is None: raise AppError("command not found")
            return dict(row)
        finally: conn.close()

    def _review_update(self, params):
        with self._review_lock:
            return self._review_update_once(params)

    def _review_update_once(self, params):
        p = self._require_params(params)
        ident, action = p.get("id"), p.get("action")
        if type(ident) is not int:
            raise AppError("review requires integer id")
        conn = self._conn()
        try:
            current = review.metadata(conn, ident)
            if current.get("trashed_at") or current.get("trash_plan") is not None:
                raise AppError("Conversation moved to Trash or cleanup interrupted; retry Empty Deleted")
            if action not in ("delete", "restore", "retry"):
                raise AppError("unknown review action")
            values = {"deleted": action == "delete"} if action in ("delete", "restore") else {"analysis_status": "pending", "analysis_error": ""}
            if action == "delete":
                values["deleted_at"] = current.get("deleted_at") if current.get("deleted") and current.get("deleted_at") else datetime.now(timezone.utc).isoformat()
            elif action == "restore":
                values["deleted_at"] = None
                values["trash_error"] = ""
            guard = (lambda _: trash.require_idle(conn, ident)) if action == "delete" else None
            return review.update(conn, ident, values, check=guard)
        finally:
            conn.close()

    def _health(self, _params):
        return build_health_checks(self.paths, self.settings, self.children)

    def _device_rename(self, params):
        """Update presentation metadata without reconnecting or touching the device."""
        if self._client_mode:
            raise AppError("rename a device in the desktop app")
        values = self._require_params(params)
        expected_id = values.get("device_id")
        if not isinstance(expected_id, str) or not expected_id:
            raise AppError("device_id is required")
        if self._claiming:
            raise AppError("finish pairing before renaming the device")
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            claim = read_claim(conn)
            if claim is None or not same_address(claim.address, expected_id):
                raise AppError("the paired device changed; reopen Rename and try again")
            nickname = set_display_name(conn, claim.address, values.get("name"))
            conn.commit()
            return {"name": nickname or claim.name, "nickname": nickname}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _pairing_progress(self, state):
        self._pairing_state = dict(state)
        if self.server:
            try:
                self.server.push_event("claim_progress", dict(state))
            except OSError:
                # Closing the UI must not interrupt claim cleanup or leave the
                # in-progress flag set before the claim thread starts.
                pass

    def _claim(self, _params):
        if self._client_mode:
            raise AppError("claim a device in the desktop app")
        if not self.settings.consent_accepted: raise AppError("consent must be accepted before claiming a device")
        if self._claiming: raise AppError("device claim already in progress")
        if self.recognition.busy: raise AppError("wait for the second-device check to finish")
        if self.empty.active: raise AppError("wait for Empty pendant to finish")
        snap = self._snapshot()
        if snap["state"] in ("recording", "paused"): raise AppError("stop capture before claiming a device")
        self._claiming = True
        self._pairing_progress({"phase": "scanning"})
        self._stop_child("supervisor")
        self._claim_thread = threading.Thread(target=self._claim_worker, daemon=True)
        self._claim_thread.start()
        return {"started": True}

    def _claim_worker(self):
        try:
            with runtime.single_instance_lock(self.paths.lock_file(runtime.SUPERVISOR), role=runtime.SUPERVISOR):
                conn = self._conn()
                try:
                    from .capture.adapter import get_adapter
                    candidate = asyncio.run(claim_device(
                        conn,
                        lambda address, adapter_id="omi": get_adapter(adapter_id).create_link(self.paths.staging_dir, address),
                        on_state=self._pairing_progress,
                        explicit_confirm=lambda timeout_s: bool(self._claim_confirm.wait(timeout_s)),
                        arm_explicit_confirm=self._claim_confirm.arm,
                        clear_explicit_confirm=self._claim_confirm.clear,
                    ))
                    conn.execute("INSERT INTO events(kind,payload,created_at) VALUES (?,?,datetime('now'))", ("device_claimed", json.dumps({"name": candidate.name, "address": candidate.address, "adapter_id": candidate.adapter_id})))
                finally: conn.close()
            self._pairing_progress({"phase": "paired", "candidate_name": candidate.name})
        except ClaimAborted as exc:
            if self._pairing_state.get("phase") != "failed":
                self._pairing_progress({"phase": "failed", "reason": "not_confirmed"})
            self._record_claim_error(str(exc))
        except Exception as exc:
            self._pairing_progress({"phase": "failed", "reason": "connection_failed"})
            self._record_claim_error(f"{type(exc).__name__}: {exc}")
        finally:
            self._claiming = False
            if self.settings.consent_accepted and not self._stop.is_set(): self._start_child("supervisor")

    def _recognition_blocked(self):
        return ("recognise a device in the desktop app" if self._client_mode else
                "consent must be accepted before checking a device" if not self.settings.consent_accepted else
                "finish pairing before checking another device" if self._claiming else None)

    def _record_claim_error(self, message):
        try:
            conn = self._conn()
            try: conn.execute("INSERT INTO events(kind,payload,created_at) VALUES (?,?,datetime('now'))", ("device_claim_failed", json.dumps({"error": message})))
            finally: conn.close()
        except Exception:
            pass

    def _shutdown(self, _params):
        if not self._client_mode:
            self._shutdown_children()
        if self.server: self.server.stop()
        return {"ok": True}

    def _review_batch(self, params):
        p = self._require_params(params)
        ids, action = p.get("ids"), p.get("action")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 10000
                or any(type(i) is not int or i <= 0 for i in ids)
                or action not in ("delete", "restore")):
            raise AppError("Batch requires conversation IDs and delete or restore")
        results = []
        with self._review_lock:
            for ident in dict.fromkeys(ids):
                try:
                    self._review_update({"id": ident, "action": action})
                    results.append({"id": ident, "ok": True})
                except Exception as exc:
                    results.append({"id": ident, "ok": False, "error": str(exc)})
        return {"results": results, "succeeded": sum(r["ok"] for r in results),
                "failed": sum(not r["ok"] for r in results)}

    def _empty_deleted(self, params):
        self._require_params(params)
        if self._client_mode:
            raise AppError("Empty Deleted in the desktop app")
        return self._clean_deleted()

    def _clean_deleted(self, *, automatic=False):
        with self._settings_lock, self._review_lock:
            conn = self._conn()
            try:
                result = trash.empty_deleted(conn, self.paths,
                    days=self.settings.deleted_retention_days if automatic else None)
                outstanding = [review.metadata(conn, r[0]) for r in conn.execute("SELECT id FROM sessions")]
                self._trash_error = "; ".join(d["trash_error"] for d in outstanding
                    if d.get("deleted") and not d.get("trashed_at") and d.get("trash_error"))[:1500]
                return result
            finally:
                conn.close()

    def _trash_loop(self):
        while not self._stop.is_set():
            try:
                self._clean_deleted(automatic=True)
            except Exception as exc:
                self._trash_error = str(exc)
            if self._stop.wait(60):
                break

    def _wrap_empty_handoff(self, fn):
        def _wrapped(params):
            try:
                return fn(params)
            except commands.WearableHandoffActiveError:
                return {"started": False, "ok": False, "reason": "busy"}
        return _wrapped

    def _register(self, server):
        self.server = server
        empty_handlers = {k: self._wrap_empty_handoff(v) for k, v in self.empty.handlers().items()}
        services.register(server, {
            "ping": lambda p: {"version": _version(), "ok": True}, "status": lambda p: self._snapshot(),
            "settings.get": self._settings_get, "settings.set": self._settings_set,
            "command": self._command, "command.result": self._command_result,
            "transcripts.review": self._review_update,
            "transcripts.batch": self._review_batch, "transcripts.empty_deleted": self._empty_deleted,
            "health": self._health, "device.claim": self._claim,
            "device.rename": self._device_rename, "shutdown": self._shutdown,
            **self.recognition.handlers(), **empty_handlers}, self.ctx)

    def memory_state(self) -> tuple:
        """What ``_snapshot`` takes from this process's memory; two are equal while none of
        it has changed (``app_monitor``). Written out as text where it can change in place."""
        return (tuple((role, id(proc), proc.poll()) for role, proc in tuple(self.children.items())),
                self.restarts.stopped, self._claiming, self._client_mode, repr(self._pairing_state),
                self.settings, self._trash_error, self.recognition.memory_state(),
                self.empty.memory_state())

    def _monitor_loop(self):
        monitor = app_monitor.Monitor(self)
        try:
            while not self._stop.wait(0.5):
                try:
                    self.restarts.watch()
                    self.recorder_restarts.watch()
                    monitor.look()
                except Exception:
                    log.debug("a monitor pass failed; the next one starts over", exc_info=True)
        finally:
            monitor.close()

    def run(self, server: RpcServer, *, client: bool = False) -> int:
        self._client_mode = client
        lock = __import__("contextlib").nullcontext() if client else _app_lock(self.paths.lock_file("app"))
        with lock:
            # Without this, the app role's only routine line is "enqueued command", so a
            # quiet app.log looked the same as a broken one (IF-4, 2026-10-14).
            log.info("app role started: core %s%s", _version(), " as a client" if client else "")
            self._register(server)
            if not client:
                # Old offers and command failures must not be replayed on reopen.
                conn = self._conn()
                try:
                    self._last_event_id = conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
                    self._command_start_id = conn.execute("SELECT COALESCE(MAX(id),0) FROM commands WHERE done_at IS NOT NULL").fetchone()[0]
                    pending = conn.execute("SELECT MIN(id) FROM commands WHERE done_at IS NULL").fetchone()[0]
                    if pending is not None:
                        self._command_start_id = min(self._command_start_id, pending - 1)
                    self._emitted_commands = {row[0] for row in conn.execute("SELECT id FROM commands WHERE id>? AND done_at IS NOT NULL", (self._command_start_id,))}
                finally:
                    conn.close()
                if self._save_resolved:   # the lock is held and the store open (C2)
                    save_settings(self.paths.home, self.settings)
                    self._save_resolved = False
                conn = self._conn()
                try: trash.seed_deleted_dates(conn)
                finally: conn.close()
                self._start_children()
                threading.Thread(target=self._trash_loop, name="deleted-cleanup", daemon=True).start()
                self._monitor = threading.Thread(target=self._monitor_loop, daemon=True)
                self._monitor.start()
                app_tasks.start(self.ctx)
            try: server.serve_forever()
            finally:
                if not client:
                    self._shutdown_children()
        return 0


def run_app(args=None) -> int:
    server, guard = RpcServer.over_stdio()
    try: return AppService().run(server, client=bool(args and "--client" in args))
    finally: guard.close()

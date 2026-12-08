"""Two-phase DB-backed supervisor quiesce handoff for active-wearable switches.

Prevents an external command writer or live supervisor tick from starting capture or
storage sync while ``device.pendants.switch`` / ``device.pendants.forget`` stops and
restarts the supervisor process.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .. import runtime
from ..app_metrics import _parse_timestamp, _stale_metric
from ..commands import (
    WEARABLE_HANDOFF_KINDS as _WEARABLE_PENDING_KINDS,
    has_pending_wearable_command as _has_pending_wearable_command,
)
from .pendant_quiesce import (
    _HANDOFF_ACK_KEY,
    _HANDOFF_REQ_KEY,
    _clear_handoff_meta,
    _write_meta,
    supervisor_handoff_quiesced,
)

log = logging.getLogger(__name__)

_HANDOFF_POLL_S = 0.025
_HANDOFF_WAIT_S = 3.5

__all__ = ["PendantHandoffGate", "supervisor_handoff_quiesced", "switch_blocked_from_app"]


def switch_blocked_from_app(app: Any) -> Optional[str]:
    """Return a user-facing refusal reason if ``app`` cannot switch/forget wearables right now.

    Reads open sessions, pending wearable commands, and active sync state + freshness
    metadata from ONE consistent SQLite snapshot (never calling ``app._snapshot()``) so
    no transition between checks or nested-lock contention can occur.
    """
    if app._client_mode:
        return "switch wearables in the desktop app"
    if app._claiming:
        return "finish pairing before switching wearables"
    if app.recognition.busy:
        return "wait for the second-device check to finish"
    if app.empty.active:
        return "wait for Empty pendant to finish"
    conn = app._conn()
    try:
        conn.execute("BEGIN DEFERRED")
        try:
            if conn.execute("SELECT id FROM sessions WHERE status='open' LIMIT 1").fetchone() is not None:
                return "stop capture before switching wearables"
            if _has_pending_wearable_command(conn):
                return "wait for pending wearable command to finish before switching wearables"
            meta = dict(
                conn.execute(
                    "SELECT key, value FROM meta WHERE key IN "
                    "('device.sync_status','standby.presence','device.last_seen_at','device.claimed_at')"
                ).fetchall()
            )
        finally:
            if conn.in_transaction:
                conn.rollback()
    finally:
        conn.close()
    raw_sync = meta.get("device.sync_status")
    if raw_sync:
        try:
            sync_status = json.loads(raw_sync)
        except (ValueError, TypeError):
            sync_status = None
        if isinstance(sync_status, dict) and sync_status.get("state") in ("syncing", "preparing"):
            supervisor = app.children.get("supervisor")
            supervisor_dead = supervisor.poll() is not None if supervisor is not None else not app._client_mode
            presence = meta.get("standby.presence", "unknown")
            claimed_at = _parse_timestamp(meta.get("device.claimed_at"))
            last_seen_at = _parse_timestamp(meta.get("device.last_seen_at"))
            if claimed_at is not None and last_seen_at is not None and last_seen_at < claimed_at:
                last_seen_at = None
            connected = presence in {"connected", "standby", "capturing"} and not supervisor_dead
            if connected and (
                last_seen_at is None
                or not 0 <= (datetime.now(timezone.utc) - last_seen_at).total_seconds() <= 60
            ):
                connected = False
            stamp = _parse_timestamp(sync_status.get("updated_at"))
            if not _stale_metric(1, stamp, connected, claimed_at):
                return "wait for pendant sync to finish before switching wearables"
    return None


class PendantHandoffGate:
    """Serializes capture/sync admission with active-wearable switch/forget supervisor handoff."""

    def __init__(self, *, quiesce_timeout_s: float = _HANDOFF_WAIT_S) -> None:
        self._lock = threading.RLock()
        self._switching = False
        self._quiesce_timeout_s = float(quiesce_timeout_s)

    def enqueue_guarded(self, kind: str, enqueue_fn: Callable[[], Any], refused_exc: type[Exception]) -> Any:
        """Atomically check switching state and enqueue capture/wearable commands under the gate lock."""
        if kind not in _WEARABLE_PENDING_KINDS:
            return enqueue_fn()
        with self._lock:
            if self._switching:
                raise refused_exc("wait for wearable switch to finish")
            return enqueue_fn()

    def _quiesce_supervisor(
        self, app: Any, sup: Any, refused_exc: type[Exception], *, token: Optional[str] = None
    ) -> str:
        tok = token or uuid.uuid4().hex
        sup_live = sup is not None and sup.poll() is None
        raw_sup_pid = getattr(sup, "pid", None) if sup_live else None
        sup_pid = raw_sup_pid if isinstance(raw_sup_pid, int) and raw_sup_pid > 0 else None
        conn = app._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if conn.execute("SELECT 1 FROM sessions WHERE status='open' LIMIT 1").fetchone() is not None:
                    raise refused_exc("stop capture before switching wearables")
                if _has_pending_wearable_command(conn):
                    raise refused_exc("wait for pending wearable command to finish before switching wearables")
                req_payload: dict[str, Any] = {
                    "token": tok,
                    "pid": os.getpid(),
                    "ts": datetime.now(timezone.utc).isoformat(),
                }
                if not sup_live:
                    req_payload["supervisor_pid"] = 0
                elif sup_pid is not None:
                    req_payload["supervisor_pid"] = sup_pid
                _write_meta(conn, _HANDOFF_REQ_KEY, json.dumps(req_payload))
                conn.execute("DELETE FROM meta WHERE key=?", (_HANDOFF_ACK_KEY,))
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            if not sup_live:
                return tok
            deadline = time.monotonic() + self._quiesce_timeout_s
            while time.monotonic() < deadline:
                if sup.poll() is not None:
                    return tok
                row = conn.execute("SELECT value FROM meta WHERE key=?", (_HANDOFF_ACK_KEY,)).fetchone()
                if row and row[0]:
                    try:
                        ack = json.loads(row[0])
                    except (ValueError, TypeError):
                        ack = None
                    if isinstance(ack, dict) and ack.get("token") == tok:
                        if ack.get("status") == "quiesced":
                            return tok
                        raise refused_exc(
                            str(ack.get("reason") or "wait for capture or sync to finish before switching wearables")
                        )
                time.sleep(_HANDOFF_POLL_S)
            if sup.poll() is not None:
                return tok
            raise refused_exc("supervisor did not confirm idle before switching wearables")
        finally:
            conn.close()

    def _cleanup_handoff_meta(self, app: Any, *, expected_token: Optional[str] = None) -> bool:
        last_exc: Optional[Exception] = None
        for attempt in range(5):
            conn = None
            try:
                conn = app._conn()
                _clear_handoff_meta(conn, expected_token=expected_token)
                return True
            except Exception as exc:  # noqa: BLE001 - retry transient DB lock
                last_exc = exc
                time.sleep(0.05 * (attempt + 1))
            finally:
                if conn is not None:
                    conn.close()
        if last_exc is not None:
            log.warning("wearable handoff cleanup failed after retries: %s", last_exc)
        return False

    def _schedule_deferred_cleanup(self, app: Any, token: Optional[str]) -> None:
        """Keep retrying handoff-token removal in the background after transient DB locks."""
        if not token:
            return

        def _retry_loop() -> None:
            stop_ev = getattr(app, "_stop", None)
            for attempt in range(40):
                if stop_ev is not None and stop_ev.is_set():
                    return
                time.sleep(min(2.0, 0.25 * (attempt + 1)))
                conn = None
                try:
                    conn = app._conn()
                    _clear_handoff_meta(conn, expected_token=token)
                    return
                except Exception:  # noqa: BLE001 - retry until SQLite recovers
                    continue
                finally:
                    if conn is not None:
                        conn.close()

        threading.Thread(target=_retry_loop, name="handoff-cleanup", daemon=True).start()

    def _stop_confirmed_supervisor(
        self, app: Any, expected_sup: Any, refused_exc: type[Exception]
    ) -> tuple[bool, Any]:
        """Under the child-lifecycle lock, stop ``expected_sup`` only if it still owns the role.

        Returns ``(stopped_ok, replacement_or_None)``. If a concurrent restart replaced
        ``expected_sup`` with a live child, returns ``(False, replacement)`` without
        stopping the replacement so the caller repeats the idle handshake with it.
        """
        restarts = getattr(app, "restarts", None)
        child_lock = getattr(restarts, "lock", None)
        end_child = getattr(app, "_end_child", None)
        if child_lock is not None and callable(end_child) and "_stop_child" not in getattr(app, "__dict__", {}):
            with child_lock:
                current = app.children.get("supervisor")
                if current is not expected_sup and current is not None and current.poll() is None:
                    return False, current
                end_child("supervisor", 5.0)
                return True, None
        current = app.children.get("supervisor")
        if current is not expected_sup and current is not None and current.poll() is None:
            return False, current
        app._stop_child("supervisor")
        return True, None

    def _confirm_quiesced_under_lock(self, app: Any, tok: str, refused_exc: type[Exception]) -> None:
        """Under the supervisor role lock, verify idle state and persist ``quiesced`` ack.

        Holding the supervisor role lock prevents another supervisor from starting and
        binding the old pendant while the claim updates; persisting ``status='quiesced'``
        keeps ``commands.enqueue`` closed for the requester's lifetime (never expiring at 15s).
        """
        conn = app._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                req_row = conn.execute("SELECT value FROM meta WHERE key=?", (_HANDOFF_REQ_KEY,)).fetchone()
                req_ok = False
                if req_row and req_row[0]:
                    try:
                        req_ok = str(json.loads(req_row[0]).get("token")) == tok
                    except (ValueError, TypeError):
                        req_ok = False
                if not req_ok:
                    raise refused_exc("wearable handoff was interrupted; try switching again")
                if conn.execute("SELECT 1 FROM sessions WHERE status='open' LIMIT 1").fetchone() is not None:
                    raise refused_exc("stop capture before switching wearables")
                if _has_pending_wearable_command(conn):
                    raise refused_exc("wait for pending wearable command to finish before switching wearables")
                _write_meta(conn, _HANDOFF_ACK_KEY, json.dumps({"token": tok, "status": "quiesced"}))
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
        finally:
            conn.close()

    def run(self, app: Any, commit_fn: Callable[[], Any], refused_exc: type[Exception] = ValueError) -> Any:
        with self._lock:
            if self._switching:
                raise refused_exc("wait for wearable switch to finish")
            blocked = app._pendant_switch_blocked()
            if blocked:
                raise refused_exc(blocked)
            self._switching = True
        quiesce_token: Optional[str] = None
        quiesce_requested = False
        cleanup_ok = True
        stopped_supervisor = False
        try:
            sup = app.children.get("supervisor")
            for _attempt in range(3):
                quiesce_token = uuid.uuid4().hex
                quiesce_requested = True
                self._quiesce_supervisor(app, sup, refused_exc, token=quiesce_token)
                stopped_ok, replacement = self._stop_confirmed_supervisor(app, sup, refused_exc)
                if stopped_ok:
                    stopped_supervisor = True
                    break
                cleanup_ok = self._cleanup_handoff_meta(app, expected_token=quiesce_token)
                quiesce_requested = False
                if not cleanup_ok:
                    raise refused_exc("wearable handoff cleanup failed; try switching again")
                sup = replacement
            else:
                raise refused_exc("supervisor restarted repeatedly during wearable switch")

            try:
                paths = getattr(app, "paths", None)
                lock_file = paths.lock_file(runtime.SUPERVISOR) if paths is not None and hasattr(paths, "lock_file") else None
                if lock_file is not None:
                    try:
                        with runtime.single_instance_lock(lock_file, role=runtime.SUPERVISOR):
                            self._confirm_quiesced_under_lock(app, quiesce_token, refused_exc)
                            result = commit_fn()
                            cleanup_ok = self._cleanup_handoff_meta(app, expected_token=quiesce_token)
                            quiesce_requested = False
                            if not cleanup_ok:
                                self._schedule_deferred_cleanup(app, quiesce_token)
                            return result
                    except runtime.AlreadyRunningError as exc:
                        raise refused_exc("another supervisor started during wearable switch") from exc
                self._confirm_quiesced_under_lock(app, quiesce_token, refused_exc)
                result = commit_fn()
                cleanup_ok = self._cleanup_handoff_meta(app, expected_token=quiesce_token)
                quiesce_requested = False
                if not cleanup_ok:
                    self._schedule_deferred_cleanup(app, quiesce_token)
                return result
            finally:
                if quiesce_requested:
                    cleanup_ok = self._cleanup_handoff_meta(app, expected_token=quiesce_token)
                    quiesce_requested = False
                    if not cleanup_ok:
                        self._schedule_deferred_cleanup(app, quiesce_token)
                # Always restart the supervisor after stopping it: the old supervisor_pid
                # (now dead) or supervisor_pid=0 guarantees the replacement never latches
                # on any surviving request and clears it automatically on its first tick.
                if (
                    stopped_supervisor
                    and app.settings.consent_accepted
                    and not app._client_mode
                    and not app._stop.is_set()
                ):
                    app._start_child("supervisor")
        finally:
            if quiesce_requested:
                if not self._cleanup_handoff_meta(app, expected_token=quiesce_token):
                    self._schedule_deferred_cleanup(app, quiesce_token)
            with self._lock:
                self._switching = False

"""Supervisor-side DB quiesce handshake and meta protocol for active-wearable handoff."""
from __future__ import annotations

import json
import os
import threading
import weakref
from datetime import datetime, timezone
from typing import Any, Optional

from ..app_metrics import _parse_timestamp
from ..commands import has_pending_wearable_command as _has_pending_wearable_command

_HANDOFF_REQ_KEY = "device.handoff_request"
_HANDOFF_ACK_KEY = "device.handoff_ack"
_HANDOFF_TTL_S = 15.0
_HANDOFF_STATUS_FRESH_S = 60.0

_QUIESCED_LOCK = threading.Lock()
_QUIESCED_BY_CONTROLLER: "weakref.WeakKeyDictionary[Any, str]" = weakref.WeakKeyDictionary()
_QUIESCED_FALLBACK: dict[int, str] = {}


def _get_quiesced(controller: Any) -> Optional[str]:
    with _QUIESCED_LOCK:
        try:
            return _QUIESCED_BY_CONTROLLER.get(controller)
        except TypeError:
            return _QUIESCED_FALLBACK.get(id(controller))


def _set_quiesced(controller: Any, token: Optional[str]) -> None:
    with _QUIESCED_LOCK:
        try:
            if token is None:
                _QUIESCED_BY_CONTROLLER.pop(controller, None)
            else:
                _QUIESCED_BY_CONTROLLER[controller] = token
        except TypeError:
            if token is None:
                _QUIESCED_FALLBACK.pop(id(controller), None)
            else:
                _QUIESCED_FALLBACK[id(controller)] = token


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _live_orchestrator(controller: Any) -> Any:
    for candidate in (controller, getattr(controller, "device", None)):
        if candidate is None:
            continue
        rt = getattr(candidate, "runtime", None)
        orch = getattr(rt, "orchestrator", None) if rt is not None else None
        if orch is not None:
            return orch
    return None


def _is_fresh_status(updated_at: Any) -> bool:
    stamp = _parse_timestamp(updated_at)
    if stamp is None:
        return False
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    return -5.0 <= age <= _HANDOFF_STATUS_FRESH_S


def _controller_busy_reason(controller: Any, conn: Any) -> Optional[str]:
    if getattr(controller, "is_capturing", False):
        return "stop capture before switching wearables"
    for attr in ("device", "mic"):
        sub = getattr(controller, attr, None)
        if sub is not None and getattr(sub, "is_capturing", False):
            return "stop capture before switching wearables"
    if conn.execute("SELECT 1 FROM sessions WHERE status='open' LIMIT 1").fetchone() is not None:
        return "stop capture before switching wearables"
    if _has_pending_wearable_command(conn):
        return "wait for pending wearable command to finish before switching wearables"
    orch = _live_orchestrator(controller)
    if orch is not None:
        transfer_active = getattr(orch, "transfer_active", None)
        if callable(transfer_active) and transfer_active():
            return "wait for pendant sync to finish before switching wearables"
        empty_task = getattr(orch, "_empty_task", None)
        if bool(getattr(orch, "empty_active", False)) or (
            empty_task is not None and callable(getattr(empty_task, "done", None)) and not empty_task.done()
        ):
            return "wait for Empty pendant to finish"
        return None
    for key, active_states, msg in (
        ("device.sync_status", ("syncing", "preparing"), "wait for pendant sync to finish before switching wearables"),
        ("device.empty_status", ("running", "emptying", "starting"), "wait for Empty pendant to finish"),
    ):
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row and row[0]:
            try:
                data = json.loads(row[0])
            except (ValueError, TypeError):
                data = None
            if (
                isinstance(data, dict)
                and data.get("state") in active_states
                and _is_fresh_status(data.get("updated_at"))
            ):
                return msg
    return None


def _write_meta(conn: Any, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _clear_handoff_meta(conn: Any, *, expected_token: Optional[str] = None) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        if expected_token is not None:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (_HANDOFF_REQ_KEY,)).fetchone()
            if row and row[0]:
                try:
                    if str(json.loads(row[0]).get("token")) != expected_token:
                        conn.rollback()
                        return
                except (ValueError, TypeError):
                    pass
        conn.execute("DELETE FROM meta WHERE key IN (?, ?)", (_HANDOFF_REQ_KEY, _HANDOFF_ACK_KEY))
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def supervisor_handoff_quiesced(conn: Any, controller: Any) -> bool:
    """Serialize wearable handoff inside ``supervisor.tick()`` before any work is admitted.

    When an active-wearable switch requests handoff via ``meta['device.handoff_request']``,
    the supervisor checks whether it is idle (no live capture, no open session, no pending
    wearable command, no active sync/empty) inside ``BEGIN IMMEDIATE``. If busy, it writes
    ``status='busy'`` and returns ``False`` so capture/sync proceeds uninterrupted. If idle,
    it latches quiesced mode, writes ``status='quiesced'``, and returns ``True`` so no new
    commands, button taps, or storage-guard drains can start before the app stops it.
    """
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_HANDOFF_REQ_KEY,)).fetchone()
    if row is None or not row[0]:
        _set_quiesced(controller, None)
        return False
    try:
        req = json.loads(row[0])
        tok = str(req["token"])
        pid = req.get("pid")
        sup_pid = req.get("supervisor_pid")
        ts = _parse_timestamp(req.get("ts"))
    except (ValueError, TypeError, KeyError):
        _set_quiesced(controller, None)
        return False
    # Requests bound to another supervisor PID (or supervisor_pid=0 when no supervisor was
    # live at handoff start) MUST never wedge a newly started replacement supervisor.
    if isinstance(sup_pid, int) and sup_pid >= 0 and sup_pid != os.getpid():
        _set_quiesced(controller, None)
        if sup_pid == 0 or not _pid_alive(sup_pid):
            _clear_handoff_meta(conn, expected_token=tok)
        return False
    already_quiesced = _get_quiesced(controller) == tok
    requester_dead = pid is not None and not _pid_alive(pid)
    expired = ts is not None and (datetime.now(timezone.utc) - ts).total_seconds() > _HANDOFF_TTL_S
    # Once acknowledged, stay quiesced until the requester releases the token or exits
    # so a slow app pause can never let the supervisor resume capture before _stop_child().
    stale = requester_dead or (not already_quiesced and expired)
    if stale:
        _set_quiesced(controller, None)
        _clear_handoff_meta(conn, expected_token=tok)
        return False
    if already_quiesced:
        return True
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute("SELECT value FROM meta WHERE key=?", (_HANDOFF_REQ_KEY,)).fetchone()
        if cur is None or not cur[0]:
            conn.rollback()
            _set_quiesced(controller, None)
            return False
        try:
            cur_tok = str(json.loads(cur[0])["token"])
        except (ValueError, TypeError, KeyError):
            conn.rollback()
            _set_quiesced(controller, None)
            return False
        if cur_tok != tok:
            conn.rollback()
            return False
        busy = _controller_busy_reason(controller, conn)
        if busy is not None:
            _write_meta(conn, _HANDOFF_ACK_KEY, json.dumps({"token": tok, "status": "busy", "reason": busy}))
            conn.commit()
            return False
        _set_quiesced(controller, tok)
        _write_meta(conn, _HANDOFF_ACK_KEY, json.dumps({"token": tok, "status": "quiesced"}))
        conn.commit()
        return True
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

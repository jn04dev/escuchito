"""RPC service for multi-pendant switching and explicit-UI buttonless claim confirmation.

Methods registered in ``services.py``:
* ``device.pendants.list``: list every remembered paired wearable (active first).
* ``device.pendants.switch``: switch active wearable without wiping others; refuses while busy.
* ``device.pendants.forget``: forget one paired wearable without touching others or data.
* ``device.claim.confirm``: confirm or skip a buttonless wearable during ``confirming_ui`` phase.
"""
from __future__ import annotations

import threading
import uuid
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .capture.device_address import InvalidAddress, canonical_address, claimed_address
from .capture.pendant_handoff import (
    PendantHandoffGate as _BasePendantHandoffGate,
    supervisor_handoff_quiesced,
    switch_blocked_from_app,
)
from .capture.pendant_registry import forget_paired, list_paired, switch_active_pendant


class PendantError(ValueError):
    """Refusal from a ``device.pendants.*`` or ``device.claim.confirm`` RPC method."""


class PendantHandoffGate(_BasePendantHandoffGate):
    """``PendantHandoffGate`` bound to ``PendantError`` for RPC refusal semantics."""

    def run(self, app: Any, commit_fn: Callable[[], Any], refused_exc: type[Exception] = PendantError) -> Any:
        return super().run(app, commit_fn, refused_exc=refused_exc)


@dataclass
class PendantHooks:
    """App-process callbacks bound weakly to ``ServiceContext``."""

    restart_supervisor: Callable[[], None]
    switch_blocked_reason: Callable[[], Optional[str]]
    confirm_claim: Callable[[bool, Optional[str]], bool]
    handoff_active: Optional[Callable[[Callable[[], Any]], Any]] = None


_HOOKS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def bind(ctx, hooks: PendantHooks) -> None:
    """Bind app-process lifecycle hooks to ``ctx`` before registering services."""
    _HOOKS[ctx] = hooks


class ClaimConfirmWaiter:
    """Thread-safe bridge between the background BLE claim thread and ``device.claim.confirm``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._pending = False
        self._token: Optional[str] = None
        self._decision: Optional[bool] = None

    def arm(self) -> str:
        with self._lock:
            self._decision = None
            self._event.clear()
            self._token = uuid.uuid4().hex
            self._pending = True
            return self._token

    def clear(self) -> None:
        with self._lock:
            self._pending = False
            self._token = None
            self._event.set()

    def submit(self, confirm: bool, token: Optional[str] = None) -> bool:
        with self._lock:
            if not self._pending:
                return False
            if self._token is not None and token != self._token:
                return False
            self._decision = bool(confirm)
            self._pending = False
            self._token = None
            self._event.set()
            return True

    def wait(self, timeout_s: float) -> Optional[bool]:
        self._event.wait(timeout=max(0.0, float(timeout_s)))
        with self._lock:
            decision = self._decision
            self._pending = False
            self._token = None
            return decision


def handlers(ctx) -> dict[str, Callable[[Any], dict[str, Any]]]:
    """Service list entry point: strictly ``handlers(ctx)`` per ``services.py`` contract."""

    def list_pendants(_params: Any) -> dict[str, Any]:
        conn = ctx.conn()
        try:
            return {
                "pendants": list_paired(conn),
                "active_id": claimed_address(conn),
            }
        finally:
            conn.close()

    def switch_pendant(params: Any) -> dict[str, Any]:
        if not isinstance(params, dict) or not isinstance(params.get("device_id"), str) or not params["device_id"].strip():
            raise PendantError("device_id must be a non-empty string")
        hooks = _HOOKS.get(ctx)
        if hooks is None:
            raise PendantError("switch wearables in the desktop app")
        blocked = hooks.switch_blocked_reason()
        if blocked:
            raise PendantError(blocked)
        try:
            target = canonical_address(params["device_id"])
        except InvalidAddress as exc:
            raise PendantError(str(exc)) from exc

        def _commit_switch() -> dict[str, Any]:
            conn = ctx.conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if hooks is not None:
                        blocked_now = hooks.switch_blocked_reason()
                        if blocked_now:
                            raise PendantError(blocked_now)
                    switched = switch_active_pendant(conn, target)
                    pendants = list_paired(conn)
                    conn.commit()
                except PendantError:
                    conn.rollback()
                    raise
                except ValueError as exc:
                    conn.rollback()
                    raise PendantError(str(exc)) from exc
                except Exception:
                    conn.rollback()
                    raise
            finally:
                conn.close()
            return {"switched": True, "active_id": switched["address"], "pendants": pendants}

        if hooks.handoff_active is None:
            raise PendantError("switch wearables in the desktop app")
        return hooks.handoff_active(_commit_switch)

    def forget_pendant(params: Any) -> dict[str, Any]:
        if not isinstance(params, dict) or not isinstance(params.get("device_id"), str) or not params["device_id"].strip():
            raise PendantError("device_id must be a non-empty string")
        hooks = _HOOKS.get(ctx)
        if hooks is None:
            raise PendantError("forget wearables in the desktop app")
        blocked = hooks.switch_blocked_reason()
        if blocked:
            raise PendantError(blocked)
        try:
            target = canonical_address(params["device_id"])
        except InvalidAddress as exc:
            raise PendantError(str(exc)) from exc

        conn_check = ctx.conn()
        try:
            targets_active = claimed_address(conn_check) == target
        finally:
            conn_check.close()

        def _commit_forget() -> tuple[bool, dict[str, Any]]:
            conn = ctx.conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if hooks is not None:
                        blocked_now = hooks.switch_blocked_reason()
                        if blocked_now:
                            raise PendantError(blocked_now)
                    was_active = claimed_address(conn) == target
                    if was_active and not targets_active:
                        raise PendantError("active wearable changed; try again")
                    existed = forget_paired(conn, target)
                    pendants = list_paired(conn)
                    active_id = claimed_address(conn)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            finally:
                conn.close()
            return was_active, {"forgotten": existed, "active_id": active_id, "pendants": pendants}

        if targets_active:
            if hooks.handoff_active is None:
                raise PendantError("forget the active wearable in the desktop app")
            _was_active, res = hooks.handoff_active(_commit_forget)
            return res
        _was_active, res = _commit_forget()
        return res

    def confirm_claim(params: Any) -> dict[str, Any]:
        if not isinstance(params, dict) or type(params.get("confirm")) is not bool:
            raise PendantError("confirm must be true or false")
        token = params.get("token")
        if token is not None and not isinstance(token, str):
            raise PendantError("token must be a string")
        hooks = _HOOKS.get(ctx)
        if hooks is None:
            raise PendantError("no pairing confirmation is waiting right now")
        accepted = hooks.confirm_claim(params["confirm"], token)
        if not accepted:
            raise PendantError("no pairing confirmation is waiting right now")
        return {"accepted": True, "confirm": params["confirm"]}

    return {
        "device.pendants.list": list_pendants,
        "device.pendants.switch": switch_pendant,
        "device.pendants.forget": forget_pendant,
        "device.claim.confirm": confirm_claim,
    }


__all__ = [
    "ClaimConfirmWaiter",
    "PendantError",
    "PendantHandoffGate",
    "PendantHooks",
    "bind",
    "handlers",
    "supervisor_handoff_quiesced",
    "switch_blocked_from_app",
]

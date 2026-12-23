"""Desktop RPC surface for recognising a second Omi (D48: recognise only).

Kept out of ``app_service`` so that file does not grow: ``AppService`` builds one of
these, registers its handlers, and merges ``snapshot`` into the status it pushes.

THE FLOW. ``device.recognise.scan`` lists Omis in range other than the claimed one, by
address and signal (every unit advertises "Omi", so the person picks). ``.check`` runs
the read-only check on one address and stores it; the same call re-checks a device that
is already recognised. ``.forget`` removes one. ``.dismiss`` clears the progress line.

ONE GUARD. ``handlers`` is the only way in, and it wraps every handler in
``guarded_handlers``: the desktop-app, consent and pairing checks (``blocked_reason``) run
before any of them, forget and dismiss included. A handler added to that table is guarded by
being in it. The Empty pendant service (``empty_service``) registers its handlers through the
same function (M2DTN-3).

ONE RADIO. A scan, a check and an Empty pendant run on a recognised device each hold the
app process's ``Radio`` while they use Bluetooth, so only one runs at a time.

WHAT IT LEAVES ALONE. It never stops or restarts the supervisor and never writes the
claim: the paired pendant keeps capturing and draining throughout. It refuses to run while a claim
is in progress, and ``AppService._claim`` refuses while this is busy, because both use
the radio and a claim stops the supervisor.

Scans and checks take seconds, so they run on a background thread (``runner``) and the
progress lives in ``state``, which reaches the UI through the status snapshot.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable, Optional

from .capture import device_registry, recognise
from .capture.device_address import InvalidAddress, canonical_address, claimed_address


class RecognitionRefused(ValueError):
    """The request cannot run now; the message says why."""


def guarded_handlers(table: dict, blocked_reason: Callable[[], Optional[str]]) -> dict:
    """``table``'s handlers, each refused (``RecognitionRefused``) while ``blocked_reason``
    gives a reason: the one guard of every device RPC the app process serves itself."""
    def guard(handler: Callable[[Any], dict]) -> Callable[[Any], dict]:
        def call(params) -> dict:
            reason = blocked_reason()
            if reason:
                raise RecognitionRefused(reason)
            return handler(params)
        return call
    return {name: guard(handler) for name, handler in table.items()}


class Radio:
    """The app process's Bluetooth radio: one user at a time (a recognise scan or check, or
    an Empty pendant run on a recognised device). ``holder`` names the one using it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holder: Optional[str] = None

    @property
    def holder(self) -> Optional[str]:
        return self._holder

    def take(self, holder: str) -> bool:
        with self._lock:
            if self._holder is not None:
                return False
            self._holder = holder
            return True

    def give_back(self, holder: str) -> None:
        with self._lock:
            if self._holder == holder:
                self._holder = None


def _address(params) -> str:
    """The canonical address an RPC call names; anything else is refused."""
    try:
        return canonical_address(params.get("address") if isinstance(params, dict) else None)
    except InvalidAddress as exc:
        raise RecognitionRefused("a valid device address is required") from exc


def _thread_runner(work: Callable[[], None]) -> None:  # pragma: no cover - real thread
    threading.Thread(target=work, name="recognise", daemon=True).start()


class RecognitionService:
    def __init__(
        self,
        conn_factory: Callable[[], Any],
        *,
        blocked_reason: Callable[[], Optional[str]],
        radio: Optional[Radio] = None,
        runner: Callable[[Callable[[], None]], None] = _thread_runner,
        scanner: Optional[Callable[..., Any]] = None,
        client_factory: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._conn_factory = conn_factory
        self._blocked_reason = blocked_reason
        self._runner = runner
        self._scanner = scanner
        self._client_factory = client_factory
        self.radio = radio if radio is not None else Radio()
        self._busy = False                 # this service's scan or check holds the radio
        self._names: dict[str, str] = {}
        self._state: dict = {"phase": "idle"}

    @property
    def busy(self) -> bool:
        """A scan or check is running (an Empty pendant run holds the radio, not this)."""
        return self._busy

    def handlers(self) -> dict:
        return guarded_handlers({
            "device.recognise.scan": self._scan,
            "device.recognise.check": self._check,
            "device.recognise.forget": self._forget,
            "device.recognise.dismiss": self._dismiss,
        }, self._blocked_reason)

    def memory_state(self) -> tuple:
        """What ``snapshot`` and the Empty pendant row take from memory (``app_monitor``)."""
        return repr(self._state), self.radio.holder

    def snapshot(self, conn) -> dict:
        return {"recognised_devices": device_registry.list_recognised(conn),
                "recognition": dict(self._state)}

    # -- handlers --------------------------------------------------------------

    def _scan(self, _params) -> dict:
        self._start({"phase": "scanning"}, self._scan_work)
        return {"started": True}

    def _check(self, params) -> dict:
        address = _address(params)
        self._start({"phase": "checking", "address": address},
                    lambda: self._check_work(address))
        return {"started": True}

    def _forget(self, params) -> dict:
        address = _address(params)
        if self.radio.holder is not None:
            raise RecognitionRefused("wait for the current device check to finish")
        conn = self._conn_factory()
        try:
            forgotten = device_registry.forget_device(conn, address)
        finally:
            conn.close()
        return {"forgotten": forgotten}

    def _dismiss(self, _params) -> dict:
        if not self.busy:
            self._state = {"phase": "idle"}
        return {"ok": True}

    # -- work ------------------------------------------------------------------

    def _start(self, state: dict, work: Callable[[], None]) -> None:
        if not self.radio.take("recognise"):
            raise RecognitionRefused("a device check is already running" if self.busy else
                                     "wait for Empty pendant to finish")
        self._busy = True
        self._state = state

        def run() -> None:
            try:
                work()
            except Exception as exc:  # noqa: BLE001 - always end in a visible state
                self._state = {**self._state, "phase": "failed",
                               "message": f"{type(exc).__name__}: {exc}"}
            finally:
                self._busy = False
                self.radio.give_back("recognise")

        self._runner(run)

    def _scan_work(self) -> None:
        conn = self._conn_factory()
        try:
            found = asyncio.run(recognise.scan_second_devices(conn, scanner=self._scanner))
        finally:
            conn.close()
        self._names.update({c.address: c.name for c in found})
        if not found:
            self._state = {"phase": "failed", "reason": "not_found",
                           "message": "no other Omi found in range"}
            return
        self._state = {"phase": "choose", "candidates": [
            {"address": c.address, "name": c.name, "rssi": c.rssi} for c in found]}

    def _check_work(self, address: str) -> None:
        conn = self._conn_factory()
        try:
            known = {d["address"]: d["name"] for d in device_registry.list_recognised(conn)}
            name = self._names.get(address) or known.get(address) or "Omi"
            try:
                result = asyncio.run(recognise.check_device(
                    address, client_factory=self._client_factory,
                    claimed_address=claimed_address(conn), name=name))
            except recognise.RecogniseError as exc:
                device_registry.record_check_failure(conn, address, str(exc))
                self._state = {"phase": "failed", "address": address,
                               "reason": "check_failed", "message": str(exc)}
                return
            device_registry.save_recognition(conn, result)
        finally:
            conn.close()
        self._state = {"phase": "recognised", "address": address}

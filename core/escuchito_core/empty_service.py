"""Desktop RPC surface for Empty pendant, in Settings > Device (design rulings D52, D58, C12).

Kept out of ``app_service``, which may grow by a few lines of wiring only: ``AppService``
builds one of these, registers its handlers and merges ``snapshot`` into its status.

TWO ROUTES, ONE RULE. Both delete through ``StorageSync.delete_index_zero``, behind the
firmware gate, run by ``empty_driver``:

  - The paired device (whatever the claim names): ``device.empty.start``
    checks the person's confirmation against the status the app shows and enqueues one
    ``empty_pendant`` row, the only place that kind is ever enqueued. The supervisor runs it
    on the link it already holds (``SyncOrchestrator.request_empty``); this process never
    opens a second link to the paired device.
  - A recognised device (``device_registry``): run here, in the app process, as the
    recognise check runs. ``device.empty.prepare`` connects its own client, reads the
    identity fresh (never the registry's reading), passes the gate, sends the one LIST
    probe, reads the count and holds the link for ``EMPTY_PREPARE_HOLD_S`` with a random
    link token; ``device.empty.confirm`` with that token starts the run on that link. Any
    other token, a late confirm, a cancel or a dropped link ends the hold with no delete,
    and the client is disconnected. It refuses the claimed address in any case, never
    enqueues a command, never writes ``device.*``, never stops the supervisor.

ONE GUARD, ONE RADIO. ``handlers`` go through ``recognition_service.guarded_handlers``, the
same guard as the recognise RPCs; a recognised run holds the same ``Radio`` as a recognise
scan or check, so one runs at a time; and ``AppService._claim`` refuses while ``active``.

Every reason this sends the app is a code; the app words it in English and Spanish.
"""
from __future__ import annotations

import asyncio
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from . import commands
from .capture import device_registry
from .capture._log import get
from .capture.device_address import InvalidAddress, canonical_address, claimed_address, same_address
from .capture.device_sync import empty_run as er
from .capture.device_sync.empty_driver import EmptyRunDriver
from .capture.device_sync.empty_eligibility import EmptyFacts, empty_refusal
from .capture.device_sync.firmware_gate import refusal_code, storage_refusal
from .capture.device_sync.orchestrator import EMPTY_CONFIRM_TTL_S, M_EMPTY_STATUS
from .capture.device_sync.storage_sync import (
    ListShapeRefused, ProtocolEraError, StorageNotReadyError, StorageSync)
from .capture import identity
from .recognition_service import Radio, RecognitionRefused, guarded_handlers

log = get("empty_service")

# How long a prepared recognised link waits for the person's confirm (ruling 4).
EMPTY_PREPARE_HOLD_S = 60.0
# The outer bound on a recognised connect; bleak's own timeout (20 s) fires first.
CONNECT_TIMEOUT_S = 25.0
DISCONNECT_TIMEOUT_S = 5.0
# A paired run is "contact lost" when its status has not been published for this long; the
# supervisor publishes a live run's at least every ``EMPTY_STATUS_HEARTBEAT_S`` (15 s).
STATUS_STALE_S = 60.0
# A paired request the supervisor never answered is given up after this.
START_ANSWER_S = EMPTY_CONFIRM_TTL_S + 30.0

ACTIVE = ("starting", "running", "stopping")
_RUN_FIELDS = ("state", "outcome", "reason", "advice", "reply", "deleted", "remaining",
               "first_count", "delete_unanswered", "started_at", "ended_at", "updated_at")


def _refused(reason: str) -> dict:
    return {"started": False, "reason": reason}


def _paired_active(run: Optional[dict], snap: dict) -> bool:
    """Whether the paired run holds every gate: until it ends, unless the supervisor is down.

    Staleness alone never lifts a gate (MEPCR-01, coordinator ruling C13): a run whose status
    is late may still be deleting. Only a stopped supervisor, whose run stopped with it, does.
    """
    return bool(run and run["state"] in ACTIVE and (snap.get("processes") or {}).get("supervisor"))


def _address(params) -> str:
    try:
        return canonical_address(params.get("address") if isinstance(params, dict) else None)
    except InvalidAddress as exc:
        raise RecognitionRefused("a valid device address is required") from exc


def _iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _thread_runner(work: Callable[[], None]) -> None:  # pragma: no cover - real thread
    threading.Thread(target=work, name="empty-device", daemon=True).start()


def _default_client_factory(address: str, on_disconnect) -> Any:  # pragma: no cover - real Bluetooth
    from bleak import BleakClient  # local import: no bleak at module import time
    from .capture.recognise import DEFAULT_CONNECT_TIMEOUT_S
    return BleakClient(address, disconnected_callback=on_disconnect,
                       timeout=DEFAULT_CONNECT_TIMEOUT_S)


async def _first(*events: asyncio.Event, timeout: float) -> None:
    waits = [asyncio.ensure_future(event.wait()) for event in events]
    try:
        await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()


class EmptyPendantService:
    def __init__(self, conn_factory: Callable[[], Any], *,
                 blocked_reason: Callable[[], Optional[str]], radio: Radio,
                 status: Callable[[], dict], claiming: Callable[[], bool], staging_dir,
                 runner: Callable[[Callable[[], None]], None] = _thread_runner,
                 client_factory: Optional[Callable[[str, Any], Any]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._conn_factory = conn_factory
        self._blocked_reason = blocked_reason
        self._radio = radio
        self._status = status
        self._claiming = claiming
        self._staging_dir = staging_dir
        self._runner = runner
        self._client_factory = client_factory or _default_client_factory
        self._clock = clock
        # The recognised session: its state for the app, and while it runs, its loop and
        # the events the RPC threads signal it with.
        self._session: dict = {"phase": "idle"}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._signals: Optional[dict] = None
        self._driver: Optional[EmptyRunDriver] = None
        # The paired route: the last request this app made, and when the person dismissed.
        self._paired_request: Optional[dict] = None
        self._paired_dismissed_at = 0.0

    def handlers(self) -> dict:
        return guarded_handlers({
            "device.empty.start": self._start,
            "device.empty.prepare": self._prepare,
            "device.empty.confirm": self._confirm,
            "device.empty.cancel": self._cancel,
            "device.empty.dismiss": self._dismiss,
        }, self._blocked_reason)

    @property
    def active(self) -> bool:
        """A run (or a recognised hold) is under way on either route."""
        if self._radio.holder == "empty":
            return True
        snap = self._status()
        return _paired_active(((snap.get("empty") or {}).get("paired") or {}).get("run"), snap)

    # -- the status snapshot --------------------------------------------------------

    def memory_state(self) -> tuple:
        """What ``snapshot`` takes from this service's memory (``app_monitor``)."""
        return repr(self._session), repr(self._paired_request), self._paired_dismissed_at

    def snapshot(self, conn, snap: dict) -> dict:
        paired = self._paired_row(conn, snap)
        paired_active = _paired_active(paired and paired["run"], snap)
        recognised = {}
        for device in snap.get("recognised_devices") or []:
            found = identity.from_stored(device.get("check"))
            facts = EmptyFacts(claiming=self._claiming(),
                               run_active=self._radio.holder == "empty" or paired_active,
                               busy=self._radio.holder == "recognise",
                               firmware_ok=found is not None and storage_refusal(found) is None,
                               needs_count=False)
            recognised[device["address"]] = {"reason": empty_refusal(facts)}
        return {"empty": {"paired": paired, "recognised": recognised,
                          "session": dict(self._session)}}

    @staticmethod
    def _paired_status(conn) -> dict:
        import json
        row = conn.execute("SELECT value FROM meta WHERE key=?", (M_EMPTY_STATUS,)).fetchone()
        try:
            value = json.loads(row[0]) if row else {}
        except (TypeError, ValueError):
            value = {}
        return value if isinstance(value, dict) else {}

    def _paired_row(self, conn, snap: dict) -> Optional[dict]:
        device = snap.get("device") or {}
        if not device.get("claimed"):
            return None
        try:
            address = canonical_address(device.get("id"))
        except InvalidAddress:
            return None
        status = self._paired_status(conn)
        run = self._paired_run(conn, status)
        count = None if device.get("storage_stale", True) else device.get("storage_files")
        live = bool(status.get("link")) and same_address(status.get("device"), address)
        facts = EmptyFacts(
            supervisor_up=bool((snap.get("processes") or {}).get("supervisor")),
            claiming=self._claiming(),
            run_active=self._radio.holder == "empty" or _paired_active(run, snap),
            busy=self._radio.holder == "recognise",
            connected=device.get("presence") in ("connected", "standby", "capturing"),
            link_blocked=status.get("blocked") if live else "not_connected",
            count=count)
        drained = conn.execute(
            "SELECT value FROM meta WHERE key='device.last_drain_ok_at'").fetchone()
        try:
            last_import = _iso(float(drained[0])) if drained else None
        except (TypeError, ValueError):
            last_import = None
        return {"address": address, "short_id": address[:8], "name": device.get("name"),
                "count": count, "count_read_at": device.get("storage_updated_at"),
                "last_import_at": last_import, "link": status.get("link") if live else None,
                "reason": empty_refusal(facts), "run": run}

    def _paired_run(self, conn, status: dict) -> Optional[dict]:
        """The paired run (or refusal) to show, the app's own unanswered request first."""
        now = self._clock()
        request = self._paired_request
        if request is not None:
            row = conn.execute("SELECT done_at, result FROM commands WHERE id=?",
                               (request["command_id"],)).fetchone()
            result = (row["result"] or "") if row is not None else ""
            if row is not None and row["done_at"] and not result.startswith("ok"):
                code = result[len("failed: "):] if result.startswith("failed: ") else "not_started"
                return {"state": "refused", "reason": code, "stale": False}
            answered = max(status.get("requested_at") or 0, status.get("started_at") or 0)
            if answered < request["confirmed_at"]:
                if now - request["confirmed_at"] > START_ANSWER_S:
                    return {"state": "refused", "reason": "not_started", "stale": False}
                return {"state": "starting", "stale": False}
        state = status.get("state")
        if state in (None, "idle"):
            return None
        if state in ("ended", "refused"):
            ended = status.get("ended_at") or status.get("requested_at") or 0
            if ended <= self._paired_dismissed_at:
                return None
        view = {key: status.get(key) for key in _RUN_FIELDS}
        view["stale"] = state in ACTIVE and now - (status.get("updated_at") or 0) > STATUS_STALE_S
        return view

    # -- the paired route -----------------------------------------------------------

    def _start(self, params) -> dict:
        """The person confirmed Empty pendant for the paired device: enqueue the row."""
        address = _address(params)
        values = params if isinstance(params, dict) else {}
        row = ((self._status().get("empty") or {}).get("paired"))
        if row is None or not same_address(address, row["address"]):
            return _refused("device_changed")
        if row["reason"]:
            return _refused(row["reason"])
        link, count = values.get("link"), values.get("count")
        if not isinstance(link, str) or link != row["link"]:
            return _refused("link_changed")
        if type(count) is not int or count != row["count"]:
            return _refused("count_changed")     # not the count the confirmation showed
        confirmed_at = self._clock()
        conn = self._conn_factory()
        try:
            ident = commands.enqueue(conn, "empty_pendant", {
                "address": row["address"], "link": link, "count": count,
                "confirmed_at": confirmed_at})
        finally:
            conn.close()
        self._paired_request = {"command_id": ident, "confirmed_at": confirmed_at}
        log.info("Empty pendant confirmed for the paired device %s (%d recordings); command %d",
                 row["address"], count, ident)
        return {"started": True, "command_id": ident}

    # -- the recognised route -------------------------------------------------------

    def _prepare(self, params) -> dict:
        address = _address(params)
        conn = self._conn_factory()
        try:
            if same_address(address, claimed_address(conn)):
                return _refused("paired_device")
            known = {d["address"]: d for d in device_registry.list_recognised(conn)}
        finally:
            conn.close()
        if address not in known:
            return _refused("not_recognised")
        reason = (((self._status().get("empty") or {}).get("recognised") or {})
                  .get(address) or {}).get("reason")
        if reason:
            return _refused(reason)
        if not self._radio.take("empty"):
            return _refused("busy" if self._radio.holder == "recognise" else "run_active")
        name = known[address].get("name") or "Omi"
        self._session = {"phase": "connecting", "address": address, "name": name,
                         "short_id": address[:8]}

        def work() -> None:
            try:
                asyncio.run(self._session_main(address, name))
            except Exception:  # noqa: BLE001 - always end in a visible state
                log.exception("Empty pendant session on %s failed", address)
                if self._session.get("phase") in ("connecting", "confirm"):
                    self._fail(address, name, "connect_failed")
            finally:
                self._loop, self._signals, self._driver = None, None, None
                self._radio.give_back("empty")

        self._runner(work)
        return {"started": True}

    def _confirm(self, params) -> dict:
        address = _address(params)
        link = params.get("link") if isinstance(params, dict) else None
        session, loop, signals = self._session, self._loop, self._signals
        if not same_address(address, session.get("address")):
            return _refused("no_prepared_link")
        if session.get("phase") != "confirm" or loop is None or signals is None:
            return _refused(session.get("reason") or "no_prepared_link")
        if link != session.get("link"):
            self._signal(loop, signals, "link_changed")       # any other token ends the hold
            return _refused("link_changed")
        if self._clock() > session["expires_at"]:
            return _refused("confirmation_expired")
        if not self._signal(loop, signals, None):
            return _refused("confirmation_expired")
        return {"started": True}

    def _cancel(self, params) -> dict:
        address = _address(params)
        conn = self._conn_factory()
        try:
            if same_address(address, claimed_address(conn)):
                commands.enqueue(conn, "empty_pendant_cancel", {"address": address})
                return {"ok": True}
        finally:
            conn.close()
        session, loop, signals, driver = self._session, self._loop, self._signals, self._driver
        if not same_address(address, session.get("address")) or loop is None:
            return {"ok": False, "reason": "no_run"}
        try:
            if driver is not None:
                loop.call_soon_threadsafe(driver.cancel)
            elif signals is not None:
                self._signal(loop, signals, "cancelled")
        except RuntimeError:
            return {"ok": False, "reason": "no_run"}
        return {"ok": True}

    def _dismiss(self, _params) -> dict:
        if self._session.get("phase") in ("ended", "failed"):
            self._session = {"phase": "idle"}
        self._paired_dismissed_at = self._clock()
        self._paired_request = None
        return {"ok": True}

    @staticmethod
    def _signal(loop, signals: dict, why: Optional[str]) -> bool:
        """Wake the session: ``why`` None is the confirm; anything else ends the hold."""
        def wake() -> None:
            if why is None:
                signals["go"].set()
            else:
                signals.setdefault("why", why)
                signals["stop"].set()
        try:
            loop.call_soon_threadsafe(wake)
            return True
        except RuntimeError:
            return False

    def _fail(self, address: str, name: str, reason: str) -> None:
        log.info("Empty pendant on %s did not start: %s", address, reason)
        self._session = {"phase": "failed", "address": address, "name": name,
                         "short_id": address[:8], "reason": reason}

    async def _session_main(self, address: str, name: str) -> None:
        loop = asyncio.get_running_loop()
        go, stop, lost = asyncio.Event(), asyncio.Event(), asyncio.Event()
        signals = {"go": go, "stop": stop}
        up = {"link": False}
        token = secrets.token_hex(8)

        def on_disconnect(_client=None) -> None:
            up["link"] = False
            loop.call_soon_threadsafe(lost.set)

        self._loop, self._signals = loop, signals
        client = self._client_factory(address, on_disconnect)
        try:
            try:
                await asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - reported, nothing was touched
                log.warning("Empty pendant: connect to %s failed: %s: %s",
                            address, type(exc).__name__, exc)
                return self._fail(address, name, "connect_failed")
            up["link"] = True
            reason = await self._probe(client, address, name, up, signals)
            if isinstance(reason, str):
                return self._fail(address, name, reason)
            sync, count = reason
            self._session = {"phase": "confirm", "address": address, "name": name,
                             "short_id": address[:8], "count": count,
                             "read_at": _iso(self._clock()), "link": token,
                             "expires_at": self._clock() + EMPTY_PREPARE_HOLD_S}
            await _first(go, stop, lost, timeout=EMPTY_PREPARE_HOLD_S)
            if not go.is_set() or lost.is_set() or not up["link"]:
                why = ("link_lost" if lost.is_set() or not up["link"] else
                       signals.get("why") or "confirmation_expired")
                return self._fail(address, name, why)
            await self._run(sync, address, name, token, lost)
        finally:
            up["link"] = False
            try:
                await asyncio.wait_for(client.disconnect(), timeout=DISCONNECT_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - teardown must not hide the outcome
                log.warning("Empty pendant: disconnect from %s raised: %s", address, exc)

    async def _probe(self, client, address: str, name: str, up: dict, signals: dict):
        """The fresh identity, the gate, the one LIST probe and the count; a code if not."""
        try:
            found = await identity.read_identity(client, address=address, name=name,
                                                 timeout=identity.READ_TIMEOUT_S,
                                                 manufacturer=True)
        except Exception:  # noqa: BLE001 - not identified: the gate cannot pass it
            return "identity_unread"
        refusal = storage_refusal(found)
        if refusal is not None:
            log.warning("Empty pendant refused for %s: %s", address, refusal)
            return "identity_unread" if refusal_code(found) == "identity_unread" else "refused_firmware"
        if signals["stop"].is_set():
            return signals.get("why") or "cancelled"
        sync = StorageSync(client, self._staging_dir,
                           identity=lambda: found if up["link"] else None, list_retries=1)
        try:
            await sync.list_files()         # Hub plan rule R1: a refused shape refuses the device
        except ListShapeRefused:
            return "refused_shape"
        except ProtocolEraError:
            return "refused_firmware"
        except StorageNotReadyError:
            return "preparing"
        except Exception as exc:  # noqa: BLE001 - no authoritative answer: nothing more
            log.warning("Empty pendant: LIST probe on %s failed: %s: %s",
                        address, type(exc).__name__, exc)
            return "probe_failed"
        try:
            _used, count = await asyncio.wait_for(sync.read_status(), timeout=er.STATUS_DEADLINE_S)
        except Exception:  # noqa: BLE001
            return "probe_failed"
        if signals["stop"].is_set():
            return signals.get("why") or "cancelled"
        reason = empty_refusal(EmptyFacts(count=count))
        return reason if reason is not None else (sync, count)

    async def _run(self, sync, address: str, name: str, token: str, lost: asyncio.Event) -> None:
        driver = EmptyRunDriver(sync, er.EmptyConfirmation(address, token), route="recognised",
                                address=address,
                                on_status=lambda status: self._on_status(address, name, status))
        self._driver = driver

        async def watch() -> None:
            await lost.wait()
            driver.link_lost()          # the run never reconnects
        watcher = asyncio.ensure_future(watch())
        try:
            final = await driver.run()
        finally:
            watcher.cancel()
            self._driver = None
        self._record(address, final)

    def _on_status(self, address: str, name: str, status: er.EmptyStatus) -> None:
        self._session = {**status.to_dict(), "phase": status.state, "address": address,
                         "name": name, "short_id": address[:8]}

    def _record(self, address: str, status: er.EmptyStatus) -> None:
        import json
        row = {"route": "recognised", "address": address, "outcome": status.outcome,
               "deleted": status.deleted, "remaining": status.remaining,
               "started_at": status.started_at, "ended_at": status.ended_at}
        try:
            conn = self._conn_factory()
            try:
                conn.execute("INSERT INTO events(kind,payload,created_at) VALUES "
                             "('device_emptied',?,datetime('now'))", (json.dumps(row),))
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - the log line is the record of last resort
            log.warning("could not record the Empty pendant run in events", exc_info=True)

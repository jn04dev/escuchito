"""Production ``BleLink`` adapter: the single BleakClient owned by StandbyManager (B1).

StandbyManager owns one BleakClient while in range; drain, button, and haptics riders share
it through announce hooks (no handoff: CV1 stops advertising while connected and drops ~1.3 s
post-connect MTU frames). Reuses protocol.py (L1), FR-2 codec refusal, FR-1 priming read,
identity reader, and StorageSync.read_status (L7).
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Optional

from . import protocol
from ._log import get
from .device_address import same_address
from .device_sync.storage_sync import StorageSync
from .identity import read_identity, read_string
from .source import DeviceInfo

log = get("capture.omi_link")

# The two Device Information strings the storage firmware gate requires (firmware_gate.py).
# A failed read of either refuses storage for the whole connection, so one that fails at
# connect is read again: IDENTITY_TRIES in all, IDENTITY_RETRY_DELAY_S apart. Still unread
# after that, the gate refuses (fail closed).
#
# IDENTITY_READ_TIMEOUT_S bounds every read connect() makes and every re-read: connect()
# runs before standby announces the link, so a read the device never answers would
# otherwise hold capture and imports for ever (M2DFGADV-1). An unanswered string is None,
# as a failed one is; an unanswered codec read is a failed connect attempt.
_GATE_STRINGS = (
    ("firmware_revision", protocol.FIRMWARE_REV_CHAR),
    ("model_number", protocol.MODEL_NUMBER_CHAR),
)
IDENTITY_TRIES = 3
IDENTITY_RETRY_DELAY_S = 1.0
IDENTITY_READ_TIMEOUT_S = 5.0


class BleakOmiLink:
    """A bleak-backed implementation of ``standby.BleLink``.

    Lifetime: one adapter instance per connection attempt. ``StandbyManager``'s
    ``link_factory`` builds a fresh one for every attempt and abandons the object (never
    reuses it) when a link is torn down or wedged, so no state has to survive a reconnect.

    ``client`` exposes the raw ``BleakClient`` for the riders. It is deliberately a plain
    attribute rather than part of the ``BleLink`` Protocol: standby itself must stay free
    of any bleak knowledge (that is what makes its whole FSM unit-testable with no
    Bluetooth stack), so the raw handle is resolved by the device runtime at announce
    time, not by the manager.
    """

    audio_char: str = protocol.AUDIO_CHAR
    rtc_read_char: str = "19b10032-e8f2-537e-4f6c-d104768a1214"

    def __init__(
        self,
        staging_dir: Path | str,
        *,
        address: Optional[str] = None,
        name_hints: tuple[str, ...] = ("omi", "friend"),
        scan_timeout: float = 15.0,
        scanner: Optional[Callable[..., Any]] = None,
        client_factory: Optional[Callable[..., Any]] = None,
        status_reader_factory: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        # StorageSync takes a staging dir for its pull paths; read_status never writes
        # there. It is passed so the status reader is the REAL StorageSync rather than a
        # stripped-down copy of its parser.
        self._staging_dir = Path(staging_dir)
        # The claimed per-OS device identifier (task 22 / B2 persists it to meta; FR-7).
        # None means "not claimed yet": fall back to service-UUID / name-hint matching,
        # which is what the Phase-0 spike and V1 used. This adapter never PERSISTS the
        # identifier -- CoreBluetooth UUIDs are machine-local and SAT-1 forbids sinks
        # storing them; it only consumes one it is handed.
        self._address = address
        self._name_hints = tuple(h.lower() for h in name_hints)
        self._scan_timeout = scan_timeout
        # Seams so the adapter is testable with no Bluetooth stack present, in the same
        # style as SyncOrchestrator's storage_sync_factory / rtc_fn.
        self._scanner = scanner
        self._client_factory = client_factory
        self._status_reader_factory = status_reader_factory or self._default_status_reader

        # Assigned by StandbyManager BEFORE connect(); invoked with no arguments on a
        # spontaneous drop. Read at call time (never captured at construction), so the
        # manager's assignment order is not load-bearing here.
        self.on_disconnect: Optional[Callable[[], None]] = None

        self.client: Any = None
        self.device_info: Optional[DeviceInfo] = None
        # None, or the task re-reading a firmware or model string the connect-time read did
        # not get. ``device_info`` is final once it is done; whoever gates storage on the
        # identity waits for it. The capture link itself never does (see connect()).
        self.identity_retry: Optional[asyncio.Future] = None
        # Advertisement RSSI captured at discovery. See read_rssi for why this is not a
        # live reading.
        self.last_rssi: Optional[int] = None
        # Set when the device reported a codec we cannot decode (FR-2). Sticky for the
        # life of this adapter instance; see connect().
        self.unsupported_codec: bool = False
        # True once this attempt observed the claimed device advertising (or reused a
        # scanned handle), so standby can keep reconnect backoff short after a handshake drop.
        self.saw_device: bool = False
        self._status_reader: Any = None
        self._discovered_device: Any = None
        self._discovered_rssi: Optional[int] = None

    def use_discovered(self, device: Any, *, rssi: Optional[int] = None) -> None:
        """Seed a BLEDevice from a prior scan so connect() skips a redundant rescan."""
        if device is None:
            return
        if self._address is not None and not same_address(
            getattr(device, "address", None), self._address
        ):
            return
        self._discovered_device = device
        self._discovered_rssi = rssi

    # -- BleLink: connection ---------------------------------------------------

    async def connect(self) -> bool:
        """Scan (or reuse a seeded BLEDevice), connect, read identity, and enforce FR-2."""
        self.saw_device = False
        cached = self._discovered_device
        cached_rssi = self._discovered_rssi
        self._discovered_device = None
        self._discovered_rssi = None
        if cached is not None:
            self.last_rssi = cached_rssi
            self.saw_device = True
            device = cached
            client = await self._connect_device(device)
            if client is None:
                device = await self._discover()
                self.saw_device = device is not None
                if device is None:
                    return False
                client = await self._connect_device(device)
        else:
            device = await self._discover()
            if device is None:
                return False
            self.saw_device = True
            client = await self._connect_device(device)
        if client is None:
            return False

        try:
            info = await self._read_device_info(client, device)
        except Exception as e:  # noqa: BLE001 - a device that will not identify is unusable
            log.warning("device-info read failed: %s: %s", type(e).__name__, e)
            await self._safe_disconnect(client)
            return False

        if info.codec_id not in protocol.SUPPORTED_CODEC_IDS:
            self.unsupported_codec = True
            log.error(
                "unsupported codec %s (id=%d); refusing to capture (FR-2)",
                info.codec_name, info.codec_id,
            )
            await self._safe_disconnect(client)
            return False

        self.client = client
        self.device_info = info
        log.info(
            "connected name=%r codec=%s firmware=%s hardware=%s model=%s",
            info.name, info.codec_name, info.firmware_revision, info.hardware_revision,
            info.model_number,
        )
        if any(getattr(info, field) is None for field, _char in _GATE_STRINGS):
            # In the background: the link is up and capture must not wait on this.
            self.identity_retry = asyncio.ensure_future(self._retry_identity(client, info))
        return True

    async def disconnect(self) -> None:
        """Drop the link. Idempotent, and never raises: the manager calls this on teardown
        paths where an exception would replace a diagnosable state with a crash in the
        recovery path itself."""
        client = self.client
        self.client = None
        self._status_reader = None
        if self.identity_retry is not None:
            self.identity_retry.cancel()
        if client is None:
            return
        await self._safe_disconnect(client)

    # -- BleLink: audio subscription -------------------------------------------

    async def start_notify(self, char: str, callback: Callable[[str, bytes], None]) -> None:
        """Subscribe to ``char``, priming the audio characteristic first (FR-1).

        THE PRIMING READ is the cold-start workaround proven in the Phase-0 spike: a
        device woken from idle delivers no notifications until something reads the
        characteristic first (stage 1 of the spike got 0 packets until enumeration woke
        it). The read's RESULT is discarded and a failure is ignored -- the read is a
        side effect, not a query.

        WHAT IS DELIBERATELY NOT PORTED: V1's ``_subscribe_with_priming`` retried the
        prime+subscribe cycle up to five times, watching a frame queue to verify flow.
        That verification now belongs to StandbyManager's first-frame watchdog, which is
        strictly stronger (it forces a full reconnect rather than re-subscribing on a
        link that may itself be half-open), and the retry now belongs to the manager's
        bounded-exponential reconnect. Keeping a second retry loop HERE would also be
        actively harmful: start_notify is awaited under the manager's ``_subscribe_lock``
        with a hard 5 s ownership bound, so a five-attempt loop would blow that bound,
        get cancelled mid-flight, and leave the link abandoned as wedged on every cold
        start.

        The callback is adapted from bleak's ``(characteristic, bytearray)`` to the
        BleLink contract's ``(char: str, data: bytes)``.
        """
        client = self._require_client()
        if char == protocol.AUDIO_CHAR:
            try:
                await client.read_gatt_char(protocol.AUDIO_CHAR)
            except Exception as e:  # noqa: BLE001 - priming is a side effect, not a query
                log.debug("priming read failed (continuing to subscribe): %s: %s",
                          type(e).__name__, e)

        def _adapt(_sender: Any, data: bytearray) -> None:
            callback(char, bytes(data))

        await client.start_notify(char, _adapt)

    async def stop_notify(self, char: str) -> None:
        await self._require_client().stop_notify(char)

    # -- BleLink: reads --------------------------------------------------------

    async def read_gatt_char(self, char: str) -> bytes:
        return bytes(await self._require_client().read_gatt_char(char))

    async def read_rssi(self) -> Optional[int]:
        """The ADVERTISEMENT RSSI captured at discovery, not a live reading.

        CoreBluetooth exposes no post-connect RSSI read through bleak on macOS, so a
        "live" signal strength is not available to us at all. Returning the discovery
        value keeps the vitals field populated and honest about its age (it is stamped
        with ``standby.vitals_at`` like every other chip); it is a proximity hint for the
        UI, and nothing in the system makes a decision on it.
        """
        return self.last_rssi

    async def read_status(self) -> Optional[str]:
        """On-device storage as a JSON string: ``{"storage_used": B, "storage_files": N}``.

        Parsed by ``StorageSync.read_status`` (L7: never hand-roll a firmware parser that
        already exists and is proven). Returns None if the read fails, which the manager
        treats as "device omits this chip" rather than an error.

        NOTE for the storage guard (task 59 / B4): these two numbers are the guard's
        inputs, but the guard must read them from the ``device.*`` meta keys the runtime
        persists, NOT from here. The guard has to keep working when BLE is down, which is
        exactly when this method cannot be called.
        """
        client = self.client
        if client is None:
            return None
        try:
            reader = self._status_reader
            if reader is None:
                reader = self._status_reader = self._status_reader_factory(client)
            used, count = await reader.read_status()
        except Exception as e:  # noqa: BLE001 - a vitals chip is best-effort
            log.debug("status read failed: %s: %s", type(e).__name__, e)
            return None
        return json.dumps({"storage_used": int(used), "storage_files": int(count)})

    # -- internals -------------------------------------------------------------

    def _default_status_reader(self, client: Any) -> Any:
        return StorageSync(client, self._staging_dir)

    def _require_client(self) -> Any:
        client = self.client
        if client is None:
            raise RuntimeError("BLE operation attempted with no live client")
        return client

    async def _connect_device(self, device: Any) -> Any:
        try:
            client = self._make_client(device)
            await client.connect()
            return client
        except Exception as e:  # noqa: BLE001 - any connect failure is a failed attempt
            log.warning("connect failed: %s: %s", type(e).__name__, e)
            return None

    def _make_client(self, device: Any) -> Any:
        """Build the BleakClient, wiring bleak's disconnected_callback to the BleLink one.

        bleak hands the client to its callback; the BleLink contract takes no arguments.
        The adapter reads ``self.on_disconnect`` AT CALL TIME so a late assignment (or
        none at all) is safe, and swallows a raising callback: a disconnect notification
        must never propagate into bleak's internals.
        """
        def _on_bleak_disconnect(_client: Any) -> None:
            was_live = self.client is not None
            self.client = None
            self._status_reader = None
            if was_live:
                log.warning("BLE link dropped by peripheral or OS")
            cb = self.on_disconnect
            if cb is None:
                return
            try:
                cb()
            except Exception as e:  # noqa: BLE001 - a drop notification must not raise
                log.warning("on_disconnect raised: %s: %s", type(e).__name__, e)

        if self._client_factory is not None:
            return self._client_factory(device, _on_bleak_disconnect)
        from bleak import BleakClient  # local import: no bleak at module import time

        return BleakClient(device, disconnected_callback=_on_bleak_disconnect)

    async def _discover(self) -> Any:
        """Scan for the device, filtered to the claimed identifier when we have one (FR-7).

        Unclaimed, this matches the advertised service UUID or a name hint, exactly as the
        Phase-0 spike and V1 did. Claimed, ONLY the claimed address matches: a second Omi
        in the room must never be picked up silently, which is the whole point of the
        claim flow. The claim is compared in one form (``same_address``, M2DRG1C-01), so a
        claim written in another case still finds the device.
        """
        target = "claimed device %s" % self._address if self._address else "any Omi"
        log.info("scanning up to %.0fs for %s (service %s)",
                 self._scan_timeout, target, protocol.SERVICE_UUID)
        self.last_rssi = None

        def matcher(dev: Any, adv: Any) -> bool:
            if self._address is not None:
                if not same_address(getattr(dev, "address", None), self._address):
                    return False
                self.last_rssi = getattr(adv, "rssi", None)
                return True
            uuids = [u.lower() for u in (getattr(adv, "service_uuids", None) or [])]
            name = (getattr(dev, "name", None) or getattr(adv, "local_name", None) or "").lower()
            if protocol.SERVICE_UUID in uuids or any(h in name for h in self._name_hints):
                self.last_rssi = getattr(adv, "rssi", None)
                return True
            return False

        try:
            found = await self._find_device(matcher)
        except Exception as e:  # noqa: BLE001 - a scan failure is usually a permission problem
            log.error(
                "BLE scan failed: %s: %s (if this is a permission error, grant the "
                "terminal app Bluetooth access and restart it)", type(e).__name__, e,
            )
            return None
        if found is None:
            log.warning("no advertisement received for %s within %.0fs", target, self._scan_timeout)
        return found

    async def _find_device(self, matcher: Callable[[Any, Any], bool]) -> Any:
        if self._scanner is not None:
            return await self._scanner(matcher, timeout=self._scan_timeout)
        from bleak import BleakScanner  # local import: no bleak at module import time

        return await BleakScanner.find_device_by_filter(matcher, timeout=self._scan_timeout)

    async def _read_device_info(self, client: Any, device: Any) -> DeviceInfo:
        """The identity, through the one reader (``identity``), every read bounded by
        ``IDENTITY_READ_TIMEOUT_S``. The storage firmware gate needs the firmware and model
        strings; absent, it refuses storage, and ``connect`` re-reads them in the background."""
        found = await read_identity(
            client, address=str(getattr(device, "address", "")),
            name=getattr(device, "name", None) or "?", timeout=IDENTITY_READ_TIMEOUT_S)
        return found.device_info(rssi=self.last_rssi)

    @staticmethod
    async def _read_gate_str(client: Any, char: str, timeout: float,
                             errors: Optional[dict] = None) -> Optional[str]:
        """Re-read one string the firmware gate requires, by the one reader's rule; a failed
        or unanswered read is logged, then None. ``timeout`` has no default, so no caller
        can leave a read unbounded.

        ``errors`` collects the last failure per characteristic for the final ERROR line.
        """
        return await read_string(client, char, timeout=timeout, errors=errors)

    async def _retry_identity(self, client: Any, info: DeviceInfo) -> None:
        """Re-read the gate strings the connect-time read did not get (M2DADV-4).

        Runs beside the live link, never in front of it, and only reads. Publishes the
        completed ``device_info`` when it ends; a link that dropped meanwhile is left alone.
        """
        errors: dict = {}
        for _try in range(2, IDENTITY_TRIES + 1):
            await asyncio.sleep(IDENTITY_RETRY_DELAY_S)
            if self.client is not client:
                return
            for field, char in _GATE_STRINGS:
                if getattr(info, field) is None:
                    value = await self._read_gate_str(
                        client, char, IDENTITY_READ_TIMEOUT_S, errors)
                    info = replace(info, **{field: value})
            if all(getattr(info, field) is not None for field, _char in _GATE_STRINGS):
                break
        if self.client is not client:
            return
        self.device_info = info
        unread = [char for field, char in _GATE_STRINGS if getattr(info, field) is None]
        for char in unread:
            log.error(
                "identity characteristic %s gave no value in %d tries (last: %s); storage "
                "commands stay refused for this connection",
                char, IDENTITY_TRIES, errors.get(char, "unknown"))
        if not unread:
            log.info("identity read completed on a retry: firmware=%s model=%s",
                     info.firmware_revision, info.model_number)

    @staticmethod
    async def _safe_disconnect(client: Any) -> None:
        try:
            await client.disconnect()
        except Exception as e:  # noqa: BLE001 - teardown must not raise
            log.warning("disconnect raised: %s: %s", type(e).__name__, e)

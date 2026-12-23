"""Factory-reset Limitless Pendant BLE adapter, link, and DeviceRuntime orchestrator (v1.1 Phase 2B).

Connects to a factory-reset Limitless Pendant over its Zephyr BLE service
(``632de001-...``, TX ``...e002``, RX ``...e003``) and delegates non-destructive
flash WAL draining to ``limitless_drain.py`` (zero ``google.protobuf``).

IMPORTANT HARDWARE NOTICE:
Physical hardware verification on a factory-reset Limitless Pendant is required
before relying on live Limitless drain. Flash pages are drained non-destructively
(no flash erase command is sent automatically).
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from ..pipeline._timeutil import iso as _iso, now as _default_now
from .adapter import WearableCapabilities
from .limitless_drain import (
    DEFAULT_DRAIN_IDLE_TIMEOUT_S,
    LIMITLESS_SOURCE_DETAIL,
    LimitlessDrainResult,
    drain_flash_pages,
    read_last_page,
    write_last_page,
)
from .limitless_gap_spool import prune_expired_gap_spools
from .limitless_spool import cleanup_abandoned_drain_dirs
from .limitless_wire import LIMITLESS_SERVICE_UUID

log = logging.getLogger(__name__)

__all__ = [
    "BleakLimitlessLink",
    "DEFAULT_DRAIN_IDLE_TIMEOUT_S",
    "LIMITLESS_SOURCE_DETAIL",
    "LimitlessDrainOrchestrator",
    "LimitlessDrainResult",
    "LimitlessPendantAdapter",
    "drain_flash_pages",
    "read_last_page",
    "write_last_page",
]


class BleakLimitlessLink:
    """``BleLink``-compatible wrapper for a factory-reset Limitless Pendant."""

    audio_char: Optional[str] = None
    rtc_read_char: Optional[str] = None

    def __init__(
        self,
        staging_dir: Path | str,
        *,
        address: Optional[str] = None,
        scan_timeout: float = 15.0,
        scanner: Optional[Callable[..., Any]] = None,
        client_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._staging_dir = Path(staging_dir)
        self._address = address
        self._scan_timeout = scan_timeout
        self._scanner = scanner
        self._client_factory = client_factory
        self.on_disconnect: Optional[Callable[[], None]] = None
        self.client: Any = None
        self.device_info: Any = None
        self._discovered: Any = None
        self.last_rssi: Optional[int] = None

    def use_discovered(self, device: Any, *, rssi: Optional[int] = None) -> None:
        self._discovered = device
        self.last_rssi = rssi

    async def connect(self) -> bool:
        target = self._discovered or self._address
        if target is None:
            return False
        if self._client_factory is not None:
            client = self._client_factory(target, disconnected_callback=self._on_drop)
        else:
            from bleak import BleakClient

            client = BleakClient(target, disconnected_callback=self._on_drop)
        try:
            await client.connect()
        except Exception as exc:  # noqa: BLE001
            log.warning("limitless BLE connect failed: %s: %s", type(exc).__name__, exc)
            return False
        self.client = client
        return True

    def _on_drop(self, _client: Any) -> None:
        self.client = None
        if self.on_disconnect is not None:
            self.on_disconnect()

    async def disconnect(self) -> None:
        client = self.client
        self.client = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def start_notify(self, char: str, callback: Callable[[str, bytes], None]) -> None:
        if self.client is None:
            raise RuntimeError("Limitless link is not connected")
        await self.client.start_notify(char, lambda _s, data: callback(char, bytes(data)))

    async def stop_notify(self, char: str) -> None:
        if self.client is not None:
            await self.client.stop_notify(char)

    async def write_gatt_char(self, char: str, data: bytes, response: bool = False) -> None:
        if self.client is None:
            raise RuntimeError("Limitless link is not connected")
        await self.client.write_gatt_char(char, data, response=response)

    async def read_gatt_char(self, char: str) -> bytes:
        if self.client is None:
            raise RuntimeError("Limitless link is not connected")
        return bytes(await self.client.read_gatt_char(char))

    async def read_rssi(self) -> Optional[int]:
        return self.last_rssi

    async def read_status(self) -> Optional[str]:
        return None


class LimitlessDrainOrchestrator:
    """Orchestrator matching the ``DeviceRuntime`` orchestrator interface for Limitless flash-drain."""

    def __init__(self, conn: Any, staging_dir: Path, *, address: Optional[str] = None) -> None:
        self.conn = conn
        self.staging_dir = Path(staging_dir)
        self._address = address
        self._device: Any = None
        self._client: Any = None
        self._active: bool = False
        self._cancel = asyncio.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_device(self, device: Any) -> None:
        self._device = device
        addr = getattr(device, "address", None)
        if addr:
            self._address = str(addr)

    def _signal_cancel(self) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                if asyncio.get_running_loop() is loop:
                    self._cancel.set()
                else:
                    loop.call_soon_threadsafe(self._cancel.set)
                return
            except RuntimeError:
                loop.call_soon_threadsafe(self._cancel.set)
                return
        self._cancel.set()

    def set_client(self, client: Any) -> None:
        self._client = client
        if client is None:
            self._signal_cancel()

    def clear_client(self) -> None:
        self.set_client(None)

    @property
    def transfer_active(self) -> bool:
        return self._active

    def _persist_status(self, state: str, *, files_imported: int = 0, error: Optional[str] = None) -> None:
        payload = {
            "state": state,
            "files_imported": int(files_imported),
            "files_deferred": 0,
            "waiting_files": 0,
            "bytes_received": 0,
            "error": error,
            "updated_at": _iso(_default_now()),
        }
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES ('device.sync_status',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(payload),),
        )

    async def reconcile_pending(self) -> None:
        """Remove abandoned drain temp dirs and clear leftover 'syncing' status after a hard exit."""
        if self._active:
            return None
        cleanup_abandoned_drain_dirs(self.staging_dir)
        prune_expired_gap_spools(self.staging_dir)
        row = self.conn.execute("SELECT value FROM meta WHERE key='device.sync_status'").fetchone()
        if not row or not row[0]:
            return None
        try:
            data = json.loads(row[0])
        except (ValueError, TypeError):
            return None
        if isinstance(data, dict) and data.get("state") in ("syncing", "preparing"):
            self._persist_status(
                "idle",
                files_imported=int(data.get("files_imported") or 0),
                error="interrupted",
            )
        return None

    async def on_vitals_cycle(self) -> None:
        return None

    async def manual_drain(self) -> Optional[LimitlessDrainResult]:
        if self._client is None or self._active:
            return None
        self._active = True
        self._loop = asyncio.get_running_loop()
        self._cancel.clear()
        try:
            self._persist_status("syncing")
            address = self._address
            if not address:
                row = self.conn.execute("SELECT value FROM meta WHERE key='device.claimed_address'").fetchone()
                address = str(row[0]) if row and row[0] else None
            result = await drain_flash_pages(
                self._client,
                self.conn,
                self.staging_dir,
                address=address,
                cancel_event=self._cancel,
                on_progress=lambda count: self._persist_status("syncing", files_imported=count),
            )
            if result.completed:
                self._persist_status("idle", files_imported=result.recordings_ingested)
            elif self._cancel.is_set():
                self._persist_status("idle", files_imported=result.recordings_ingested, error="cancelled")
            else:
                self._persist_status("error", files_imported=result.recordings_ingested, error="drain_incomplete")
            return result
        except asyncio.CancelledError:
            try:
                self._persist_status("idle", error="cancelled")
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("limitless flash drain failed: %s: %s", type(exc).__name__, exc)
            try:
                self._persist_status("error", error=str(exc))
            except Exception:  # noqa: BLE001
                pass
            return None
        finally:
            self._active = False

    async def sync_now(self, client: Any = None) -> Optional[LimitlessDrainResult]:
        if client is not None:
            self.set_client(client)
        return await self.manual_drain()

    def request_cancel(self) -> None:
        self._signal_cancel()

    def request_empty(self, _payload: Any = None) -> str:
        return "Empty pendant is not supported for Limitless Pendant; flash drain is read-only"

    def request_empty_cancel(self) -> None:
        return None

    def shutdown(self) -> None:
        self._signal_cancel()
        self._client = None


class _LimitlessNullAssembler:
    """Conforms to ``FrameAssemblerProtocol`` for flash-drain-only Limitless Pendant."""

    def feed(self, _packet: bytes) -> list[bytes]:
        return []

    def flush(self) -> bytes | None:
        return None


class LimitlessPendantAdapter:
    """``WearableAdapter`` for factory-reset Limitless Pendant (flash-drain over BLE)."""

    adapter_id = "limitless"
    display_name = "Limitless Pendant"

    def matches_adv(self, name: str, service_uuids: Sequence[str]) -> bool:
        uuids = [str(u).lower() for u in (service_uuids or ())]
        lowered = (name or "").lower()
        return LIMITLESS_SERVICE_UUID in uuids or "limitless" in lowered

    def capabilities_for(self, _identity: Optional[Any]) -> WearableCapabilities:
        return WearableCapabilities(
            live_audio=False,
            offline_drain=True,
            buttons=False,
            haptics=False,
            rtc_sync=True,
            confirm_mode="explicit_pick",
        )

    def create_link(self, staging_dir: Path, address: str) -> BleakLimitlessLink:
        return BleakLimitlessLink(staging_dir, address=address)

    def create_assembler(self) -> _LimitlessNullAssembler:
        return _LimitlessNullAssembler()

    def create_orchestrator(self, rt_conn: Any, paths: Any, _device_runtime: Any) -> LimitlessDrainOrchestrator:
        return LimitlessDrainOrchestrator(rt_conn, paths.staging_dir)

"""Capability-aware wearable adapter seam and registry (v1.1 Phase 2A).

Decouples BLE discovery, link creation, frame assembly, and optional on-device
storage sync from hardcoded Omi CV 1 assumptions while preserving every single
invariant:

* ``firmware_gate.py`` remains strictly fail-closed (``Omi CV 1`` + ``3.0.19``)
  for destructive Omi storage commands.
* Non-CV1 Omi-protocol wearables (Omi DevKit 2, OpenGlass) run live BLE capture
  cleanly with ``offline_drain=False`` and a calm live-only capability state.
* ``meta['device.claimed_adapter']`` defaults to ``"omi"`` when absent, so 1.0.0
  stores upgrade with zero SQLite migrations.
"""
from __future__ import annotations

import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Protocol, Sequence, Tuple

from . import protocol
from .device_sync.firmware_gate import storage_refusal

M_CLAIMED_ADAPTER = "device.claimed_adapter"
DEFAULT_ADAPTER_ID = "omi"


@dataclass(frozen=True)
class WearableCapabilities:
    """What a claimed wearable supports right now."""

    live_audio: bool
    offline_drain: bool
    buttons: bool
    haptics: bool
    rtc_sync: bool
    confirm_mode: str  # "button" | "explicit_pick"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class FrameAssemblerProtocol(Protocol):
    def feed(self, packet: bytes) -> list[bytes]: ...
    def flush(self) -> bytes | None: ...


class WearableAdapter(Protocol):
    adapter_id: str
    display_name: str

    def matches_adv(self, name: str, service_uuids: Sequence[str]) -> bool: ...
    def capabilities_for(self, identity: Optional[Any]) -> WearableCapabilities: ...
    def create_link(self, staging_dir: Path, address: str) -> Any: ...
    def create_assembler(self) -> FrameAssemblerProtocol: ...
    def create_orchestrator(self, rt_conn: Any, paths: Any, device_runtime: Any) -> Any | None: ...


class OmiWearableAdapter:
    """Adapter for Omi-protocol wearables (Omi CV 1, Omi DevKit 2, OpenGlass)."""

    adapter_id = "omi"
    display_name = "Omi"
    name_hints = ("omi", "friend", "openglass")

    def matches_adv(self, name: str, service_uuids: Sequence[str]) -> bool:
        uuids = [str(u).lower() for u in (service_uuids or ())]
        lowered = (name or "").lower()
        return protocol.SERVICE_UUID in uuids or any(h in lowered for h in self.name_hints)

    def capabilities_for(self, identity: Optional[Any]) -> WearableCapabilities:
        # Strictly fail-closed: only Omi CV 1 @ 3.0.19 enables destructive storage sync.
        drain_allowed = identity is not None and storage_refusal(identity) is None
        model = str(getattr(identity, "model_number", None) or "").strip().lower() if identity is not None else ""
        name = str(getattr(identity, "name", None) or "").strip().lower() if identity is not None else ""
        recognized_button_model = "cv 1" in model or "devkit" in model
        is_openglass = "openglass" in model or (not recognized_button_model and "openglass" in name)
        return WearableCapabilities(
            live_audio=True,
            offline_drain=drain_allowed,
            buttons=not is_openglass,
            haptics=drain_allowed,
            rtc_sync=True,
            confirm_mode="explicit_pick" if is_openglass else "button",
        )

    def create_link(self, staging_dir: Path, address: str) -> Any:
        from .omi_link import BleakOmiLink

        return BleakOmiLink(staging_dir, address=address)

    def create_assembler(self) -> FrameAssemblerProtocol:
        return protocol.FrameAssembler()

    def create_orchestrator(self, rt_conn: Any, paths: Any, device_runtime: Any) -> Any:
        from .device_sync.orchestrator import SyncOrchestrator

        return SyncOrchestrator(
            rt_conn,
            paths.home / "audio",
            paths.staging_dir,
            throttle=lambda: device_runtime.drain_throttle(),
        )


_ADAPTERS: Dict[str, WearableAdapter] = {}
_BUILTINS_LOCK = threading.RLock()
_BUILTINS_LOADED = False


def _ensure_builtins() -> None:
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    with _BUILTINS_LOCK:
        if _BUILTINS_LOADED:
            return
        omi = OmiWearableAdapter()
        from .limitless_adapter import LimitlessPendantAdapter

        limitless = LimitlessPendantAdapter()
        _ADAPTERS.setdefault(omi.adapter_id, omi)
        _ADAPTERS.setdefault(limitless.adapter_id, limitless)
        _BUILTINS_LOADED = True


def register_adapter(adapter: WearableAdapter) -> None:
    with _BUILTINS_LOCK:
        _ADAPTERS[adapter.adapter_id] = adapter


def get_adapter(adapter_id: Optional[str] = None) -> WearableAdapter:
    _ensure_builtins()
    key = (adapter_id or DEFAULT_ADAPTER_ID).strip() or DEFAULT_ADAPTER_ID
    if key in _ADAPTERS:
        return _ADAPTERS[key]
    return _ADAPTERS[DEFAULT_ADAPTER_ID]


def list_adapters() -> Tuple[WearableAdapter, ...]:
    _ensure_builtins()
    return tuple(_ADAPTERS.values())


def match_adapter(name: Optional[str], service_uuids: Sequence[str]) -> Optional[WearableAdapter]:
    _ensure_builtins()
    for adapter in _ADAPTERS.values():
        if adapter.matches_adv(name or "", service_uuids):
            return adapter
    return None


def read_claimed_adapter(conn) -> str:
    _ensure_builtins()
    row = conn.execute("SELECT value FROM meta WHERE key=?", (M_CLAIMED_ADAPTER,)).fetchone()
    if row is None or not row[0]:
        return DEFAULT_ADAPTER_ID
    val = str(row[0]).strip()
    return val if val in _ADAPTERS else DEFAULT_ADAPTER_ID


def claimed_supports_live(conn) -> bool:
    """True when the active claimed wearable supports live BLE audio streaming."""
    return bool(get_adapter(read_claimed_adapter(conn)).capabilities_for(None).live_audio)


def capabilities_for_device(adapter_id: Optional[str], device_info: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Compute JSON-safe capabilities dict from adapter_id and cached ``device_info``."""
    adapter = get_adapter(adapter_id)
    identity = None
    if isinstance(device_info, dict):
        class _InfoProxy:
            firmware_revision = device_info.get("firmware_revision")
            hardware_revision = device_info.get("hardware_revision")
            model_number = device_info.get("model_number")
            name = device_info.get("name") or device_info.get("model_number") or ""
        identity = _InfoProxy()
    return adapter.capabilities_for(identity).to_dict()


def source_detail_for_device(conn, *, device_info: Optional[Any] = None) -> Optional[str]:
    """Build ``<adapter_id>:<model_or_name>`` for tagging live BLE segments."""
    adapter_id = read_claimed_adapter(conn)
    model = None
    if device_info is not None:
        model = (
            device_info.get("model_number")
            if isinstance(device_info, dict)
            else getattr(device_info, "model_number", None)
        )
    if not model:
        row = conn.execute("SELECT value FROM meta WHERE key='device.claimed_name'").fetchone()
        model = str(row[0]).strip() if row and row[0] else None
    label = (model or get_adapter(adapter_id).display_name).strip()
    return f"{adapter_id}:{label}" if label else None

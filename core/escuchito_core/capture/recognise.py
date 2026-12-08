"""Recognise a second Omi beside the claimed one, without claiming it (D48: recognise only).

WHAT RECOGNITION IS. A read-only visit to a pendant that is NOT the claimed device:
connect, read the Device Information strings (firmware, hardware, model, manufacturer),
the audio codec, the battery level and the list of GATT services, then disconnect. The
result is stored per device (``device_registry``) and shown in the app as
"recognised, not collecting".

WHAT RECOGNITION NEVER DOES. No storage command (a completed READ deletes the file on
the pendant), no clock write, no settings write, no audio subscription and no vibration.
Only ``connect``, ``read_gatt_char``, ``services`` and ``disconnect`` are called on the
client; the tests use a client that records any other call as a violation.

WHY IT DOES NOT TOUCH THE PAIRED PENDANT'S LINK. The claimed device's link belongs to the supervisor
process. Recognition runs in the app process with its own client, never stops the
supervisor, never changes ``device.claimed_*``, and refuses the claimed address outright.
If CoreBluetooth cannot connect a second peripheral while the first is held, the check
fails with a message; nothing here can drop the first link to make room.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, List, Optional

from ._log import get
from . import device_address
from .identity import DeviceIdentity, read_identity, read_raw
from .claim import Candidate, scan_candidates
from .device_address import InvalidAddress, canonical_address
from .device_sync.protocol import BATTERY_CHAR

log = get("capture.recognise")

DEFAULT_SCAN_TIMEOUT_S = 10.0
DEFAULT_CONNECT_TIMEOUT_S = 20.0
DISCONNECT_TIMEOUT_S = 5.0
# Bounds each read after the connect. A device that connects and then never answers would
# otherwise hold the check for ever, and the service stays busy until the app restarts
# (M2DFGADV-2). An unanswered codec read fails the check; any other read is "unknown".
READ_TIMEOUT_S = 5.0


class RecogniseError(RuntimeError):
    """The check did not complete. The message is written for the person using the app."""


@dataclass(frozen=True)
class Recognition:
    """What one read-only check learned about a pendant."""

    address: str
    name: str
    firmware_revision: Optional[str]
    hardware_revision: Optional[str]
    model_number: Optional[str]
    manufacturer: Optional[str]
    codec_id: int
    codec_name: str
    battery: Optional[int]
    services: List[str] = field(default_factory=list)
    checked_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_identity(cls, found: DeviceIdentity, *, battery: Optional[int],
                      services: List[str], checked_at: str) -> "Recognition":
        """The recognise check's projection of the one identity (M2DTN-2); stored as before."""
        return cls(address=found.address, name=found.name,
                   firmware_revision=found.firmware_revision,
                   hardware_revision=found.hardware_revision, model_number=found.model_number,
                   manufacturer=found.manufacturer, codec_id=found.codec_id,
                   codec_name=found.codec_name, battery=battery, services=services,
                   checked_at=checked_at)


async def scan_second_devices(
    conn,
    *,
    scanner: Optional[Callable[..., Any]] = None,
    timeout: float = DEFAULT_SCAN_TIMEOUT_S,
) -> List[Candidate]:
    """Every Omi in range except the claimed one, strongest signal first.

    Every unit advertises the same name, so the person picks by address and signal. The
    claimed device normally does not advertise while its link is held; it is excluded by
    address anyway so it can never be offered here. Addresses are compared and returned in
    canonical form (``device_address``); a result that is not an address is left out.
    """
    claimed = device_address.claimed_address(conn)
    offered = []
    for candidate in await scan_candidates(scanner, timeout=timeout):
        try:
            address = canonical_address(candidate.address)
        except InvalidAddress:
            continue
        if address != claimed:
            offered.append(replace(candidate, address=address))
    return offered


def _default_client_factory(address: str) -> Any:  # pragma: no cover - real Bluetooth
    from bleak import BleakClient  # local import: no bleak at module import time

    return BleakClient(address, timeout=DEFAULT_CONNECT_TIMEOUT_S)


async def check_device(
    address: str,
    *,
    client_factory: Optional[Callable[[str], Any]] = None,
    claimed_address: Optional[str],
    name: str = "Omi",
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
) -> Recognition:
    """Run the read-only check on ``address`` and return what it read.

    Raises ``RecogniseError`` for an address that does not validate and for the claimed
    address in any case (both without connecting), for a failed connect, and for a failed
    or unanswered codec read. Every read is bounded by ``READ_TIMEOUT_S``. The client is always disconnected once it was asked to connect. The check
    connects to, and reports, the canonical address.
    """
    if not address:
        raise RecogniseError("no device was chosen")
    try:
        address = canonical_address(address)
    except InvalidAddress as exc:
        raise RecogniseError("that is not a device address; no device was contacted") from exc
    if device_address.same_address(address, claimed_address):
        raise RecogniseError("that is the paired device; it is already set up for collecting")
    client = (client_factory or _default_client_factory)(address)
    try:
        try:
            await asyncio.wait_for(client.connect(), timeout=connect_timeout_s)
        except Exception as exc:  # noqa: BLE001 - any connect failure is reported, not raised raw
            log.warning("recognise: connect to %s failed: %s: %s",
                        address, type(exc).__name__, exc)
            raise RecogniseError(
                "could not connect to that device. Your paired device was not touched. "
                "Wake the second device, keep it close, and try again"
            ) from exc
        try:
            found = await read_identity(client, address=address, name=name or "Omi",
                                        timeout=READ_TIMEOUT_S, manufacturer=True)
        except Exception as exc:  # noqa: BLE001 - only the codec read raises
            raise RecogniseError("connected, but the device did not report its audio codec") from exc
        result = Recognition.from_identity(
            found,
            battery=await _read_battery(client),
            services=sorted(str(s.uuid).lower() for s in (getattr(client, "services", None) or [])),
            checked_at=datetime.now(timezone.utc).isoformat(),
        )
    finally:
        await _safe_disconnect(client)
    log.info("recognised %s: firmware=%s model=%s codec=%s battery=%s services=%d",
             address, result.firmware_revision, result.model_number, result.codec_name,
             result.battery, len(result.services))
    return result


async def _read_battery(client: Any) -> Optional[int]:
    try:
        raw = await read_raw(client, BATTERY_CHAR, timeout=READ_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - a missing battery reading is "unknown"
        return None
    return int(raw[0]) if raw else None


async def _safe_disconnect(client: Any) -> None:
    try:
        await asyncio.wait_for(client.disconnect(), timeout=DISCONNECT_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - teardown must not mask the result
        log.warning("recognise: disconnect raised: %s: %s", type(exc).__name__, exc)

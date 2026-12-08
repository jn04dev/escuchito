"""One reader for a pendant's identity (deferred row M2DTN-2).

A pendant identifies itself through its audio codec and its Device Information strings
(firmware, hardware, model, manufacturer). Three routes read them: the paired link at
connect (``BleakOmiLink``), the read-only recognise check (``recognise.check_device``) and
an Empty pendant run on a recognised device, which reads them fresh on its own link for
the firmware gate. All three read through here, so a string means the same thing whoever
read it, and ``DeviceInfo`` and ``Recognition`` are projections of the one value,
``DeviceIdentity``. The firmware gate (``firmware_gate.storage_refusal``) takes any of them.

EVERY READ IS BOUNDED (two-device fix round 2, M2DFGADV-1 and M2DFGADV-2): ``timeout`` has
no default, so no caller can leave a read open. A string read that fails or is not
answered is logged and is None, which the gate treats as "not reported" and refuses; a
codec read that fails or is not answered raises, and each caller says what that means.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Optional

from . import protocol
from ._log import get
from .source import DeviceInfo

log = get("capture.identity")

# The bound on each read of an Empty pendant run's identity. The paired link and the
# recognise check pass their own (``omi_link.IDENTITY_READ_TIMEOUT_S``,
# ``recognise.READ_TIMEOUT_S``), each 5 s.
READ_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class DeviceIdentity:
    address: str
    name: str
    codec_id: int
    codec_name: str
    firmware_revision: Optional[str]
    hardware_revision: Optional[str]
    model_number: Optional[str]
    manufacturer: Optional[str] = None

    def device_info(self, *, rssi: Optional[int] = None) -> DeviceInfo:
        """The paired link's projection, as the capture and drain code takes it."""
        return DeviceInfo(name=self.name, address=self.address, codec_id=self.codec_id,
                          codec_name=self.codec_name, firmware_revision=self.firmware_revision,
                          hardware_revision=self.hardware_revision, rssi=rssi,
                          model_number=self.model_number)


def from_stored(reading: Optional[dict]) -> Optional[DeviceIdentity]:
    """A stored recognise reading (the registry's ``check``) as an identity, or None."""
    if not isinstance(reading, dict):
        return None
    codec_id = reading.get("codec_id")
    return DeviceIdentity(
        address=str(reading.get("address") or ""), name=str(reading.get("name") or "Omi"),
        codec_id=codec_id if isinstance(codec_id, int) else -1,
        codec_name=str(reading.get("codec_name") or ""),
        firmware_revision=_text(reading.get("firmware_revision")),
        hardware_revision=_text(reading.get("hardware_revision")),
        model_number=_text(reading.get("model_number")),
        manufacturer=_text(reading.get("manufacturer")))


def _text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def decode_string(raw: Any) -> Optional[str]:
    """The one rule for a Device Information string.

    UTF-8, an invalid byte replaced rather than refused; NUL padding stripped from both
    ends, then whitespace; nothing left is None ("not reported"). This is the rule both
    readers already used, unchanged, so a string the gate accepted before it accepts now.
    """
    return bytes(raw).decode("utf-8", "replace").strip("\x00").strip() or None


async def read_raw(client: Any, char: str, *, timeout: float) -> Any:
    """One bounded read."""
    return await asyncio.wait_for(client.read_gatt_char(char), timeout=timeout)


async def read_string(client: Any, char: str, *, timeout: float,
                      errors: Optional[dict] = None) -> Optional[str]:
    """Read and decode one string. A failed, unanswered or empty read gives None; a failed
    or unanswered one is logged. ``errors`` collects the last failure per characteristic."""
    try:
        value = decode_string(await read_raw(client, char, timeout=timeout))
        failure = None if value is not None else "the value read was empty"
    except Exception as exc:  # noqa: BLE001 - reported; the gate fails closed on None
        value, failure = None, f"{type(exc).__name__}: {exc}"
        log.warning("identity read of characteristic %s failed: %s", char, failure)
    if errors is not None and failure is not None:
        errors[char] = failure
    return value


async def read_identity(client: Any, *, address: str, name: str, timeout: float,
                        manufacturer: bool = False) -> DeviceIdentity:
    """Read the codec, then the strings, on a connected client; each read bounded.

    Raises when the codec read fails or is not answered. ``manufacturer``: read that string
    too (the recognise check and an Empty pendant run do; the paired link never has).
    """
    codec_raw = await read_raw(client, protocol.CODEC_CHAR, timeout=timeout)
    codec_id = codec_raw[0] if codec_raw else -1
    firmware = await read_string(client, protocol.FIRMWARE_REV_CHAR, timeout=timeout)
    hardware = await read_string(client, protocol.HARDWARE_REV_CHAR, timeout=timeout)
    model = await read_string(client, protocol.MODEL_NUMBER_CHAR, timeout=timeout)
    maker = (await read_string(client, protocol.MANUFACTURER_CHAR, timeout=timeout)
             if manufacturer else None)
    return DeviceIdentity(address=address, name=name, codec_id=codec_id,
                          codec_name=protocol.codec_name(codec_id), firmware_revision=firmware,
                          hardware_revision=hardware, model_number=model, manufacturer=maker)

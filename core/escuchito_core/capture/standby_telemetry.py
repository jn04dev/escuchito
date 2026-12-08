"""Standby device telemetry: RTC-delta probing and periodic vitals polling.

Extracted from ``standby.py`` so device-clock decoding, GATT vitals reading,
and ``standby.*`` telemetry meta persistence live in one cohesive module while
``StandbyManager`` focuses on connection lifecycle, presence FSM, backoff, and
audio-subscription ownership.
"""
from __future__ import annotations

import json
import struct
from typing import Any, Callable, Optional

from . import rtc_evidence
from ._log import get
from .device_meta import M_BATTERY_UPDATED_AT

log = get("capture.standby.telemetry")

# Characteristics used by standby vitals + RTC-delta reads (Omi audio service /
# standard Battery Service). Declared outside the frozen task-19 protocol.py.
BATTERY_CHAR = "00002a19-0000-1000-8000-00805f9b34fb"   # read: u8 battery level %
RTC_READ_CHAR = "19b10032-e8f2-537e-4f6c-d104768a1214"  # read: u32 device RTC epoch, LE
RTC_MIN_EPOCH = 1_700_000_000  # firmware treats an epoch below this as an unset clock

_U32_LE = "<I"

# Telemetry meta keys (all namespaced under 'standby.').
# RTC keys are imported from capture.rtc_evidence so FR-57 classification shares
# the exact same key names instead of drifting silently.
M_LAST_CONNECT = "standby.last_connect_at"
M_RTC_DELTA = rtc_evidence.M_RTC_DELTA
M_DEVICE_RTC = rtc_evidence.M_DEVICE_RTC
M_RTC_VALID = rtc_evidence.M_RTC_VALID
M_BATTERY = "standby.battery"
M_RSSI = "standby.rssi"
M_STATUS = "standby.status"
M_VITALS = "standby.vitals"
M_VITALS_AT = "standby.vitals_at"

MetaWriter = Callable[[str, str], None]
NowFn = Callable[[], float]
IsoFn = Callable[[], str]


async def record_connect_telemetry(
    link: Any,
    *,
    now_fn: NowFn,
    iso_fn: IsoFn,
    set_meta: MetaWriter,
) -> None:
    """Stamp ``standby.last_connect_at`` and record the RTC delta (never blocks connect)."""
    set_meta(M_LAST_CONNECT, iso_fn())
    rtc_char = getattr(link, "rtc_read_char", RTC_READ_CHAR)
    if not rtc_char:
        return
    try:
        raw = bytes(await link.read_gatt_char(rtc_char))
        device_epoch = struct.unpack(_U32_LE, raw)[0]
    except Exception as e:  # noqa: BLE001 - RTC read must never block a connect
        log.warning("RTC read failed; skipping rtc-delta: %s: %s", type(e).__name__, e)
        return
    host_epoch = int(now_fn())
    delta = host_epoch - device_epoch
    valid = device_epoch >= RTC_MIN_EPOCH
    set_meta(M_DEVICE_RTC, str(device_epoch))
    set_meta(M_RTC_DELTA, str(delta))
    set_meta(M_RTC_VALID, "1" if valid else "0")
    if not valid:
        log.warning(
            "device RTC looks unset (%d < %d); rtc-delta %d may be meaningless",
            device_epoch,
            RTC_MIN_EPOCH,
            delta,
        )


async def poll_link_vitals(
    link: Any,
    *,
    iso_fn: IsoFn,
    set_meta: MetaWriter,
) -> Optional[dict[str, Any]]:
    """Read status / battery / RSSI off a live link and persist them to meta.

    Best-effort per field (a device that omits one simply omits that key).
    Returns the vitals dict, or ``None`` when ``link`` is ``None``.
    """
    if link is None:
        return None
    vitals: dict[str, Any] = {}
    try:
        raw = await link.read_gatt_char(BATTERY_CHAR)
        if raw and 0 <= int(raw[0]) <= 100:
            vitals["battery"] = int(raw[0])
    except Exception:  # noqa: BLE001 - device may not expose standard battery service
        pass
    try:
        rssi = await link.read_rssi()
        if rssi is not None:
            vitals["rssi"] = int(rssi)
    except Exception:  # noqa: BLE001 - best-effort vitals field
        pass
    try:
        status = await link.read_status()
        if status is not None:
            vitals["status"] = str(status)
    except Exception:  # noqa: BLE001 - best-effort vitals field
        pass
    if not vitals:
        return {}
    if "battery" in vitals:
        set_meta(M_BATTERY, str(vitals["battery"]))
        set_meta(M_BATTERY_UPDATED_AT, iso_fn())
    if "rssi" in vitals:
        set_meta(M_RSSI, str(vitals["rssi"]))
    if "status" in vitals:
        set_meta(M_STATUS, vitals["status"])
    set_meta(M_VITALS, json.dumps(vitals))
    set_meta(M_VITALS_AT, iso_fn())
    return vitals

"""Check Omi's clock against the Mac, correct drift, and verify the write.

Clock correction changes future timestamps, never existing device file names.
The host must invalidate old clock-epoch evidence BEFORE attempting a write.
"""
import asyncio
import struct
import time
from dataclasses import asdict, dataclass

from .._log import get
from . import protocol as p

log = get("device_sync.rtc")
MAX_DRIFT_S = 5
GATT_TIMEOUT_S = 5.0
CHECK_INTERVAL_S = 3600.0
RETRY_INTERVAL_S = 60.0


@dataclass
class ClockCheck:
    checked_at: float
    offset_s: int | None = None
    updated: bool = False
    verified: bool = False
    error: str | None = None

    def to_dict(self):
        return asdict(self)


async def check_rtc(client, *, now_fn=time.time, max_drift_s=MAX_DRIFT_S,
                    before_write=None) -> ClockCheck:
    result = ClockCheck(checked_at=now_fn())
    try:
        raw = await asyncio.wait_for(client.read_gatt_char(p.RTC_READ_CHAR), GATT_TIMEOUT_S)
        rtc = struct.unpack("<I", bytes(raw))[0]
        epoch = int(now_fn())
        if epoch < p.RTC_MIN_EPOCH or epoch > 0xFFFFFFFF:
            raise ValueError("host clock outside supported range")
        result.offset_s = epoch - rtc
        if rtc >= p.RTC_MIN_EPOCH and abs(result.offset_s) <= max_drift_s:
            result.verified = True
            log.info("device clock checked: offset=%ds, within tolerance", result.offset_s)
            return result
        # Even an interrupted write can have reached the device. Clear evidence
        # before issuing it so old files cannot inherit the new clock epoch.
        if before_write is not None:
            before_write()
        await asyncio.wait_for(client.write_gatt_char(
            p.RTC_WRITE_CHAR, struct.pack("<I", epoch), response=True), GATT_TIMEOUT_S)
        result.updated = True
        raw = await asyncio.wait_for(client.read_gatt_char(p.RTC_READ_CHAR), GATT_TIMEOUT_S)
        back = struct.unpack("<I", bytes(raw))[0]
        if back < p.RTC_MIN_EPOCH or abs(int(now_fn()) - back) > max_drift_s:
            raise ValueError("device clock read-back did not match the Mac")
        result.verified = True
        log.info("device clock corrected: prior offset=%ds; read-back offset=%ds",
                 result.offset_s, int(now_fn()) - back)
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        log.warning("device clock check failed: %s", result.error)
    return result


async def ensure_rtc(client, *, now_fn=time.time, max_drift_s=MAX_DRIFT_S) -> bool:
    """Compatibility surface: True when a write completed, with verification logged."""
    return (await check_rtc(client, now_fn=now_fn, max_drift_s=max_drift_s)).updated

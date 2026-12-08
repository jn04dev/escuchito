"""Device-control (button + haptic) GATT constants and event parsing.

Faithful port from omi-scribe V1 (`omi_scribe/device_control/protocol.py`). This module
is pure (struct + enum only) and carries ZERO import rehoming; the constants, the wire
format, and parse/classify are byte-for-byte identical to V1.

Facts were copied verbatim from the read-only research spike `spike/device_control_probe.py`
(@ 40506c9) and the three `spike/device_control_probe_run*.log` captures against firmware
3.0.19 (C-9). These constants live in this device_control package, NOT in either existing
`protocol.py` (audio-framing or device_sync/storage), to avoid a split-constants mistake (D-5).

Button characteristic `23ba7925`: read + notify. Payload is int32[2] little-endian,
8 bytes; the FIRST int is the event code. Confirmed codes on fw 3.0.19:

    1 = SINGLE_TAP    a single physical tap
    2 = DOUBLE_TAP    a crisp double tap (the firmware classifies this itself; two
                      taps ~450-480ms apart arrive as two SINGLE_TAPs, not a DOUBLE,
                      C-3 / SAT-8 -- a device characteristic, not a bug)
    3 = LONG_TAP      dead code in firmware; a >=3s hold powers the device OFF, so it
                      MUST NOT be used as an app trigger (C-2)
    4 = PRESS         never fires on fw 3.0.19; MUST NOT be handled (FR-1)
    5 = RELEASE       a trailer that follows EVERY tap by 30-255ms (observed range in
                      run3.log); MUST be ignored (FR-1)

Haptic characteristic `cab1ab96`: write-with-response ONLY (C-4). Presets 1/2/3 map to
100/300/500ms buzzes; these are the entire BLE-exposed haptic surface. Every write MUST
use response=True -- macOS/bleak silently drops write-without-response to it (L3).
"""

import struct
from enum import IntEnum

# -- GATT UUIDs (full 128-bit, lower-cased to match bleak's char.uuid) ---------
BUTTON_SERVICE_UUID = "23ba7924-0000-1000-7450-346eac492e92"
BUTTON_CHAR = "23ba7925-0000-1000-7450-346eac492e92"
HAPTIC_SERVICE_UUID = "cab1ab95-2ea5-4f4d-bb56-874b72cfc984"
HAPTIC_CHAR = "cab1ab96-2ea5-4f4d-bb56-874b72cfc984"


class ButtonEvent(IntEnum):
    """Raw button event codes as reported by char 23ba7925 (int32[2] LE, first int)."""

    SINGLE_TAP = 1
    DOUBLE_TAP = 2
    LONG_TAP = 3   # dead code; hold >=3s powers off (C-2). Never acted on.
    PRESS = 4      # never fires on fw 3.0.19 (FR-1). Never acted on.
    RELEASE = 5    # trailer after every tap, 30-255ms (FR-1). Always ignored.
    UNKNOWN = -1   # short/garbled payload or an unmapped code


# Haptic presets: preset id -> nominal buzz duration in milliseconds (C-4).
HAPTIC_PRESET_MS = {1: 100, 2: 300, 3: 500}
HAPTIC_SHORT = 1   # 100ms
HAPTIC_MEDIUM = 2  # 300ms
HAPTIC_LONG = 3    # 500ms

# Button payload is int32[2] LE = 8 bytes; only the first int (the event code) is used.
_EVENT_STRUCT = struct.Struct("<i")


def parse_event(data: bytes) -> int:
    """Return the raw event-code int from a button notification payload.

    Mirrors the spike exactly: `struct.unpack("<i", data[:4])`. A payload shorter than
    4 bytes cannot carry a code and returns ButtonEvent.UNKNOWN (-1), never raises.
    """
    if len(data) < 4:
        return int(ButtonEvent.UNKNOWN)
    return _EVENT_STRUCT.unpack(bytes(data[:4]))[0]


def classify(code: int) -> ButtonEvent:
    """Map a raw event code to a ButtonEvent; unmapped codes become UNKNOWN."""
    try:
        return ButtonEvent(code)
    except ValueError:
        return ButtonEvent.UNKNOWN

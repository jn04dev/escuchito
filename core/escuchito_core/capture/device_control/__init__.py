"""Device-control package: Omi CV1 button + haptic surfaces (plan task 20).

A faithful port of omi-scribe V1's `omi_scribe/device_control/` (protocol + button FSM +
haptic writer), rehomed under the V2 capture package with only intra-package import changes,
mirroring how task 19 rehomed the BLE modules. Everything here is pure logic over an injected
BleakClient; the daemon assembles it ABOVE the CaptureSource seam (D-6), so nothing in the
capture/transcribe pipeline learns about buttons.

FR-8's pending-capture-start (V1 SAT-10c) is superseded by FR-56 (capture and drain run
concurrently; a capture-start is never deferred). No capture-deferral/coordinator layer
exists by design. A double-tap capture toggle starts capture
immediately at daemon-wiring time (task 18).
"""

from .buttons import ButtonClassifier, Tap
from .haptics import HapticWriter
from .protocol import (
    BUTTON_CHAR,
    BUTTON_SERVICE_UUID,
    HAPTIC_CHAR,
    HAPTIC_PRESET_MS,
    HAPTIC_SERVICE_UUID,
    ButtonEvent,
    classify,
    parse_event,
)

__all__ = [
    "ButtonClassifier",
    "Tap",
    "HapticWriter",
    "ButtonEvent",
    "classify",
    "parse_event",
    "BUTTON_CHAR",
    "BUTTON_SERVICE_UUID",
    "HAPTIC_CHAR",
    "HAPTIC_SERVICE_UUID",
    "HAPTIC_PRESET_MS",
]

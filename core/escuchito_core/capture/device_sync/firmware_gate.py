"""The firmware gate in front of every storage command (Hub plan rules R1 and R5).

Firmware 3.0.20 and later reuse the 3.0.19 command bytes for different commands: a
3.0.19-style READ or ADVANCE sent to the wrong protocol can delete recordings (Hub plan
P16 to P19). The protocol is not detectable from the storage replies before the first
command, so the device's own Device Information strings decide, before any storage
command is written: the firmware string must be exactly ``3.0.19`` and the model exactly
``Omi CV 1``. An absent string is a refusal, never a pass.

One accepted version only. Adding one needs a coordinator decision and a hardware test.
"""
from __future__ import annotations

from typing import Any, Optional

ALLOWED_FIRMWARE = "3.0.19"
ALLOWED_MODEL = "Omi CV 1"


def storage_refusal(device: Any) -> Optional[str]:
    """Why storage commands must not go to ``device``, or None when they may.

    ``device`` is a ``DeviceInfo`` (or anything with ``firmware_revision`` and
    ``model_number``). The returned reason is written for a log line and names the
    value that failed, so a refused pendant can be identified from the log alone.
    """
    firmware = getattr(device, "firmware_revision", None)
    model = getattr(device, "model_number", None)
    if firmware != ALLOWED_FIRMWARE:
        shown = "not reported" if firmware is None else repr(firmware)
        return (f"firmware {shown} is not the one accepted version {ALLOWED_FIRMWARE!r}; "
                "no storage command is sent to this device")
    if model != ALLOWED_MODEL:
        shown = "not reported" if model is None else repr(model)
        return (f"model {shown} is not {ALLOWED_MODEL!r}; "
                "no storage command is sent to this device")
    return None


def refusal_code(device: Any) -> Optional[str]:
    """The reason code ``storage_refusal(device)`` is shown under, or None when it passes.

    ``identity_unread`` when the value that fails was never read on this connection: the
    reading failed, not the firmware, and the next connection reads it again (M2DFG2CR-01).
    ``firmware_refused`` otherwise. It refuses exactly what ``storage_refusal`` refuses.
    """
    firmware = getattr(device, "firmware_revision", None)
    model = getattr(device, "model_number", None)
    if firmware != ALLOWED_FIRMWARE:
        return "identity_unread" if firmware is None else "firmware_refused"
    if model != ALLOWED_MODEL:
        return "identity_unread" if model is None else "firmware_refused"
    return None

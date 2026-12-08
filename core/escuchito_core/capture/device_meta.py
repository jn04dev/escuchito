"""The `meta` keys the device runtime WRITES and the storage guard READS.

These three names are a contract between two modules that must not import each other.
``device_runtime`` pulls the BLE stack (via ``standby``); ``pipeline.storage_guard`` is
deliberately database-only, because its whole job is to keep alarming when Bluetooth is
down or its worker thread is wedged -- exactly when it cannot read the device. So the
guard reads these rows, never the link.

They used to be string literals declared independently in both files. Renaming either
side would leave the guard reading rows nobody writes: it would find no observations,
report NORMAL, and never alarm again -- a silent permanent failure in the one module
whose entire purpose is to alarm, and one no test could catch while each suite defined
its own copy of the constants.

This module exists so there is exactly one declaration, and stays dependency-free so
either side can import it.

Be precise about the constraint, because a looser version of this sentence was itself a
false comment: what the guard must not import is the device RUNTIME, which pulls
``standby`` and with it the BLE stack. It imports dependency-free LEAVES from ``capture``
quite happily -- ``device_sync.protocol`` for the storage cap, and ``rtc_evidence`` is
the same shape. "The guard imports nothing from capture" was never true and is not the
rule; "the guard's import graph never reaches BLE" is, and there is a test for it.
"""
from __future__ import annotations

# Last observed on-device storage usage, in bytes.
M_STORAGE_USED = "device.storage_used"

# Last observed count of files on the device. Count binds BEFORE bytes on the CV1
# (wall-clock rotation produces ~48 files/day regardless of audio), so this is a
# first-class pressure axis, not a diagnostic.
M_STORAGE_FILES = "device.storage_files"

# Successful-read timestamps used to distinguish retained values from current
# telemetry. These are ISO-8601 strings.
M_BATTERY_UPDATED_AT = "device.battery_updated_at"
M_STORAGE_UPDATED_AT = "device.storage_updated_at"

# When the device was last observed at all, drain or no drain. The staleness alarm is
# built on this, which is why it keeps working with the radio off.
M_LAST_SEEN_AT = "device.last_seen_at"

__all__ = ["M_STORAGE_USED", "M_STORAGE_FILES", "M_LAST_SEEN_AT",
           "M_BATTERY_UPDATED_AT", "M_STORAGE_UPDATED_AT"]

# One connection observation, bound to the device address and read timestamp.
M_DEVICE_INFO = "device.info"

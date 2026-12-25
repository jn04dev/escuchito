"""``DeviceInfo``: what a connected wearable reported about itself."""

from dataclasses import dataclass


@dataclass(frozen=True)
class DeviceInfo:
    """Snapshot of the connected device.

    `address` is macOS CoreBluetooth's machine-local UUID (not a stable MAC).
    It is for in-memory use and logs only; sinks MUST NOT persist it (FR-1, SAT-1).
    """

    name: str
    address: str
    codec_id: int
    codec_name: str
    firmware_revision: str | None
    hardware_revision: str | None
    rssi: int | None = None  # advertisement RSSI (dBm) captured at discovery; best-effort
    # Device Information Service model string ("Omi CV 1" on supported CV1 hardware). The storage firmware
    # gate requires it, so None means "not reported" and refuses storage commands.
    model_number: str | None = None

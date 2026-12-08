"""CaptureSource seam (CON-2).

Omi over BLE is the ONLY V1 implementation. V2 adds other wearables by
implementing this interface; nothing else in the pipeline may know about BLE.
A source emits complete codec frames (framing/fragmentation already handled).
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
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


class CaptureEvent:
    pass


@dataclass(frozen=True)
class Connected(CaptureEvent):
    device: DeviceInfo


@dataclass(frozen=True)
class FrameReceived(CaptureEvent):
    payload: bytes  # one complete codec (Opus) frame
    received_at: float  # time.monotonic()


@dataclass(frozen=True)
class Disconnected(CaptureEvent):
    reason: str


class CaptureSource(ABC):
    @abstractmethod
    def events(self) -> AsyncIterator[CaptureEvent]:
        """Yield Connected / FrameReceived / Disconnected until stop() is called.

        Implementations own reconnection: after an unexpected disconnect they
        emit Disconnected and keep trying to reconnect (NFR-4).
        """

    @abstractmethod
    async def stop(self) -> None:
        """Ask events() to wind down; it emits a final Disconnected and returns."""

"""Omi BLE protocol constants and framing.

Verified on the real device 2026-07-02 (Omi CV 1, firmware 3.0.19, hardware rev 5.0):
audio notifications are 2-byte packet counter (LE) + 1-byte fragment index + Opus
payload. Fragment index 0 starts a new codec frame; higher indexes are continuations
(at the negotiated MTU each notification carried one complete frame, index always 0).
Codec characteristic reported 0x15 = Opus FS320: 320-sample / 20 ms frames, 16 kHz mono.
"""

from dataclasses import dataclass, field

SERVICE_UUID = "19b10000-e8f2-537e-4f6c-d104768a1214"
AUDIO_CHAR = "19b10001-e8f2-537e-4f6c-d104768a1214"
CODEC_CHAR = "19b10002-e8f2-537e-4f6c-d104768a1214"

# Standard Device Information Service characteristics (readable on the Omi).
FIRMWARE_REV_CHAR = "00002a26-0000-1000-8000-00805f9b34fb"
HARDWARE_REV_CHAR = "00002a27-0000-1000-8000-00805f9b34fb"
MODEL_NUMBER_CHAR = "00002a24-0000-1000-8000-00805f9b34fb"   # "Omi CV 1"
MANUFACTURER_CHAR = "00002a29-0000-1000-8000-00805f9b34fb"   # "Based Hardware"

CODEC_MAP = {
    0: "pcm16",
    1: "pcm8",
    10: "mulaw16",
    20: "opus",
    21: "opus-fs320",
}
# FR-2: only Opus variants are supported; anything else must refuse to capture.
SUPPORTED_CODEC_IDS = {20, 21}

SAMPLE_RATE = 16000
CHANNELS = 1
FRAME_MS = 20
SAMPLES_PER_FRAME = 320


def codec_name(codec_id: int) -> str:
    return CODEC_MAP.get(codec_id, f"unknown(0x{codec_id:02x})")


@dataclass
class AssemblerStats:
    packets: int = 0
    short_packets: int = 0
    frames: int = 0
    counter_gaps: int = 0


@dataclass
class FrameAssembler:
    """Reassembles complete Opus frames from Omi BLE notification packets.

    feed() returns zero or more COMPLETED frames: a frame is only known complete
    when the next index-0 packet arrives, so call flush() on disconnect/stop to
    recover the final in-flight frame.
    """

    stats: AssemblerStats = field(default_factory=AssemblerStats)
    _current: bytearray | None = None
    _last_counter: int | None = None

    def feed(self, packet: bytes) -> list[bytes]:
        completed: list[bytes] = []
        self.stats.packets += 1
        if len(packet) < 3:
            self.stats.short_packets += 1
            return completed

        counter = int.from_bytes(packet[0:2], "little")
        index = packet[2]
        payload = packet[3:]

        if self._last_counter is not None:
            expected = (self._last_counter + 1) & 0xFFFF
            if counter not in (expected, self._last_counter):
                self.stats.counter_gaps += 1
        self._last_counter = counter

        if index == 0:
            if self._current:
                completed.append(bytes(self._current))
                self.stats.frames += 1
            self._current = bytearray(payload)
        elif self._current is not None:
            self._current += payload
        return completed

    def flush(self) -> bytes | None:
        if self._current:
            frame = bytes(self._current)
            self._current = None
            self.stats.frames += 1
            return frame
        self._current = None
        return None

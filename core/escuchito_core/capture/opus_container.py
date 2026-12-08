"""Compressed audio container (NFR-3): stores the Opus frames exactly as captured.

The BLE stream already IS Opus, so persisting the raw frames is lossless and needs
no re-encode. Format: 16-byte header, then repeated [u16 LE frame length][frame bytes].

Header: magic "OMISCRB1" (8) + version u8 + codec_id u8 + frame_ms u8 + reserved u8
        + sample_rate u32 LE.
"""

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator

from . import protocol

MAGIC = b"OMISCRB1"
VERSION = 1
SUFFIX = ".omiopus"
_HEADER = struct.Struct("<8sBBBBI")


@dataclass(frozen=True)
class ContainerInfo:
    version: int
    codec_id: int
    frame_ms: int
    sample_rate: int


class OpusContainerWriter:
    def __init__(
        self,
        path: Path,
        codec_id: int,
        frame_ms: int = protocol.FRAME_MS,
        sample_rate: int = protocol.SAMPLE_RATE,
    ):
        self.path = Path(path)
        self.frame_count = 0
        self._frame_ms = frame_ms
        self._fh: BinaryIO | None = self.path.open("wb")
        self._fh.write(_HEADER.pack(MAGIC, VERSION, codec_id, frame_ms, 0, sample_rate))

    def add_frame(self, payload: bytes) -> None:
        if self._fh is None:
            raise ValueError(f"container {self.path} already closed")
        if not payload or len(payload) > 0xFFFF:
            raise ValueError(f"bad frame length {len(payload)}")
        self._fh.write(struct.pack("<H", len(payload)))
        self._fh.write(payload)
        self.frame_count += 1

    @property
    def duration_s(self) -> float:
        return self.frame_count * self._frame_ms / 1000.0

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def read_header(fh: BinaryIO) -> ContainerInfo:
    raw = fh.read(_HEADER.size)
    magic, version, codec_id, frame_ms, _reserved, sample_rate = _HEADER.unpack(raw)
    if magic != MAGIC:
        raise ValueError("not an omi-scribe audio container")
    return ContainerInfo(version, codec_id, frame_ms, sample_rate)


def read_frames(path: Path) -> tuple[ContainerInfo, Iterator[bytes]]:
    fh = Path(path).open("rb")
    info = read_header(fh)

    def frames() -> Iterator[bytes]:
        with fh:
            while True:
                lb = fh.read(2)
                if len(lb) < 2:
                    return
                (length,) = struct.unpack("<H", lb)
                frame = fh.read(length)
                if len(frame) < length:
                    return  # truncated tail (crash mid-write); everything before it is valid
                yield frame

    return info, frames()

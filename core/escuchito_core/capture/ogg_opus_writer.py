"""Pure-Python RFC 6716 Opus packet validator and RFC 7845 Ogg Opus streaming writer.

Zero external dependencies: validates RFC 6716 Opus TOC framing (codes 0..3, padding,
CBR/VBR frame lengths, 1,275-byte per-frame cap, 120 ms packet duration cap), computes
exact per-packet 48 kHz sample durations for Ogg granule positions, and streams
checksummed Ogg Opus pages to disk in O(1) memory.
"""
from __future__ import annotations

import struct
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple


class OpusFramingError(ValueError):
    """Raised when an Opus packet or Ogg Opus stream violates RFC 6716 / RFC 7845."""


OggOpusError = OpusFramingError


# RFC 6716 Section 3.1 Table 2: TOC config (0..31) -> frame duration in 48 kHz samples.
_OPUS_CONFIG_SAMPLES_48K: Tuple[int, ...] = (
    480, 960, 1920, 2880,   # 0..3:  SILK NB (10, 20, 40, 60 ms)
    480, 960, 1920, 2880,   # 4..7:  SILK MB (10, 20, 40, 60 ms)
    480, 960, 1920, 2880,   # 8..11: SILK WB (10, 20, 40, 60 ms)
    480, 960,               # 12..13: Hybrid SWB (10, 20 ms)
    480, 960,               # 14..15: Hybrid FB (10, 20 ms)
    120, 240, 480, 960,     # 16..19: CELT NB (2.5, 5, 10, 20 ms)
    120, 240, 480, 960,     # 20..23: CELT WB (2.5, 5, 10, 20 ms)
    120, 240, 480, 960,     # 24..27: CELT SWB (2.5, 5, 10, 20 ms)
    120, 240, 480, 960,     # 28..31: CELT FB (2.5, 5, 10, 20 ms)
)
_OPUS_MAX_FRAME_BYTES = 1275
_OPUS_MAX_PACKET_SAMPLES_48K = 5760  # 120 ms at 48 kHz


def _read_opus_frame_len(pkt: bytes, pos: int, end: int) -> Tuple[int, int]:
    if pos >= end:
        raise OpusFramingError("malformed Opus packet (truncated frame length)")
    b1 = pkt[pos]
    pos += 1
    if b1 < 252:
        return b1, pos
    if pos >= end:
        raise OpusFramingError("malformed Opus packet (truncated 2-byte frame length)")
    b2 = pkt[pos]
    pos += 1
    return (b2 * 4) + b1, pos


def opus_packet_samples_48k(pkt: bytes) -> int:
    """Validate RFC 6716 Opus packet framing and return its total duration in 48 kHz samples."""
    n = len(pkt)
    if n < 1:
        raise OpusFramingError("empty Opus packet")
    toc = pkt[0]
    frame_samples = _OPUS_CONFIG_SAMPLES_48K[(toc >> 3) & 0x1F]
    code = toc & 0x03
    if code == 0:
        if n - 1 > _OPUS_MAX_FRAME_BYTES:
            raise OpusFramingError("malformed Opus code-0 packet (frame > 1275 bytes)")
        return frame_samples
    if code == 1:
        if (n - 1) % 2 != 0:
            raise OpusFramingError("malformed Opus code-1 packet (odd payload length)")
        if (n - 1) // 2 > _OPUS_MAX_FRAME_BYTES:
            raise OpusFramingError("malformed Opus code-1 packet (frame > 1275 bytes)")
        return frame_samples * 2
    if code == 2:
        f1, pos = _read_opus_frame_len(pkt, 1, n)
        f2 = n - pos - f1
        if f2 < 0 or f1 > _OPUS_MAX_FRAME_BYTES or f2 > _OPUS_MAX_FRAME_BYTES:
            raise OpusFramingError("malformed Opus code-2 packet (invalid frame lengths)")
        return frame_samples * 2

    # code == 3: arbitrary frame count, optional padding, CBR or VBR
    if n < 2:
        raise OpusFramingError("malformed Opus code-3 packet (missing frame-count byte)")
    vbr = bool(pkt[1] & 0x80)
    has_pad = bool(pkt[1] & 0x40)
    count = pkt[1] & 0x3F
    if count < 1 or count > 48:
        raise OpusFramingError(f"malformed Opus code-3 packet (invalid frame count {count})")
    total_samples = count * frame_samples
    if total_samples > _OPUS_MAX_PACKET_SAMPLES_48K:
        raise OpusFramingError("malformed Opus code-3 packet (duration exceeds 120 ms)")
    pos = 2
    pad_bytes = 0
    if has_pad:
        while True:
            if pos >= n:
                raise OpusFramingError("malformed Opus code-3 packet (missing padding length)")
            p = pkt[pos]
            pos += 1
            if p == 255:
                pad_bytes += 254
                if pos + pad_bytes > n:
                    raise OpusFramingError("malformed Opus code-3 packet (padding exceeds packet)")
            else:
                pad_bytes += p
                break
    data_end = n - pad_bytes
    if data_end < pos:
        raise OpusFramingError("malformed Opus code-3 packet (padding exceeds payload)")
    if not vbr:
        rem = data_end - pos
        if rem % count != 0 or (rem // count) > _OPUS_MAX_FRAME_BYTES:
            raise OpusFramingError("malformed Opus code-3 CBR packet (invalid frame size)")
    else:
        used = 0
        for _ in range(count - 1):
            flen, pos = _read_opus_frame_len(pkt, pos, data_end)
            if flen > _OPUS_MAX_FRAME_BYTES:
                raise OpusFramingError("malformed Opus code-3 VBR packet (frame > 1275 bytes)")
            used += flen
        last_len = (data_end - pos) - used
        if last_len < 0 or last_len > _OPUS_MAX_FRAME_BYTES:
            raise OpusFramingError("malformed Opus code-3 VBR packet (invalid trailing frame)")
    return total_samples


def _make_ogg_crc_table() -> Tuple[int, ...]:
    table = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) if (r & 0x80000000) else (r << 1)
            r &= 0xFFFFFFFF
        table.append(r)
    return tuple(table)


_OGG_CRC_TABLE = _make_ogg_crc_table()


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _OGG_CRC_TABLE[((crc >> 24) ^ byte) & 0xFF]
    return crc


def _ogg_page(
    header_type: int,
    granule_pos: int,
    serial: int,
    page_seq: int,
    packets: Sequence[bytes],
) -> bytes:
    """Build one checksummed Ogg page carrying ``packets``."""
    lace: List[int] = []
    body_parts: List[bytes] = []
    for pkt in packets:
        rem = len(pkt)
        while rem >= 255:
            lace.append(255)
            rem -= 255
        lace.append(rem)
        body_parts.append(pkt)
    header = struct.pack(
        "<4sBBqIIIB",
        b"OggS",
        0,
        header_type,
        granule_pos,
        serial & 0xFFFFFFFF,
        page_seq & 0xFFFFFFFF,
        0,
        len(lace),
    ) + bytes(lace)
    body = b"".join(body_parts)
    crc = _ogg_crc(header + body)
    return header[:22] + struct.pack("<I", crc) + header[26:] + body


def write_ogg_opus(
    destination: Path,
    opus_frames: Iterable[bytes],
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    pre_skip: int = 312,
    serial: int = 0x4C494D49,
    comments: Sequence[str] = (),
) -> Path:
    """Stream raw Opus packets into a standard RFC 7845 ``.opus`` file with O(1) memory."""
    opus_head = struct.pack(
        "<8sBBHIhB", b"OpusHead", 1, channels, pre_skip, sample_rate, 0, 0
    )
    vendor = b"escuchito-limitless"
    encoded_comments = [str(c).encode("utf-8") for c in comments if c]
    opus_tags = (
        b"OpusTags"
        + struct.pack("<I", len(vendor))
        + vendor
        + struct.pack("<I", len(encoded_comments))
        + b"".join(struct.pack("<I", len(c)) + c for c in encoded_comments)
    )

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    granule = 0
    page_seq = 2
    pending_batch: Optional[Tuple[List[bytes], int]] = None
    current_batch: List[bytes] = []
    current_samples = 0
    current_laces = 0
    wrote_any = False

    try:
        with destination.open("wb") as fh:
            fh.write(_ogg_page(0x02, 0, serial, 0, [opus_head]))  # BOS
            fh.write(_ogg_page(0x00, 0, serial, 1, [opus_tags]))

            for raw_frame in opus_frames:
                if not raw_frame:
                    continue
                frame = bytes(raw_frame)
                pkt_samples = opus_packet_samples_48k(frame)
                needed_laces = (len(frame) // 255) + 1
                if needed_laces > 255:
                    raise OpusFramingError(
                        f"Opus frame too large for a single Ogg page ({len(frame)} bytes)"
                    )
                if current_batch and (current_laces + needed_laces > 255 or len(current_batch) >= 25):
                    if pending_batch is not None:
                        p_frames, p_samples = pending_batch
                        granule += p_samples
                        fh.write(_ogg_page(0x00, granule, serial, page_seq, p_frames))
                        page_seq += 1
                    pending_batch = (current_batch, current_samples)
                    current_batch = []
                    current_samples = 0
                    current_laces = 0
                current_batch.append(frame)
                current_samples += pkt_samples
                current_laces += needed_laces
                wrote_any = True

            if not wrote_any:
                raise OpusFramingError("cannot write Ogg Opus file with zero frames")

            if pending_batch is not None:
                p_frames, p_samples = pending_batch
                granule += p_samples
                fh.write(_ogg_page(0x00, granule, serial, page_seq, p_frames))
                page_seq += 1
            if current_batch:
                granule += current_samples
                fh.write(_ogg_page(0x04, granule, serial, page_seq, current_batch))
    except Exception:
        destination.unlink(missing_ok=True)
        raise

    return destination

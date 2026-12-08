"""Zero-dependency protobuf wire codec & Ogg Opus writer for Limitless Pendant (v1.1 Phase 2B).

Escuchito's REM-4 bundle guard (``build/bundle_check.py``) strictly forbids
``google.protobuf`` in the frozen core. This module implements the minimal
protobuf wire primitives (varint + length-delimited + fixed32/64), BLE packet
fragmentation/reassembly over ``632de001-...`` (``...e002`` TX / ``...e003`` RX),
and a pure-Python RFC 7845 Ogg Opus container writer using Python stdlib only.

Protocol facts verified against Limitless Pendant FCC ID ``2BL99-LSPT01``
(Zephyr RTOS firmware v1.1.20, ``MAkcanca/pendant-cli``, ``BasedHardware/omi``).
Physical hardware verification on a factory-reset Pendant is required before
relying on live Limitless drain for critical recordings.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .ogg_opus_writer import OggOpusError, opus_packet_samples_48k, write_ogg_opus

# Limitless Pendant Zephyr RTOS BLE GATT UUIDs.
LIMITLESS_SERVICE_UUID = "632de001-604c-446b-a80f-7963e950f3fb"
LIMITLESS_TX_CHAR = "632de002-604c-446b-a80f-7963e950f3fb"  # Command Write
LIMITLESS_RX_CHAR = "632de003-604c-446b-a80f-7963e950f3fb"  # Data Notify

# Protobuf wire types.
WIRE_VARINT = 0
WIRE_64BIT = 1
WIRE_BYTES = 2
WIRE_32BIT = 5


class LimitlessWireError(OggOpusError):
    """Malformed protobuf wire data or BLE fragment frame."""


# --------------------------------------------------------------------------- #
# Pure-Python protobuf wire encoder / decoder (stdlib only)                   #
# --------------------------------------------------------------------------- #


def encode_varint(value: int) -> bytes:
    """Encode a non-negative integer as an unsigned protobuf base-128 varint."""
    if value < 0:
        # 64-bit two's complement for signed int64/int32 compatibility.
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def decode_varint(buf: bytes, pos: int = 0) -> Tuple[int, int]:
    """Decode one protobuf 64-bit varint starting at ``pos``; returns ``(value, next_pos)``."""
    result = 0
    shift = 0
    end = len(buf)
    while pos < end:
        byte = buf[pos]
        pos += 1
        # A 64-bit unsigned protobuf varint is at most 10 bytes; the 10th byte (shift==63)
        # carries only bit 63, so any value > 0x01 overflows 64 bits or exceeds 10 bytes.
        if shift == 63 and byte > 0x01:
            raise LimitlessWireError("varint exceeds 64-bit / 10-byte wire limit")
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 63:
            raise LimitlessWireError("varint exceeds 64-bit / 10-byte wire limit")
    raise LimitlessWireError("truncated varint")


def encode_tag(field_number: int, wire_type: int) -> bytes:
    if field_number <= 0:
        raise LimitlessWireError(f"invalid protobuf field number: {field_number}")
    return encode_varint((field_number << 3) | (wire_type & 0x07))


def encode_varint_field(field_number: int, value: int) -> bytes:
    return encode_tag(field_number, WIRE_VARINT) + encode_varint(value)


def encode_bytes_field(field_number: int, payload: bytes) -> bytes:
    return encode_tag(field_number, WIRE_BYTES) + encode_varint(len(payload)) + payload


def encode_string_field(field_number: int, text: str) -> bytes:
    return encode_bytes_field(field_number, text.encode("utf-8"))


def decode_fields(data: bytes) -> List[Tuple[int, int, Any]]:
    """Decode all top-level protobuf fields in ``data`` as ``(field_num, wire_type, val)``."""
    pos = 0
    end = len(data)
    out: List[Tuple[int, int, Any]] = []
    while pos < end:
        tag, pos = decode_varint(data, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise LimitlessWireError("field number 0 is invalid")
        if wire_type == WIRE_VARINT:
            val, pos = decode_varint(data, pos)
        elif wire_type == WIRE_64BIT:
            if pos + 8 > end:
                raise LimitlessWireError("truncated 64-bit field")
            val = struct.unpack_from("<Q", data, pos)[0]
            pos += 8
        elif wire_type == WIRE_BYTES:
            length, pos = decode_varint(data, pos)
            if pos + length > end:
                raise LimitlessWireError("truncated length-delimited field")
            val = data[pos : pos + length]
            pos += length
        elif wire_type == WIRE_32BIT:
            if pos + 4 > end:
                raise LimitlessWireError("truncated 32-bit field")
            val = struct.unpack_from("<I", data, pos)[0]
            pos += 4
        else:
            raise LimitlessWireError(f"unsupported protobuf wire type: {wire_type}")
        out.append((field_num, wire_type, val))
    return out


def fields_map(data: bytes) -> Dict[int, List[Any]]:
    """Group decoded protobuf field values by field number."""
    grouped: Dict[int, List[Any]] = {}
    for field_num, _wire_type, val in decode_fields(data):
        grouped.setdefault(field_num, []).append(val)
    return grouped


def _typed_fields_map(data: bytes) -> Dict[int, List[Tuple[int, Any]]]:
    """Group decoded protobuf fields with their exact wire types by field number."""
    grouped: Dict[int, List[Tuple[int, Any]]] = {}
    for field_num, wire_type, val in decode_fields(data):
        grouped.setdefault(field_num, []).append((wire_type, val))
    return grouped


def _merge_embedded_fields(entries: Sequence[bytes]) -> Dict[int, List[Tuple[int, Any]]]:
    """Decode each embedded message occurrence within its own byte boundary and merge in wire order.

    Unlike concatenating raw bytes with ``b"".join(entries)``, decoding each occurrence
    separately rejects truncated fields inside an earlier occurrence instead of letting
    them consume bytes from a subsequent occurrence.
    """
    merged: Dict[int, List[Tuple[int, Any]]] = {}
    for entry in entries:
        for field_num, wire_type, val in decode_fields(entry):
            merged.setdefault(field_num, []).append((wire_type, val))
    return merged


def _require_typed_varint(
    tmap: Dict[int, List[Tuple[int, Any]]],
    field_num: int,
    *,
    default: Optional[int] = None,
) -> Optional[int]:
    """Validate EVERY occurrence of ``field_num`` is ``WIRE_VARINT`` and return the last value."""
    entries = tmap.get(field_num)
    if not entries:
        return default
    last_val: Optional[int] = None
    for wire_type, val in entries:
        if wire_type != WIRE_VARINT or not isinstance(val, int) or isinstance(val, bool):
            raise LimitlessWireError(f"protobuf field {field_num} requires WIRE_VARINT (got wire type {wire_type})")
        last_val = val
    return last_val


def _require_typed_bytes(
    tmap: Dict[int, List[Tuple[int, Any]]],
    field_num: int,
) -> List[bytes]:
    """Validate EVERY occurrence of ``field_num`` is ``WIRE_BYTES`` and return bytes list."""
    entries = tmap.get(field_num)
    if not entries:
        return []
    out: List[bytes] = []
    for wire_type, val in entries:
        if wire_type != WIRE_BYTES or not isinstance(val, (bytes, bytearray)):
            raise LimitlessWireError(f"protobuf field {field_num} requires WIRE_BYTES (got wire type {wire_type})")
        out.append(bytes(val))
    return out


# --------------------------------------------------------------------------- #
# Limitless BLE packet fragmentation & reassembly                             #
# --------------------------------------------------------------------------- #
# Header layout (BasedHardware/omi & pendant-cli):
#   field 1 (varint): message index
#   field 2 (varint): fragment seq (0-based)
#   field 3 (varint): total fragment count
#   field 4 (bytes):  raw payload slice of the inner protobuf message


def fragment_message(payload: bytes, *, index: int, chunk_size: int = 180) -> List[bytes]:
    """Split a serialized command protobuf into BLE-sized ``BLEData`` fragments."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    chunks = [payload[i : i + chunk_size] for i in range(0, len(payload), chunk_size)] or [b""]
    total = len(chunks)
    out: List[bytes] = []
    for seq, part in enumerate(chunks):
        pkt = (
            encode_varint_field(1, index)
            + encode_varint_field(2, seq)
            + encode_varint_field(3, total)
            + encode_bytes_field(4, part)
        )
        out.append(pkt)
    return out


MAX_BLE_FRAGMENTS = 512
MAX_BLE_MESSAGE_BYTES = 256 * 1024
MAX_PENDING_MESSAGES = 64


@dataclass
class BleFragmentReassembler:
    """Reassembles ``BLEData`` notification fragments into complete protobuf messages.

    Strictly validates wire types (preventing integer-as-byte-length OOM) and bounds
    fragment counts, assembled byte lengths, and concurrent incomplete messages.
    """

    _pending: Dict[int, Tuple[int, int, Dict[int, bytes]]] = field(default_factory=dict)

    def feed(self, packet: bytes) -> Optional[bytes]:
        """Feed one BLE notification packet; returns complete inner bytes when assembled."""
        tmap = _typed_fields_map(packet)
        index = _require_typed_varint(tmap, 1, default=0)
        seq = _require_typed_varint(tmap, 2, default=0)
        total = _require_typed_varint(tmap, 3, default=1)
        chunks = _require_typed_bytes(tmap, 4)
        assert index is not None and seq is not None and total is not None
        if total <= 0 or total > MAX_BLE_FRAGMENTS or seq < 0 or seq >= total:
            raise LimitlessWireError(f"invalid BLE fragment bounds: seq={seq}, total={total}")
        if not chunks:
            return None
        chunk = chunks[-1]
        if len(chunk) > MAX_BLE_MESSAGE_BYTES:
            raise LimitlessWireError("BLE fragment exceeds maximum message size")
        if total == 1:
            return chunk
        if index not in self._pending and len(self._pending) >= MAX_PENDING_MESSAGES:
            oldest = next(iter(self._pending))
            self._pending.pop(oldest, None)
        expected_total, acc_bytes, parts = self._pending.get(index, (total, 0, {}))
        if expected_total != total:
            self._pending.pop(index, None)
            raise LimitlessWireError("mismatched fragment total for message index")
        if seq not in parts:
            acc_bytes += len(chunk)
            if acc_bytes > MAX_BLE_MESSAGE_BYTES:
                self._pending.pop(index, None)
                raise LimitlessWireError("reassembled BLE message exceeds size limit")
            parts[seq] = chunk
            self._pending[index] = (expected_total, acc_bytes, parts)
        if len(parts) < expected_total:
            return None
        self._pending.pop(index, None)
        return b"".join(parts[i] for i in range(expected_total))


# --------------------------------------------------------------------------- #
# Limitless ServerCommand builders & PendantMessage parsers                   #
# --------------------------------------------------------------------------- #


def build_get_device_info_cmd(request_id: int = 1) -> bytes:
    """ServerCommand requesting DeviceInfo (field 1=request_id, field 2=empty message)."""
    return encode_varint_field(1, request_id) + encode_bytes_field(2, b"")


def build_get_device_status_cmd(request_id: int = 2) -> bytes:
    """ServerCommand requesting DeviceStatus (field 1=request_id, field 3=empty message)."""
    return encode_varint_field(1, request_id) + encode_bytes_field(3, b"")


def build_set_current_time_cmd(timestamp_ms: int, request_id: int = 3) -> bytes:
    """ServerCommand setting device UTC clock in milliseconds (field 4)."""
    inner = encode_varint_field(1, int(timestamp_ms))
    return encode_varint_field(1, request_id) + encode_bytes_field(4, inner)


def build_download_flash_pages_cmd(
    *,
    batch_mode: bool = True,
    real_time: bool = False,
    request_id: int = 4,
) -> bytes:
    """ServerCommand requesting non-destructive flash WAL page stream (field 8)."""
    inner = (
        encode_varint_field(1, 1 if batch_mode else 0)
        + encode_varint_field(2, 1 if real_time else 0)
    )
    return encode_varint_field(1, request_id) + encode_bytes_field(8, inner)


@dataclass(frozen=True)
class LimitlessDeviceInfo:
    firmware_version: Optional[str] = None
    hardware_version: Optional[str] = None
    serial_number: Optional[str] = None


@dataclass(frozen=True)
class LimitlessDeviceStatus:
    battery_percent: Optional[int] = None
    oldest_flash_page: Optional[int] = None
    newest_flash_page: Optional[int] = None


@dataclass(frozen=True)
class LimitlessFlashPage:
    page_index: int
    timestamp_ms: Optional[int]
    opus_frames: Tuple[bytes, ...]
    is_complete: bool = False


def _decode_str(raw: Any) -> Optional[str]:
    if not isinstance(raw, (bytes, bytearray)):
        return None
    text = bytes(raw).decode("utf-8", "replace").strip("\x00").strip()
    return text or None


def _parse_flash_page_fields(tmap: Dict[int, List[Tuple[int, Any]]]) -> LimitlessFlashPage:
    """Parse merged StorageBuffer / FlashPage protobuf fields carrying WAL AudioData Opus frames.

    Schema:
      field 1 (varint): page_index
      field 2 (varint): timestamp_ms
      field 3 (bytes, repeated): nested AudioData message whose field 1 (bytes) holds
          one or more raw Opus frame payloads. Empty AudioData messages (0 bytes or
          field 1 omitted) yield 0 frames; EVERY present field-1 frame (including 0-byte
          frames) is validated with RFC 6716 framing and wrong wire types raise
          ``LimitlessWireError``.
      field 4 (varint): is_complete (1 = end of batch)
    """
    page_index = _require_typed_varint(tmap, 1, default=0)
    assert page_index is not None
    timestamp_ms = _require_typed_varint(tmap, 2, default=None)
    complete_val = _require_typed_varint(tmap, 4, default=0)
    is_complete = bool(complete_val)
    opus_frames: List[bytes] = []
    for entry in _require_typed_bytes(tmap, 3):
        if not entry:
            continue  # Empty AudioData protobuf message -> 0 frames (valid protobuf)
        sub = _typed_fields_map(entry)
        for frame in _require_typed_bytes(sub, 1):
            try:
                opus_packet_samples_48k(frame)
            except OggOpusError as exc:
                raise LimitlessWireError(str(exc)) from exc
            opus_frames.append(frame)
    return LimitlessFlashPage(
        page_index=page_index,
        timestamp_ms=timestamp_ms,
        opus_frames=tuple(opus_frames),
        is_complete=is_complete,
    )


def extract_flash_page_index(payload: bytes) -> Optional[int]:
    """Best-effort extraction of FlashPage.page_index when audio or trailing fields fail.

    Walks each ``flash_page`` occurrence field-by-field so a valid ``page_index`` (field 1)
    decoded BEFORE a truncated trailing audio field is preserved for quarantine tracking.
    Treats an omitted field 1 as proto3 default ``0`` only when the page fields parse
    without truncation, and returns ``None`` if field 1 is malformed or truncated first.
    """
    try:
        tmap = _typed_fields_map(payload)
        page_entries = _require_typed_bytes(tmap, 4)
        if not page_entries:
            return None
        found: Optional[int] = None
        saw_truncation = False
        for entry in page_entries:
            pos = 0
            end = len(entry)
            while pos < end:
                try:
                    tag, pos = decode_varint(entry, pos)
                except LimitlessWireError:
                    saw_truncation = True
                    break
                field_num = tag >> 3
                wire_type = tag & 0x07
                if field_num <= 0:
                    return None
                if field_num == 1:
                    if wire_type != WIRE_VARINT:
                        return None
                    try:
                        found, pos = decode_varint(entry, pos)
                    except LimitlessWireError:
                        return None
                    continue
                try:
                    if wire_type == WIRE_VARINT:
                        _, pos = decode_varint(entry, pos)
                    elif wire_type == WIRE_64BIT:
                        if pos + 8 > end:
                            raise LimitlessWireError("truncated fixed64")
                        pos += 8
                    elif wire_type == WIRE_BYTES:
                        length, pos = decode_varint(entry, pos)
                        if pos + length > end:
                            raise LimitlessWireError("truncated bytes")
                        pos += length
                    elif wire_type == WIRE_32BIT:
                        if pos + 4 > end:
                            raise LimitlessWireError("truncated fixed32")
                        pos += 4
                    else:
                        return None
                except LimitlessWireError:
                    saw_truncation = True
                    break
            if saw_truncation:
                break
        if found is not None:
            return found
        return None if saw_truncation else 0
    except Exception:  # noqa: BLE001
        return None


def parse_pendant_message(payload: bytes) -> Dict[str, Any]:
    """Decode one reassembled Limitless ``PendantMessage`` protobuf.

    Per Protobuf embedded-message merge semantics, each repeated occurrence of an
    embedded message field is decoded independently within its own declared byte
    boundary and then merged in wire order.
    """
    tmap = _typed_fields_map(payload)
    out: Dict[str, Any] = {}
    info_entries = _require_typed_bytes(tmap, 2)
    if info_entries:
        sub = _merge_embedded_fields(info_entries)
        fw = _require_typed_bytes(sub, 1)
        hw = _require_typed_bytes(sub, 2)
        sn = _require_typed_bytes(sub, 3)
        out["device_info"] = LimitlessDeviceInfo(
            firmware_version=_decode_str(fw[-1]) if fw else None,
            hardware_version=_decode_str(hw[-1]) if hw else None,
            serial_number=_decode_str(sn[-1]) if sn else None,
        )
    status_entries = _require_typed_bytes(tmap, 3)
    if status_entries:
        sub = _merge_embedded_fields(status_entries)
        out["device_status"] = LimitlessDeviceStatus(
            battery_percent=_require_typed_varint(sub, 1, default=None),
            oldest_flash_page=_require_typed_varint(sub, 2, default=None),
            newest_flash_page=_require_typed_varint(sub, 3, default=None),
        )
    page_entries = _require_typed_bytes(tmap, 4)
    if page_entries:
        out["flash_page"] = _parse_flash_page_fields(_merge_embedded_fields(page_entries))
    return out


__all__ = [
    "LIMITLESS_RX_CHAR",
    "LIMITLESS_SERVICE_UUID",
    "LIMITLESS_TX_CHAR",
    "BleFragmentReassembler",
    "LimitlessDeviceInfo",
    "LimitlessDeviceStatus",
    "LimitlessFlashPage",
    "LimitlessWireError",
    "build_download_flash_pages_cmd",
    "build_get_device_info_cmd",
    "build_get_device_status_cmd",
    "build_set_current_time_cmd",
    "decode_fields",
    "decode_varint",
    "encode_bytes_field",
    "encode_string_field",
    "encode_varint",
    "encode_varint_field",
    "extract_flash_page_index",
    "fields_map",
    "fragment_message",
    "opus_packet_samples_48k",
    "parse_pendant_message",
    "write_ogg_opus",
]

"""Unit tests for zero-dependency Limitless Pendant protobuf wire codec and Ogg Opus writer."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from escuchito_core.capture.limitless_wire import (
    BleFragmentReassembler,
    LimitlessWireError,
    build_download_flash_pages_cmd,
    build_get_device_info_cmd,
    build_get_device_status_cmd,
    build_set_current_time_cmd,
    decode_fields,
    decode_varint,
    encode_bytes_field,
    encode_string_field,
    encode_varint,
    encode_varint_field,
    fragment_message,
    parse_pendant_message,
    write_ogg_opus,
)


class LimitlessWireCodecTests(unittest.TestCase):
    def test_varint_and_protobuf_wire_roundtrip(self):
        for val in (0, 1, 127, 128, 300, 16384, 1_764_800_000_000):
            encoded = encode_varint(val)
            decoded, next_pos = decode_varint(encoded, 0)
            self.assertEqual(decoded, val)
            self.assertEqual(next_pos, len(encoded))

        blob = (
            encode_varint_field(1, 42)
            + encode_string_field(2, "1.1.20")
            + encode_bytes_field(3, b"\x01\x02\x03")
        )
        fields = decode_fields(blob)
        self.assertEqual(fields, [(1, 0, 42), (2, 2, b"1.1.20"), (3, 2, b"\x01\x02\x03")])

        with self.assertRaises(LimitlessWireError):
            decode_varint(b"\x80\x80")

    def test_ble_fragmentation_and_reassembly(self):
        payload = b"X" * 420
        frags = fragment_message(payload, index=7, chunk_size=180)
        self.assertEqual(len(frags), 3)
        reassembler = BleFragmentReassembler()
        self.assertIsNone(reassembler.feed(frags[0]))
        self.assertIsNone(reassembler.feed(frags[2]))  # out-of-order delivery handled
        self.assertEqual(reassembler.feed(frags[1]), payload)

    def test_command_builders_and_pendant_message_parsing(self):
        info_cmd = decode_fields(build_get_device_info_cmd(1))
        self.assertEqual(info_cmd[0], (1, 0, 1))
        status_cmd = decode_fields(build_get_device_status_cmd(2))
        self.assertEqual(status_cmd[0], (1, 0, 2))
        time_cmd = decode_fields(build_set_current_time_cmd(1_764_800_000_000, 3))
        self.assertEqual(time_cmd[0], (1, 0, 3))
        dl_cmd = decode_fields(build_download_flash_pages_cmd(batch_mode=True, real_time=False, request_id=4))
        self.assertEqual(dl_cmd[0], (1, 0, 4))

        dev_info = (
            encode_string_field(1, "1.1.20")
            + encode_string_field(2, "LSPT01")
            + encode_string_field(3, "SN-999")
        )
        dev_status = (
            encode_varint_field(1, 87)
            + encode_varint_field(2, 10)
            + encode_varint_field(3, 12)
        )
        audio_entry = (
            encode_bytes_field(1, b"\xf8\xff\xfeopus-frame-1")
            + encode_bytes_field(1, b"\xf8\xff\xfeopus-frame-2")
        )
        flash_page = (
            encode_varint_field(1, 10)
            + encode_varint_field(2, 1_764_800_000_000)
            + encode_bytes_field(3, audio_entry)
            + encode_varint_field(4, 1)
        )
        msg = (
            encode_bytes_field(2, dev_info)
            + encode_bytes_field(3, dev_status)
            + encode_bytes_field(4, flash_page)
        )
        parsed = parse_pendant_message(msg)
        self.assertEqual(parsed["device_info"].firmware_version, "1.1.20")
        self.assertEqual(parsed["device_status"].battery_percent, 87)
        self.assertEqual(parsed["flash_page"].page_index, 10)
        self.assertEqual(len(parsed["flash_page"].opus_frames), 2)
        self.assertTrue(parsed["flash_page"].is_complete)

        # Empty AudioData entry is valid protobuf (0 frames); truncated code-3 Opus raises LimitlessWireError
        empty_audio_page = encode_bytes_field(
            4, encode_varint_field(1, 11) + encode_bytes_field(3, b"") + encode_varint_field(4, 1)
        )
        self.assertEqual(parse_pendant_message(empty_audio_page)["flash_page"].opus_frames, ())
        bad_opus_page = encode_bytes_field(
            4, encode_varint_field(1, 12) + encode_bytes_field(3, encode_bytes_field(1, b"\x03"))
        )
        with self.assertRaises(LimitlessWireError):
            parse_pendant_message(bad_opus_page)
        # Code-3 packet with padding flag (0x40) but missing padding length byte rejected
        bad_pad_page = encode_bytes_field(
            4, encode_varint_field(1, 13) + encode_bytes_field(3, encode_bytes_field(1, b"\x03\x41"))
        )
        with self.assertRaises(LimitlessWireError):
            parse_pendant_message(bad_pad_page)
        # Wrong wire type on field 4 (bytes or fixed32 instead of varint) rejected
        bad_complete_wire = encode_bytes_field(
            4, encode_varint_field(1, 14) + encode_bytes_field(4, b"\x00")
        )
        with self.assertRaises(LimitlessWireError):
            parse_pendant_message(bad_complete_wire)
        # fixed32 (wire type 5) on field 4 must also be rejected
        bad_fixed32_complete = encode_bytes_field(
            4, encode_varint_field(1, 15) + bytes([(4 << 3) | 5, 1, 0, 0, 0])
        )
        with self.assertRaises(LimitlessWireError):
            parse_pendant_message(bad_fixed32_complete)
        # Present zero-byte Opus frame in AudioData field 1 must be rejected (never treated as empty page)
        empty_opus_frame = encode_bytes_field(
            4, encode_varint_field(1, 16) + encode_bytes_field(3, encode_bytes_field(1, b""))
        )
        with self.assertRaises(LimitlessWireError):
            parse_pendant_message(empty_opus_frame)
        # Repeated flash_page occurrences merge in wire order (preserving earlier audio + later is_complete)
        split_msg = (
            encode_bytes_field(4, encode_varint_field(1, 20) + encode_bytes_field(3, encode_bytes_field(1, b"\xf8\xff\xfeabc")))
            + encode_bytes_field(4, encode_varint_field(1, 20) + encode_varint_field(4, 1))
        )
        merged_page = parse_pendant_message(split_msg)["flash_page"]
        self.assertEqual(merged_page.page_index, 20)
        self.assertEqual(len(merged_page.opus_frames), 1)
        self.assertTrue(merged_page.is_complete)
        # Payload-free BLE fragment with fixed32 header field still rejected
        bad_hdr_no_payload = bytes([(1 << 3) | 5, 1, 0, 0, 0])
        with self.assertRaises(LimitlessWireError):
            BleFragmentReassembler().feed(bad_hdr_no_payload)
        # 11-byte varint overflow rejected
        with self.assertRaises(LimitlessWireError):
            decode_varint(b"\x80" * 10 + b"\x01")

    def test_reassembler_rejects_malformed_field_types_and_bounds_pending(self):
        reassembler = BleFragmentReassembler()
        bad_pkt = (
            encode_varint_field(1, 1)
            + encode_varint_field(2, 1)
            + encode_varint_field(3, 0)
            + encode_varint_field(4, 999_999_999)
        )
        with self.assertRaises(LimitlessWireError):
            reassembler.feed(bad_pkt)

        too_many = (
            encode_varint_field(1, 2)
            + encode_varint_field(2, 0)
            + encode_varint_field(3, 10_000)
            + encode_bytes_field(4, b"x")
        )
        with self.assertRaises(LimitlessWireError):
            reassembler.feed(too_many)

        for idx in range(100):
            pkt = (
                encode_varint_field(1, idx + 10)
                + encode_varint_field(2, 0)
                + encode_varint_field(3, 2)
                + encode_bytes_field(4, b"part0")
            )
            self.assertIsNone(reassembler.feed(pkt))
        self.assertLessEqual(len(reassembler._pending), 64)

    def test_write_ogg_opus_streams_valid_ogg_header_and_pages(self):
        import struct
        with tempfile.TemporaryDirectory() as tmp:
            frames = (b"\xf8\xff\xfe" + b"\x00" * 600 for _ in range(120))
            out = write_ogg_opus(Path(tmp) / "clip.opus", frames)
            raw = out.read_bytes()
            self.assertTrue(raw.startswith(b"OggS"))
            self.assertIn(b"OpusHead", raw)
            self.assertIn(b"OpusTags", raw)
            self.assertGreaterEqual(raw.count(b"OggS"), 4)

            # 25 valid 80 ms packets (config 2 = SILK NB 40 ms -> 1920 samples, code 1 = 2 frames -> 3840 samples/pkt)
            # must advance the audio page granule to exactly 25 * 3840 = 96,000 samples.
            pkt_80ms = bytes([(2 << 3) | 1]) + b"\x11\x22"
            out80 = write_ogg_opus(Path(tmp) / "clip80.opus", [pkt_80ms] * 25)
            data80 = out80.read_bytes()
            # Find the 3rd OggS page (first audio page) and read its little-endian int64 granule at offset +6
            positions = []
            idx = 0
            while True:
                pos = data80.find(b"OggS", idx)
                if pos == -1:
                    break
                positions.append(pos)
                idx = pos + 4
            self.assertEqual(len(positions), 3)
            (granule,) = struct.unpack("<q", data80[positions[2] + 6 : positions[2] + 14])
            self.assertEqual(granule, 96_000)

    def test_truncated_embedded_occurrence_and_empty_fragment_bounds(self):
        from escuchito_core.capture.limitless_wire import extract_flash_page_index

        truncated_occ1 = b"\x0a\x0aAB"  # field 1 (bytes), length=10, only 2 bytes present
        valid_occ2 = encode_string_field(2, "LSPT01-EXTRA-BYTES")
        malformed_msg = encode_bytes_field(2, truncated_occ1) + encode_bytes_field(2, valid_occ2)
        with self.assertRaises(LimitlessWireError):
            parse_pendant_message(malformed_msg)

        bad_fp_msg = encode_bytes_field(4, b"\x1a\x0aAB") + encode_bytes_field(4, encode_varint_field(1, 5))
        with self.assertRaises(LimitlessWireError):
            parse_pendant_message(bad_fp_msg)
        self.assertIsNone(extract_flash_page_index(bad_fp_msg))

        # Page index 12 decoded BEFORE a truncated trailing audio field MUST be preserved for quarantine!
        p12_trunc_audio = encode_bytes_field(4, encode_varint_field(1, 12) + b"\x1a\x20short")
        with self.assertRaises(LimitlessWireError):
            parse_pendant_message(p12_trunc_audio)
        self.assertEqual(extract_flash_page_index(p12_trunc_audio), 12)

        reasm = BleFragmentReassembler()
        bad_frag = encode_varint_field(1, 1) + encode_varint_field(2, 5) + encode_varint_field(3, 2)
        with self.assertRaises(LimitlessWireError):
            reasm.feed(bad_frag)


if __name__ == "__main__":
    unittest.main()

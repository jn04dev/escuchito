"""Recovery, continuity, reset, quarantine, and wire-boundary tests for Limitless drain."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

from escuchito_core.capture.limitless_adapter import (
    LimitlessDrainOrchestrator,
    drain_flash_pages,
    read_last_page,
    write_last_page,
)
from escuchito_core.capture.limitless_spool import read_cursor_anchor
from escuchito_core.capture.limitless_wire import (
    LIMITLESS_RX_CHAR,
    BleFragmentReassembler,
    LimitlessWireError,
    encode_bytes_field,
    encode_string_field,
    encode_varint_field,
    extract_flash_page_index,
    fragment_message,
    parse_pendant_message,
)
from escuchito_core.db import open_db


class _ScriptedClient:
    def __init__(self, messages):
        self.notify_cb = None
        self.written = []
        self.messages = messages

    async def start_notify(self, _char, cb):
        self.notify_cb = cb

    async def stop_notify(self, _char):
        self.notify_cb = None

    async def write_gatt_char(self, _char, data, response=False):
        self.written.append(bytes(data))
        if len(self.written) == 4 and self.notify_cb is not None:
            for idx, msg in enumerate(self.messages, start=1):
                for frag in fragment_message(msg, index=idx, chunk_size=64):
                    self.notify_cb(LIMITLESS_RX_CHAR, bytearray(frag))


def _page(idx: int, ts_ms: int, payload_byte: bytes, complete: int = 0) -> bytes:
    return encode_bytes_field(
        4,
        encode_varint_field(1, idx)
        + encode_varint_field(2, ts_ms)
        + encode_bytes_field(3, encode_bytes_field(1, b"\xf8\xff\xfe" + payload_byte * 20))
        + encode_varint_field(4, complete),
    )


def _empty_page(idx: int, complete: int = 0) -> bytes:
    return encode_bytes_field(
        4,
        encode_varint_field(1, idx) + encode_varint_field(4, complete),
    )


def _status(oldest: int, newest: int) -> bytes:
    return encode_bytes_field(
        3,
        encode_varint_field(1, 80)
        + encode_varint_field(2, oldest)
        + encode_varint_field(3, newest),
    )


class LimitlessRecoveryTests(unittest.TestCase):
    def test_lost_middle_page_reset_quarantine_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # 1) Page 1 arrives twice (deduped) + page 3 arrives, page 2 is LOST in transit.
            c1 = _ScriptedClient([
                _status(1, 3),
                _page(1, 1_764_800_000_000, b"\x11", 0),
                _page(1, 1_764_800_000_000, b"\x11", 0),
                _page(3, 1_764_800_020_000, b"\x33", 1),
            ])
            r1 = asyncio.run(drain_flash_pages(c1, conn, root / "staging", address="LIM-GAP", idle_timeout_s=0.1))
            self.assertFalse(r1.completed)
            self.assertEqual(r1.last_page_index, 1)
            self.assertEqual(r1.frames_written, 1)
            self.assertEqual(read_last_page(conn, "LIM-GAP"), 1)

            # 2) Next drain delivers pages 1..3 intact: page 1 verified+skipped, pages 2-3 imported!
            c2 = _ScriptedClient([
                _status(1, 3),
                _page(1, 1_764_800_000_000, b"\x11", 0),
                _page(2, 1_764_800_010_000, b"\x22", 0),
                _page(3, 1_764_800_020_000, b"\x33", 1),
            ])
            r2 = asyncio.run(drain_flash_pages(c2, conn, root / "staging", address="LIM-GAP", idle_timeout_s=0.1))
            self.assertTrue(r2.completed)
            self.assertEqual(r2.pages_skipped, 1)
            self.assertEqual(r2.frames_written, 2)
            self.assertEqual(read_last_page(conn, "LIM-GAP"), 3)

            # 3) Pendant reset restarts numbering at pages 1..2 (< cursor 3): detected & imported!
            c3 = _ScriptedClient([
                _status(1, 2),
                _page(1, 1_764_900_000_000, b"\x44", 0),
                _page(2, 1_764_900_010_000, b"\x55", 1),
            ])
            r3 = asyncio.run(drain_flash_pages(c3, conn, root / "staging", address="LIM-GAP", idle_timeout_s=0.1))
            self.assertTrue(r3.completed)
            self.assertEqual(r3.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-GAP"), 2)

            # 3b) Reset pendant that ALREADY recorded past old cursor (pages 1..4 with new content):
            # fingerprint mismatch on anchor page 2 resets cursor to -1 without skipping new pages 1..2!
            c3b = _ScriptedClient([
                _status(1, 4),
                _page(1, 1_764_910_000_000, b"\xa1", 0),
                _page(2, 1_764_910_010_000, b"\xa2", 0),
                _page(3, 1_764_910_020_000, b"\xa3", 0),
                _page(4, 1_764_910_030_000, b"\xa4", 1),
            ])
            r3b = asyncio.run(drain_flash_pages(c3b, conn, root / "staging", address="LIM-GAP", idle_timeout_s=0.1))
            self.assertFalse(r3b.completed)
            self.assertEqual(read_last_page(conn, "LIM-GAP"), -1)

            c3c = _ScriptedClient([
                _status(1, 4),
                _page(1, 1_764_910_000_000, b"\xa1", 0),
                _page(2, 1_764_910_010_000, b"\xa2", 0),
                _page(3, 1_764_910_020_000, b"\xa3", 0),
                _page(4, 1_764_910_030_000, b"\xa4", 1),
            ])
            r3c = asyncio.run(drain_flash_pages(c3c, conn, root / "staging", address="LIM-GAP", idle_timeout_s=0.1))
            self.assertTrue(r3c.completed)
            self.assertEqual(r3c.frames_written, 4)
            self.assertEqual(read_last_page(conn, "LIM-GAP"), 4)

            # 4) Dropped page 0 (known oldest=0 OR unknown status) must NOT advance cursor
            r_zero = asyncio.run(
                drain_flash_pages(
                    _ScriptedClient([_status(0, 2), _page(1, 1_764_950_000_000, b"\x66", 0), _page(2, 1_764_950_010_000, b"\x77", 1)]),
                    conn, root / "staging", address="LIM-ZERO", idle_timeout_s=0.1,
                )
            )
            self.assertFalse(r_zero.completed)
            self.assertEqual(read_last_page(conn, "LIM-ZERO"), -1)

            r_nostat = asyncio.run(
                drain_flash_pages(
                    _ScriptedClient([_page(1, 1_764_955_000_000, b"\x67", 1)]),
                    conn, root / "staging", address="LIM-NOSTAT", idle_timeout_s=0.1,
                )
            )
            self.assertFalse(r_nostat.completed)
            self.assertEqual(read_last_page(conn, "LIM-NOSTAT"), -1)

            # 5) Cancelling a replay with cursor=100 preserves cursor=100
            write_last_page(conn, "LIM-CANCEL", 100)
            cancel_ev = asyncio.Event()
            cancel_ev.set()
            r_cancel = asyncio.run(
                drain_flash_pages(
                    _ScriptedClient([_status(1, 120), _page(1, 1_764_960_000_000, b"\x88", 0)]),
                    conn, root / "staging", address="LIM-CANCEL", idle_timeout_s=0.1, cancel_event=cancel_ev,
                )
            )
            self.assertFalse(r_cancel.completed)
            self.assertEqual(read_last_page(conn, "LIM-CANCEL"), 100)

            # 6) Persistently corrupt page blocks retries 1-2, quarantines on attempt 3 so page 2 imports
            bad_page_1 = encode_bytes_field(
                4, encode_varint_field(1, 1) + encode_bytes_field(3, encode_bytes_field(1, b"\x03"))
            )
            mk_corrupt = lambda: _ScriptedClient([
                _status(0, 2),
                _page(0, 1_764_970_000_000, b"\xaa", 0),
                bad_page_1,
                _page(2, 1_764_970_020_000, b"\xbb", 1),
            ])
            self.assertFalse(asyncio.run(drain_flash_pages(mk_corrupt(), conn, root / "staging", address="LIM-CORRUPT", idle_timeout_s=0.1)).completed)
            self.assertEqual(read_last_page(conn, "LIM-CORRUPT"), 0)
            self.assertFalse(asyncio.run(drain_flash_pages(mk_corrupt(), conn, root / "staging", address="LIM-CORRUPT", idle_timeout_s=0.1)).completed)
            self.assertEqual(read_last_page(conn, "LIM-CORRUPT"), 0)
            r_c3 = asyncio.run(drain_flash_pages(mk_corrupt(), conn, root / "staging", address="LIM-CORRUPT", idle_timeout_s=0.1))
            self.assertTrue(r_c3.completed)
            self.assertEqual(read_last_page(conn, "LIM-CORRUPT"), 2)
            skip_ev = conn.execute("SELECT payload FROM events WHERE kind='limitless_page_skipped'").fetchone()
            self.assertEqual(json.loads(skip_ev[0])["page_index"], 1)

            # Subsequent drain that still sees old quarantined corrupt page 1 + new page 3 MUST complete cleanly
            c_after_q = _ScriptedClient([
                _status(0, 3),
                _page(0, 1_764_970_000_000, b"\xaa", 0),
                bad_page_1,
                _page(2, 1_764_970_020_000, b"\xbb", 0),
                _page(3, 1_764_970_030_000, b"\xcc", 1),
            ])
            r_c4 = asyncio.run(drain_flash_pages(c_after_q, conn, root / "staging", address="LIM-CORRUPT", idle_timeout_s=0.1))
            self.assertTrue(r_c4.completed)
            self.assertEqual(r_c4.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-CORRUPT"), 3)

    def test_dropped_anchor_page_refuses_to_advance_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # Drain 1 imports pages 1..2 -> cursor=2, anchor=(2, fp2)
            c1 = _ScriptedClient([
                _status(1, 2),
                _page(1, 1_764_800_000_000, b"\x11", 0),
                _page(2, 1_764_800_010_000, b"\x22", 1),
            ])
            r1 = asyncio.run(drain_flash_pages(c1, conn, root / "staging", address="LIM-DROP-ANC", idle_timeout_s=0.1))
            self.assertTrue(r1.completed)
            self.assertEqual(read_last_page(conn, "LIM-DROP-ANC"), 2)
            self.assertEqual(read_cursor_anchor(conn, "LIM-DROP-ANC")[0], 2)

            # Drain 2: anchor page 2 is DROPPED in transit while oldest=1 <= 2 and pages 3..4 arrive.
            # MUST refuse to advance past 2 so a dropped anchor never skips continuity verification!
            c2 = _ScriptedClient([
                _status(1, 4),
                _page(3, 1_764_910_020_000, b"\xcc", 0),
                _page(4, 1_764_910_030_000, b"\xdd", 1),
            ])
            r2 = asyncio.run(drain_flash_pages(c2, conn, root / "staging", address="LIM-DROP-ANC", idle_timeout_s=0.1))
            self.assertFalse(r2.completed)
            self.assertEqual(r2.recordings_ingested, 0)
            self.assertEqual(read_last_page(conn, "LIM-DROP-ANC"), 2)

            # Drain 3: flash ring genuinely wrapped past anchor (oldest=3 > anchor 2) -> allowed to advance!
            c3 = _ScriptedClient([
                _status(3, 4),
                _page(3, 1_764_920_000_000, b"\xee", 0),
                _page(4, 1_764_920_010_000, b"\xff", 1),
            ])
            r3 = asyncio.run(drain_flash_pages(c3, conn, root / "staging", address="LIM-DROP-ANC", idle_timeout_s=0.1))
            self.assertTrue(r3.completed)
            self.assertEqual(r3.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-DROP-ANC"), 4)

    def test_trailing_empty_page_retains_content_anchor_for_reset_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # Drain 1: page 1 has audio, page 2 is empty -> last_page=2, anchor stays at page 1!
            c1 = _ScriptedClient([
                _status(1, 2),
                _page(1, 1_764_800_000_000, b"\x11", 0),
                _empty_page(2, complete=1),
            ])
            r1 = asyncio.run(drain_flash_pages(c1, conn, root / "staging", address="LIM-EMPTY-ANC", idle_timeout_s=0.1))
            self.assertTrue(r1.completed)
            self.assertEqual(read_last_page(conn, "LIM-EMPTY-ANC"), 2)
            anchor_idx, anchor_fp = read_cursor_anchor(conn, "LIM-EMPTY-ANC")
            self.assertEqual(anchor_idx, 1)
            self.assertTrue(anchor_fp)

            # Drain 2: factory-reset pendant writes NEW audio on page 1, empty page 2, new audio page 3.
            # Because anchor stayed on page 1 (NOT empty page 2), divergence IS caught and cursor resets!
            c2 = _ScriptedClient([
                _status(1, 3),
                _page(1, 1_764_990_000_000, b"\x99", 0),
                _empty_page(2, complete=0),
                _page(3, 1_764_990_020_000, b"\x88", 1),
            ])
            r2 = asyncio.run(drain_flash_pages(c2, conn, root / "staging", address="LIM-EMPTY-ANC", idle_timeout_s=0.1))
            self.assertFalse(r2.completed)
            self.assertEqual(read_last_page(conn, "LIM-EMPTY-ANC"), -1)

            # Drain 3: anchor page 100 rolled off flash while oldest=105 overlaps cursor=120 -> MUST reset & replay 105..130!
            write_last_page(conn, "LIM-ROLLOVER", 100, fingerprint="old-fp-100", anchor_page=100)
            write_last_page(conn, "LIM-ROLLOVER", 120)
            c_roll = _ScriptedClient([
                _status(105, 106),
                _page(105, 1_764_995_000_000, b"\x41", 0),
                _page(106, 1_764_995_010_000, b"\x42", 1),
            ])
            # Also test oldest=105, newest=121 (overlaps cursor 120 AND reaches past it!)
            c_roll_past = _ScriptedClient([
                _status(105, 121),
                _page(105, 1_764_995_000_000, b"\x41", 0),
                _page(121, 1_764_995_010_000, b"\x42", 1),
            ])
            r_roll = asyncio.run(drain_flash_pages(c_roll_past, conn, root / "staging", address="LIM-ROLLOVER", idle_timeout_s=0.1))
            self.assertFalse(r_roll.completed)
            self.assertEqual(read_last_page(conn, "LIM-ROLLOVER"), -1)
            r_roll2 = asyncio.run(drain_flash_pages(c_roll, conn, root / "staging", address="LIM-ROLLOVER", idle_timeout_s=0.1))
            self.assertTrue(r_roll2.completed)
            self.assertEqual(r_roll2.frames_written, 2)
            self.assertEqual(read_last_page(conn, "LIM-ROLLOVER"), 106)

    def test_empty_first_drain_does_not_set_unanchored_cursor_and_corrupt_page_zero_quarantines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # 1) Empty-only first drain MUST leave cursor at -1 so a reset placing audio at page 0 imports both 0 & 1
            r_empty = asyncio.run(
                drain_flash_pages(
                    _ScriptedClient([_status(0, 0), _empty_page(0, complete=1)]),
                    conn, root / "staging", address="LIM-EMPTY-FIRST", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_empty.completed)
            self.assertEqual(read_last_page(conn, "LIM-EMPTY-FIRST"), -1)
            r_after = asyncio.run(
                drain_flash_pages(
                    _ScriptedClient([
                        _status(0, 1),
                        _page(0, 1_764_980_000_000, b"\x11", 0),
                        _page(1, 1_764_980_010_000, b"\x22", 1),
                    ]),
                    conn, root / "staging", address="LIM-EMPTY-FIRST", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_after.completed)
            self.assertEqual(r_after.frames_written, 2)
            self.assertEqual(read_last_page(conn, "LIM-EMPTY-FIRST"), 1)

            # 2) Corrupt page 0 with omitted proto3 field 1 extracts index 0 and quarantines after 3 tries
            bad_page_0 = encode_bytes_field(4, encode_bytes_field(3, encode_bytes_field(1, b"\x03")))
            self.assertEqual(extract_flash_page_index(bad_page_0), 0)
            # Explicitly malformed field 1 wire type still returns None
            bad_field1 = encode_bytes_field(4, encode_bytes_field(1, b"bad"))
            self.assertIsNone(extract_flash_page_index(bad_field1))

            mk_bad0 = lambda: _ScriptedClient([
                _status(0, 1),
                bad_page_0,
                _page(1, 1_764_985_000_000, b"\x33", 1),
            ])
            self.assertFalse(asyncio.run(drain_flash_pages(mk_bad0(), conn, root / "staging", address="LIM-BAD0", idle_timeout_s=0.1)).completed)
            self.assertFalse(asyncio.run(drain_flash_pages(mk_bad0(), conn, root / "staging", address="LIM-BAD0", idle_timeout_s=0.1)).completed)
            r3 = asyncio.run(drain_flash_pages(mk_bad0(), conn, root / "staging", address="LIM-BAD0", idle_timeout_s=0.1))
            self.assertTrue(r3.completed)
            self.assertEqual(r3.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-BAD0"), 1)

            # 3) Two consecutive corrupt leading pages (0 and 1) before valid audio page 2:
            # page 0 quarantines on try 3 (persisted), page 1 quarantines on try 6, and page 2 imports!
            bad_page_1_lead = encode_bytes_field(
                4, encode_varint_field(1, 1) + encode_bytes_field(3, encode_bytes_field(1, b"\x03"))
            )
            mk_bad01 = lambda: _ScriptedClient([
                _status(0, 2),
                bad_page_0,
                bad_page_1_lead,
                _page(2, 1_764_988_000_000, b"\x44", 1),
            ])
            for _ in range(5):
                res_partial = asyncio.run(
                    drain_flash_pages(mk_bad01(), conn, root / "staging", address="LIM-BAD01", idle_timeout_s=0.1)
                )
                self.assertFalse(res_partial.completed)
            res_6 = asyncio.run(
                drain_flash_pages(mk_bad01(), conn, root / "staging", address="LIM-BAD01", idle_timeout_s=0.1)
            )
            self.assertTrue(res_6.completed)
            self.assertEqual(res_6.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-BAD01"), 2)

            # 4) Disk-full spool write error on final page MUST return completed=False and keep cursor -1
            c_io = _ScriptedClient([_page(0, 1_764_990_000_000, b"\x55", 1)])
            with mock.patch("escuchito_core.capture.limitless_drain.write_spool_frames", side_effect=OSError(28, "No space left on device")):
                r_io = asyncio.run(drain_flash_pages(c_io, conn, root / "staging", address="LIM-IOERR", idle_timeout_s=0.1))
            self.assertFalse(r_io.completed)
            self.assertEqual(r_io.recordings_ingested, 0)
            self.assertEqual(read_last_page(conn, "LIM-IOERR"), -1)

            # 5) Retransmitted valid copy of a failed page in the same batch completes cleanly
            c_retx = _ScriptedClient([_status(0, 0), bad_page_0, _page(0, 1_764_991_000_000, b"\x66", 1)])
            r_retx = asyncio.run(drain_flash_pages(c_retx, conn, root / "staging", address="LIM-RETX", idle_timeout_s=0.1))
            self.assertTrue(r_retx.completed)
            self.assertEqual(r_retx.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-RETX"), 0)


if __name__ == "__main__":
    unittest.main()

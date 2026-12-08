"""Tests for Limitless empty-page range compression, flash-wrap reporting, and identical-audio separation."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from escuchito_core.capture.limitless_adapter import drain_flash_pages, read_last_page, write_last_page
from escuchito_core.capture.limitless_ranges import EmptyPageRanges
from escuchito_core.capture.limitless_spool import read_cursor_anchor
from escuchito_core.capture.limitless_wire import (
    LIMITLESS_RX_CHAR,
    encode_bytes_field,
    encode_varint_field,
    fragment_message,
)
from escuchito_core.db import open_db


class _BulkClient:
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
                for frag in fragment_message(msg, index=idx, chunk_size=240):
                    self.notify_cb(LIMITLESS_RX_CHAR, bytearray(frag))


def _page(idx: int, ts_ms: int, payload_byte: bytes, complete: int = 0) -> bytes:
    return encode_bytes_field(
        4,
        encode_varint_field(1, idx)
        + encode_varint_field(2, ts_ms)
        + encode_bytes_field(3, encode_bytes_field(1, b"\xf8\xff\xfe" + payload_byte * 20))
        + encode_varint_field(4, complete),
    )


def _empty(idx: int, complete: int = 0) -> bytes:
    return encode_bytes_field(4, encode_varint_field(1, idx) + encode_varint_field(4, complete))


def _status(oldest: int, newest: int) -> bytes:
    return encode_bytes_field(
        3,
        encode_varint_field(1, 80) + encode_varint_field(2, oldest) + encode_varint_field(3, newest),
    )


class LimitlessRangesAndLossTests(unittest.TestCase):
    def test_empty_page_ranges_compress_and_detect_gaps(self):
        ranges = EmptyPageRanges(max_ranges=4)
        for i in range(5000):
            self.assertTrue(ranges.add(i))
        self.assertEqual(len(ranges), 1)
        self.assertEqual(ranges.range_end(0), 4999)
        self.assertTrue(ranges.contains(2500))
        self.assertFalse(ranges.contains(5000))
        self.assertTrue(ranges.add(5002))
        self.assertEqual(len(ranges), 2)
        self.assertTrue(ranges.add(5001))
        self.assertEqual(len(ranges), 2)
        self.assertTrue(ranges.add(5000))
        self.assertEqual(len(ranges), 1)
        self.assertEqual(ranges.range_end(0), 5002)

    def test_identical_audio_separated_by_gap_creates_two_distinct_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # Page 0 and Page 1 carry IDENTICAL Opus packets, 120 seconds apart (> 60 s gap).
            c = _BulkClient([
                _status(0, 1),
                _page(0, 1_764_800_000_000, b"\xaa", 0),
                _page(1, 1_764_800_120_000, b"\xaa", 1),
            ])
            res = asyncio.run(drain_flash_pages(c, conn, root / "staging", address="LIM-IDENT", idle_timeout_s=0.1))
            self.assertTrue(res.completed)
            self.assertEqual(res.recordings_ingested, 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 2)
            self.assertEqual(read_last_page(conn, "LIM-IDENT"), 1)

    def test_flash_ring_overwrite_records_loss_event_and_imports_surviving_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            write_last_page(conn, "LIM-WRAP", 10, fingerprint="old-fp-10", anchor_page=10)
            # Flash ring wrapped so oldest=20 (pages 11..19 overwritten) and surviving audio is at 20..21
            c = _BulkClient([
                _status(20, 21),
                _page(20, 1_764_900_000_000, b"\x11", 0),
                _page(21, 1_764_900_010_000, b"\x22", 1),
            ])
            res = asyncio.run(drain_flash_pages(c, conn, root / "staging", address="LIM-WRAP", idle_timeout_s=0.1))
            self.assertFalse(res.completed)
            self.assertEqual(res.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-WRAP"), 21)
            ev = conn.execute("SELECT payload FROM events WHERE kind='limitless_flash_wrapped'").fetchone()
            self.assertIsNotNone(ev)
            payload = json.loads(ev[0])
            self.assertEqual(payload["missing_from"], 11)
            self.assertEqual(payload["missing_to"], 19)

            # If oldest advances to 11 AFTER page 10 was already recovered into spool (cursor=9, pages 10..12),
            # page 10 MUST be retained and imported with zero loss!
            write_last_page(conn, "LIM-RECOV-WRAP", 9, fingerprint="old-fp-9", anchor_page=9)
            c_recov = _BulkClient([
                _page(10, 1_764_905_000_000, b"\x31", 0),
                _status(11, 12),
                _page(11, 1_764_905_010_000, b"\x32", 0),
                _page(12, 1_764_905_020_000, b"\x33", 1),
            ])
            r_recov = asyncio.run(drain_flash_pages(c_recov, conn, root / "staging", address="LIM-RECOV-WRAP", idle_timeout_s=0.1))
            self.assertTrue(r_recov.completed)
            self.assertEqual(r_recov.frames_written, 3)
            self.assertEqual(read_last_page(conn, "LIM-RECOV-WRAP"), 12)

    def test_thousands_of_leading_empty_pages_do_not_overflow_before_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # 4,200 leading empty pages (> MAX_SPOOLED_PAGES=4096) followed by valid audio page 4200
            msgs = [_status(0, 4200)] + [_empty(i, 0) for i in range(4200)] + [
                _page(4200, 1_764_950_000_000, b"\x77", 1)
            ]
            res = asyncio.run(
                drain_flash_pages(_BulkClient(msgs), conn, root / "staging", address="LIM-LEAD-EMPTY", idle_timeout_s=0.5)
            )
            self.assertTrue(res.completed)
            self.assertEqual(res.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-LEAD-EMPTY"), 4200)
            self.assertEqual(read_cursor_anchor(conn, "LIM-LEAD-EMPTY")[0], 4200)

    def test_corrupt_saved_anchor_resets_after_3_retries_so_newer_audio_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # Drain 1 imports page 0 -> cursor=0, anchor=0
            r1 = asyncio.run(
                drain_flash_pages(
                    _BulkClient([_status(0, 0), _page(0, 1_764_960_000_000, b"\x11", 1)]),
                    conn, root / "staging", address="LIM-CORR-ANC", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r1.completed)
            self.assertEqual(read_last_page(conn, "LIM-CORR-ANC"), 0)

            # Now saved anchor page 0 becomes corrupt on flash while new audio arrives on page 1!
            bad_p0 = encode_bytes_field(4, encode_varint_field(1, 0) + encode_bytes_field(3, encode_bytes_field(1, b"\x03")))
            mk = lambda: _BulkClient([_status(0, 1), bad_p0, _page(1, 1_764_960_020_000, b"\x22", 1)])
            # Tries 1-2 keep cursor=0; try 3 resets cursor=-1 and logs limitless_anchor_corrupt
            self.assertFalse(asyncio.run(drain_flash_pages(mk(), conn, root / "staging", address="LIM-CORR-ANC", idle_timeout_s=0.1)).completed)
            self.assertEqual(read_last_page(conn, "LIM-CORR-ANC"), 0)
            self.assertFalse(asyncio.run(drain_flash_pages(mk(), conn, root / "staging", address="LIM-CORR-ANC", idle_timeout_s=0.1)).completed)
            self.assertEqual(read_last_page(conn, "LIM-CORR-ANC"), 0)
            self.assertFalse(asyncio.run(drain_flash_pages(mk(), conn, root / "staging", address="LIM-CORR-ANC", idle_timeout_s=0.1)).completed)
            self.assertEqual(read_last_page(conn, "LIM-CORR-ANC"), -1)
            self.assertIsNotNone(conn.execute("SELECT 1 FROM events WHERE kind='limitless_anchor_corrupt'").fetchone())
            # Subsequent retries quarantine corrupt page 0 and import valid page 1 cleanly!
            for _ in range(2):
                asyncio.run(drain_flash_pages(mk(), conn, root / "staging", address="LIM-CORR-ANC", idle_timeout_s=0.1))
            r_final = asyncio.run(drain_flash_pages(mk(), conn, root / "staging", address="LIM-CORR-ANC", idle_timeout_s=0.1))
            self.assertTrue(r_final.completed)
            self.assertEqual(r_final.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-CORR-ANC"), 1)

    def test_full_spool_evicts_highest_pages_so_late_page_zero_advances_cursor(self):
        import unittest.mock as mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # With MAX_SPOOLED_PAGES=3, pages 1,2,3 arrive BEFORE page 0:
            # page 0 MUST evict page 3 so pages 0,1,2 import and advance cursor to 2!
            mk = lambda: _BulkClient([
                _status(0, 3),
                _page(1, 1_764_970_010_000, b"\x11", 0),
                _page(2, 1_764_970_020_000, b"\x22", 0),
                _page(3, 1_764_970_030_000, b"\x33", 0),
                _page(0, 1_764_970_000_000, b"\x00", 1),
            ])
            with mock.patch("escuchito_core.capture.limitless_drain.MAX_SPOOLED_PAGES", 3):
                r1 = asyncio.run(drain_flash_pages(mk(), conn, root / "staging", address="LIM-EVICT", idle_timeout_s=0.1))
            self.assertFalse(r1.completed)
            self.assertEqual(r1.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-EVICT"), 2)

            # Next sync skips 0..2 and imports page 3 cleanly!
            with mock.patch("escuchito_core.capture.limitless_drain.MAX_SPOOLED_PAGES", 3):
                r2 = asyncio.run(drain_flash_pages(mk(), conn, root / "staging", address="LIM-EVICT", idle_timeout_s=0.1))
            self.assertTrue(r2.completed)
            self.assertEqual(r2.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-EVICT"), 3)

    def test_out_of_order_final_page_waits_for_missing_page_and_startup_cleans_abandoned_dirs(self):
        from escuchito_core.capture.limitless_adapter import LimitlessDrainOrchestrator

        class _DelayedClient:
            def __init__(self, initial_msgs, late_msg):
                self.notify_cb = None
                self.written = []
                self.initial_msgs = initial_msgs
                self.late_msg = late_msg

            async def start_notify(self, _char, cb):
                self.notify_cb = cb

            async def stop_notify(self, _char):
                self.notify_cb = None

            async def write_gatt_char(self, _char, data, response=False):
                self.written.append(bytes(data))
                if len(self.written) == 4 and self.notify_cb is not None:
                    for idx, msg in enumerate(self.initial_msgs, start=1):
                        for frag in fragment_message(msg, index=idx, chunk_size=240):
                            self.notify_cb(LIMITLESS_RX_CHAR, bytearray(frag))

                    async def _deliver_late():
                        await asyncio.sleep(0.03)
                        if self.notify_cb is not None:
                            for frag in fragment_message(self.late_msg, index=9, chunk_size=240):
                                self.notify_cb(LIMITLESS_RX_CHAR, bytearray(frag))

                    asyncio.create_task(_deliver_late())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # Out-of-order delivery (0, 2[final], late 1) MUST wait for page 1 and import all 3!
            c_ooo = _DelayedClient(
                [_status(0, 2), _page(0, 1_764_975_000_000, b"\x01", 0), _page(2, 1_764_975_020_000, b"\x03", 1)],
                _page(1, 1_764_975_010_000, b"\x02", 0),
            )
            res = asyncio.run(drain_flash_pages(c_ooo, conn, root / "staging", address="LIM-OOO", idle_timeout_s=0.3))
            self.assertTrue(res.completed)
            self.assertEqual(res.frames_written, 3)
            self.assertEqual(read_last_page(conn, "LIM-OOO"), 2)

            # Abandoned .limitless-drain-* dir from a killed supervisor is removed on reconcile_pending()
            abandoned = root / "staging" / ".limitless-drain-killed123"
            abandoned.mkdir(parents=True, exist_ok=True)
            (abandoned / "orphan.opus").write_bytes(b"raw")
            orch = LimitlessDrainOrchestrator(conn, root / "staging", address="LIM-OOO")
            asyncio.run(orch.reconcile_pending())
            self.assertFalse(abandoned.exists())

            # Terminal page 11 arriving BEFORE saved anchor page 10 MUST wait for anchor 10 and import 11!
            r_seed = asyncio.run(
                drain_flash_pages(
                    _BulkClient([_status(10, 10), _page(10, 1_764_976_000_000, b"\x10", 1)]),
                    conn, root / "staging", address="LIM-OOO-ANC", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_seed.completed)
            self.assertEqual(read_last_page(conn, "LIM-OOO-ANC"), 10)

            c_anc = _DelayedClient(
                [_status(0, 11), _page(11, 1_764_976_020_000, b"\x11", 1)],
                _page(10, 1_764_976_000_000, b"\x10", 0),
            )
            r_anc = asyncio.run(drain_flash_pages(c_anc, conn, root / "staging", address="LIM-OOO-ANC", idle_timeout_s=0.3))
            self.assertTrue(r_anc.completed)
            self.assertEqual(r_anc.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-OOO-ANC"), 11)

    def test_corrupt_anchor_with_backup_anchor_avoids_duplicate_and_wrap_counts_disjoint_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # 1) Import pages 0..3 as ONE recording -> saves backup anchor 0 and primary anchor 3
            seed_msgs = [_status(0, 3)] + [
                _page(i, 1_764_980_000_000 + i * 5000, bytes([0x10 + i]), 1 if i == 3 else 0)
                for i in range(4)
            ]
            r1 = asyncio.run(drain_flash_pages(_BulkClient(seed_msgs), conn, root / "staging", address="LIM-BACKUP", idle_timeout_s=0.1))
            self.assertTrue(r1.completed)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)

            # Now primary anchor 3 is corrupt (truncated trailing audio) while page 4 arrives and page 0 is intact!
            bad_p3 = encode_bytes_field(4, encode_varint_field(1, 3) + b"\x1a\x20short")
            mk_b = lambda: _BulkClient(
                [_status(0, 4)]
                + [_page(i, 1_764_980_000_000 + i * 5000, bytes([0x10 + i]), 0) for i in range(3)]
                + [bad_p3, _page(4, 1_764_980_200_000, b"\x44", 1)]
            )
            self.assertFalse(asyncio.run(drain_flash_pages(mk_b(), conn, root / "staging", address="LIM-BACKUP", idle_timeout_s=0.1)).completed)
            self.assertFalse(asyncio.run(drain_flash_pages(mk_b(), conn, root / "staging", address="LIM-BACKUP", idle_timeout_s=0.1)).completed)
            r3 = asyncio.run(drain_flash_pages(mk_b(), conn, root / "staging", address="LIM-BACKUP", idle_timeout_s=0.1))
            self.assertTrue(r3.completed)
            self.assertEqual(r3.recordings_ingested, 1)
            self.assertEqual(read_last_page(conn, "LIM-BACKUP"), 4)
            # Total sessions is 2 (original 0..3 + new page 4); pages 0..2 were NOT duplicated!
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 2)

            # 2) Disjoint missing count: cursor=10, oldest=15, recovered=12,14,15 -> missing 11 and 13 (count=2, NOT 3!)
            write_last_page(conn, "LIM-DISJOINT", 10, fingerprint="fp10", anchor_page=10)
            c_disj = _BulkClient([
                _status(15, 15),
                _page(12, 1_764_985_000_000, b"\x12", 0),
                _page(14, 1_764_985_010_000, b"\x14", 0),
                _page(15, 1_764_985_020_000, b"\x15", 1),
            ])
            r_disj = asyncio.run(drain_flash_pages(c_disj, conn, root / "staging", address="LIM-DISJOINT", idle_timeout_s=0.1))
            self.assertFalse(r_disj.completed)
            ev = conn.execute("SELECT payload FROM events WHERE kind='limitless_flash_wrapped' ORDER BY id DESC LIMIT 1").fetchone()
            data = json.loads(ev[0])
            self.assertEqual(data["missing_ranges"], [[11, 11], [13, 13]])
            self.assertEqual(data["missing_count"], 2)

            # 3) First sync (cursor=-1) with pages 100 and 102[complete] and oldest=newest=102:
            # missing page 101 MUST be recorded in limitless_flash_wrapped and completed=False!
            c_first_gap = _BulkClient([
                _page(100, 1_764_986_000_000, b"\x64", 0),
                _status(102, 102),
                _page(102, 1_764_986_020_000, b"\x66", 1),
            ])
            r_fg = asyncio.run(drain_flash_pages(c_first_gap, conn, root / "staging", address="LIM-FIRST-GAP", idle_timeout_s=0.1))
            self.assertFalse(r_fg.completed)
            ev_fg = conn.execute("SELECT payload FROM events WHERE kind='limitless_flash_wrapped' ORDER BY id DESC LIMIT 1").fetchone()
            fg_data = json.loads(ev_fg[0])
            self.assertEqual(fg_data["missing_ranges"], [[101, 101]])
            self.assertEqual(fg_data["missing_count"], 1)

            # 4) EmptyPageRanges cap evicts highest range when late page 0 arrives so cursor advances!
            er = EmptyPageRanges(max_ranges=2)
            self.assertTrue(er.add(2))
            self.assertTrue(er.add(4))
            self.assertFalse(er.add(0))
            self.assertTrue(er.contains(0))
            self.assertFalse(er.contains(4))


if __name__ == "__main__":
    unittest.main()

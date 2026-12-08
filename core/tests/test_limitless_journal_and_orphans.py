"""Tests for Limitless SQLite cache journal replay, orphan recovery, pre-anchor retention, and evicted barrier."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

from escuchito_core.capture.limitless_adapter import drain_flash_pages, read_last_page
from escuchito_core.capture.limitless_cache_journal import replay_cache_journal
from escuchito_core.capture.limitless_gap_spool import (
    CachedPageEntry,
    gap_spool_device_dir,
    select_verified_cached_pages,
)
from escuchito_core.capture.limitless_ranges import SpooledPage, select_contiguous_prefix
from escuchito_core.capture.limitless_wire import (
    LIMITLESS_RX_CHAR,
    LimitlessDeviceStatus,
    encode_bytes_field,
    encode_varint_field,
    fragment_message,
)
from escuchito_core.db import open_db


class _Scripted:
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


def _status(oldest: int, newest: int) -> bytes:
    return encode_bytes_field(
        3,
        encode_varint_field(1, 80) + encode_varint_field(2, oldest) + encode_varint_field(3, newest),
    )


class LimitlessJournalAndOrphanTests(unittest.TestCase):
    def test_journal_crash_replay_ambiguous_verified_generations_and_evicted_page_barrier(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # 1) Crash after SQLite commit before post-drain cache retirement replays journal on next drain!
            with mock.patch("escuchito_core.capture.limitless_drain.replay_cache_journal", side_effect=[{}, RuntimeError("crash-after-commit")]):
                with self.assertRaises(RuntimeError):
                    asyncio.run(
                        drain_flash_pages(
                            _Scripted([
                                _status(0, 2),
                                _page(0, 1_765_030_000_000, b"\x61", 0),
                                _page(2, 1_765_030_020_000, b"\x63", 1),
                            ]),
                            conn, staging, address="LIM-CRASH-JRN", idle_timeout_s=0.1,
                        )
                    )
            jdir = gap_spool_device_dir(staging, "LIM-CRASH-JRN")
            self.assertEqual(len(list(jdir.glob("p0-*.bin"))), 1)
            self.assertEqual(len(list(jdir.glob("p2-*.bin"))), 1)
            anchors = replay_cache_journal(conn, staging, "LIM-CRASH-JRN")
            self.assertEqual(len(list(jdir.glob("p0-*.bin"))), 0)
            self.assertEqual(len(list(jdir.glob("p2-*.bin"))), 1)
            self.assertTrue(bool(anchors))

            # 2) Two verified generations disagreeing on fingerprint for page 2 MUST leave index 2 omitted!
            p0_live = SpooledPage(0, 1000, 1, root / "l0", "fp0", 10)
            e_a = CachedPageEntry(SpooledPage(2, 3000, 1, root / "ca", "fp2-a", 10, from_cache=True), "gen-a", "fp0", root / "ca")
            e_b = CachedPageEntry(SpooledPage(2, 3000, 1, root / "cb", "fp2-b", 10, from_cache=True), "gen-b", "fp0", root / "cb")
            selected, gens = select_verified_cached_pages(
                [e_a, e_b],
                live_spooled={0: p0_live},
                observed_anchor_fp="fp0",
                device_status=LimitlessDeviceStatus(80, 0, 3),
                complete_page_index=3,
                last_ingested=0,
                cursor_reset=False,
            )
            self.assertEqual(gens, {"gen-a", "gen-b"})
            self.assertNotIn(2, selected)

            # 3) Evicted durable page barrier stops cursor from advancing past stop_before_page when oldest jumps!
            p4 = SpooledPage(4, 4000, 1, root / "p4", "fp4", 10)
            p7 = SpooledPage(7, 7000, 1, root / "p7", "fp7", 10)
            contig, highest, has_gap, _missing = select_contiguous_prefix(
                {4: p4, 7: p7},
                last_ingested=3,
                device_status=LimitlessDeviceStatus(80, 7, 7),
                stop_before_page=5,
            )
            self.assertEqual([p.page_index for p in contig], [4])
            self.assertEqual(highest, 4)
            self.assertTrue(has_gap)

            # 4) Pre-crash cached pages 0..1 are NOT stranded when flash ring wraps to 2..3 before reconnect!
            with mock.patch("escuchito_core.capture.limitless_drain.ingest_drain_groups", side_effect=RuntimeError("crash")):
                with self.assertRaises(RuntimeError):
                    asyncio.run(
                        drain_flash_pages(
                            _Scripted([
                                _status(0, 1),
                                _page(0, 1_765_040_000_000, b"\x71", 0),
                                _page(1, 1_765_040_010_000, b"\x72", 1),
                            ]),
                            conn, staging, address="LIM-ORPHAN-WRAP", idle_timeout_s=0.1,
                        )
                    )
            ow_dir = gap_spool_device_dir(staging, "LIM-ORPHAN-WRAP")
            self.assertEqual(len(list(ow_dir.glob("p*.bin"))), 2)
            segs_before = conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]
            r_ow = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(2, 3),
                        _page(2, 1_765_040_020_000, b"\x73", 0),
                        _page(3, 1_765_040_030_000, b"\x74", 1),
                    ]),
                    conn, staging, address="LIM-ORPHAN-WRAP", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_ow.completed)
            self.assertEqual(read_last_page(conn, "LIM-ORPHAN-WRAP"), 3)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] - segs_before, 2)
            self.assertFalse(ow_dir.exists())

            # 5) Reset detected at anchor page 2 retains newly received pages 0..2 in cache so a ring wrap
            #    before the next reconnect STILL recovers 0..2!
            asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(0, 2),
                        _page(0, 1_765_050_000_000, b"\x01", 0),
                        _page(1, 1_765_050_010_000, b"\x02", 0),
                        _page(2, 1_765_050_020_000, b"\x03", 1),
                    ]),
                    conn, staging, address="LIM-PRE-ANC", idle_timeout_s=0.1,
                )
            )
            r_div = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(0, 3),
                        _page(0, 1_765_051_000_000, b"\xa0", 0),
                        _page(1, 1_765_051_010_000, b"\xa1", 0),
                        _page(2, 1_765_051_020_000, b"\xa2", 0),
                        _page(3, 1_765_051_030_000, b"\xa3", 1),
                    ]),
                    conn, staging, address="LIM-PRE-ANC", idle_timeout_s=0.1,
                )
            )
            self.assertFalse(r_div.completed)
            self.assertEqual(read_last_page(conn, "LIM-PRE-ANC"), -1)
            pa_dir = gap_spool_device_dir(staging, "LIM-PRE-ANC")
            self.assertEqual(len(list(pa_dir.glob("p*.bin"))), 4)
            r_rec = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(3, 3),
                        _page(3, 1_765_051_030_000, b"\xa3", 1),
                    ]),
                    conn, staging, address="LIM-PRE-ANC", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_rec.completed)
            self.assertEqual(r_rec.frames_written, 4)
            self.assertEqual(read_last_page(conn, "LIM-PRE-ANC"), 3)
            self.assertFalse(pa_dir.exists())


if __name__ == "__main__":
    unittest.main()

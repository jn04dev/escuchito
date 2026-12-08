"""Tests for content-addressed Limitless page cache safety, corruption recovery, reset cancel, and cap limits."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

from escuchito_core.capture.limitless_adapter import drain_flash_pages, read_last_page
from escuchito_core.capture.limitless_gap_spool import (
    GAP_SPOOL_DIRNAME,
    gap_spool_device_dir,
    prune_expired_gap_spools,
    write_cached_pages,
)
from escuchito_core.capture.limitless_ranges import SpooledPage
from escuchito_core.capture.limitless_wire import (
    LIMITLESS_RX_CHAR,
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


class LimitlessRecoveryArchiveTests(unittest.TestCase):
    def test_dot_address_is_safe_cursor_reset_preserves_old_pages_and_missing_anchor_caches_fresh_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            staging.mkdir()
            sentinel = staging / "keep-me.txt"
            sentinel.write_text("do not delete", encoding="utf-8")

            for weird in (".", "..", "../..", "a/../../b"):
                d = gap_spool_device_dir(staging, weird)
                self.assertEqual(d.parent, staging / GAP_SPOOL_DIRNAME)
                self.assertTrue(d.name.startswith("dev-"))
            self.assertTrue(sentinel.is_file())

            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # Seed cursor=5, then cache post-gap page 7 (while page 6 is missing)
            asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(5, 5), _page(5, 1_765_000_000_000, b"\x05", 1)]),
                    conn, staging, address="LIM-RESET-5", idle_timeout_s=0.1,
                )
            )
            asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(5, 7),
                        _page(5, 1_765_000_000_000, b"\x05", 0),
                        _page(7, 1_765_000_020_000, b"\x77", 1),
                    ]),
                    conn, staging, address="LIM-RESET-5", idle_timeout_s=0.1,
                )
            )
            dev_dir = gap_spool_device_dir(staging, "LIM-RESET-5")
            old_p7_file = list(dev_dir.glob("p7-*.bin"))[0]
            old_p7_bytes = old_p7_file.read_bytes()

            # Factory reset with newest=2 < cursor=5: new batch 0..2 ingests cleanly AND
            # contradicted pre-reset p7 is recovered independently into SQLite and cleanly retired!
            r_new = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(0, 2),
                        _page(0, 1_765_001_000_000, b"\x10", 0),
                        _page(1, 1_765_001_010_000, b"\x11", 0),
                        _page(2, 1_765_001_020_000, b"\x12", 1),
                    ]),
                    conn, staging, address="LIM-RESET-5", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_new.completed)
            # 1 from initial seed (p5) + 1 from live 0..2 + 1 recovered from contradicted p7!
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0], 3)
            self.assertEqual(read_last_page(conn, "LIM-RESET-5"), 2)
            self.assertFalse(old_p7_file.exists())

            # Missing-anchor partial drain caches fresh pages 3..4 once (deduplicated across repeated retries!)
            miss_msgs = lambda: _Scripted([
                _status(0, 4),
                _page(3, 1_765_001_030_000, b"\x13", 0),
                _page(4, 1_765_001_040_000, b"\x14", 0),
            ])
            r_miss = asyncio.run(drain_flash_pages(miss_msgs(), conn, staging, address="LIM-RESET-5", idle_timeout_s=0.05))
            r_miss2 = asyncio.run(drain_flash_pages(miss_msgs(), conn, staging, address="LIM-RESET-5", idle_timeout_s=0.05))
            self.assertFalse(r_miss.completed)
            self.assertFalse(r_miss2.completed)
            self.assertEqual(read_last_page(conn, "LIM-RESET-5"), 2)
            self.assertEqual(len(list(dev_dir.glob("p3-*.bin"))), 1)
            self.assertEqual(len(list(dev_dir.glob("p4-*.bin"))), 1)
            # Startup prune MUST NEVER silently delete verified cached audio files!
            self.assertEqual(prune_expired_gap_spools(staging, max_age_s=0), 0)
            self.assertEqual(len(list(dev_dir.glob("p3-*.bin"))), 1)

    def test_battery_only_status_flash_wrap_anchor_and_ingest_exception_preserve_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # 1) Battery-only status (newest_flash_page=None): cached page 1 from before reset
            #    MUST NOT advance cursor past final page 0!
            asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(0, 1), _page(1, 1_765_002_010_000, b"\xee", 1)]),
                    conn, staging, address="LIM-BAT-ONLY", idle_timeout_s=0.1,
                )
            )
            batt_only = encode_bytes_field(3, encode_varint_field(1, 75))
            r_bat = asyncio.run(
                drain_flash_pages(
                    _Scripted([batt_only, _page(0, 1_765_003_000_000, b"\x01", 1)]),
                    conn, staging, address="LIM-BAT-ONLY", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_bat.completed)
            self.assertEqual(read_last_page(conn, "LIM-BAT-ONLY"), 0)

            # 2) Flash wrap commits new anchor 10 -> uncommitted page 12 stays persisted on disk!
            asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(9, 9), _page(9, 1_765_004_000_000, b"\x09", 1)]),
                    conn, staging, address="LIM-WRAP-ACT", idle_timeout_s=0.1,
                )
            )
            r_wrap = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(10, 12),
                        _page(10, 1_765_004_010_000, b"\x0a", 0),
                        _page(12, 1_765_004_030_000, b"\x0c", 1),
                    ]),
                    conn, staging, address="LIM-WRAP-ACT", idle_timeout_s=0.1,
                )
            )
            self.assertFalse(r_wrap.completed)
            self.assertEqual(read_last_page(conn, "LIM-WRAP-ACT"), 10)
            wrap_dir = gap_spool_device_dir(staging, "LIM-WRAP-ACT")
            self.assertEqual(len(list(wrap_dir.glob("p12-*.bin"))), 1)

            # 3) Post-download ingest exception preserves remaining uncommitted pages!
            with mock.patch("escuchito_core.capture.limitless_drain.ingest_drain_groups", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    asyncio.run(
                        drain_flash_pages(
                            _Scripted([_status(0, 0), _page(0, 1_765_005_000_000, b"\x44", 1)]),
                            conn, staging, address="LIM-INGEST-EXC", idle_timeout_s=0.1,
                        )
                    )
            exc_dir = gap_spool_device_dir(staging, "LIM-INGEST-EXC")
            self.assertEqual(len(list(exc_dir.glob("p0-*.bin"))), 1)

    def test_unverified_cache_cannot_fill_gap_corrupt_cache_replaced_and_reset_cancel_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # 1) cursor=-1, cached page 1 from before reset; reset pendant sends fresh 0 and 2[complete]:
            #    unverified cached page 1 MUST NOT fill the gap or advance cursor to 2!
            asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(0, 1), _page(1, 1_765_010_010_000, b"\xaa", 1)]),
                    conn, staging, address="LIM-NOGAP-FILL", idle_timeout_s=0.1,
                )
            )
            r_rst = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(0, 2),
                        _page(0, 1_765_011_000_000, b"\x11", 0),
                        _page(2, 1_765_011_020_000, b"\x33", 1),
                    ]),
                    conn, staging, address="LIM-NOGAP-FILL", idle_timeout_s=0.1,
                )
            )
            self.assertFalse(r_rst.completed)
            self.assertEqual(read_last_page(conn, "LIM-NOGAP-FILL"), 0)

            # 2) Corrupt cached file fails SHA check and is atomically replaced by valid BLE retransmission!
            asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(0, 1), _page(1, 1_765_012_010_000, b"\x77", 1)]),
                    conn, staging, address="LIM-TRUNC-CACHE", idle_timeout_s=0.1,
                )
            )
            tdir = gap_spool_device_dir(staging, "LIM-TRUNC-CACHE")
            p1_file = list(tdir.glob("p1-*.bin"))[0]
            p1_file.write_bytes(b"LSP1corrupt")
            r_intact = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(0, 1),
                        _page(0, 1_765_012_000_000, b"\x66", 0),
                        _page(1, 1_765_012_010_000, b"\x77", 1),
                    ]),
                    conn, staging, address="LIM-TRUNC-CACHE", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_intact.completed)
            self.assertEqual(read_last_page(conn, "LIM-TRUNC-CACHE"), 1)

            # 3) Cap full emits limitless_recovery_full without ever deleting existing cached pages!
            f1, f2 = root / "o1.bin", root / "o2.bin"
            f1.write_bytes(b"\x04\x00\x00\x00aaaa")
            f2.write_bytes(b"\x04\x00\x00\x00bbbb")
            import hashlib
            fp1 = hashlib.sha256(b"1:None:\x04\x00\x00\x00aaaa").hexdigest()
            fp2 = hashlib.sha256(b"2:None:\x04\x00\x00\x00bbbb").hexdigest()
            saved = write_cached_pages(
                staging,
                "LIM-REC-CAP",
                [SpooledPage(1, None, 1, f1, fp1, 8), SpooledPage(2, None, 1, f2, fp2, 8)],
                generation="gcap",
                anchor_fp=None,
                max_pages=1,
                max_bytes=4096,
                conn=conn,
            )
            self.assertEqual(saved, {(1, fp1)})
            self.assertIsNotNone(conn.execute("SELECT 1 FROM events WHERE kind='limitless_recovery_full'").fetchone())

            # 4) Cancellation after detected cursor_reset preserves reset pages so reconnect recovers them!
            asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(10, 10), _page(10, 1_765_013_000_000, b"\x0a", 1)]),
                    conn, staging, address="LIM-RST-CANCEL", idle_timeout_s=0.1,
                )
            )
            cancel = asyncio.Event()

            class _DropAfterReset(_Scripted):
                async def write_gatt_char(self, _char, data, response=False):
                    self.written.append(bytes(data))
                    if len(self.written) == 4 and self.notify_cb is not None:
                        for idx, msg in enumerate(self.messages, start=1):
                            for frag in fragment_message(msg, index=idx, chunk_size=240):
                                self.notify_cb(LIMITLESS_RX_CHAR, bytearray(frag))
                        cancel.set()

            r_can = asyncio.run(
                drain_flash_pages(
                    _DropAfterReset([
                        _status(0, 2),
                        _page(0, 1_765_014_000_000, b"\x21", 0),
                        _page(1, 1_765_014_010_000, b"\x22", 0),
                    ]),
                    conn, staging, address="LIM-RST-CANCEL", idle_timeout_s=0.1, cancel_event=cancel,
                )
            )
            self.assertFalse(r_can.completed)
            self.assertEqual(read_last_page(conn, "LIM-RST-CANCEL"), 10)
            # Reconnect after flash overwrote page 0: fresh p1 proves match -> cached p0 combines with p1 + p2!
            r_fin = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(1, 2),
                        _page(1, 1_765_014_010_000, b"\x22", 0),
                        _page(2, 1_765_014_020_000, b"\x23", 1),
                    ]),
                    conn, staging, address="LIM-RST-CANCEL", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_fin.completed)
            self.assertEqual(r_fin.frames_written, 3)
            self.assertEqual(read_last_page(conn, "LIM-RST-CANCEL"), 2)

            # 5) First drain receives 0 and 2 -> commits 0 and tags cached 2 with anchor 0!
            #    Retry receives 0, 1, 3 -> anchor 0 proves continuity -> cached 2 fills gap -> cursor=3!
            r_g0 = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(0, 2),
                        _page(0, 1_765_020_000_000, b"\x51", 0),
                        _page(2, 1_765_020_020_000, b"\x53", 1),
                    ]),
                    conn, staging, address="LIM-FIRST-ANCHOR", idle_timeout_s=0.1,
                )
            )
            self.assertFalse(r_g0.completed)
            self.assertEqual(read_last_page(conn, "LIM-FIRST-ANCHOR"), 0)
            r_g1 = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(0, 3),
                        _page(0, 1_765_020_000_000, b"\x51", 0),
                        _page(1, 1_765_020_010_000, b"\x52", 0),
                        _page(3, 1_765_020_030_000, b"\x54", 1),
                    ]),
                    conn, staging, address="LIM-FIRST-ANCHOR", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_g1.completed)
            self.assertEqual(r_g1.frames_written, 3)
            self.assertEqual(read_last_page(conn, "LIM-FIRST-ANCHOR"), 3)


if __name__ == "__main__":
    unittest.main()

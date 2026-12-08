"""Tests for immutable content-addressed Limitless page cache, first-drain wrap, and SHA-verified duplicate repair."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

from escuchito_core.capture.limitless_adapter import drain_flash_pages, read_last_page
from escuchito_core.capture.limitless_gap_spool import (
    GAP_SPOOL_DIRNAME,
    gap_spool_device_dir,
    write_cached_pages,
)
from escuchito_core.capture.limitless_ranges import (
    SpooledPage,
    duplicate_ingest_is_recoverable,
    hash_file_sha256,
    select_contiguous_prefix,
)
from escuchito_core.capture.limitless_spool import _merge_ranges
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


class LimitlessGapSpoolAndIntegrityTests(unittest.TestCase):
    def test_post_gap_pages_survive_retry_even_if_pendant_drops_them_and_clean_up_on_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # Drain 1: seed page 9 -> cursor=9, anchor=9
            r0 = asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(9, 9), _page(9, 1_764_990_000_000, b"\x09", 1)]),
                    conn, root / "staging", address="LIM-GAPSPOOL", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r0.completed)

            # Drain 2: page 10 is corrupt, valid pages 11 & 12 arrive -> persisted to content-addressed cache!
            bad_p10 = encode_bytes_field(4, encode_varint_field(1, 10) + b"\x1a\x20short")
            r1 = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(9, 12),
                        _page(9, 1_764_990_000_000, b"\x09", 0),
                        bad_p10,
                        _page(11, 1_764_990_020_000, b"\x0b", 0),
                        _page(12, 1_764_990_030_000, b"\x0c", 1),
                    ]),
                    conn, root / "staging", address="LIM-GAPSPOOL", idle_timeout_s=0.1,
                )
            )
            self.assertFalse(r1.completed)
            self.assertEqual(read_last_page(conn, "LIM-GAPSPOOL"), 9)
            gs_dir = gap_spool_device_dir(root / "staging", "LIM-GAPSPOOL")
            self.assertEqual(len(list(gs_dir.glob("p11-*.bin"))), 1)
            self.assertEqual(len(list(gs_dir.glob("p12-*.bin"))), 1)

            # Drain 3: page 10 recovers while pendant does NOT resend 11..12!
            # Anchor 9 proves generation continuity -> cached 11 & 12 import cleanly and are retired!
            r2 = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(9, 12),
                        _page(9, 1_764_990_000_000, b"\x09", 0),
                        _page(10, 1_764_990_010_000, b"\x0a", 1),
                    ]),
                    conn, root / "staging", address="LIM-GAPSPOOL", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r2.completed)
            self.assertEqual(r2.frames_written, 3)
            self.assertEqual(read_last_page(conn, "LIM-GAPSPOOL"), 12)
            self.assertFalse(gs_dir.exists())

    def test_first_drain_initial_oldest_wrap_is_reported_and_not_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            c = _Scripted([_status(10, 12), _status(12, 12), _page(12, 1_764_995_000_000, b"\x12", 1)])
            res = asyncio.run(drain_flash_pages(c, conn, root / "staging", address="LIM-INIT-WRAP", idle_timeout_s=0.1))
            self.assertFalse(res.completed)
            ev = conn.execute("SELECT payload FROM events WHERE kind='limitless_flash_wrapped'").fetchone()
            self.assertIsNotNone(ev)
            data = json.loads(ev[0])
            self.assertEqual(data["missing_ranges"], [[10, 11]])
            self.assertEqual(data["missing_count"], 2)

    def test_truncated_duplicate_staged_file_is_rejected_without_repair_and_repaired_when_source_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            r0 = asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(0, 0), _page(0, 1_764_996_000_000, b"\x55", 1)]),
                    conn, root / "staging", address="LIM-DUP-SHA", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r0.completed)
            row = conn.execute(
                "SELECT f.sha256, s.media_path FROM ingest_files f JOIN segments s ON s.session_id=f.session_id LIMIT 1"
            ).fetchone()
            good_sha, media_path = row[0], Path(row[1])
            good_copy = root / "reconstructed.opus"
            good_copy.write_bytes(media_path.read_bytes())

            media_path.write_bytes(b"")
            self.assertFalse(duplicate_ingest_is_recoverable(conn, good_sha))
            self.assertTrue(duplicate_ingest_is_recoverable(conn, good_sha, repair_from=good_copy))
            self.assertEqual(hash_file_sha256(media_path), good_sha)

            ranges = []
            for idx in range(70):
                ranges = _merge_ranges([(a, b) for a, b in ranges], extra=idx)
            self.assertEqual(ranges, [[0, 69]])

    def test_cached_page_ignored_on_factory_reset_and_failed_write_preserves_existing_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # 1) First drain caches page 1 (old audio) while page 0 is missing -> cursor stays -1
            r1 = asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(0, 1), _page(1, 1_764_997_010_000, b"\xaa", 1)]),
                    conn, root / "staging", address="LIM-CACHE-RST", idle_timeout_s=0.1,
                )
            )
            self.assertFalse(r1.completed)
            cdir = gap_spool_device_dir(root / "staging", "LIM-CACHE-RST")
            old_files = list(cdir.glob("p1-*.bin"))
            self.assertEqual(len(old_files), 1)
            old_bytes = old_files[0].read_bytes()

            # 2) Failed write_cached_pages MUST preserve previously saved p1 file intact!
            dummy_src = root / "p2.bin"
            dummy_src.write_bytes(b"1234")
            with mock.patch("escuchito_core.capture.limitless_gap_spool.shutil.copyfileobj", side_effect=OSError(28, "No space")):
                saved = write_cached_pages(
                    root / "staging",
                    "LIM-CACHE-RST",
                    [SpooledPage(2, None, 1, dummy_src, "fp2", 4)],
                    generation="gen2",
                    anchor_fp=None,
                    max_pages=10,
                    max_bytes=1024,
                )
            self.assertEqual(saved, set())
            self.assertEqual(old_files[0].read_bytes(), old_bytes)

            # 3) After factory reset, new pages 0..2 arrive with NEW content on page 1:
            #    new batch ingests cleanly WITHOUT mixing old page 1, AND contradicted old p1
            #    is recovered independently into the library and cleanly retired from cache!
            r_ok = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(0, 2),
                        _page(0, 1_764_998_000_000, b"\x11", 0),
                        _page(1, 1_764_998_010_000, b"\x22", 0),
                        _page(2, 1_764_998_020_000, b"\x33", 1),
                    ]),
                    conn, root / "staging", address="LIM-CACHE-RST", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_ok.completed)
            self.assertEqual(r_ok.frames_written, 3)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0], 2)
            self.assertEqual(read_last_page(conn, "LIM-CACHE-RST"), 2)
            self.assertFalse(old_files[0].exists())

    def test_cached_page_above_reported_newest_is_preserved_not_mixed_into_new_cursor(self):
        spooled = {
            0: SpooledPage(0, 1000, 1, None, "fp0", 10, from_cache=False),
            1: SpooledPage(1, 2000, 1, None, "fp1", 10, from_cache=False),
            2: SpooledPage(2, 3000, 1, None, "fp2", 10, from_cache=True),
        }
        cont, highest, has_gap, missing = select_contiguous_prefix(
            spooled,
            last_ingested=-1,
            device_status=LimitlessDeviceStatus(oldest_flash_page=0, newest_flash_page=1),
        )
        self.assertEqual([p.page_index for p in cont], [0, 1])
        self.assertEqual(highest, 1)
        self.assertFalse(has_gap)
        self.assertEqual(missing, [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)
            r0 = asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(0, 2), _page(2, 1_764_997_020_000, b"\xcc", 1)]),
                    conn, root / "staging", address="LIM-NEWEST-RST", idle_timeout_s=0.1,
                )
            )
            self.assertFalse(r0.completed)
            nr_dir = gap_spool_device_dir(root / "staging", "LIM-NEWEST-RST")
            p2_files = list(nr_dir.glob("p2-*.bin"))
            self.assertEqual(len(p2_files), 1)

            r1 = asyncio.run(
                drain_flash_pages(
                    _Scripted([
                        _status(0, 1),
                        _page(0, 1_764_998_000_000, b"\x01", 0),
                        _page(1, 1_764_998_010_000, b"\x02", 1),
                    ]),
                    conn, root / "staging", address="LIM-NEWEST-RST", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r1.completed)
            self.assertEqual(r1.frames_written, 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0], 2)
            self.assertEqual(read_last_page(conn, "LIM-NEWEST-RST"), 1)
            # Contradicted pre-reset cached page 2 was recovered into library & cleanly retired!
            self.assertFalse(p2_files[0].exists())

    def test_gap_spool_load_io_error_aborts_drain_and_preserves_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)
            asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(0, 1), _page(1, 1_764_997_010_000, b"\xaa", 1)]),
                    conn, root / "staging", address="LIM-LOAD-ERR", idle_timeout_s=0.1,
                )
            )
            cdir = gap_spool_device_dir(root / "staging", "LIM-LOAD-ERR")
            cached = list(cdir.glob("p1-*.bin"))[0]
            self.assertTrue(cached.is_file())

            with mock.patch("escuchito_core.capture.limitless_gap_spool._read_and_verify_file", side_effect=OSError(28, "No space")):
                r = asyncio.run(
                    drain_flash_pages(
                        _Scripted([_status(0, 1), _page(0, 1_764_997_000_000, b"\x01", 1)]),
                        conn, root / "staging", address="LIM-LOAD-ERR", idle_timeout_s=0.1,
                    )
                )
            self.assertFalse(r.completed)
            self.assertEqual(read_last_page(conn, "LIM-LOAD-ERR"), -1)
            self.assertTrue(cached.is_file())

    def test_ble_disconnect_cancel_persists_downloaded_pages_for_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            cancel = asyncio.Event()

            class _DropMidDrain(_Scripted):
                async def write_gatt_char(self, _char, data, response=False):
                    self.written.append(bytes(data))
                    if len(self.written) == 4 and self.notify_cb is not None:
                        for idx, msg in enumerate(self.messages, start=1):
                            for frag in fragment_message(msg, index=idx, chunk_size=240):
                                self.notify_cb(LIMITLESS_RX_CHAR, bytearray(frag))
                        cancel.set()

            r_drop = asyncio.run(
                drain_flash_pages(
                    _DropMidDrain([_status(0, 2), _page(0, 1_764_999_000_000, b"\x31", 0), _page(1, 1_764_999_010_000, b"\x32", 0)]),
                    conn, root / "staging", address="LIM-BLE-DROP", idle_timeout_s=0.1, cancel_event=cancel,
                )
            )
            self.assertFalse(r_drop.completed)
            self.assertEqual(read_last_page(conn, "LIM-BLE-DROP"), -1)
            bd_dir = gap_spool_device_dir(root / "staging", "LIM-BLE-DROP")
            self.assertEqual(len(list(bd_dir.glob("p0-*.bin"))), 1)
            self.assertEqual(len(list(bd_dir.glob("p1-*.bin"))), 1)

            # Reconnect after flash overwrote page 0: fresh p1 proves generation match -> cached p0 combines with p1 + p2!
            r_rec = asyncio.run(
                drain_flash_pages(
                    _Scripted([_status(1, 2), _page(1, 1_764_999_010_000, b"\x32", 0), _page(2, 1_764_999_020_000, b"\x33", 1)]),
                    conn, root / "staging", address="LIM-BLE-DROP", idle_timeout_s=0.1,
                )
            )
            self.assertTrue(r_rec.completed)
            self.assertEqual(r_rec.frames_written, 3)
            self.assertEqual(read_last_page(conn, "LIM-BLE-DROP"), 2)
            self.assertFalse(bd_dir.exists())


if __name__ == "__main__":
    unittest.main()

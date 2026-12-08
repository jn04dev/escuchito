"""Tests for Phase 2B: Factory-reset Limitless Pendant zero-dep protobuf wire codec & BLE flash-drain."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from escuchito_core.capture.adapter import get_adapter, list_adapters, match_adapter
from escuchito_core.capture.limitless_adapter import (
    LIMITLESS_SOURCE_DETAIL,
    BleakLimitlessLink,
    LimitlessDrainOrchestrator,
    LimitlessPendantAdapter,
    drain_flash_pages,
    read_last_page,
)
from escuchito_core.capture.limitless_wire import (
    LIMITLESS_RX_CHAR,
    LIMITLESS_SERVICE_UUID,
    LIMITLESS_TX_CHAR,
    encode_bytes_field,
    encode_string_field,
    encode_varint_field,
    fragment_message,
)
from escuchito_core.db import open_db
from escuchito_core.pipeline.publish import publish_session


class LimitlessAdapterAndDrainTests(unittest.TestCase):
    def test_adapter_registration_and_capabilities(self):
        adapter = get_adapter("limitless")
        self.assertIsInstance(adapter, LimitlessPendantAdapter)
        self.assertIn("limitless", [a.adapter_id for a in list_adapters()])
        self.assertEqual(match_adapter("Pendant", [LIMITLESS_SERVICE_UUID]).adapter_id, "limitless")
        self.assertEqual(match_adapter("Limitless Pendant", []).adapter_id, "limitless")
        caps = adapter.capabilities_for(None)
        self.assertFalse(caps.live_audio)
        self.assertTrue(caps.offline_drain)
        self.assertEqual(caps.confirm_mode, "explicit_pick")

    def test_synthetic_flash_drain_writes_opus_ingests_and_tags_vault_frontmatter(self):
        class _FakeLimitlessBleClient:
            def __init__(self):
                self.notify_cb = None
                self.written = []

            async def start_notify(self, char, cb):
                assert char == LIMITLESS_RX_CHAR
                self.notify_cb = cb

            async def stop_notify(self, _char):
                self.notify_cb = None

            async def write_gatt_char(self, char, data, response=False):
                assert char == LIMITLESS_TX_CHAR
                self.written.append(bytes(data))
                # On the 4th write (download_flash_pages), push synthetic WAL/protobuf pages!
                if len(self.written) == 4 and self.notify_cb is not None:
                    info_msg = encode_bytes_field(
                        2, encode_string_field(1, "1.1.20") + encode_string_field(2, "LSPT01")
                    )
                    status_msg = encode_bytes_field(
                        3, encode_varint_field(1, 92) + encode_varint_field(2, 1) + encode_varint_field(3, 2)
                    )
                    page1 = encode_bytes_field(
                        4,
                        encode_varint_field(1, 1)
                        + encode_varint_field(2, 1_764_800_000_000)
                        + encode_bytes_field(3, encode_bytes_field(1, b"\xf8\xff\xfe" + b"\x11" * 24))
                        + encode_varint_field(4, 0),
                    )
                    page2 = encode_bytes_field(
                        4,
                        encode_varint_field(1, 2)
                        + encode_varint_field(2, 1_764_800_020_000)
                        + encode_bytes_field(3, encode_bytes_field(1, b"\xf8\xff\xfe" + b"\x22" * 24))
                        + encode_varint_field(4, 1),
                    )
                    for idx, msg in enumerate((info_msg, status_msg, page1, page2), start=1):
                        for frag in fragment_message(msg, index=idx, chunk_size=64):
                            self.notify_cb(LIMITLESS_RX_CHAR, bytearray(frag))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)
            now = datetime(2026, 12, 3, 18, 30, 0, tzinfo=timezone.utc)
            client = _FakeLimitlessBleClient()

            res = asyncio.run(
                drain_flash_pages(
                    client,
                    conn,
                    root / "staging",
                    address="LIM-ADDR-1",
                    now=lambda: now,
                    idle_timeout_s=0.5,
                )
            )
            self.assertTrue(res.completed)
            self.assertEqual(res.pages_received, 2)
            self.assertEqual(res.pages_skipped, 0)
            self.assertEqual(res.frames_written, 2)
            self.assertEqual(res.recordings_ingested, 1)
            self.assertEqual(len(res.ingest_ids), 1)
            self.assertEqual(res.last_page_index, 2)
            self.assertEqual(read_last_page(conn, "LIM-ADDR-1"), 2)
            self.assertEqual(res.device_info.firmware_version, "1.1.20")
            self.assertEqual(res.device_status.battery_percent, 92)
            # No temporary .limitless-drain-* directory left behind outside content-addressed staging
            self.assertEqual(list((root / "staging").glob(".limitless-drain-*")), [])

            # Repeat drain with the same pages skips all already-imported pages (zero duplicates)
            client2 = _FakeLimitlessBleClient()
            res2 = asyncio.run(
                drain_flash_pages(
                    client2,
                    conn,
                    root / "staging",
                    address="LIM-ADDR-1",
                    now=lambda: now,
                    idle_timeout_s=0.5,
                )
            )
            self.assertTrue(res2.completed)
            self.assertEqual(res2.pages_received, 2)
            self.assertEqual(res2.pages_skipped, 2)
            self.assertEqual(res2.recordings_ingested, 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0], 1)

            # Verify DB segment landed with source='file' and source_detail='ble:limitless'
            seg = conn.execute(
                "SELECT id, session_id, source, source_detail, media_format FROM segments"
            ).fetchone()
            self.assertEqual(seg["source"], "file")
            self.assertEqual(seg["source_detail"], LIMITLESS_SOURCE_DETAIL)
            self.assertEqual(seg["media_format"], "opus")

            # Simulate ASR completion and verify published vault Markdown frontmatter
            conn.execute(
                "UPDATE segments SET status='transcribed', duration_s=10.0, asr_segments=? WHERE id=?",
                (json.dumps([[0.0, 4.0, "Limitless pendant test note", "en"]]), seg["id"]),
            )
            pub = publish_session(conn, seg["session_id"], root / "vault", root / "staging", now=now)
            md = pub.path.read_text(encoding="utf-8")
            self.assertIn("device: limitless", md)
            self.assertIn('source_detail: "ble:limitless"', md)
            self.assertIn("Limitless pendant test note", md)

    def test_splits_recordings_on_gaps_and_marks_incomplete_drain_as_error(self):
        class _GapAndIncompleteClient:
            def __init__(self, complete_flag: int):
                self.notify_cb = None
                self.written = []
                self.complete_flag = complete_flag

            async def start_notify(self, _char, cb):
                self.notify_cb = cb

            async def stop_notify(self, _char):
                self.notify_cb = None

            async def write_gatt_char(self, _char, data, response=False):
                self.written.append(bytes(data))
                if len(self.written) == 4 and self.notify_cb is not None:
                    # Page 0 at t=0, page 1 at t=+120s (> 60s gap -> separate recording!)
                    p1 = encode_bytes_field(
                        4,
                        encode_varint_field(1, 0)
                        + encode_varint_field(2, 1_764_800_000_000)
                        + encode_bytes_field(3, encode_bytes_field(1, b"\xf8\xff\xfe" + b"\xaa" * 20))
                        + encode_varint_field(4, 0),
                    )
                    p2 = encode_bytes_field(
                        4,
                        encode_varint_field(1, 1)
                        + encode_varint_field(2, 1_764_800_120_000)
                        + encode_bytes_field(3, encode_bytes_field(1, b"\xf8\xff\xfe" + b"\xbb" * 20))
                        + encode_varint_field(4, self.complete_flag),
                    )
                    for idx, msg in enumerate((p1, p2), start=1):
                        for frag in fragment_message(msg, index=idx, chunk_size=64):
                            self.notify_cb(LIMITLESS_RX_CHAR, bytearray(frag))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(root / "state.db")
            self.addCleanup(conn.close)

            # Complete drain with 120s gap splits into 2 separate sessions
            res = asyncio.run(
                drain_flash_pages(
                    _GapAndIncompleteClient(1),
                    conn,
                    root / "staging",
                    address="LIM-SPLIT",
                    idle_timeout_s=0.1,
                )
            )
            self.assertTrue(res.completed)
            self.assertEqual(res.recordings_ingested, 2)

            # Incomplete drain (no is_complete flag) through LimitlessDrainOrchestrator marks error
            orch = LimitlessDrainOrchestrator(conn, root / "staging", address="LIM-INCOMPLETE")
            orch.set_device(SimpleNamespace(address="LIM-INCOMPLETE"))
            link = BleakLimitlessLink(root / "staging", address="LIM-INCOMPLETE")
            link.client = _GapAndIncompleteClient(0)
            orch.set_client(link)
            asyncio.run(orch.reconcile_pending())
            asyncio.run(orch.on_vitals_cycle())
            # Override idle_timeout via direct drain check + orchestrator manual_drain contract
            import unittest.mock as mock
            with mock.patch("escuchito_core.capture.limitless_adapter.DEFAULT_DRAIN_IDLE_TIMEOUT_S", 0.05):
                # Also patch drain_flash_pages default argument via wrapper
                orig = drain_flash_pages
                async def _fast_drain(*a, **kw):
                    kw["idle_timeout_s"] = 0.05
                    return await orig(*a, **kw)
                with mock.patch("escuchito_core.capture.limitless_adapter.drain_flash_pages", side_effect=_fast_drain):
                    out = asyncio.run(orch.manual_drain())
            self.assertIsNotNone(out)
            self.assertFalse(out.completed)
            status = json.loads(
                conn.execute("SELECT value FROM meta WHERE key='device.sync_status'").fetchone()[0]
            )
            self.assertEqual(status["state"], "error")
            self.assertEqual(status["error"], "drain_incomplete")
            self.assertIn("read-only", orch.request_empty())
            orch.request_empty_cancel()
            orch.request_cancel()
            orch.shutdown()

            # Assembler conforms to FrameAssemblerProtocol
            asm = LimitlessPendantAdapter().create_assembler()
            self.assertEqual(asm.feed(b"\x01\x02"), [])
            self.assertIsNone(asm.flush())

            # Failed initial status write clears _active in finally, and reconcile_pending clears leftover syncing
            with mock.patch.object(orch, "_persist_status", side_effect=RuntimeError("db locked")):
                self.assertIsNone(asyncio.run(orch.manual_drain()))
            self.assertFalse(orch.transfer_active())
            orch._persist_status("syncing", files_imported=1)
            asyncio.run(orch.reconcile_pending())
            st = json.loads(conn.execute("SELECT value FROM meta WHERE key='device.sync_status'").fetchone()[0])
            self.assertEqual(st["state"], "idle")

    def test_direct_import_of_limitless_adapter_has_no_circular_import(self):
        proc = subprocess.run(
            [sys.executable, "-c", "import escuchito_core.capture.limitless_adapter as m; print(m.LimitlessPendantAdapter.adapter_id)"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "limitless")


if __name__ == "__main__":
    unittest.main()

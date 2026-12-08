"""LIST reply shape guard (two-device goal item 5; Hub plan facts P17, P18, rule R1).

Firmware 3.0.20 and later answer the first command byte 0x10 with a 31-byte INFO reply
that starts 0x02. The old completion rule ("at least 1 plus 8 times the first byte")
accepted that as a list of two files, and a drain would then READ by index on a
protocol where the same byte means something else. A 3.0.19 LIST reply is either one
status byte or exactly 1 plus 8 times its first byte, with a first byte from 1 to 50.
Anything else is refused, never parsed.

A reply is read only once it has gone quiet (fix round 1, M2DADV-1 and M2DCR-03): the
31-byte INFO reply can arrive as 17 bytes then 14, and its first 17 bytes are exactly a
two-file list. Bytes that follow the declared length within the quiet interval refuse the
reply; a second reply that comes later, or before the command was written, or that is a
whole list again, must not refuse storage for the rest of the connection.

No Bluetooth: a scripted client answers CMD_LIST with fixed bytes.
"""
import asyncio
import json
import struct
import tempfile
import unittest
from pathlib import Path

from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture.device_sync.orchestrator import SyncOrchestrator
from escuchito_core.capture.device_sync.storage_sync import (
    FileEntry,
    ListError,
    ProtocolEraError,
    StorageSync,
)
from escuchito_core.capture.source import DeviceInfo
from escuchito_core.db import open_db


class _RawListClient:
    """Answers CMD_LIST with ``reply`` (one notification) and records every write."""

    def __init__(self, reply: bytes):
        self._reply = bytes(reply)
        self._cb = None
        self.writes: list[bytes] = []

    async def start_notify(self, char, cb):
        self._cb = cb

    async def write_gatt_char(self, char, data, response=True):
        self.writes.append(bytes(data))
        if data[0] == p.CMD_LIST:
            self._cb(char, bytearray(self._reply))

    async def stop_notify(self, char):
        return None

    async def read_gatt_char(self, char):
        return b"\x00" * 16


class _TimedListClient:
    """Answers CMD_LIST with ``parts``, each ``(seconds after the write, bytes)``.

    ``before_write`` is notified between the subscribe and the command write (the late
    answer to an earlier LIST); ``during_unsubscribe`` is notified while the unsubscribe
    is still in flight. Nothing is delivered after the unsubscribe returns, as on a real
    link. A READ is answered FILE_NOT_FOUND so a drain that wrongly reaches one ends at
    once. Every write is recorded.
    """

    def __init__(self, parts, *, before_write: bytes = b"", during_unsubscribe: bytes = b""):
        self._parts = [(delay, bytes(part)) for delay, part in parts]
        self._before_write = bytes(before_write)
        self._during_unsubscribe = bytes(during_unsubscribe)
        self._cb = None
        self.writes: list[bytes] = []

    def _emit(self, part: bytes) -> None:
        if self._cb is not None:
            self._cb(p.CMD_CHAR, bytearray(part))

    async def start_notify(self, char, cb):
        self._cb = cb
        if self._before_write:
            self._emit(self._before_write)

    async def write_gatt_char(self, char, data, response=True):
        self.writes.append(bytes(data))
        if data[0] == p.CMD_LIST:
            loop = asyncio.get_running_loop()
            for delay, part in self._parts:
                if delay:
                    loop.call_later(delay, self._emit, part)
                else:
                    self._emit(part)
        elif data[0] == p.CMD_READ:
            self._emit(bytes([7]))  # FILE_NOT_FOUND

    async def stop_notify(self, char):
        if self._during_unsubscribe:
            self._emit(self._during_unsubscribe)
        self._cb = None

    async def read_gatt_char(self, char):
        return b"\x00" * 16


def _paired_omi() -> DeviceInfo:
    # A pendant that reports 3.0.19 and Omi CV 1, so the firmware gate lets the LIST out.
    return DeviceInfo(
        name="Omi", address="local-uuid", codec_id=21, codec_name="opus-fs320",
        firmware_revision="3.0.19", hardware_revision="5.0", model_number="Omi CV 1")


def _list_reply(*entries) -> bytes:
    return bytes([len(entries)]) + b"".join(struct.pack(">II", ts, size) for ts, size in entries)


def _info_reply_3_0_20() -> bytes:
    # Shape from FW20 storage.c:334-352 (Hub plan P17): 31 bytes, first byte 0x02.
    return bytes([0x02]) + bytes(range(1, 31))


class ListReplyShapeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    async def _list(self, reply: bytes):
        client = _RawListClient(reply)
        sync = StorageSync(client, self.staging, identity=_paired_omi, list_retries=1, not_ready_backoff_s=0)
        return client, sync

    async def test_info_reply_from_newer_firmware_is_refused_not_parsed(self):
        client, sync = await self._list(_info_reply_3_0_20())
        with self.assertRaises(ProtocolEraError) as caught:
            await sync.list_files()
        self.assertIn("31", str(caught.exception))
        self.assertEqual(client.writes, [bytes([p.CMD_LIST])])  # nothing after the LIST

    async def test_exact_list_reply_still_parses(self):
        reply = bytes([2]) + struct.pack(">II", 1_780_000_000, 880) + struct.pack(">II", 1_780_000_100, 440)
        _client, sync = await self._list(reply)
        self.assertEqual(await sync.list_files(), [
            FileEntry(index=0, file_ts=1_780_000_000, size=880),
            FileEntry(index=1, file_ts=1_780_000_100, size=440),
        ])

    async def test_reply_longer_than_its_count_is_refused(self):
        reply = bytes([1]) + struct.pack(">II", 1_780_000_000, 880) + b"\x00\x00\x00"
        _client, sync = await self._list(reply)
        with self.assertRaises(ProtocolEraError):
            await sync.list_files()

    async def test_zero_count_with_trailing_bytes_is_refused(self):
        _client, sync = await self._list(bytes([0, 1, 2]))
        with self.assertRaises(ProtocolEraError):
            await sync.list_files()

    async def test_count_above_fifty_is_refused(self):
        reply = bytes([51]) + b"\x00" * (8 * 51)
        _client, sync = await self._list(reply)
        with self.assertRaises(ProtocolEraError):
            await sync.list_files()


class SplitReplyTest(unittest.IsolatedAsyncioTestCase):
    """A reply is judged once, after it has gone quiet (M2DADV-1, M2DCR-03, M2DCR-15)."""

    FILES = ((1_780_000_000, 880), (1_780_000_100, 440))
    PARSED = [FileEntry(index=0, file_ts=1_780_000_000, size=880),
              FileEntry(index=1, file_ts=1_780_000_100, size=440)]

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _sync(self, client) -> StorageSync:
        return StorageSync(client, self.staging, identity=_paired_omi, list_retries=1, not_ready_backoff_s=0)

    async def test_info_reply_split_17_then_14_is_refused(self):
        # M2DADV-1: the first 17 bytes are a complete two-file list; the rest follows 20 ms on.
        info = _info_reply_3_0_20()
        client = _TimedListClient([(0, info[:17]), (0.02, info[17:])])
        with self.assertRaises(ProtocolEraError) as caught:
            await self._sync(client).list_files()
        self.assertIn("31", str(caught.exception))
        self.assertEqual(client.writes, [bytes([p.CMD_LIST])])

    async def test_list_split_over_two_notifications_still_parses(self):
        reply = _list_reply(*self.FILES)
        client = _TimedListClient([(0, reply[:9]), (0.02, reply[9:])])
        self.assertEqual(await self._sync(client).list_files(), self.PARSED)

    async def test_exactly_fifty_entries_parses(self):
        files = [(1_780_000_000 + i, 440 + i) for i in range(50)]
        client = _TimedListClient([(0, _list_reply(*files))])
        listed = await self._sync(client).list_files()
        self.assertEqual([(f.index, f.file_ts, f.size) for f in listed],
                         [(i, ts, size) for i, (ts, size) in enumerate(files)])

    async def test_second_reply_during_the_unsubscribe_is_ignored(self):
        # M2DCR-03: the reply was already complete and quiet; what lands while the
        # unsubscribe is in flight is not part of it.
        reply = _list_reply(*self.FILES)
        client = _TimedListClient([(0, reply)], during_unsubscribe=reply)
        self.assertEqual(await self._sync(client).list_files(), self.PARSED)

    async def test_reply_that_arrives_before_the_list_is_written_is_dropped(self):
        # M2DCR-03: the late answer to a LIST that stalled earlier cannot answer this one.
        stale = _list_reply((1_779_000_000, 440))
        client = _TimedListClient([(0, _list_reply(*self.FILES))], before_write=stale)
        self.assertEqual(await self._sync(client).list_files(), self.PARSED)

    async def test_two_whole_replies_back_to_back_are_retryable_not_a_refusal(self):
        # M2DCR-03: the pendant answers the stalled LIST and this one together. Neither
        # is parsed (which one is current is unknown), and the connection is not refused.
        reply = _list_reply(*self.FILES)
        client = _TimedListClient([(0, reply), (0, reply)])
        with self.assertRaises(ListError):
            await self._sync(client).list_files()
        self.assertEqual(client.writes, [bytes([p.CMD_LIST])])


class SplitInfoReplyDrainTest(unittest.IsolatedAsyncioTestCase):
    """M2DADV-1 through the drain: the split INFO reply must never be followed by a READ."""

    async def test_no_read_follows_a_split_info_reply(self):
        info = _info_reply_3_0_20()
        client = _TimedListClient([(0, info[:17]), (0.02, info[17:])])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = open_db(str(root / "state.db"))

            async def no_clock(_client):
                return False

            orch = SyncOrchestrator(conn, root / "media", root / "staging", rtc_fn=no_clock)
            try:
                # A pendant that reports 3.0.19 and Omi CV 1 but speaks the newer protocol.
                orch.set_device(_paired_omi())
                orch.set_client(client)
                await asyncio.wait_for(next(iter(orch._bg_tasks)), timeout=10.0)
                self.assertEqual([w[0] for w in client.writes], [p.CMD_LIST])
                self.assertEqual(orch.sync_state, "unsupported")
                # Its own error code, so the app can say "Import refused" (M2DCR-01).
                self.assertEqual(orch.sync_error, "list_shape_refused")
                saved = json.loads(conn.execute(
                    "SELECT value FROM meta WHERE key='device.sync_status'").fetchone()[0])
                self.assertEqual(saved["error"], "list_shape_refused")
            finally:
                orch.shutdown()
                await asyncio.gather(*list(orch._bg_tasks), return_exceptions=True)
                conn.close()


if __name__ == "__main__":
    unittest.main()

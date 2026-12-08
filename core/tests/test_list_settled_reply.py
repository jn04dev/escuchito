"""A LIST reply is classified once, after it has settled (deferred row M2DRG1C-02).

Before, any two-byte notification cleared the LIST buffer and was taken as the ring-era
acknowledgement, so a list whose last fragment happened to be two bytes long was refused
for the connection. Now every fragment is kept until the quiet snapshot, and the settled
reply is classified: exactly two bytes is the ring-era acknowledgement. The Empty pendant
run is a second consumer of command-characteristic replies, which is why the rule is
settled here, once. No Bluetooth.
"""
import tempfile
import unittest
from pathlib import Path

from escuchito_core.capture.device_sync.storage_sync import (
    FileEntry,
    ListShapeRefused,
    ProtocolEraError,
    StorageSync,
)

from tests.test_list_reply_shape import _paired_omi, _list_reply, _TimedListClient


class SettledReplyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _sync(self, client) -> StorageSync:
        return StorageSync(client, self.staging, identity=_paired_omi, list_retries=1,
                           not_ready_backoff_s=0, list_quiet_s=0.05)

    async def test_a_list_split_4_3_2_parses(self):
        reply = _list_reply((1_780_000_000, 440))
        self.assertEqual(len(reply), 9)
        client = _TimedListClient([(0, reply[:4]), (0.01, reply[4:7]), (0.02, reply[7:])])
        self.assertEqual(await self._sync(client).list_files(),
                         [FileEntry(index=0, file_ts=1_780_000_000, size=440)])

    async def test_a_lone_two_byte_reply_is_still_the_ring_era(self):
        client = _TimedListClient([(0, b"\x01\x00")])
        with self.assertRaises(ProtocolEraError) as caught:
            await self._sync(client).list_files()
        self.assertNotIsInstance(caught.exception, ListShapeRefused)
        self.assertIn("2-byte typed ack", str(caught.exception))

    async def test_a_two_byte_reply_in_two_fragments_is_the_ring_era_too(self):
        client = _TimedListClient([(0, b"\x01"), (0.01, b"\x00")])
        with self.assertRaises(ProtocolEraError) as caught:
            await self._sync(client).list_files()
        self.assertIn("2-byte typed ack", str(caught.exception))

    async def test_two_bytes_then_more_is_judged_whole(self):
        # A two-byte first fragment is not the end of the reply: what follows within the
        # quiet interval belongs to it, and the whole is a list.
        reply = _list_reply((1_780_000_000, 440))
        client = _TimedListClient([(0, reply[:2]), (0.01, reply[2:])])
        self.assertEqual(len(await self._sync(client).list_files()), 1)

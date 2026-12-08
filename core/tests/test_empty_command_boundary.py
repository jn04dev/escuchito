"""The Empty pendant delete at the storage command boundary (rulings 2, 7, 8 and 11).

``StorageSync.delete_index_zero`` is the one place the delete bytes are built. It passes
the firmware gate like every storage command, then refuses unless the run's confirmation
is still live and names the address of the identity the sync is bound to. These tests use
the real ``StorageSync`` over the scripted pendant, so what reaches the pendant is
observed, not assumed. No Bluetooth.
"""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture.device_sync.empty_run import EmptyConfirmation
from escuchito_core.capture.device_sync.storage_sync import StorageRefusedError, StorageSync

from tests._empty_fakes import PAIRED_OMI, SECOND, EmptyPendant, PendantClock, device, settle


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.staging = Path(self._tmp.name)
        self.identity = device(PAIRED_OMI)

    def tearDown(self):
        self._tmp.cleanup()

    def sync(self, pendant, **kw):
        return StorageSync(pendant, self.staging, identity=lambda: self.identity, **kw)


class DeleteBytesTest(_Base):
    async def test_the_delete_writes_exactly_12_00_through_command(self):
        pendant = EmptyPendant(3)
        sync = self.sync(pendant)
        sent = []
        real = StorageSync._command

        async def spy(self_, payload):
            sent.append(bytes(payload))
            return await real(self_, payload)

        with mock.patch.object(StorageSync, "_command", spy):
            await sync.delete_index_zero(EmptyConfirmation(PAIRED_OMI, "link-1"))
        self.assertEqual(sent, [b"\x12\x00"])
        self.assertEqual(pendant.writes, [(p.CMD_CHAR, b"\x12\x00")])
        self.assertEqual(pendant.files, 2)

    async def test_the_delete_takes_no_index(self):
        with self.assertRaises(TypeError):
            await self.sync(EmptyPendant(3)).delete_index_zero(EmptyConfirmation(PAIRED_OMI, "l"), 1)


class DeleteRefusalTest(_Base):
    async def _refused(self, sync, confirmation, pendant):
        with self.assertRaises(StorageRefusedError):
            await sync.delete_index_zero(confirmation)
        self.assertEqual(pendant.writes, [])

    async def test_the_delete_is_refused_without_an_identity_for_a_refused_identity_and_after_it_is_withdrawn(self):
        confirmation = EmptyConfirmation(PAIRED_OMI, "link-1")
        pendant = EmptyPendant(3)
        await self._refused(StorageSync(pendant, self.staging), confirmation, pendant)
        self.identity = None
        await self._refused(self.sync(pendant), confirmation, pendant)
        for firmware, model in (("3.0.21", "Omi CV 1"), ("3.0.19", "Omi CV 2"), (None, "Omi CV 1")):
            self.identity = device(PAIRED_OMI, firmware=firmware, model=model)
            await self._refused(self.sync(pendant), confirmation, pendant)
        # Validated, then withdrawn (the link was retired): the same sync refuses.
        self.identity = device(PAIRED_OMI)
        sync = self.sync(pendant)
        await sync.delete_index_zero(confirmation)
        self.assertEqual(pendant.deletes(), 1)
        self.identity = None
        with self.assertRaises(StorageRefusedError):
            await sync.delete_index_zero(confirmation)
        self.assertEqual(pendant.deletes(), 1)

    async def test_the_delete_is_refused_without_a_live_confirmation_and_for_another_address(self):
        pendant = EmptyPendant(3)
        sync = self.sync(pendant)
        await self._refused(sync, None, pendant)
        ended = EmptyConfirmation(PAIRED_OMI, "link-1")
        ended.revoke()
        await self._refused(sync, ended, pendant)
        await self._refused(sync, EmptyConfirmation(SECOND, "link-1"), pendant)
        await self._refused(sync, EmptyConfirmation("not-an-address", "link-1"), pendant)
        # The same device named in lower case is the same device.
        await sync.delete_index_zero(EmptyConfirmation(PAIRED_OMI.lower(), "link-1"))
        self.assertEqual(pendant.deletes(), 1)


class RepliesTest(_Base):
    async def test_each_reply_reaches_the_run_while_it_is_subscribed(self):
        pendant = EmptyPendant(2, replies=[p.STATUS_OK, p.STATUS_STORAGE_NOT_READY])
        sync = self.sync(pendant)
        got = []
        await sync.subscribe_replies(got.append)
        await sync.delete_index_zero(EmptyConfirmation(PAIRED_OMI, "l"))
        await sync.delete_index_zero(EmptyConfirmation(PAIRED_OMI, "l"))
        await settle(lambda: len(got) == 2)
        await sync.unsubscribe_replies()
        pendant.emit(b"\x00")                       # after the run: nobody listens
        self.assertEqual(got, [b"\x00", b"\x09"])
        self.assertIn(("start_notify", p.CMD_CHAR), pendant.calls)
        self.assertIn(("stop_notify", p.CMD_CHAR), pendant.calls)

    async def test_a_refused_pendant_is_not_even_subscribed(self):
        self.identity = device(PAIRED_OMI, firmware="3.0.21")
        pendant = EmptyPendant(2)
        with self.assertRaises(StorageRefusedError):
            await self.sync(pendant).subscribe_replies(lambda _r: None)
        self.assertFalse(pendant.touched_storage())


class StatusReadLockTest(_Base):
    async def test_status_reads_on_one_client_are_never_out_together(self):
        pendant = EmptyPendant(4, status_delay=0.02)
        # Three readers, as on the paired link: standby's vitals poll, the cap-health read
        # and the vitals cycle, each with its own StorageSync on the one client.
        readers = [StorageSync(pendant, self.staging), self.sync(pendant), self.sync(pendant)]
        results = await asyncio.gather(*(r.read_status() for r in readers for _ in range(3)))
        self.assertEqual(set(results), {(p.STORAGE_BLOCK * 4, 4)})
        self.assertEqual(pendant.status_reads, 9)
        self.assertEqual(pendant.max_status_reads_out, 1)

    async def test_a_read_waits_for_the_read_already_out(self):
        pendant = EmptyPendant(4)
        pendant.hold_status = asyncio.Event()
        first = asyncio.ensure_future(StorageSync(pendant, self.staging).read_status())
        await asyncio.sleep(0.01)
        second = asyncio.ensure_future(self.sync(pendant).read_status())
        await asyncio.sleep(0.05)
        self.assertEqual(pendant.status_reads, 1)    # the second has not been sent
        self.assertFalse(second.done())
        pendant.hold_status.set()
        await asyncio.gather(first, second)
        self.assertEqual(pendant.status_reads, 2)
        self.assertEqual(pendant.max_status_reads_out, 1)

    async def test_reads_on_two_clients_do_not_wait_for_each_other(self):
        a, b = EmptyPendant(1), EmptyPendant(2)
        a.hold_status = asyncio.Event()
        held = asyncio.ensure_future(StorageSync(a, self.staging).read_status())
        await asyncio.sleep(0.01)
        self.assertEqual(await asyncio.wait_for(StorageSync(b, self.staging).read_status(), 1.0),
                         (p.STORAGE_BLOCK * 2, 2))
        a.hold_status.set()
        await held


class StatusRefreshTest(_Base):
    """The scripted pendant's count follows stock 3.0.19 (coordinator ruling C17): the status
    characteristic fetches the file count again at most every 2 s (``storage.c:140-156``)."""

    async def test_a_count_read_within_2_s_of_the_last_fetch_is_the_old_count(self):
        clock = PendantClock(speedup=0)                    # moves only when the test moves it
        pendant = EmptyPendant(3, clock=clock)
        self.assertEqual(pendant.status_refresh_s, 2.0)
        sync = self.sync(pendant)
        self.assertEqual(await sync.read_status(), (p.STORAGE_BLOCK * 3, 3))
        await sync.delete_index_zero(EmptyConfirmation(PAIRED_OMI, "l"))
        self.assertEqual(pendant.files, 2)
        clock.advance(1.9)
        self.assertEqual(await sync.read_status(), (p.STORAGE_BLOCK * 3, 3))   # the old count
        clock.advance(0.1)
        self.assertEqual(await sync.read_status(), (p.STORAGE_BLOCK * 2, 2))   # fetched again
        await sync.delete_index_zero(EmptyConfirmation(PAIRED_OMI, "l"))
        clock.advance(1.9)
        self.assertEqual((await sync.read_status())[1], 2)    # the 2 s run from the last fetch
        self.assertEqual((pendant.status_reads, pendant.status_refreshes), (4, 2))

    async def test_a_refresh_of_0_gives_the_instant_count(self):
        pendant = EmptyPendant(3, status_refresh_s=0, clock=PendantClock(speedup=0))
        sync = self.sync(pendant)
        await sync.read_status()
        await sync.delete_index_zero(EmptyConfirmation(PAIRED_OMI, "l"))
        self.assertEqual((await sync.read_status())[1], 2)

    async def test_recordings_that_appear_are_counted_at_the_next_read(self):
        # Recording a file takes far longer than the 2 s, so add_files moves the clock past it.
        pendant = EmptyPendant(0, clock=PendantClock(speedup=0))
        sync = self.sync(pendant)
        self.assertEqual((await sync.read_status())[1], 0)
        pendant.add_files(3)
        self.assertEqual((await sync.read_status())[1], 3)

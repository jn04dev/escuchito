"""The thin driver that carries an Empty pendant run's actions out (ruling 11).

The real ``StorageSync`` over the scripted pendant; the deadlines are shortened so a
silent delete or a hung status read is seen in milliseconds. No Bluetooth.
"""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.capture.device_sync import empty_run as er
from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture.device_sync.empty_driver import EmptyRunDriver
from escuchito_core.capture.device_sync.storage_sync import StorageSync

from tests._empty_fakes import PAIRED_OMI, EmptyPendant, PendantClock, device, settle, speed_up


class DriverTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.identity = device(PAIRED_OMI)
        self.statuses = []
        for name, value in (("REPLY_DEADLINE_S", 0.2), ("STATUS_DEADLINE_S", 0.2),
                            ("NOT_READY_WAIT_S", 0.01), ("OUT_OF_RANGE_WAIT_S", 0.01)):
            patcher = mock.patch.object(er, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        speed_up(self)

    def tearDown(self):
        self._tmp.cleanup()

    def driver(self, pendant, confirmation=None, **kw):
        sync = StorageSync(pendant, Path(self._tmp.name), identity=lambda: self.identity)
        self.confirmation = confirmation or er.EmptyConfirmation(PAIRED_OMI, "link-1")
        return EmptyRunDriver(sync, self.confirmation, route="paired", address=PAIRED_OMI,
                              on_status=self.statuses.append, **kw)

    async def test_it_empties_the_pendant_and_lets_go(self):
        pendant = EmptyPendant(3)
        status = await asyncio.wait_for(self.driver(pendant).run(), 5)
        self.assertEqual((status.outcome, status.deleted, status.remaining), ("emptied", 3, 0))
        self.assertEqual(pendant.storage_writes(), [b"\x12\x00"] * 3)
        self.assertEqual(pendant.files, 0)
        self.assertEqual(pendant.calls[-1], ("stop_notify", p.CMD_CHAR))
        self.assertFalse(self.confirmation.live)
        self.assertEqual(self.statuses[-1], status)
        self.assertEqual(self.statuses[0].state, "running")

    async def test_a_settle_wait_well_short_of_the_refresh_stops_as_on_hardware(self):
        # Ruling C17's margin guard. Three count reads inside one 2 s refresh each give the
        # count from before the first delete: the log of 22222222's two runs.
        pendant = EmptyPendant(3, clock=PendantClock(4))   # slower here: a 125 ms margin
        short = pendant.status_refresh_s / 4 / 4
        with mock.patch.object(er, "COUNT_SETTLE_S", short):
            status = await asyncio.wait_for(self.driver(pendant).run(), 5)
        self.assertEqual((status.outcome, status.reason, status.deleted, status.remaining),
                         ("stopped", "count_not_falling", 0, 3))
        self.assertEqual((pendant.deletes(), pendant.files), (3, 0))   # each delete removed one

    async def test_a_delete_that_removes_nothing_stops_after_three_settled_reads(self):
        # H2 of the 2026-10-17 diagnosis: the wait must not hide a pendant that answers 0
        # and keeps the file.
        pendant = EmptyPendant(3, delete_removes=False)
        status = await asyncio.wait_for(self.driver(pendant).run(), 5)
        self.assertEqual((status.outcome, status.reason, status.deleted, status.remaining),
                         ("stopped", "count_not_falling", 0, 3))
        self.assertEqual((pendant.deletes(), pendant.files), (3, 3))
        self.assertEqual(pendant.status_refreshes, pendant.status_reads)   # every read settled

    async def test_cancel_or_a_lost_link_while_the_count_settles_ends_it_at_once(self):
        for stop, outcome in (("cancel", "cancelled"), ("link_lost", "link_lost")):
            with self.subTest(stop=stop):
                pendant = EmptyPendant(5)
                driver = self.driver(pendant)
                with mock.patch.object(er, "COUNT_SETTLE_S", 30.0):
                    task = asyncio.ensure_future(driver.run())
                    self.assertTrue(await settle(lambda: driver.status.reply == 0))
                    getattr(driver, stop)()
                    status = await asyncio.wait_for(task, 1)
                self.assertEqual((status.outcome, status.delete_unanswered), (outcome, False))
                self.assertEqual((pendant.deletes(), pendant.status_reads), (1, 1))

    async def test_a_silent_delete_ends_it_and_nothing_follows(self):
        pendant = EmptyPendant(3, replies=[None])
        status = await asyncio.wait_for(self.driver(pendant).run(), 5)
        self.assertEqual((status.outcome, status.reason), ("stopped", "no_reply"))
        self.assertEqual(pendant.deletes(), 1)
        reads = pendant.status_reads
        await asyncio.sleep(0.3)                           # no timer, no read, no write after it
        self.assertEqual((pendant.deletes(), pendant.status_reads), (1, reads))

    async def test_a_hung_status_read_ends_it_at_its_deadline(self):
        pendant = EmptyPendant(3)
        pendant.hold_status = asyncio.Event()             # never answers
        status = await asyncio.wait_for(self.driver(pendant).run(), 5)
        self.assertEqual(status.reason, "status_timeout")
        self.assertEqual(pendant.deletes(), 0)

    async def test_cancel_stops_after_the_delete_in_flight(self):
        pendant = EmptyPendant(5, reply_delay=0.1)
        driver = self.driver(pendant)
        task = asyncio.ensure_future(driver.run())
        await settle(lambda: pendant.deletes() == 1)
        driver.cancel()
        status = await asyncio.wait_for(task, 5)
        self.assertEqual(status.outcome, "cancelled")
        self.assertEqual(pendant.deletes(), 1)
        self.assertEqual(status.deleted, 1)

    async def test_a_lost_link_ends_it_with_no_further_delete(self):
        pendant = EmptyPendant(5, replies=[None])
        driver = self.driver(pendant)
        task = asyncio.ensure_future(driver.run())
        await settle(lambda: pendant.deletes() == 1)
        driver.link_lost()
        status = await asyncio.wait_for(task, 5)
        self.assertEqual(status.outcome, "link_lost")
        self.assertTrue(status.delete_unanswered)
        await asyncio.sleep(0.3)
        self.assertEqual(pendant.deletes(), 1)

    async def test_a_failed_subscribe_ends_it_before_any_delete(self):
        pendant = EmptyPendant(5)

        async def broken(char, cb):
            raise OSError("gone")
        pendant.start_notify = broken
        status = await asyncio.wait_for(self.driver(pendant).run(), 5)
        self.assertEqual(status.outcome, "link_lost")
        self.assertEqual(pendant.deletes(), 0)
        self.assertEqual(pendant.status_reads, 0)

    async def test_a_cancelled_driver_task_still_ends_the_run(self):
        pendant = EmptyPendant(5, replies=[None])
        driver = self.driver(pendant)
        task = asyncio.ensure_future(driver.run())
        await settle(lambda: pendant.deletes() == 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(driver.status.outcome, "link_lost")
        self.assertFalse(self.confirmation.live)

    async def test_every_event_of_a_live_run_publishes_its_status_and_none_after_it_ends(self):
        # MEPCR-01 (coordinator ruling C13). Waiting out a reply 9 changes nothing in the
        # status, yet the reply, the end of the wait and the count read again each publish it,
        # so the age of what was published shows the run is alive.
        pendant = EmptyPendant(1, replies=[9])
        driver = self.driver(pendant)
        status = await asyncio.wait_for(driver.run(), 5)
        self.assertEqual(status.outcome, "emptied")
        self.assertEqual(len([s for s in self.statuses if s.reply == 9]), 3)
        published = len(self.statuses)
        driver.cancel()
        driver.link_lost()
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.statuses), published)    # an ended run publishes nothing

    async def test_the_heartbeat_publishes_while_the_run_lives_and_never_after(self):
        # MEPCR-01 (coordinator ruling C13): the heartbeat is part of the run's lifetime.
        pendant = EmptyPendant(3, replies=[9] * 10)
        with mock.patch.object(er, "NOT_READY_WAIT_S", 30.0):    # a long wait with no event
            driver = self.driver(pendant, heartbeat_s=0.02)
            task = asyncio.ensure_future(driver.run())
            self.assertTrue(await settle(lambda: driver.status.reply == 9))
            await asyncio.sleep(0.25)                      # the answered read's and delete's deadlines pass
            waiting = len(self.statuses)
            await asyncio.sleep(0.2)
            self.assertGreaterEqual(len(self.statuses) - waiting, 3)
            driver.cancel()
            status = await asyncio.wait_for(task, 5)
        self.assertEqual(status.outcome, "cancelled")
        published = len(self.statuses)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.statuses), published)    # it ended with the run

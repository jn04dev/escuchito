"""Empty pendant on the paired device, through the orchestrator (rulings 2, 3, 7, 9, 10).

The real ``SyncOrchestrator`` and ``StorageSync`` over the scripted pendant, so every byte
the link would carry is observed. The run goes through ``request_empty`` on the link the
orchestrator already holds; nothing here opens a second link. Deadlines are shortened
where a test waits on one. No Bluetooth.
"""
import asyncio
import json
import logging
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from escuchito_core.capture.device_sync import empty_run as er
from escuchito_core.capture.device_sync import orchestrator as orch_mod
from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture.device_sync.orchestrator import SyncOrchestrator
from escuchito_core.capture.device_sync.storage_sync import StorageSync
from escuchito_core.db import open_db

from tests._empty_fakes import PAIRED_OMI, SECOND, EmptyPendant, Wall, device, settle, speed_up


class _PairedBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.conn = open_db(str(root / "state.db"))
        self.media_dir, self.staging_dir = root / "media", root / "staging"
        self.media_dir.mkdir()
        self.staging_dir.mkdir()
        self.orch = None
        self._orchs = []
        for name, value in (("REPLY_DEADLINE_S", 0.3), ("STATUS_DEADLINE_S", 0.3)):
            patcher = mock.patch.object(er, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        speed_up(self)

    async def asyncTearDown(self):
        for orch in self._orchs:
            orch.shutdown()
            await asyncio.gather(*list(orch._bg_tasks), return_exceptions=True)
        self.conn.close()
        self._tmp.cleanup()

    def make_orch(self, **kw) -> SyncOrchestrator:
        async def no_clock(_client):
            return False

        def sync_for(client):
            return StorageSync(client, self.staging_dir, identity=lambda: orch._identity_of(client),
                               list_retries=1, not_ready_backoff_s=0, list_quiet_s=0.01,
                               ble_op_timeout_s=0.5)

        kw.setdefault("rtc_fn", no_clock)
        orch = self.orch = SyncOrchestrator(self.conn, self.media_dir, self.staging_dir,
                                            storage_sync_factory=sync_for, **kw)
        self._orchs.append(orch)
        return orch

    async def connect(self, orch, pendant, dev=None):
        orch.set_device(dev or device(PAIRED_OMI))
        orch.set_client(pendant)
        self.assertTrue(await settle(lambda: all(t.done() for t in orch._bg_tasks)))

    def payload(self, orch, pendant, **change):
        status = orch.empty_status
        value = {"address": PAIRED_OMI, "link": status["link"], "count": pendant.files,
                 "confirmed_at": time.time()}
        value.update(change)
        return value

    async def until_ended(self, orch):
        self.assertTrue(await settle(lambda: orch.empty_status.get("state") == "ended"))
        await settle(lambda: all(t.done() for t in orch._bg_tasks))
        return orch.empty_status

    def events(self):
        return [json.loads(r["payload"]) for r in self.conn.execute(
            "SELECT payload FROM events WHERE kind='device_emptied' ORDER BY id")]

    def meta(self, key):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None


class PairedRunTest(_PairedBase):
    async def test_a_confirmed_run_empties_the_paired_device_on_its_own_link(self):
        pendant = EmptyPendant(3)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        before = pendant.storage_writes()
        self.assertNotIn(p.CMD_DELETE, pendant.commands())
        self.assertIsNone(orch.request_empty(self.payload(orch, pendant)))
        status = await self.until_ended(orch)
        self.assertEqual((status["outcome"], status["deleted"], status["remaining"]), ("emptied", 3, 0))
        self.assertEqual(pendant.storage_writes()[len(before):], [b"\x12\x00"] * 3)
        self.assertEqual(pendant.connects, 0)          # the link it already holds
        self.assertEqual(status["address"], PAIRED_OMI)

    async def test_the_link_is_a_fresh_random_id_per_connection(self):
        orch = self.make_orch()
        await self.connect(orch, EmptyPendant(1))
        first = orch.empty_status["link"]
        self.assertRegex(first, r"^[0-9a-f]{16,}$")
        self.assertEqual(self.meta("device.empty_status")["link"], first)
        orch.set_client(None)
        self.assertIsNone(orch.empty_status["link"])
        await self.connect(orch, EmptyPendant(1))
        self.assertNotIn(orch.empty_status["link"], (None, first))

    async def test_a_run_ends_with_its_events_row_and_log_lines(self):
        pendant = EmptyPendant(12)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        with self.assertLogs("escuchito_core.capture.device_sync", level="INFO") as caught:
            self.assertIsNone(orch.request_empty(self.payload(orch, pendant)))
            status = await self.until_ended(orch)
        lines = [r.getMessage() for r in caught.records if "Empty pendant" in r.getMessage()]
        self.assertIn(f"Empty pendant started (paired, {PAIRED_OMI}); the pendant counts 12 recordings",
                      lines)
        self.assertTrue(any("10 deleted, 2 left" in line for line in lines))
        self.assertTrue(any(line.startswith(f"Empty pendant ended (paired, {PAIRED_OMI}): emptied; "
                                            "12 deleted, 0 left; last reply 0") for line in lines))
        [row] = self.events()
        self.assertEqual(set(row), {"route", "address", "outcome", "deleted", "remaining",
                                    "started_at", "ended_at"})
        self.assertEqual((row["route"], row["address"], row["outcome"], row["deleted"], row["remaining"]),
                         ("paired", PAIRED_OMI, "emptied", 12, 0))
        self.assertLessEqual(row["started_at"], row["ended_at"])
        self.assertEqual(status["started_at"], row["started_at"])

    async def test_the_run_reports_nothing_to_the_storage_guard(self):
        pendant = EmptyPendant(2)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        with mock.patch.object(orch_mod.storage_guard, "record_drain_success") as success, \
                mock.patch.object(orch_mod.storage_guard, "latch_command_timeout", create=True) as latch:
            orch.request_empty(self.payload(orch, pendant))
            await self.until_ended(orch)
            pendant2 = EmptyPendant(2, replies=[None])
            await self.connect(orch, pendant2)
            orch.request_empty(self.payload(orch, pendant2))
            self.assertEqual((await self.until_ended(orch))["reason"], "no_reply")
        success.assert_not_called()
        latch.assert_not_called()


class ConfirmationRefusedTest(_PairedBase):
    async def _refused(self, orch, pendant, payload, reason):
        before = len(pendant.storage_writes())
        self.assertEqual(orch.request_empty(payload), reason)
        await settle()
        self.assertNotIn(p.CMD_DELETE, pendant.commands()[before:])
        self.assertEqual(orch.empty_status["state"], "refused")
        self.assertEqual(orch.empty_status["reason"], reason)
        self.assertEqual(self.events(), [])

    async def test_a_row_older_than_the_ttl_sends_no_delete(self):
        pendant = EmptyPendant(3)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        self.assertEqual(orch_mod.EMPTY_CONFIRM_TTL_S, 30.0)
        await self._refused(orch, pendant, self.payload(orch, pendant, confirmed_at=time.time() - 31),
                            "confirmation_expired")
        # A confirmation dated ahead of the clock is not live either.
        await self._refused(orch, pendant, self.payload(orch, pendant, confirmed_at=time.time() + 60),
                            "confirmation_expired")

    async def test_a_row_for_another_link_or_address_sends_no_delete(self):
        pendant = EmptyPendant(3)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        await self._refused(orch, pendant, self.payload(orch, pendant, link="0" * 16), "link_changed")
        await self._refused(orch, pendant, self.payload(orch, pendant, address=SECOND), "device_changed")
        # Paired-Omi's own address in lower case is Paired-Omi.
        self.assertIsNone(orch.request_empty(self.payload(orch, pendant, address=PAIRED_OMI.lower())))
        await self.until_ended(orch)
        self.assertEqual(pendant.deletes(), 3)

    async def test_a_malformed_confirmation_sends_no_delete(self):
        pendant = EmptyPendant(3)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        good = self.payload(orch, pendant)
        for broken in (None, {}, {**good, "address": "nope"}, {**good, "link": 7},
                       {**good, "count": "3"}, {**good, "confirmed_at": None}, {**good, "count": True}):
            await self._refused(orch, pendant, broken, "confirmation_invalid")

    async def test_with_no_link_it_is_not_connected(self):
        pendant = EmptyPendant(3)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        payload = self.payload(orch, pendant)
        orch.set_client(None)
        await self._refused(orch, pendant, payload, "not_connected")


class _Gate:
    """An rtc_fn that holds the clock check until released, counting its calls."""

    def __init__(self):
        self.release = asyncio.Event()
        self.calls = 0

    async def __call__(self, _client):
        self.calls += 1
        await self.release.wait()
        return False


class RefusedWhileBusyTest(_PairedBase):
    async def _refused_with(self, orch, pendant, reason):
        self.assertEqual(orch.empty_status["blocked"], reason)        # what the row shows
        self.assertEqual(orch.request_empty(self.payload(orch, pendant)), reason)   # a real start
        self.assertNotIn(p.CMD_DELETE, pendant.commands())

    async def test_a_paired_run_is_refused_during_a_drain(self):
        pendant = EmptyPendant(3, read="silent")          # the reconnect drain stays in flight
        orch = self.make_orch()
        orch.set_device(device(PAIRED_OMI))
        orch.set_client(pendant)
        self.assertTrue(await settle(lambda: orch._draining))
        await self._refused_with(orch, pendant, "importing")
        self.assertEqual(self.meta("device.empty_status")["blocked"], "importing")

    async def test_a_paired_run_is_refused_during_the_reconcile_before_a_drain(self):
        from escuchito_core.capture.device_sync.manifest import write_pending_marker
        pendant = EmptyPendant(3)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        staged = self.staging_dir / "pull-default-2100000100.blocks"
        staged.write_bytes(b"\x00" * 440)
        write_pending_marker(staged, device_id="default", file_ts=2_100_000_100)
        pendant.hold_list = asyncio.Event()
        task = asyncio.ensure_future(orch.reconcile_pending())
        self.assertTrue(await settle(lambda: p.CMD_LIST in pendant.commands()[-1:]))
        await self._refused_with(orch, pendant, "importing")
        pendant.hold_list.set()
        await task

    async def test_a_paired_run_is_refused_while_preparing_refused_or_connecting(self):
        # Connecting: the link is announced, its connect sequence has not finished.
        pendant = EmptyPendant(3)
        orch = self.make_orch()
        orch.set_device(device(PAIRED_OMI))
        orch.set_client(pendant)
        await self._refused_with(orch, pendant, "preparing")
        await settle(lambda: all(t.done() for t in orch._bg_tasks))
        # Later in the same sequence: the link's sync is built, the cap-health read is out.
        pendant = EmptyPendant(3)
        pendant.hold_status = asyncio.Event()
        orch = self.make_orch()
        orch.set_device(device(PAIRED_OMI))
        orch.set_client(pendant)
        self.assertTrue(await settle(lambda: orch._sync is not None and pendant.status_reads == 1))
        await self._refused_with(orch, pendant, "preparing")
        pendant.hold_status.set()
        await settle(lambda: all(t.done() for t in orch._bg_tasks))
        # Storage not ready: the back-off before the retry.
        pendant = EmptyPendant(3, list_reply=b"\x09")
        orch = self.make_orch()
        orch.set_device(device(PAIRED_OMI))
        orch.set_client(pendant)                           # its retry waits 15 s
        self.assertTrue(await settle(lambda: orch.sync_state == "preparing"
                                     and not orch._draining and not orch._connecting))
        await self._refused_with(orch, pendant, "preparing")
        # Refused by the firmware gate, and by the LIST shape check.
        pendant = EmptyPendant(3)
        orch = self.make_orch()
        await self.connect(orch, pendant, device(PAIRED_OMI, firmware="3.0.21"))
        await self._refused_with(orch, pendant, "refused_firmware")
        pendant = EmptyPendant(3, list_reply=bytes([0x02]) + bytes(range(1, 31)))
        orch = self.make_orch()
        await self.connect(orch, pendant)
        self.assertEqual(orch.sync_error, "list_shape_refused")
        await self._refused_with(orch, pendant, "refused_shape")

    async def test_a_paired_run_is_refused_while_the_clock_check_holds_the_link(self):
        gate = _Gate()
        gate.release.set()
        pendant = EmptyPendant(3)
        orch = self.make_orch(rtc_fn=gate)
        await self.connect(orch, pendant)
        gate.release.clear()
        orch._next_clock_check = 0.0
        orch._last_vitals_t = 0.0
        cycle = asyncio.ensure_future(orch.on_vitals_cycle())
        self.assertTrue(await settle(lambda: gate.calls == 2))
        await self._refused_with(orch, pendant, "preparing")
        gate.release.set()
        await cycle


class HeldDuringRunTest(_PairedBase):
    async def _running(self, files=6):
        pendant = EmptyPendant(files, reply_delay=0.2)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        self.assertIsNone(orch.request_empty(self.payload(orch, pendant)))
        self.assertTrue(await settle(lambda: pendant.deletes() == 1))
        return orch, pendant

    async def test_a_drain_requested_during_a_run_is_held(self):
        orch, pendant = await self._running()
        mark = len(pendant.storage_writes())
        with self.assertLogs("escuchito_core.capture.device_sync", level="INFO") as caught:
            await orch.request_drain("vitals-cycle")       # the vitals trigger
            orch._last_vitals_t = 0.0
            await orch.on_vitals_cycle()                    # the vitals cycle itself
            await orch.manual_drain()                       # Check device, and the guard's sync_now
            await orch._retry_after("reconnect", 0, link=orch._link_id)  # the preparing retry
            await orch.reconcile_pending()
        held = [r.getMessage() for r in caught.records if "held" in r.getMessage()]
        self.assertEqual(len([m for m in held if m.startswith("drain held: an empty run is active")]), 3)
        self.assertIn("reconcile held: an empty run is active", held)
        others = [c for c in pendant.commands()[mark:] if c != p.CMD_DELETE]
        self.assertEqual(others, [])                         # no LIST, READ or STOP
        self.assertFalse(orch._draining)
        await self.until_ended(orch)

    async def test_the_clock_check_is_skipped_during_a_run(self):
        gate = _Gate()
        gate.release.set()
        pendant = EmptyPendant(6, reply_delay=0.2)
        orch = self.make_orch(rtc_fn=gate)
        await self.connect(orch, pendant)
        calls = gate.calls
        orch.request_empty(self.payload(orch, pendant))
        await settle(lambda: pendant.deletes() == 1)
        await orch._check_clock(pendant)
        self.assertEqual(gate.calls, calls)
        await self.until_ended(orch)
        await orch._check_clock(pendant)                   # after the run, it runs again
        self.assertEqual(gate.calls, calls + 1)

    async def test_a_run_and_a_drain_cannot_both_start(self):
        # The drain is asked first but has not run yet; the run starts in the same turn.
        pendant = EmptyPendant(6, reply_delay=0.2)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        drain = asyncio.ensure_future(orch.request_drain("manual"))
        self.assertIsNone(orch.request_empty(self.payload(orch, pendant)))
        both = []

        async def watch():
            while not drain.done() or orch._empty_active():
                both.append(orch._draining and orch._empty_active())
                await asyncio.sleep(0)
        await asyncio.wait_for(asyncio.gather(drain, watch()), 10)
        self.assertNotIn(True, both)
        self.assertEqual(orch.empty_status["outcome"], "emptied")
        # The drain has started; the run is refused, and does not wait for it.
        pendant = EmptyPendant(3, read="silent")
        orch2 = self.make_orch()
        orch2.set_device(device(PAIRED_OMI))
        orch2.set_client(pendant)
        self.assertTrue(await settle(lambda: orch2._draining))
        self.assertEqual(orch2.request_empty(self.payload(orch2, pendant)), "importing")
        self.assertFalse(orch2._empty_active())

    async def test_paired_omi_still_drains_after_a_run_ends_and_after_a_cancelled_run(self):
        # A run that emptied the pendant; the pendant records two more; the next vitals
        # cycle drains them. Each pendant connects empty and records afterwards, so the
        # connect drain has nothing to strand, and every file has its own time.
        pendant = EmptyPendant(0)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        pendant.add_files(3, start=1_780_100_000)
        orch.request_empty(self.payload(orch, pendant))
        self.assertEqual((await self.until_ended(orch))["outcome"], "emptied")
        pendant.add_files(2, start=1_780_200_000)
        pendant.read = "ok"
        orch._last_vitals_t = 0.0
        await orch.on_vitals_cycle()
        await settle(lambda: not orch._draining)
        self.assertEqual(self._sessions(), 2)
        self.assertEqual(pendant.files, 0)
        # A run cancelled after one delete; the vitals cycle drains the four left.
        pendant = EmptyPendant(0, reply_delay=0.2)
        await self.connect(orch, pendant)
        pendant.add_files(5, start=1_780_300_000)
        orch.request_empty(self.payload(orch, pendant))
        await settle(lambda: pendant.deletes() == 1)
        self.assertIsNone(orch.request_empty_cancel())
        self.assertEqual((await self.until_ended(orch))["outcome"], "cancelled")
        pendant.read = "ok"
        orch._last_vitals_t = 0.0
        await orch.on_vitals_cycle()
        await settle(lambda: not orch._draining)
        self.assertEqual(self._sessions(), 6)
        self.assertEqual((pendant.files, pendant.deletes()), (0, 1))

    def _sessions(self):
        return self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


class LinkChangeTest(_PairedBase):
    async def test_a_link_lost_mid_run_ends_it_and_no_delete_follows_the_reconnect(self):
        pendant = EmptyPendant(4, replies=[None])          # the first delete is never answered
        orch = self.make_orch()
        await self.connect(orch, pendant)
        orch.request_empty(self.payload(orch, pendant))
        await settle(lambda: pendant.deletes() == 1)
        orch.set_client(None)
        status = await self.until_ended(orch)
        self.assertEqual((status["outcome"], status["delete_unanswered"]), ("link_lost", True))
        await self.connect(orch, pendant)                  # the same pendant comes back
        await asyncio.sleep(0.5)                          # longer than any deadline here
        self.assertEqual(pendant.deletes(), 1)
        self.assertIn(p.CMD_LIST, pendant.commands())      # the reconnect drain ran
        [row] = self.events()
        self.assertEqual(row["outcome"], "link_lost")

    async def test_a_new_client_mid_run_ends_it(self):
        pendant = EmptyPendant(4, reply_delay=0.2)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        orch.request_empty(self.payload(orch, pendant))
        await settle(lambda: pendant.deletes() == 1)
        await self.connect(orch, EmptyPendant(4))
        self.assertEqual((await self.until_ended(orch))["outcome"], "link_lost")
        await asyncio.sleep(0.5)
        self.assertEqual(pendant.deletes(), 1)

    async def test_another_device_on_the_link_ends_the_run(self):
        pendant = EmptyPendant(4, reply_delay=0.2)
        orch = self.make_orch()
        await self.connect(orch, pendant)
        orch.request_empty(self.payload(orch, pendant))
        await settle(lambda: pendant.deletes() == 1)
        orch.set_device(device(SECOND))
        self.assertEqual((await self.until_ended(orch))["outcome"], "link_lost")
        await asyncio.sleep(0.5)
        self.assertEqual(pendant.deletes(), 1)


class LiveStatusTest(_PairedBase):
    """What a run publishes while it runs, and after (MEPCR-01, coordinator ruling C13)."""

    async def test_the_heartbeat_publishes_a_waiting_run_and_ends_with_it(self):
        self.assertEqual(orch_mod.EMPTY_STATUS_HEARTBEAT_S, 15.0)
        heartbeat = mock.patch.object(orch_mod, "EMPTY_STATUS_HEARTBEAT_S", 0.02)
        heartbeat.start()
        self.addCleanup(heartbeat.stop)
        wall = Wall()
        pendant = EmptyPendant(5, replies=[9] * 40)        # storage not ready, again and again
        orch = self.make_orch(wall=wall)
        await self.connect(orch, pendant)
        self.assertIsNone(orch.request_empty(self.payload(orch, pendant, confirmed_at=wall())))
        self.assertTrue(await settle(lambda: self.meta("device.empty_status").get("reply") == 9))
        await asyncio.sleep(max(er.STATUS_DEADLINE_S, er.REPLY_DEADLINE_S) + 0.1)   # answered: their deadlines pass
        # The run waits 30 s on the reply 9, with no event: the heartbeat alone publishes it.
        for _ in range(3):
            wall.advance(14)
            self.assertTrue(await settle(
                lambda: self.meta("device.empty_status")["updated_at"] == wall()))
        self.assertEqual(self.meta("device.empty_status")["state"], "running")
        self.assertIsNone(orch.request_empty_cancel())     # mid-wait: it ends at once
        self.assertEqual((await self.until_ended(orch))["outcome"], "cancelled")
        ended = self.meta("device.empty_status")
        wall.advance(14)
        await asyncio.sleep(0.2)                           # ten heartbeats' worth
        self.assertEqual(self.meta("device.empty_status"), ended)
        self.assertEqual(pendant.deletes(), 1)


# The last status a supervisor published for a run it was still running when it stopped.
LEFT_RUNNING = {"state": "running", "address": PAIRED_OMI, "deleted": 2, "remaining": 5,
                "first_count": 7, "outcome": None, "reason": None, "reply": 0,
                "delete_unanswered": False, "started_at": 1_780_000_100.0, "ended_at": None,
                "advice": None, "requested_at": 1_780_000_099.0, "link": "0123456789abcdef",
                "device": PAIRED_OMI, "blocked": None, "updated_at": 1_780_000_160.0}


class OrphanedRunTest(_PairedBase):
    """A run the last supervisor left active ends when the next one starts (MEPRG1C-01, C16)."""

    def left(self, status):
        self.conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('device.empty_status',?)",
                          (status if isinstance(status, str) else json.dumps(status),))

    async def test_a_run_left_active_ends_as_a_lost_link_with_its_counts_and_events_row(self):
        self.left(LEFT_RUNNING)
        with self.assertLogs("escuchito_core.capture.device_sync", level="WARNING") as caught:
            orch = self.make_orch(wall=Wall(1_780_000_400.0))
        ended = {**LEFT_RUNNING, "state": "ended", "outcome": "link_lost",
                 "ended_at": 1_780_000_400.0, "updated_at": 1_780_000_400.0,
                 "link": None, "device": None, "blocked": "not_connected"}
        self.assertEqual(self.meta("device.empty_status"), ended)
        self.assertEqual(orch.empty_status, ended)
        self.assertEqual(self.events(), [{"route": "paired", "address": PAIRED_OMI,
                                          "outcome": "link_lost", "deleted": 2, "remaining": 5,
                                          "started_at": 1_780_000_100.0,
                                          "ended_at": 1_780_000_400.0}])
        [line] = [r.getMessage() for r in caught.records]
        self.assertIn(PAIRED_OMI, line)
        self.assertIn("1780000100.0", line)
        self.assertIn("2 deleted, 5 left", line)

    async def test_each_active_state_ends_as_a_lost_link_ends_that_run(self):
        # The run's own rule (EmptyRun, LinkLost): a run asked to stop ends cancelled, any
        # other link_lost. A run still starting had sent nothing.
        starting = {**LEFT_RUNNING, "state": "starting", "deleted": 0, "remaining": None,
                    "first_count": None, "reply": None, "started_at": None}
        for left, outcome in ((starting, "link_lost"), (LEFT_RUNNING, "link_lost"),
                              ({**LEFT_RUNNING, "state": "stopping"}, "cancelled")):
            with self.subTest(state=left["state"]):
                self.left(left)
                self.make_orch()
                published = self.meta("device.empty_status")
                self.assertEqual((published["state"], published["outcome"], published["reason"],
                                  published["deleted"], published["remaining"]),
                                 ("ended", outcome, None, left["deleted"], left["remaining"]))
                self.assertEqual(self.events()[-1]["outcome"], outcome)

    async def test_an_idle_refused_or_ended_status_is_left_exactly_as_it_is(self):
        idle = {**LEFT_RUNNING, "state": "idle", "address": None, "deleted": 0,
                "remaining": None, "first_count": None, "reply": None, "started_at": None,
                "requested_at": None}
        refused = {**idle, "state": "refused", "reason": "importing", "address": PAIRED_OMI,
                   "requested_at": 1_780_000_050.0}
        ended = {**LEFT_RUNNING, "state": "ended", "outcome": "emptied", "deleted": 7,
                 "remaining": 0, "ended_at": 1_780_000_200.0}
        for left in (idle, refused, ended, "{not json", "[1]"):
            with self.subTest(left=left if isinstance(left, str) else left["state"]):
                self.left(left)
                stored = self.conn.execute(
                    "SELECT value FROM meta WHERE key='device.empty_status'").fetchone()[0]
                if isinstance(left, dict):
                    with self.assertNoLogs("escuchito_core.capture.device_sync", level="WARNING"):
                        self.make_orch()
                else:
                    self.make_orch()             # unreadable: the app reads it as no run
                self.assertEqual(self.conn.execute(
                    "SELECT value FROM meta WHERE key='device.empty_status'").fetchone()[0], stored)
        self.conn.execute("DELETE FROM meta WHERE key='device.empty_status'")
        self.make_orch()
        self.assertIsNone(self.meta("device.empty_status"))
        self.assertEqual(self.events(), [])

    async def test_a_reconnect_does_not_hide_how_the_run_left_active_ended(self):
        self.left(LEFT_RUNNING)
        orch = self.make_orch()
        await self.connect(orch, EmptyPendant(5))
        shown = self.meta("device.empty_status")
        self.assertEqual((shown["state"], shown["outcome"], shown["deleted"], shown["remaining"],
                          shown["started_at"]), ("ended", "link_lost", 2, 5, 1_780_000_100.0))
        self.assertEqual(shown["link"], orch.empty_status["link"])      # the new link's
        self.assertIsNotNone(shown["link"])
        self.assertEqual(len(self.events()), 1)

    async def test_a_run_this_orchestrator_starts_after_it_is_live_and_its_own(self):
        heartbeat = mock.patch.object(orch_mod, "EMPTY_STATUS_HEARTBEAT_S", 0.02)
        heartbeat.start()
        self.addCleanup(heartbeat.stop)
        self.left(LEFT_RUNNING)
        wall = Wall(1_780_000_400.0)
        pendant = EmptyPendant(3, replies=[9] * 40)        # storage not ready: the run waits
        orch = self.make_orch(wall=wall)
        await self.connect(orch, pendant)
        wall.advance(10)
        self.assertIsNone(orch.request_empty(self.payload(orch, pendant, confirmed_at=wall())))
        self.assertTrue(await settle(lambda: self.meta("device.empty_status").get("reply") == 9))
        for _ in range(3):                                  # heartbeats publish the live run
            wall.advance(14)
            self.assertTrue(await settle(
                lambda: self.meta("device.empty_status")["updated_at"] == wall()))
            live = self.meta("device.empty_status")
            self.assertEqual((live["state"], live["outcome"], live["first_count"], live["deleted"],
                              live["remaining"], live["started_at"], live["blocked"]),
                             ("running", None, 3, 0, 3, 1_780_000_410.0, "run_active"))
            self.assertEqual([e["outcome"] for e in self.events()], ["link_lost"])
        self.assertIsNone(orch.request_empty_cancel())
        self.assertEqual((await self.until_ended(orch))["outcome"], "cancelled")
        self.assertEqual([(e["outcome"], e["started_at"]) for e in self.events()],
                         [("link_lost", 1_780_000_100.0), ("cancelled", 1_780_000_410.0)])

"""The app's side of Empty pendant on the paired device, and the one eligibility rule (rulings 3 and 5).

The status snapshot enables or disables each device's button with the reason the route
itself would refuse with. Here the real ``AppService`` and the real ``SyncOrchestrator``
share one store, as the app and the supervisor do, so the row the app shows and a real
start are compared on the same state, for every reason code of ruling 5. No Bluetooth.
"""
import asyncio
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from escuchito_core.app_service import AppError
from escuchito_core.capture.claim import Candidate, persist_claim
from escuchito_core.capture.device_registry import save_recognition
from escuchito_core.capture.device_sync import empty_eligibility
from escuchito_core.capture.device_sync import empty_run as er
from escuchito_core.capture.device_sync import orchestrator as orch_mod
from escuchito_core.capture.device_sync.orchestrator import SyncOrchestrator
from escuchito_core.capture.device_sync.storage_sync import StorageSync
from escuchito_core.db import open_db
from escuchito_core.empty_service import EmptyPendantService
from escuchito_core.recognition_service import Radio

from tests import test_app_service as app_tests
from tests._empty_fakes import PAIRED_OMI, SECOND, EmptyPendant, Wall, device, settle, speed_up
from tests.test_app_service import FakeServer
from tests.test_empty_recognised import _recognition


class _AppBase(unittest.IsolatedAsyncioTestCase):
    make_app = app_tests.AppServiceTests.make_app

    def setUp(self):
        for name, value in (("REPLY_DEADLINE_S", 0.5), ("STATUS_DEADLINE_S", 0.5)):
            patcher = mock.patch.object(er, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        speed_up(self)
        self.app = self.make_app(consent=True)
        self.app._start_children()
        self.radio = Radio()
        self.app.recognition.radio = self.radio
        self.app.empty = self._empty_service()
        self.server = FakeServer()
        self.app._register(self.server)
        self.conn = open_db(self.app.paths.store)        # the supervisor's side of the store
        self.orchs = []
        self.meta(**{"device.claimed_at": "1"})
        persist_claim(self.conn, Candidate(address=PAIRED_OMI, name="Omi", rssi=None))
        save_recognition(self.conn, _recognition(SECOND))
        self.meta(**{"device.claimed_at": "1"})
        self.seen(files=3)

    async def asyncTearDown(self):
        for orch in self.orchs:
            orch.shutdown()
            await asyncio.gather(*list(orch._bg_tasks), return_exceptions=True)
        self.conn.close()

    def _empty_service(self, **kw):
        return EmptyPendantService(
            self.app._conn, blocked_reason=self.app._recognition_blocked, radio=self.radio,
            status=self.app._snapshot, claiming=lambda: self.app._claiming,
            staging_dir=self.app.paths.staging_dir, runner=lambda work: None, **kw)

    def use_wall(self) -> Wall:
        """One wall clock the test moves, for the app's side and every orchestrator after."""
        self.wall = Wall()
        self.app.empty = self._empty_service(clock=self.wall)
        self.app._register(self.server)
        return self.wall

    def meta(self, **values):
        self.conn.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", values.items())

    def seen(self, *, files=3, count_age_s=0.0, presence="standby"):
        """What standby's vitals poll writes for Paired-Omi: presence, last seen, storage."""
        now = datetime.now(timezone.utc)
        counted = now - timedelta(seconds=count_age_s)
        self.meta(**{"standby.presence": presence, "device.last_seen_at": str(now.timestamp()),
                     "device.storage_used": str(440 * files), "device.storage_files": str(files),
                     "device.storage_updated_at": counted.isoformat()})

    async def link(self, pendant=None, dev=None, *, wait=True, **kw):
        """A real orchestrator holding Paired-Omi's link, on the shared store."""
        holder = {}
        if getattr(self, "wall", None) is not None:
            kw.setdefault("wall", self.wall)

        def sync_for(client):
            return StorageSync(client, self.app.paths.staging_dir,
                               identity=lambda: holder["o"]._identity_of(client), list_retries=1,
                               not_ready_backoff_s=0, list_quiet_s=0.01)

        async def no_clock(_client):
            return False
        orch = holder["o"] = SyncOrchestrator(self.conn, self.app.paths.home / "audio",
                                              self.app.paths.staging_dir, rtc_fn=no_clock,
                                              storage_sync_factory=sync_for, **kw)
        self.orchs.append(orch)
        self.pendant = pendant or EmptyPendant(3)
        orch.set_device(dev or device(PAIRED_OMI))
        orch.set_client(self.pendant)
        if wait:
            await settle(lambda: not orch._connecting and not orch._draining
                         and orch.sync_state in ("idle", "error", "unsupported", "preparing"))
        return orch

    def row(self):
        return self.app._snapshot()["empty"]["paired"]

    def start(self, **change):
        row = self.row()
        params = {"address": PAIRED_OMI, "link": row["link"], "count": row["count"]}
        params.update(change)
        return self.server.handlers["device.empty.start"](params)

    def rows_enqueued(self):
        return self.conn.execute(
            "SELECT payload FROM commands WHERE kind='empty_pendant' ORDER BY id").fetchall()


class AgreementTest(_AppBase):
    async def _agree(self, reason, orch=None):
        """The row shows ``reason``; a real start through the RPC, and through the
        orchestrator where it has a link, refuses with the same reason and sends nothing."""
        self.assertEqual(self.row()["reason"], reason)
        self.assertEqual(self.start(), {"started": False, "reason": reason})
        if orch is not None:
            payload = {"address": PAIRED_OMI, "link": orch.empty_status["link"],
                       "count": self.row()["count"] or 0, "confirmed_at": time.time()}
            self.assertEqual(orch.request_empty(payload), reason)
        self.assertEqual(self.rows_enqueued(), [])

    async def test_row_availability_and_a_real_start_agree_on_every_refusal(self):
        covered = set()
        # Ready first: the row is available and a start would be accepted.
        orch = await self.link()
        self.assertIsNone(self.row()["reason"])
        # The app's own facts.
        self.app.children["supervisor"].returncode = 1
        await self._agree("supervisor_down"); covered.add("supervisor_down")
        self.app.children["supervisor"].returncode = None
        self.radio.take("empty")
        await self._agree("run_active"); covered.add("run_active")
        self.radio.give_back("empty")
        self.radio.take("recognise")
        await self._agree("busy"); covered.add("busy")
        self.radio.give_back("recognise")
        self.seen(presence="away")
        await self._agree("not_connected"); covered.add("not_connected")
        self.seen(files=3, count_age_s=120)               # the count is stale
        await self._agree("count_unknown"); covered.add("count_unknown")
        self.seen(files=0)
        await self._agree("count_zero", orch); covered.add("count_zero")
        self.seen(files=3)
        # Claiming: the row says so, and the one guard refuses every RPC.
        self.app._claiming = True
        self.assertEqual(self.row()["reason"], "claiming")
        with self.assertRaises(ValueError):
            self.start()
        self.app._claiming = False
        covered.add("claiming")
        # The paired link's own facts, published by the orchestrator.
        for reason, pendant, dev in (
                ("importing", EmptyPendant(3, read="silent"), None),
                ("preparing", EmptyPendant(3, list_reply=b"\x09"), None),
                ("refused_firmware", EmptyPendant(3), device(PAIRED_OMI, firmware="3.0.21")),
                ("identity_unread", EmptyPendant(3), device(PAIRED_OMI, firmware=None)),
                ("refused_shape", EmptyPendant(3, list_reply=bytes([2]) + bytes(range(1, 31))), None)):
            orch.set_client(None)
            orch = await self.link(pendant, dev, wait=False)
            self.assertTrue(await settle(lambda: orch.empty_status["blocked"] == reason), reason)
            await self._agree(reason, orch); covered.add(reason)
        # A recognised device: its last check fails the gate.
        save_recognition(self.conn, _recognition(SECOND, firmware="3.0.21"))
        self.assertEqual(self.app._snapshot()["empty"]["recognised"][SECOND]["reason"],
                         "firmware_unsupported")
        self.assertEqual(self.server.handlers["device.empty.prepare"]({"address": SECOND}),
                         {"started": False, "reason": "firmware_unsupported"})
        covered.add("firmware_unsupported")
        self.assertEqual(covered, set(empty_eligibility.REASONS))


class PairedStartTest(_AppBase):
    async def test_a_paired_start_enqueues_one_confirmation_row(self):
        orch = await self.link()
        row = self.row()
        self.assertEqual((row["address"], row["short_id"], row["count"]), (PAIRED_OMI, PAIRED_OMI[:8], 3))
        self.assertIsNone(row["run"])
        before = time.time()
        result = self.start()
        self.assertTrue(result["started"])
        [payload] = [json.loads(r[0]) for r in self.rows_enqueued()]
        self.assertEqual(set(payload), {"address", "link", "count", "confirmed_at"})
        self.assertEqual((payload["address"], payload["link"], payload["count"]),
                         (PAIRED_OMI, orch.empty_status["link"], 3))
        self.assertGreaterEqual(payload["confirmed_at"], before)
        self.assertEqual(self.row()["run"]["state"], "starting")
        # The supervisor takes the row: the run starts on the link, and the app follows it.
        self.assertIsNone(orch.request_empty(payload))
        self.assertTrue(await settle(lambda: orch.empty_status["state"] == "ended"))
        run = self.row()["run"]
        self.assertEqual((run["state"], run["outcome"], run["deleted"]), ("ended", "emptied", 3))
        self.server.handlers["device.empty.dismiss"]({})
        self.assertIsNone(self.row()["run"])

    async def test_a_start_for_another_count_link_or_device_is_refused(self):
        await self.link()
        self.assertEqual(self.start(count=2), {"started": False, "reason": "count_changed"})
        self.assertEqual(self.start(link="ab" * 8), {"started": False, "reason": "link_changed"})
        self.assertEqual(self.start(address=SECOND), {"started": False, "reason": "device_changed"})
        self.assertEqual(self.rows_enqueued(), [])

    async def test_a_refused_row_is_shown_with_its_reason(self):
        orch = await self.link()
        self.start()
        [payload] = [json.loads(r[0]) for r in self.rows_enqueued()]
        payload["confirmed_at"] -= 60                       # the supervisor took it too late
        self.assertEqual(orch.request_empty(payload), "confirmation_expired")
        run = self.row()["run"]
        self.assertEqual((run["state"], run["reason"]), ("refused", "confirmation_expired"))

    async def test_a_stale_running_status_shows_contact_lost(self):
        await self.link()
        self.meta(**{"device.empty_status": json.dumps({
            "state": "running", "address": PAIRED_OMI, "link": "x", "device": PAIRED_OMI, "deleted": 2,
            "remaining": 5, "updated_at": time.time() - 61})})
        run = self.row()["run"]
        self.assertEqual((run["state"], run["stale"]), ("running", True))
        self.meta(**{"device.empty_status": json.dumps({
            "state": "running", "address": PAIRED_OMI, "link": "x", "device": PAIRED_OMI, "deleted": 2,
            "remaining": 5, "updated_at": time.time() - 5})})
        self.assertFalse(self.row()["run"]["stale"])

    async def test_a_claim_is_refused_while_a_paired_run_is_active(self):
        self.app._claim_worker = lambda: None               # never real Bluetooth
        await self.link(EmptyPendant(5, reply_delay=0.3))
        self.start()
        [payload] = [json.loads(r[0]) for r in self.rows_enqueued()]
        orch = self.orchs[-1]
        self.assertIsNone(orch.request_empty(payload))
        self.assertTrue(await settle(lambda: orch.empty_status["state"] == "running"))
        with self.assertRaises(AppError):
            self.app._claim({})
        self.assertTrue(self.app.empty.active)

    def test_the_generic_command_rpc_refuses_empty_pendant(self):
        for kind in ("empty_pendant", "empty_pendant_cancel"):
            with self.assertRaises(AppError) as refused:
                self.server.handlers["command"]({"kind": kind, "payload": {
                    "address": PAIRED_OMI, "link": "x", "count": 1, "confirmed_at": time.time()}})
            self.assertEqual(str(refused.exception), "use Empty pendant in Settings")
        self.assertEqual(self.rows_enqueued(), [])

    def test_a_refusal_that_names_the_action_calls_it_empty_pendant(self):
        # Ruling C12: on screen the action is "Empty pendant", as on the phone.
        self.app._claim_worker = lambda: None               # never real Bluetooth
        self.app.recognition._scan_work = lambda: None
        self.radio.take("empty")                            # a run holds the radio
        with self.assertRaises(AppError) as claim:
            self.app._claim({})
        with self.assertRaises(ValueError) as scan:
            self.server.handlers["device.recognise.scan"]({})
        self.radio.give_back("empty")
        for refused in (claim, scan):
            self.assertEqual(str(refused.exception), "wait for Empty pendant to finish")

    async def test_the_confirmation_names_what_it_needs(self):
        await self.link()
        self.meta(**{"device.last_drain_ok_at": "1800000000"})
        row = self.row()
        self.assertEqual(row["last_import_at"], "2027-01-15T08:00:00+00:00")
        self.assertTrue(row["count_read_at"])
        self.assertEqual(row["name"], "Omi")


class LiveRunTest(_AppBase):
    """A paired run stays live while the supervisor runs it (MEPCR-01, coordinator ruling C13)."""

    def published(self):
        row = self.conn.execute("SELECT value FROM meta WHERE key='device.empty_status'").fetchone()
        return json.loads(row[0])

    async def test_a_run_held_on_reply_9_past_a_minute_stays_active_and_holds_every_gate(self):
        self.app._claim_worker = lambda: None               # never real Bluetooth
        heartbeat = mock.patch.object(orch_mod, "EMPTY_STATUS_HEARTBEAT_S", 0.02)
        heartbeat.start()
        self.addCleanup(heartbeat.stop)
        wall = self.use_wall()
        pendant = EmptyPendant(5, replies=[9] * 40)        # storage not ready, again and again
        orch = await self.link(pendant)
        self.start()
        [payload] = [json.loads(r[0]) for r in self.rows_enqueued()]
        self.assertIsNone(orch.request_empty(payload))
        self.assertTrue(await settle(lambda: self.published().get("reply") == 9))
        await asyncio.sleep(max(er.STATUS_DEADLINE_S, er.REPLY_DEADLINE_S) + 0.1)   # answered: their deadlines pass
        # The run now waits 30 s before it tries again: no event comes and nothing changes.
        for _ in range(5):                                  # 70 s on the wall clock
            wall.advance(14)
            await settle(lambda: self.published()["updated_at"] == wall(), rounds=50)
        row = self.row()
        self.assertEqual((row["run"]["state"], row["run"]["stale"]), ("running", False))
        self.assertEqual(row["reason"], "run_active")
        self.assertTrue(self.app.empty.active)
        with self.assertRaises(AppError):
            self.app._claim({})
        self.assertEqual(self.server.handlers["device.empty.prepare"]({"address": SECOND}),
                         {"started": False, "reason": "run_active"})
        self.assertEqual(pendant.deletes(), 1)

    async def test_staleness_alone_never_lifts_a_gate_a_stopped_supervisor_does(self):
        self.app._claim_worker = lambda: None               # never real Bluetooth
        await self.link()
        self.meta(**{"device.empty_status": json.dumps({
            "state": "running", "address": PAIRED_OMI, "link": "x", "device": PAIRED_OMI, "deleted": 2,
            "remaining": 5, "updated_at": time.time() - 61})})
        # The supervisor runs: the row says contact lost, and every gate holds.
        row = self.row()
        self.assertEqual((row["run"]["state"], row["run"]["stale"], row["reason"]),
                         ("running", True, "run_active"))
        self.assertTrue(self.app.empty.active)
        with self.assertRaises(AppError):
            self.app._claim({})
        self.assertEqual(self.server.handlers["device.empty.prepare"]({"address": SECOND}),
                         {"started": False, "reason": "run_active"})
        # The supervisor stops: its run is gone with it, so the gates lift; the row still
        # says contact lost.
        self.app.children["supervisor"].returncode = 1
        row = self.row()
        self.assertEqual((row["run"]["state"], row["run"]["stale"], row["reason"]),
                         ("running", True, "supervisor_down"))
        self.assertFalse(self.app.empty.active)
        self.assertEqual(self.server.handlers["device.empty.prepare"]({"address": SECOND}),
                         {"started": True})
        self.radio.give_back("empty")                      # the prepare above holds it
        self.assertEqual(self.app._claim({}), {"started": True})


class OrphanedRunTest(_AppBase):
    """A run the last supervisor left active ends when the next one starts (MEPRG1C-01, C16)."""

    async def test_a_run_a_dead_supervisor_left_active_holds_no_gate_once_the_next_one_starts(self):
        self.app._claim_worker = lambda: None               # never real Bluetooth
        wall = self.use_wall()
        # The supervisor stopped mid-run: the last status it published still says running.
        self.meta(**{"device.empty_status": json.dumps({
            "state": "running", "address": PAIRED_OMI, "link": "x", "device": PAIRED_OMI, "deleted": 2,
            "remaining": 5, "first_count": 7, "started_at": wall() - 120,
            "updated_at": wall() - 90})})
        self.assertTrue(self.app.empty.active)              # what MEPRG1C-01 found
        # The next supervisor starts: its orchestrator is built, with no run and no link.
        self.orchs.append(SyncOrchestrator(self.conn, self.app.paths.home / "audio",
                                           self.app.paths.staging_dir, wall=wall))
        row = self.row()
        self.assertEqual((row["run"]["state"], row["run"]["outcome"], row["run"]["deleted"],
                          row["run"]["remaining"], row["reason"]),
                         ("ended", "link_lost", 2, 5, "not_connected"))
        [event] = [json.loads(r[0]) for r in self.conn.execute(
            "SELECT payload FROM events WHERE kind='device_emptied'")]
        self.assertEqual((event["address"], event["outcome"]), (PAIRED_OMI, "link_lost"))
        self.assertFalse(self.app.empty.active)
        self.assertEqual(self.server.handlers["device.empty.prepare"]({"address": SECOND}),
                         {"started": True})
        self.radio.give_back("empty")                      # the prepare above holds it
        self.assertEqual(self.app._claim({}), {"started": True})

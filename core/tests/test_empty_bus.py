"""Empty pendant on the paired device through the audited command bus (rulings 2, 3 and 9).

The whole supervisor-side chain is real: an ``empty_pendant`` row, ``supervisor``'s
dispatch, ``CaptureRouter``, ``DeviceCaptureController``, the ``DeviceRuntime`` thread and
its loop, and the ``SyncOrchestrator`` on the link standby holds. Only the pendant is
scripted. The bus carries a confirmation, not a request: a row that is stale, re-dispatched
after a restart, or names another link or device sends no delete, and is finalized as
``failed: <reason>``. No Bluetooth.
"""
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from escuchito_core import commands, supervisor
from escuchito_core.capture.device_controller import CaptureRouter, DeviceCaptureController
from escuchito_core.capture.device_runtime import DeviceRuntime
from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture.device_sync.orchestrator import SyncOrchestrator
from escuchito_core.capture.device_sync.storage_sync import StorageSync
from escuchito_core.config import Paths
from escuchito_core.db.migrations import open_db
from escuchito_core.pipeline.sessions import SessionEngine

from tests import _locks
from tests._empty_fakes import PAIRED_OMI, SECOND, EmptyPendant, PendantLink, device, speed_up


def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class _Mic:
    is_capturing = False

    def rotate_capture(self):
        return None

    def pump_heartbeat(self):
        return None


def empty_status(conn) -> dict:
    row = conn.execute("SELECT value FROM meta WHERE key='device.empty_status'").fetchone()
    return json.loads(row[0]) if row else {}


def paired_ready(conn) -> bool:
    """The orchestrator holds a link whose connect sequence and first drain are over."""
    status = empty_status(conn)
    return bool(status.get("link")) and status.get("blocked") is None


def start_paired_runtime(paths, pendant, info=None, *, vitals_interval_s=60.0) -> DeviceRuntime:
    """A real DeviceRuntime and SyncOrchestrator holding Paired-Omi's link over ``pendant``."""
    link = PendantLink(pendant, info or device(PAIRED_OMI))
    staging, media = paths.staging_dir, paths.home / "audio"

    def build(conn):
        holder = {}

        def sync_for(client):
            return StorageSync(client, staging, identity=lambda: holder["o"]._identity_of(client),
                               list_retries=1, not_ready_backoff_s=0, list_quiet_s=0.01)

        async def no_clock(_client):
            return False
        holder["o"] = SyncOrchestrator(conn, media, staging, rtc_fn=no_clock,
                                       storage_sync_factory=sync_for)
        return holder["o"]

    rt = DeviceRuntime(paths, link_factory=lambda: link, orchestrator_factory=build,
                       vitals_interval_s=vitals_interval_s)
    rt.start()
    return rt


class BusBase(unittest.TestCase):
    vitals_interval_s = 60.0     # no vitals cycle unless a test asks for one

    def setUp(self):
        speed_up(self)
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        self.paths = Paths(home=home, transcripts_dir=home / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.runtimes = []

    def tearDown(self):
        for rt in self.runtimes:
            rt.stop(timeout_s=5.0)
        self.conn.close()
        self._tmp.cleanup()

    def start(self, pendant, info=None):
        rt = start_paired_runtime(self.paths, pendant, info, vitals_interval_s=self.vitals_interval_s)
        self.runtimes.append(rt)
        controller = DeviceCaptureController(self.conn, self.paths, SessionEngine(self.conn), rt)
        self.router = CaptureRouter(_Mic(), controller)
        self.assertTrue(wait_for(lambda: paired_ready(self.conn)), self.status())
        return rt

    def status(self):
        return empty_status(self.conn)


    def payload(self, pendant, **change):
        value = {"address": PAIRED_OMI, "link": self.status()["link"], "count": pendant.files,
                 "confirmed_at": time.time()}
        value.update(change)
        return value

    def dispatch(self):
        return supervisor.dispatch_capture_commands(self.conn, self.router, owner="test")

    def result(self, command_id):
        return self.conn.execute("SELECT result FROM commands WHERE id=?", (command_id,)).fetchone()[0]


class RowTest(BusBase):
    def test_a_confirmed_row_runs_on_the_held_link(self):
        pendant = EmptyPendant(0)
        self.start(pendant)
        pendant.add_files(3, start=1_780_100_000)
        ident = commands.enqueue(self.conn, "empty_pendant", self.payload(pendant))
        self.assertEqual(self.dispatch(), 1)
        self.assertTrue(self.result(ident).startswith("ok: "), self.result(ident))
        self.assertTrue(wait_for(lambda: self.status().get("state") == "ended"))
        self.assertEqual(self.status()["outcome"], "emptied")
        self.assertEqual(pendant.deletes(), 3)

    def test_a_row_older_than_the_ttl_sends_no_delete(self):
        pendant = EmptyPendant(0)
        self.start(pendant)
        pendant.add_files(3, start=1_780_100_000)
        ident = commands.enqueue(self.conn, "empty_pendant",
                                 self.payload(pendant, confirmed_at=time.time() - 31))
        with self.assertLogs("escuchito_core.supervisor", level="WARNING") as caught:
            self.dispatch()
        self.assertEqual(self.result(ident), "failed: confirmation_expired")
        self.assertIn(f"command empty_pendant id={ident} -> failed: confirmation_expired",
                      caught.output[0])
        time.sleep(0.2)
        self.assertNotIn(p.CMD_DELETE, pendant.commands())

    def test_a_row_for_another_link_or_address_sends_no_delete(self):
        pendant = EmptyPendant(0)
        self.start(pendant)
        pendant.add_files(3, start=1_780_100_000)
        stale = commands.enqueue(self.conn, "empty_pendant", self.payload(pendant, link="ab" * 8))
        other = commands.enqueue(self.conn, "empty_pendant", self.payload(pendant, address=SECOND))
        self.dispatch()
        self.assertEqual(self.result(stale), "failed: link_changed")
        self.assertEqual(self.result(other), "failed: device_changed")
        time.sleep(0.2)
        self.assertNotIn(p.CMD_DELETE, pendant.commands())

    def test_a_row_reclaimed_after_a_restart_sends_no_delete(self):
        pendant = EmptyPendant(0)
        rt = self.start(pendant)
        pendant.add_files(3, start=1_780_100_000)
        ident = commands.enqueue(self.conn, "empty_pendant", self.payload(pendant))
        # The supervisor claims the row and dies before it is finished.
        claimed = commands.take_next(self.conn, commands.CAPTURE_LIFECYCLE, owner="dead")
        self.assertEqual(claimed["id"], ident)
        rt.stop(timeout_s=5.0)
        self.runtimes.remove(rt)
        # The next supervisor: a new link (a new id), then startup's reclaim, then dispatch.
        self.start(pendant)
        [row] = commands.reclaim_inflight(self.conn, commands.CAPTURE_LIFECYCLE, _locks.held())
        self.assertEqual(row["id"], ident)
        self.dispatch()
        self.assertEqual(self.result(ident), "failed: link_changed")
        time.sleep(0.2)
        self.assertNotIn(p.CMD_DELETE, pendant.commands())
        self.assertEqual(pendant.files, 3)

    def test_a_cancel_row_stops_the_run_after_the_delete_in_flight(self):
        pendant = EmptyPendant(0, reply_delay=0.3)
        self.start(pendant)
        pendant.add_files(5, start=1_780_100_000)
        commands.enqueue(self.conn, "empty_pendant", self.payload(pendant))
        self.dispatch()
        self.assertTrue(wait_for(lambda: pendant.deletes() == 1))
        cancel = commands.enqueue(self.conn, "empty_pendant_cancel", {"address": PAIRED_OMI})
        self.dispatch()
        self.assertEqual(self.result(cancel), "ok")
        self.assertTrue(wait_for(lambda: self.status().get("state") == "ended"))
        self.assertEqual((self.status()["outcome"], pendant.deletes()), ("cancelled", 1))

    def test_no_device_path_fails_the_row_loudly(self):
        router = CaptureRouter(_Mic(), None)
        ident = commands.enqueue(self.conn, "empty_pendant", {"address": PAIRED_OMI})
        supervisor.dispatch_capture_commands(self.conn, router, owner="test")
        self.assertTrue(self.result(ident).startswith("error: RuntimeError"))


class NeverAutomaticTest(BusBase):
    vitals_interval_s = 0.05

    def test_no_delete_without_a_confirm(self):
        from escuchito_core.pipeline.failover import FailoverEngine
        from escuchito_core.pipeline.storage_guard import GuardConfig, StorageGuard

        pendant = EmptyPendant(0, read="ok")
        rt = self.start(pendant)
        sessions = SessionEngine(self.conn)
        failover = FailoverEngine(self.conn, session_engine=sessions)
        guard = StorageGuard(self.conn, config=GuardConfig(file_thresholds=(1, 2, 3, 4)))

        def published():
            return self.conn.execute("SELECT COUNT(*) FROM sessions WHERE kind='offline'").fetchone()[0]

        # Files appear: the vitals cycle drains them.
        pendant.add_files(3, start=1_780_100_000)
        self.assertTrue(wait_for(lambda: published() == 3))
        # A capture starts and stops on the link.
        self.assertTrue(rt.request_capture(timeout_s=3.0))
        rt.stop_capture()
        # Check device, and its cancel.
        commands.enqueue(self.conn, "sync_now", None)
        commands.enqueue(self.conn, "sync_cancel", None)
        self.dispatch()
        # Storage pressure: files the drain cannot take (each READ is refused), so they stay
        # and the guard sees them and asks for a drain through the bus.
        pendant.read = "not_found"
        pendant.add_files(4, start=1_780_200_000)
        self.assertTrue(wait_for(lambda: self.conn.execute(
            "SELECT value FROM meta WHERE key='device.storage_files'").fetchone()[0] == "4"))
        result = supervisor.tick(self.conn, self.router, sessions, failover, storage_monitor=guard)
        sync_id = result.storage_guard.sync_enqueued
        self.assertIsNotNone(sync_id)
        self.assertTrue(self.result(sync_id).startswith("ok: drain started"))
        # The link drops and comes back: the reconnect drain runs and takes new files.
        pendant.read = "ok"
        link_before = self.status()["link"]
        rt._loop.call_soon_threadsafe(rt._link.on_disconnect)
        self.assertTrue(wait_for(lambda: self.status().get("link") not in (None, link_before)))
        pendant.add_files(2, start=1_780_300_000)
        # The final count: the 3 from before, the 4 once refused, and the 2 added after the
        # reconnect. The drain passes through each count below it in a few milliseconds.
        self.assertTrue(wait_for(lambda: published() == 9))
        time.sleep(0.5)                                   # more vitals cycles
        self.assertNotIn(p.CMD_DELETE, pendant.commands())
        self.assertIn(p.CMD_READ, pendant.commands())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM commands WHERE kind LIKE 'empty_pendant%'").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind='device_emptied'").fetchone()[0], 0)


class GuardBesideRunTest(BusBase):
    vitals_interval_s = 0.1

    def test_the_storage_guards_sync_now_is_held_during_a_run(self):
        from escuchito_core.pipeline.storage_guard import GuardConfig, StorageGuard
        pendant = EmptyPendant(0, reply_delay=0.2)
        self.start(pendant)
        pendant.add_files(6, start=1_780_100_000)
        self.assertTrue(wait_for(lambda: self.conn.execute(
            "SELECT value FROM meta WHERE key='device.storage_files'").fetchone()[0] == "6"))
        commands.enqueue(self.conn, "empty_pendant", self.payload(pendant))
        self.dispatch()
        self.assertTrue(wait_for(lambda: pendant.deletes() == 1))
        mark = len(pendant.commands())
        guard = StorageGuard(self.conn, config=GuardConfig(file_thresholds=(1, 2, 3, 4)))
        result = guard.tick()
        self.assertIsNotNone(result.sync_enqueued)
        with self.assertLogs("escuchito_core.capture.device_sync", level="INFO") as caught:
            self.dispatch()
            time.sleep(0.3)
        self.assertTrue(any("drain held: an empty run is active (manual)" in r.getMessage()
                            for r in caught.records))
        self.assertTrue(wait_for(lambda: self.status().get("state") == "ended"))
        self.assertEqual([c for c in pendant.commands()[mark:] if c != p.CMD_DELETE], [])



class GuardAfterRunTest(BusBase):
    def _observed(self, files):
        """What standby's vitals poll writes for the guard (the vitals loop is off here)."""
        now = time.time()
        self.conn.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", [
            ("device.storage_used", str(440 * files)), ("device.storage_files", str(files)),
            ("device.last_seen_at", str(now)),
            ("device.storage_updated_at", datetime.now(timezone.utc).isoformat())])

    def test_what_the_storage_guard_shows_after_a_paired_run(self):
        """Ruling 10: the run tells the guard nothing. Recorded here, changed nowhere."""
        from escuchito_core.pipeline.storage_guard import GuardConfig, StorageGuard
        pendant = EmptyPendant(0)
        self.start(pendant)
        pendant.add_files(30, start=1_780_100_000)
        self._observed(30)
        # No grace: the fall is judged on the tick that sees it, not after the 30 s an
        # unexplained fall waits for a drain's report.
        guard = StorageGuard(self.conn, config=GuardConfig(decrease_grace_s=0.0))
        before = guard.tick()
        # Under that pressure the guard asks for a drain first; while it runs, a start is
        # refused as importing. Let it finish, then confirm.
        self.assertIsNotNone(before.sync_enqueued)
        self.dispatch()
        self.assertTrue(wait_for(lambda: p.CMD_READ in pendant.commands()))   # it ran
        self.assertTrue(wait_for(lambda: paired_ready(self.conn)))
        commands.enqueue(self.conn, "empty_pendant", self.payload(pendant))
        self.dispatch()
        self.assertTrue(wait_for(lambda: self.status().get("state") == "ended"))
        self.assertEqual(self.status()["outcome"], "emptied")
        self._observed(0)
        with self.assertLogs("escuchito_core.pipeline.storage_guard", level="WARNING") as caught:
            after = guard.tick()
        drained = self.conn.execute(
            "SELECT value FROM meta WHERE key='device.last_drain_ok_at'").fetchone()
        self.assertIsNone(drained)                        # no drain success was recorded
        self.assertTrue(any("DECREASED" in line and "no drain reported" in line
                            for line in caught.output), caught.output)
        print(f"\nstorage guard before the run: tier={before.tier} health={before.health} "
              f"staleness={before.staleness} sync_enqueued={before.sync_enqueued}; after: "
              f"tier={after.tier} health={after.health} staleness={after.staleness} "
              f"sync_enqueued={after.sync_enqueued}")


class OrphanedRunTest(BusBase):
    """The next supervisor's start ends a run the last one left active (MEPRG1C-01, C16)."""

    def test_a_run_left_active_is_ended_before_the_runtime_can_serve_a_command(self):
        # The last supervisor died mid-run (killed, or the Mac lost power): its status says running.
        left = {"state": "running", "address": PAIRED_OMI, "link": "0123456789abcdef", "device": PAIRED_OMI,
                "deleted": 2, "remaining": 3, "first_count": 5, "started_at": time.time() - 120,
                "updated_at": time.time() - 90}
        self.conn.execute("INSERT INTO meta(key,value) VALUES ('device.empty_status',?)",
                          (json.dumps(left),))
        pendant = EmptyPendant(3)
        rt = start_paired_runtime(self.paths, pendant)
        self.runtimes.append(rt)
        # start() has returned, as build_device_side does before the supervisor's tick loop
        # dispatches anything: the run is already ended.
        status = self.status()
        self.assertEqual((status["state"], status.get("outcome")), ("ended", "link_lost"))
        controller = DeviceCaptureController(self.conn, self.paths, SessionEngine(self.conn), rt)
        self.router = CaptureRouter(_Mic(), controller)
        self.assertTrue(wait_for(lambda: paired_ready(self.conn)), self.status())
        self.assertEqual(self.status()["outcome"], "link_lost")   # shown until the next run
        # A run confirmed on the new link starts, and empties the pendant.
        ident = commands.enqueue(self.conn, "empty_pendant", self.payload(pendant))
        self.dispatch()
        self.assertTrue(self.result(ident).startswith("ok: "), self.result(ident))
        self.assertTrue(wait_for(lambda: self.status().get("outcome") == "emptied"))
        self.assertEqual(pendant.deletes(), 3)
        self.assertEqual([json.loads(r[0])["outcome"] for r in self.conn.execute(
            "SELECT payload FROM events WHERE kind='device_emptied' ORDER BY id")],
            ["link_lost", "emptied"])

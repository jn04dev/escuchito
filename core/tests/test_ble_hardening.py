"""Regression tests for PR #99 BLE link hardening and reconnect recovery.

Covers the three live A5 defects (2026-11-26):
1. DeviceRuntime._vitals_loop polled BATTERY_CHAR and STATUS_CHAR mid-drain.
2. StandbyManager.request_capture() failed in 4ms when a connect was in flight.
3. Mid-handshake drops stayed pinned at 60s backoff with no manual Reconnect wake.
"""
import asyncio
import logging
import struct
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from escuchito_core.capture import omi_link, pendant_quiesce, protocol, standby
from escuchito_core.capture.device_controller import DeviceCaptureController
from escuchito_core.capture.device_runtime import M_LAST_SEEN_AT, DeviceRuntime
from escuchito_core.capture.device_sync.orchestrator import SyncOrchestrator
from escuchito_core.capture.limitless_adapter import LimitlessDrainOrchestrator
from escuchito_core.capture.omi_link import BleakOmiLink
from escuchito_core.capture.standby import CAPTURING, OUT_OF_RANGE, STANDBY, StandbyManager
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.failover import FailoverEngine
from escuchito_core.pipeline.sessions import SessionEngine

NOW = datetime(2026, 11, 26, 11, 30, 0, tzinfo=timezone.utc)


def _wait_for(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class _CountingLink:
    def __init__(self, *, connectable=True, saw_device=False, unsupported_codec=False,
                 frame_on_subscribe=True, connect_gate=None, connect_entered=None,
                 rtc_gate=None, rtc_entered=None):
        self.connectable = connectable
        self.saw_device = saw_device
        self.unsupported_codec = unsupported_codec
        self.frame_on_subscribe = frame_on_subscribe
        self.connect_gate = connect_gate
        self.connect_entered = connect_entered
        self.rtc_gate = rtc_gate
        self.rtc_entered = rtc_entered
        self.on_disconnect = None
        self.client = SimpleNamespace(name="fake-bleak")
        self.device_info = SimpleNamespace(name="Omi", codec_id=21)
        self.battery_reads = self.status_reads = self.connect_calls = 0
        self.started, self.stopped, self.disconnected = [], [], False

    async def connect(self):
        self.connect_calls += 1
        if self.connect_entered is not None:
            self.connect_entered.set()
        if self.connect_gate is not None:
            await self.connect_gate.wait()
        return self.connectable

    async def disconnect(self):
        self.disconnected = True

    async def start_notify(self, char, callback):
        self.started.append(char)
        if self.frame_on_subscribe and char == protocol.AUDIO_CHAR:
            callback(char, b"\x00\x00\x00FRAME")

    async def stop_notify(self, char):
        self.stopped.append(char)

    async def read_gatt_char(self, char):
        if char == standby.RTC_READ_CHAR:
            if self.rtc_entered is not None:
                self.rtc_entered.set()
            if self.rtc_gate is not None:
                await self.rtc_gate.wait()
            return struct.pack("<I", 1_800_000_000)
        if char == standby.BATTERY_CHAR:
            self.battery_reads += 1
            return bytes([82])
        return b""

    async def read_rssi(self):
        return -60

    async def read_status(self):
        self.status_reads += 1
        return '{"storage_used": 1000, "storage_files": 2}'


class _FakeOrchestrator:
    def __init__(self, *, transfer_active=False):
        self.transfer_active = transfer_active
        self.client = self.device = None
        self.vitals_calls = self.manual_drains = 0

    def set_device(self, device):
        self.device = device

    def set_client(self, client):
        self.client = client

    async def reconcile_pending(self):
        pass

    async def on_vitals_cycle(self):
        self.vitals_calls += 1

    async def manual_drain(self):
        self.manual_drains += 1

    def shutdown(self):
        pass


class _FakeHaptics:
    def set_client(self, _client):
        pass

    async def capture_started(self):
        pass

    async def capture_stopped(self):
        pass

    async def marker_ack(self):
        pass


class _FakeWriter:
    def __init__(self, path):
        self.path = Path(path)
        self.frames_written = self.frames_bad = 0

    def add_packet(self, _pkt):
        self.frames_written += 320

    def set_audio_clock(self, _clock):
        pass

    def close(self):
        return self.path


class _RuntimeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        self.paths = Paths(home=home, transcripts_dir=home / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            self.runtime.stop(timeout_s=5.0)
        self.conn.close()
        self._tmp.cleanup()


class MidDrainVitalsPauseTest(_RuntimeCase):
    def test_vitals_loop_skips_gatt_reads_during_transfer_and_keeps_last_seen_fresh(self):
        link = _CountingLink()
        orch = _FakeOrchestrator(transfer_active=True)
        self.runtime = DeviceRuntime(
            self.paths, link_factory=lambda: link, orchestrator_factory=lambda _c: orch,
            haptics=_FakeHaptics(), vitals_interval_s=0.02,
        )
        self.runtime.start()
        self.assertTrue(_wait_for(lambda: self.runtime.standby.connected))

        time.sleep(0.12)
        self.assertEqual(link.battery_reads, 0)
        self.assertEqual(link.status_reads, 0)
        self.assertEqual(orch.vitals_calls, 0)
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (M_LAST_SEEN_AT,)).fetchone()
        self.assertIsNotNone(row)

        orch.transfer_active = False
        self.assertTrue(_wait_for(
            lambda: link.battery_reads > 0 and link.status_reads > 0 and orch.vitals_calls > 0
        ))

    def test_orchestrator_transfer_active_reflects_drain_and_empty_state(self):
        orch = SyncOrchestrator(self.conn, self.paths.home / "audio", self.paths.staging_dir)
        self.assertFalse(orch.transfer_active)
        orch._draining = True
        self.assertTrue(orch.transfer_active)
        orch._draining = False
        self.assertFalse(orch.transfer_active)
        orch._empty = SimpleNamespace(status=SimpleNamespace(state="running"))
        self.assertTrue(orch.transfer_active)
        orch._empty = SimpleNamespace(status=SimpleNamespace(state="ended"))
        self.assertFalse(orch.transfer_active)


    def test_switching_wearables_waits_for_a_sync_and_for_empty_pendant_by_name(self):
        orch = SyncOrchestrator(self.conn, self.paths.home / "audio", self.paths.staging_dir)
        controller = SimpleNamespace(is_capturing=False, runtime=SimpleNamespace(orchestrator=orch))
        reason = lambda: pendant_quiesce._controller_busy_reason(controller, self.conn)
        self.assertIsNone(reason())
        orch._draining = True
        self.assertIn("pendant sync", reason())
        orch._draining = False
        orch._empty = SimpleNamespace(status=SimpleNamespace(state="running"))
        self.assertIn("Empty pendant", reason())
        orch._empty = SimpleNamespace(status=SimpleNamespace(state="ended"))
        self.assertIsNone(reason())
        limitless = LimitlessDrainOrchestrator(self.conn, self.paths.staging_dir)
        controller.runtime.orchestrator = limitless
        self.assertIsNone(reason())
        limitless._active = True
        self.assertIn("pendant sync", reason())

    def test_an_idle_limitless_pendant_is_read_and_a_syncing_one_is_not(self):
        link = _CountingLink()
        orch = LimitlessDrainOrchestrator(self.conn, self.paths.staging_dir)
        orch._active = True
        self.runtime = DeviceRuntime(
            self.paths, link_factory=lambda: link, orchestrator_factory=lambda _c: orch,
            haptics=_FakeHaptics(), vitals_interval_s=0.02,
        )
        self.runtime.start()
        self.assertTrue(_wait_for(lambda: self.runtime.standby.connected))
        time.sleep(0.12)
        self.assertEqual(link.battery_reads, 0)
        orch._active = False
        self.assertTrue(_wait_for(lambda: link.battery_reads > 0))


class InFlightConnectCaptureTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = open_db(":memory:")

    def tearDown(self):
        self.conn.close()

    async def test_request_capture_waits_for_in_flight_connect_and_captures(self):
        gate, entered = asyncio.Event(), asyncio.Event()
        link = _CountingLink(frame_on_subscribe=True, connect_gate=gate, connect_entered=entered)
        mgr = StandbyManager(self.conn, lambda: link, standby_enabled=True, first_frame_timeout_s=1.0)
        connect_task = asyncio.ensure_future(mgr._attempt_connect())
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        req_task = asyncio.ensure_future(mgr.request_capture())
        await asyncio.sleep(0.02)
        self.assertFalse(req_task.done())

        gate.set()
        self.assertTrue(await asyncio.wait_for(connect_task, timeout=2.0))
        self.assertTrue(await asyncio.wait_for(req_task, timeout=2.0))
        self.assertEqual(mgr.state, CAPTURING)
        self.assertEqual(link.connect_calls, 1)

    async def test_request_capture_during_rtc_read_waits_without_double_subscribe(self):
        rtc_gate, rtc_entered = asyncio.Event(), asyncio.Event()
        link = _CountingLink(frame_on_subscribe=True, rtc_gate=rtc_gate, rtc_entered=rtc_entered)
        mgr = StandbyManager(self.conn, lambda: link, standby_enabled=True, first_frame_timeout_s=1.0)
        connect_task = asyncio.ensure_future(mgr._attempt_connect())
        await asyncio.wait_for(rtc_entered.wait(), timeout=2.0)

        self.assertIsNotNone(mgr._link)
        self.assertTrue(mgr._connecting)
        req_task = asyncio.ensure_future(mgr.request_capture())
        await asyncio.sleep(0.02)
        self.assertFalse(req_task.done())

        rtc_gate.set()
        self.assertTrue(await asyncio.wait_for(connect_task, timeout=2.0))
        self.assertTrue(await asyncio.wait_for(req_task, timeout=2.0))
        self.assertEqual(mgr.state, CAPTURING)
        self.assertEqual(link.started.count(protocol.AUDIO_CHAR), 1)

    async def test_request_capture_returns_false_when_in_flight_connect_fails(self):
        gate, entered = asyncio.Event(), asyncio.Event()
        calls = {"n": 0}

        def factory():
            calls["n"] += 1
            return _CountingLink(connectable=False, saw_device=True, connect_gate=gate, connect_entered=entered)

        mgr = StandbyManager(self.conn, factory, standby_enabled=True)
        connect_task = asyncio.ensure_future(mgr._attempt_connect())
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        req_task = asyncio.ensure_future(mgr.request_capture())
        await asyncio.sleep(0.02)
        gate.set()

        self.assertFalse(await asyncio.wait_for(connect_task, timeout=2.0))
        self.assertFalse(await asyncio.wait_for(req_task, timeout=2.0))
        self.assertEqual(calls["n"], 1)

    async def test_stop_capture_unblocks_waiting_request_capture(self):
        gate, entered = asyncio.Event(), asyncio.Event()
        link = _CountingLink(frame_on_subscribe=True, connect_gate=gate, connect_entered=entered)
        mgr = StandbyManager(self.conn, lambda: link, standby_enabled=True)
        connect_task = asyncio.ensure_future(mgr._attempt_connect())
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        req_task = asyncio.ensure_future(mgr.request_capture())
        await asyncio.sleep(0.02)
        await mgr.stop_capture()
        self.assertFalse(await asyncio.wait_for(req_task, timeout=2.0))

        gate.set()
        self.assertTrue(await asyncio.wait_for(connect_task, timeout=2.0))
        self.assertEqual(mgr.state, STANDBY)
        self.assertNotIn(protocol.AUDIO_CHAR, link.started)


class InFlightTimeoutClearsIntentTest(_RuntimeCase):
    def test_runtime_request_capture_timeout_clears_intent_via_finally(self):
        gate, entered = threading.Event(), threading.Event()

        class _SlowLink(_CountingLink):
            async def connect(self):
                entered.set()
                while not gate.is_set():
                    await asyncio.sleep(0.01)
                return True

        link = _SlowLink(frame_on_subscribe=False)
        self.runtime = DeviceRuntime(
            self.paths, link_factory=lambda: link,
            orchestrator_factory=lambda _c: _FakeOrchestrator(),
            haptics=_FakeHaptics(), vitals_interval_s=0.05, call_timeout_s=0.08,
        )
        self.runtime.start()
        self.assertTrue(_wait_for(entered.is_set))

        self.assertFalse(self.runtime.request_capture(timeout_s=0.08))
        self.assertTrue(_wait_for(lambda: not self.runtime.standby._capture_requested))

        gate.set()
        self.assertTrue(_wait_for(lambda: self.runtime.standby.state == STANDBY))
        self.assertNotIn(protocol.AUDIO_CHAR, link.started)


class SeenBackoffAndWakeReconnectTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = open_db(":memory:")

    def tearDown(self):
        self.conn.close()

    async def test_seen_device_handshake_drop_resets_high_backoff_and_caps_at_seen_max(self):
        script = (
            [dict(connectable=False, saw_device=False)] * 7
            + [dict(connectable=False, saw_device=True)] * 5
            + [dict(connectable=False, saw_device=False)] * 4
        )
        idx = {"n": 0}

        def factory():
            spec = script[idx["n"]]
            idx["n"] += 1
            return _CountingLink(**spec)

        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True,
            reconnect_initial_s=1.0, reconnect_max_s=60.0, reconnect_seen_max_s=8.0,
        )
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= len(script):
                mgr._stopped_evt.set()

        mgr._sleep = fake_sleep
        await asyncio.wait_for(mgr.run(), timeout=5.0)
        self.assertEqual(
            sleeps,
            [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0,
             1.0, 2.0, 4.0, 8.0, 8.0,
             8.0, 16.0, 32.0, 60.0],
        )

    async def test_unsupported_codec_does_not_get_short_seen_backoff(self):
        mgr = StandbyManager(
            self.conn,
            lambda: _CountingLink(connectable=False, saw_device=True, unsupported_codec=True),
            standby_enabled=True, reconnect_initial_s=1.0, reconnect_max_s=60.0, reconnect_seen_max_s=8.0,
        )
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 6:
                mgr._stopped_evt.set()

        mgr._sleep = fake_sleep
        await asyncio.wait_for(mgr.run(), timeout=5.0)
        self.assertEqual(sleeps, [1.0, 2.0, 4.0, 8.0, 16.0, 32.0])

    async def test_wake_reconnect_interrupts_long_backoff_immediately(self):
        links = [
            _CountingLink(connectable=False, saw_device=False),
            _CountingLink(connectable=True, saw_device=True),
        ]
        mgr = StandbyManager(
            self.conn, lambda: links.pop(0), standby_enabled=True,
            reconnect_initial_s=30.0, reconnect_max_s=60.0,
        )
        run_task = asyncio.ensure_future(mgr.run())
        try:
            deadline = time.monotonic() + 2.0
            while len(links) == 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.03)
            self.assertEqual(mgr.state, OUT_OF_RANGE)

            t0 = time.monotonic()
            mgr.wake_reconnect()
            deadline = time.monotonic() + 2.0
            while mgr.state != STANDBY and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertEqual(mgr.state, STANDBY)
            self.assertLess(time.monotonic() - t0, 1.0)
        finally:
            await mgr.stop()
            await asyncio.wait_for(run_task, timeout=2.0)

    async def test_vitals_loop_does_not_spin_after_connect_or_wake_reconnect(self):
        link = _CountingLink(connectable=True, saw_device=True)
        mgr = StandbyManager(self.conn, lambda: link, standby_enabled=True, vitals_interval_s=0.5)
        run_task = asyncio.ensure_future(mgr.run())
        vitals_task = asyncio.ensure_future(mgr.vitals_loop())
        try:
            deadline = time.monotonic() + 2.0
            while mgr.state != STANDBY and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            mgr.wake_reconnect()
            await asyncio.sleep(0.08)
            self.assertLessEqual(link.battery_reads, 2)
            self.assertFalse(mgr._reconnect_now.is_set())
        finally:
            await mgr.stop()
            await asyncio.wait_for(run_task, timeout=2.0)
            await asyncio.wait_for(vitals_task, timeout=2.0)


class OmiLinkSawDeviceAndDisconnectLogTest(unittest.IsolatedAsyncioTestCase):
    async def test_saw_device_tracks_discovery_and_spontaneous_disconnect_logs(self):
        dev = SimpleNamespace(address="AA:BB", name="Omi")

        class _FailingClient:
            def __init__(self, _d, _cb):
                pass

            async def connect(self):
                raise RuntimeError("disconnected")

        class _LiveClient:
            def __init__(self, _d, cb):
                self.cb = cb

            async def disconnect(self):
                self.cb(self)

        with tempfile.TemporaryDirectory() as td:
            absent = BleakOmiLink(td, address="AA:BB", scanner=lambda m, timeout: asyncio.sleep(0, result=None))
            self.assertFalse(await absent.connect())
            self.assertFalse(absent.saw_device)

            seen = BleakOmiLink(
                td, address="AA:BB",
                scanner=lambda m, timeout: asyncio.sleep(0, result=dev),
                client_factory=_FailingClient,
            )
            self.assertFalse(await seen.connect())
            self.assertTrue(seen.saw_device)

            link = BleakOmiLink(td, address="AA:BB", client_factory=_LiveClient)
            live = link._make_client(dev)
            link.client = live
            with self.assertLogs(omi_link.log.name, level=logging.WARNING) as cm:
                live.cb(live)
            self.assertTrue(any("dropped by peripheral or OS" in m for m in cm.output))

            link.client = live
            with self.assertNoLogs(omi_link.log.name, level=logging.WARNING):
                await link.disconnect()


class SyncNowWakeReconnectRoutingTest(_RuntimeCase):
    def test_sync_now_wake_reconnect_wakes_away_standby_without_manual_drain(self):
        links = [
            _CountingLink(connectable=False, saw_device=False),
            _CountingLink(connectable=True, saw_device=True),
        ]
        orch = _FakeOrchestrator()
        self.runtime = DeviceRuntime(
            self.paths,
            link_factory=lambda: links.pop(0) if len(links) > 1 else links[0],
            standby_factory=lambda conn, lf, **kw: StandbyManager(
                conn, lf, reconnect_initial_s=30.0, reconnect_max_s=60.0, **kw,
            ),
            orchestrator_factory=lambda _c: orch, haptics=_FakeHaptics(), vitals_interval_s=0.05,
        )
        self.runtime.start()
        sessions = SessionEngine(self.conn, lambda: NOW)
        controller = DeviceCaptureController(
            self.conn, self.paths, sessions, self.runtime,
            FailoverEngine(self.conn, session_engine=sessions),
            writer_factory=_FakeWriter, now=lambda: NOW,
        )
        self.assertTrue(_wait_for(lambda: len(links) == 1 and self.runtime.standby.state == OUT_OF_RANGE))

        wake_out = controller.sync_now({"wake_reconnect": True})
        self.assertTrue(wake_out.ok)
        self.assertIn("reconnect wake", wake_out.detail)
        self.assertTrue(_wait_for(lambda: self.runtime.standby.state == STANDBY, timeout=2.0))
        self.assertEqual(orch.manual_drains, 0)

        self.assertTrue(controller.sync_now({"wake_reconnect": True}).ok)
        self.assertTrue(_wait_for(lambda: orch.manual_drains == 1, timeout=2.0))
        plain_out = controller.sync_now()
        self.assertTrue(plain_out.ok)
        self.assertIn("drain started", plain_out.detail)


if __name__ == "__main__":
    unittest.main()

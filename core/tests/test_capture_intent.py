"""Regression tests for capture-intent lifecycle and watchdog backoff.

Reproduces the live A5 hardware bug (2026-11-25):
1. A failed start_capture() or a mid-recording link death left
   StandbyManager._capture_requested stuck True with no active recording.
2. Every subsequent reconnect forced _subscribe_audio_watchdog() even while
   idle, and _record_connect() reset _backoff to 1.0 s before the watchdog ran,
   causing an infinite 8-second connect/disconnect loop that starved drains.
"""
import asyncio
import struct
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from escuchito_core.capture import protocol, standby
from escuchito_core.capture.device_controller import DeviceCaptureController
from escuchito_core.capture.device_runtime import DeviceRuntime
from escuchito_core.capture.standby import CAPTURING, OUT_OF_RANGE, STANDBY, StandbyManager
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.failover import FailoverEngine
from escuchito_core.pipeline.sessions import SessionEngine

NOW = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)


class _ScriptedLink:
    def __init__(self, *, frame_on_subscribe=False, connect_gate=None, connect_entered=None):
        self.frame_on_subscribe = frame_on_subscribe
        self.connect_gate = connect_gate
        self.connect_entered = connect_entered
        self.on_disconnect = None
        self.client = SimpleNamespace(name="fake-bleak")
        self.device_info = SimpleNamespace(name="Omi", codec_id=21)
        self.started = []
        self.stopped = []
        self.disconnected = False

    async def connect(self):
        if self.connect_entered is not None:
            self.connect_entered.set()
        if self.connect_gate is not None:
            await self.connect_gate.wait()
        return True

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
            return struct.pack("<I", 1_800_000_000)
        if char == standby.BATTERY_CHAR:
            return bytes([90])
        return b""

    async def read_rssi(self):
        return -55

    async def read_status(self):
        return None


class _FakeOrchestrator:
    def __init__(self):
        self.client = None
        self.announced_count = 0

    def set_device(self, _device):
        pass

    def set_client(self, client):
        self.client = client
        if client is not None:
            self.announced_count += 1

    async def reconcile_pending(self):
        pass

    async def on_vitals_cycle(self):
        pass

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
        self.frames_written = 0
        self.frames_bad = 0
        self.closed = False

    def add_packet(self, _pkt):
        self.frames_written += 320

    def set_audio_clock(self, _clock):
        pass

    def close(self):
        self.closed = True
        return self.path


def _wait_for(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class CaptureIntentLifecycleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        self.paths = Paths(home=home, transcripts_dir=home / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.sessions = SessionEngine(self.conn, lambda: NOW)
        self.failover = FailoverEngine(self.conn, session_engine=self.sessions)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            self.runtime.stop(timeout_s=5.0)
        self.conn.close()
        self._tmp.cleanup()

    def _start_stack(self, links, *, standby_enabled=True, watchdog_s=0.05, call_timeout_s=2.0):
        queue = list(links)
        orch = _FakeOrchestrator()

        def link_factory():
            return queue.pop(0) if len(queue) > 1 else queue[0]

        def standby_factory(conn, lf, **kw):
            return StandbyManager(
                conn, lf, first_frame_timeout_s=watchdog_s,
                reconnect_initial_s=0.02, reconnect_max_s=0.2, **kw,
            )

        self.runtime = DeviceRuntime(
            self.paths,
            link_factory=link_factory,
            standby_factory=standby_factory,
            orchestrator_factory=lambda _c: orch,
            haptics=_FakeHaptics(),
            vitals_interval_s=0.05,
            call_timeout_s=call_timeout_s,
            standby_enabled=standby_enabled,
        )
        self.runtime.start()
        controller = DeviceCaptureController(
            self.conn, self.paths, self.sessions, self.runtime, self.failover,
            writer_factory=_FakeWriter, now=lambda: NOW, monotonic=lambda: 100.0,
        )
        return controller, orch

    def test_failed_start_capture_clears_intent_so_reconnect_stays_standby(self):
        silent_first = _ScriptedLink(frame_on_subscribe=False)
        silent_second = _ScriptedLink(frame_on_subscribe=False)
        controller, orch = self._start_stack([silent_first, silent_second])
        self.assertTrue(_wait_for(lambda: self.runtime.standby.state == STANDBY))

        with self.assertRaises(RuntimeError):
            controller.start_capture({})

        # Capture failed; intent must be cleared so the next link stays in STANDBY
        # and announces riders instead of looping on the first-frame watchdog.
        self.assertFalse(self.runtime.standby._capture_requested)
        self.assertTrue(_wait_for(lambda: self.runtime.standby._link is silent_second
                                  and self.runtime.standby.state == STANDBY
                                  and orch.client is silent_second.client))
        time.sleep(0.15)  # past 3x the 0.05s watchdog window
        self.assertEqual(self.runtime.standby.state, STANDBY)
        self.assertNotIn(protocol.AUDIO_CHAR, silent_second.started)
        self.assertFalse(silent_second.disconnected)

    def test_link_death_during_recording_clears_intent_before_reconnect(self):
        live_link = _ScriptedLink(frame_on_subscribe=True)
        reconnect_link = _ScriptedLink(frame_on_subscribe=False)
        controller, orch = self._start_stack([live_link, reconnect_link])
        self.assertTrue(_wait_for(lambda: self.runtime.standby.state == STANDBY))

        controller.start_capture({})
        self.assertEqual(self.runtime.standby.state, CAPTURING)
        self.assertTrue(self.runtime.standby._capture_requested)

        # Spontaneous link drop mid-recording (before poll_device_events runs).
        self.runtime._loop.call_soon_threadsafe(live_link.on_disconnect)

        # Reconnect link must settle in STANDBY and announce riders without waiting
        # for poll_device_events, and never subscribe audio for the dead recording.
        self.assertTrue(_wait_for(lambda: self.runtime.standby._link is reconnect_link
                                  and self.runtime.standby.state == STANDBY
                                  and orch.client is reconnect_link.client))
        self.assertFalse(self.runtime.standby._capture_requested)
        time.sleep(0.15)
        self.assertEqual(self.runtime.standby.state, STANDBY)
        self.assertNotIn(protocol.AUDIO_CHAR, reconnect_link.started)

        offered = controller.poll_device_events()
        self.assertEqual(len(offered), 1)
        self.assertEqual(self.runtime.standby.state, STANDBY)
        self.assertFalse(self.runtime.standby._capture_requested)

    def test_link_death_in_connect_on_demand_parks_out_of_range(self):
        live_link = _ScriptedLink(frame_on_subscribe=True)
        unused_link = _ScriptedLink(frame_on_subscribe=False)
        controller, _orch = self._start_stack([live_link, unused_link], standby_enabled=False)

        controller.start_capture({})
        self.assertEqual(self.runtime.standby.state, CAPTURING)

        self.runtime._loop.call_soon_threadsafe(live_link.on_disconnect)
        self.assertTrue(_wait_for(lambda: self.runtime.standby.state == OUT_OF_RANGE))
        time.sleep(0.15)
        # No reconnect for the dead capture when standby is OFF.
        self.assertEqual(self.runtime.standby.state, OUT_OF_RANGE)
        self.assertIsNone(self.runtime.standby._link)
        self.assertFalse(self.runtime.standby._capture_requested)

    def test_timed_out_request_capture_clears_intent_and_leaves_connecting(self):
        gate = threading.Event()
        entered = threading.Event()

        class _SlowLink(_ScriptedLink):
            async def connect(self):
                entered.set()
                while not gate.is_set():
                    await asyncio.sleep(0.01)
                return True

        slow = _SlowLink(frame_on_subscribe=False)
        controller, _orch = self._start_stack(
            [slow], standby_enabled=False, call_timeout_s=0.08,
        )

        with self.assertRaises(RuntimeError):
            controller.start_capture({})

        self.assertTrue(entered.is_set())
        self.assertFalse(self.runtime.standby._capture_requested)
        gate.set()
        self.assertTrue(_wait_for(lambda: self.runtime.standby.state == OUT_OF_RANGE))
        time.sleep(0.1)
        self.assertEqual(self.runtime.standby.state, OUT_OF_RANGE)
        self.assertIsNone(self.runtime.standby._link)
        self.assertNotIn(protocol.AUDIO_CHAR, slow.started)

    def test_stale_request_capture_cannot_clear_newer_capture_intent(self):
        # Regression for blind Opus M1: a cancellation-resistant first request that
        # resolves False after a retry has started must not clear the retry's intent.
        first_entered = threading.Event()
        release_first = threading.Event()
        calls = {"n": 0}

        class _RacingStandby(StandbyManager):
            async def request_capture(self):
                calls["n"] += 1
                self._capture_requested = True
                if calls["n"] == 1:
                    first_entered.set()
                    while not release_first.is_set():
                        try:
                            await asyncio.sleep(0.01)
                        except asyncio.CancelledError:
                            pass
                    return False
                self._state = CAPTURING
                return True

        link = _ScriptedLink(frame_on_subscribe=True)
        self.runtime = DeviceRuntime(
            self.paths,
            link_factory=lambda: link,
            standby_factory=lambda conn, lf, **kw: _RacingStandby(
                conn, lf, first_frame_timeout_s=0.05, **kw,
            ),
            orchestrator_factory=lambda _c: _FakeOrchestrator(),
            haptics=_FakeHaptics(),
            vitals_interval_s=0.05,
            call_timeout_s=0.08,
        )
        self.runtime.start()
        self.assertTrue(_wait_for(lambda: self.runtime.standby.connected))

        self.assertFalse(self.runtime.request_capture(timeout_s=0.08))
        self.assertTrue(first_entered.is_set())
        self.assertTrue(self.runtime.request_capture(timeout_s=1.0))
        self.assertTrue(self.runtime.standby._capture_requested)

        release_first.set()
        time.sleep(0.1)
        self.assertTrue(self.runtime.standby._capture_requested)
        self.assertEqual(self.runtime.standby.state, CAPTURING)


class WatchdogBackoffTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = open_db(":memory:")

    def tearDown(self):
        self.conn.close()

    async def test_repeated_watchdog_timeouts_apply_exponential_backoff(self):
        links = [_ScriptedLink(frame_on_subscribe=False) for _ in range(7)]
        idx = {"n": 0}

        def factory():
            link = links[idx["n"]]
            idx["n"] += 1
            return link

        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True,
            first_frame_timeout_s=0.01, reconnect_initial_s=1.0, reconnect_max_s=60.0,
        )
        mgr._capture_requested = True
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 6:
                mgr._stopped_evt.set()

        mgr._sleep = fake_sleep
        await asyncio.wait_for(mgr.run(), timeout=5.0)

        self.assertEqual(sleeps, [1.0, 2.0, 4.0, 8.0, 16.0, 32.0])

    async def test_backoff_resets_only_after_watchdog_passes(self):
        links = [
            _ScriptedLink(frame_on_subscribe=False),
            _ScriptedLink(frame_on_subscribe=False),
            _ScriptedLink(frame_on_subscribe=True),
        ]
        mgr = StandbyManager(
            self.conn, lambda: links.pop(0), standby_enabled=True,
            first_frame_timeout_s=0.01, reconnect_initial_s=1.0, reconnect_max_s=60.0,
        )
        mgr._capture_requested = True
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        mgr._sleep = fake_sleep
        task = asyncio.ensure_future(mgr.run())
        try:
            deadline = time.monotonic() + 3.0
            while mgr.state != CAPTURING and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertEqual(mgr.state, CAPTURING)
            self.assertEqual(sleeps, [1.0, 2.0])
            self.assertEqual(mgr._backoff, 1.0)
        finally:
            await mgr.stop()
            await asyncio.wait_for(task, timeout=2.0)

    async def test_stop_capture_during_connect_watchdog_keeps_warm_standby_announced(self):
        link = _ScriptedLink(frame_on_subscribe=False)
        announced = []
        mgr = StandbyManager(
            self.conn, lambda: link, standby_enabled=True,
            first_frame_timeout_s=5.0, on_client_announced=announced.append,
        )
        req = asyncio.ensure_future(mgr.request_capture())
        deadline = time.monotonic() + 2.0
        while not mgr.audio_subscribed and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

        await mgr.stop_capture()
        got = await asyncio.wait_for(req, timeout=2.0)
        self.assertFalse(got)
        self.assertEqual(mgr.state, STANDBY)
        self.assertIs(mgr._link, link)
        self.assertEqual(announced, [link])

    async def test_stop_capture_during_in_flight_connect_drops_standby_off_link(self):
        gate = asyncio.Event()
        entered = asyncio.Event()
        link = _ScriptedLink(
            frame_on_subscribe=False, connect_gate=gate, connect_entered=entered,
        )
        mgr = StandbyManager(
            self.conn, lambda: link, standby_enabled=False, first_frame_timeout_s=5.0,
        )
        req = asyncio.ensure_future(mgr.request_capture())
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        await mgr.stop_capture()
        gate.set()
        got = await asyncio.wait_for(req, timeout=2.0)
        self.assertFalse(got)
        self.assertTrue(link.disconnected)
        self.assertEqual(mgr.state, OUT_OF_RANGE)
        self.assertNotIn(protocol.AUDIO_CHAR, link.started)


if __name__ == "__main__":
    unittest.main()

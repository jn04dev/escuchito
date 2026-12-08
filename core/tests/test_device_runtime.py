"""Device runtime thread tests (Slice B, B1b).

Real thread, real asyncio loop, real sqlite store on disk (the second-connection
question is the whole point, so an in-memory DB would test nothing), fake BLE. The
standby manager under it is the real one driven by a fake link, so the announce/lost
pairing that wires the riders is exercised end to end rather than stubbed.
"""
import asyncio
import json
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from escuchito_core.capture import device_runtime, protocol, standby
from escuchito_core.capture.device_control import BUTTON_CHAR, Tap
from escuchito_core.capture.device_runtime import (
    M_LAST_SEEN_AT,
    M_STORAGE_FILES,
    M_STORAGE_UPDATED_AT,
    M_STORAGE_USED,
    DeviceRuntime,
    LinkDeath,
    TapEvent,
)
from escuchito_core.config import Paths
from escuchito_core.db.migrations import open_db



def _taps(rt):
    """Only the TapEvents from the one ordered runtime stream."""
    return [e for e in rt.drain_events() if isinstance(e, TapEvent)]


def _deaths(rt):
    """Only the LinkDeaths from the one ordered runtime stream."""
    return [e for e in rt.drain_events() if isinstance(e, LinkDeath)]

class _FakeLink:
    """A BleLink with a raw ``client`` attached, which is what the riders need."""

    def __init__(self, *, connectable=True, status=None, device_epoch=1_800_000_000):
        self.connectable = connectable
        self.status = status
        self.device_epoch = device_epoch
        self.on_disconnect = None
        self.client = SimpleNamespace(name="fake-bleak-client")
        self.device_info = SimpleNamespace(name="Omi", codec_id=21)
        self.notify_cbs = {}
        self.started = []
        self.stopped = []
        self.disconnected = False
        self.button_subscribe_error = None

    async def connect(self):
        return self.connectable

    async def disconnect(self):
        self.disconnected = True

    async def start_notify(self, char, callback):
        if char == BUTTON_CHAR and self.button_subscribe_error is not None:
            raise self.button_subscribe_error
        self.started.append(char)
        self.notify_cbs[char] = callback

    async def stop_notify(self, char):
        self.stopped.append(char)
        self.notify_cbs.pop(char, None)

    async def read_gatt_char(self, char):
        if char == standby.RTC_READ_CHAR:
            return struct.pack("<I", self.device_epoch)
        if char == standby.BATTERY_CHAR:
            return bytes([88])
        return b""

    async def read_rssi(self):
        return -50

    async def read_status(self):
        return self.status

    def press_button(self, code=1):
        """The real payload is int32[2] LE with the event code in the first int; a code
        of None sends a short/garbled payload instead."""
        cb = self.notify_cbs.get(BUTTON_CHAR)
        if cb is None:
            return False
        payload = b"" if code is None else struct.pack("<ii", code, 0)
        cb(BUTTON_CHAR, payload)
        return True

    def emit_audio(self, payload=b"\x00\x00\x00FRAME"):
        cb = self.notify_cbs.get(protocol.AUDIO_CHAR)
        if cb is None:
            return False
        cb(protocol.AUDIO_CHAR, payload)
        return True


class _FakeOrchestrator:
    def __init__(self, conn=None):
        self.conn = conn
        self.calls = []
        self.client = None
        self.device = None
        self.cancelled = 0
        self.shutdown_calls = 0
        self.vitals_error = None

    def set_client(self, client):
        self.client = client
        self.calls.append(("set_client", client is not None))

    def set_device(self, device):
        self.device = device
        self.calls.append(("set_device", True))

    async def reconcile_pending(self):
        self.calls.append(("reconcile_pending", True))

    async def on_vitals_cycle(self):
        self.calls.append(("on_vitals_cycle", True))
        if self.vitals_error is not None:
            raise self.vitals_error

    async def manual_drain(self):
        self.calls.append(("manual_drain", True))

    def request_cancel(self):
        self.cancelled += 1

    def shutdown(self):
        self.shutdown_calls += 1


class _FakeHaptics:
    def __init__(self):
        self.client = None
        self.fired = []

    def set_client(self, client):
        self.client = client

    async def capture_started(self):
        self.fired.append("started")

    async def capture_stopped(self):
        self.fired.append("stopped")

    async def marker_ack(self):
        self.fired.append("marker")


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class RuntimeTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        self.paths = Paths(home=home, transcripts_dir=home / "transcripts")
        self.paths.ensure_dirs()
        self.link = _FakeLink()
        self.orchestrator = _FakeOrchestrator()
        self.haptics = _FakeHaptics()
        self.runtime = None
        self._reader = None

    def tearDown(self):
        if self.runtime is not None:
            self.runtime.stop(timeout_s=5.0)
        if self._reader is not None:
            self._reader.close()
        self._tmp.cleanup()

    def read_meta(self, key):
        """Read meta from the MAIN thread, over the main thread's OWN connection.

        This is not test ceremony: sqlite3 refuses cross-thread use of a connection
        outright (``check_same_thread``), so reading ``runtime.conn`` from here raises.
        That refusal is the property the second connection exists to respect, and doing
        it the correct way in the tests is what keeps it honest."""
        if self._reader is None:
            self._reader = open_db(self.paths.store)
        return _meta(self._reader, key)

    def _start(self, **kw):
        kw.setdefault("link_factory", lambda: self.link)
        kw.setdefault("orchestrator_factory", lambda conn: self.orchestrator)
        kw.setdefault("haptics", self.haptics)
        kw.setdefault("vitals_interval_s", 0.02)
        self.runtime = DeviceRuntime(self.paths, **kw)
        self.runtime.start()
        return self.runtime


class LifecycleTest(RuntimeTestBase):
    def test_connection_persists_device_reported_versions_without_new_link(self):
        self.link.device_info = SimpleNamespace(name="Omi", codec_id=21,
            address="test-device", firmware_revision="3.0.19", hardware_revision="5.0")
        self._start()
        deadline = time.monotonic() + 3
        while not self.read_meta("device.info") and time.monotonic() < deadline:
            time.sleep(0.01)
        info = json.loads(self.read_meta("device.info"))
        self.assertEqual(info["address"], "test-device")
        self.assertEqual(info["firmware_revision"], "3.0.19")
        self.assertEqual(info["hardware_revision"], "5.0")
        self.assertTrue(info["checked_at"])

    def test_start_opens_its_own_connection_on_its_own_thread(self):
        rt = self._start()

        self.assertIsNotNone(rt.conn)
        self.assertIsNotNone(rt.standby)
        # A DIFFERENT connection object from anything the main thread holds.
        main_conn = open_db(self.paths.store)
        try:
            self.assertIsNot(rt.conn, main_conn)
        finally:
            main_conn.close()

    def test_start_twice_is_refused(self):
        rt = self._start()
        with self.assertRaises(RuntimeError):
            rt.start()

    def test_failed_construction_raises_instead_of_hanging_the_caller(self):
        def _bad_conn():
            raise RuntimeError("store is gone")

        rt = DeviceRuntime(
            self.paths, link_factory=lambda: self.link, conn_factory=_bad_conn,
            call_timeout_s=2.0,
        )
        with self.assertRaises(RuntimeError):
            rt.start()

    def test_stop_is_idempotent_and_safe_before_start(self):
        rt = DeviceRuntime(self.paths, link_factory=lambda: self.link)
        rt.stop()  # never started: a no-op, not a crash

        rt2 = self._start()
        rt2.stop(timeout_s=5.0)
        rt2.stop(timeout_s=5.0)
        self.runtime = None

    def test_stop_disconnects_the_link_and_shuts_the_orchestrator_down(self):
        rt = self._start()
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))

        rt.stop(timeout_s=5.0)
        self.runtime = None

        self.assertTrue(self.link.disconnected)
        self.assertEqual(self.orchestrator.shutdown_calls, 1)


class RiderWiringTest(RuntimeTestBase):
    def test_announce_wires_every_rider_in_the_right_order(self):
        self._start()
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))

        kinds = [name for name, _ in self.orchestrator.calls]
        # set_device MUST precede set_client: the orchestrator's connect sequence waits
        # on device info, and the reverse order costs a 5 s timeout and a drain that
        # reports no device.
        self.assertLess(kinds.index("set_device"), kinds.index("set_client"))
        # reconcile_pending is spawned as a task, so it lands a loop turn after set_client.
        self.assertTrue(_wait_for(
            lambda: ("reconcile_pending", True) in self.orchestrator.calls))
        self.assertIs(self.haptics.client, self.link.client)
        self.assertTrue(_wait_for(lambda: BUTTON_CHAR in self.link.notify_cbs))

    def test_storage_riders_wait_for_a_pending_identity_but_the_link_does_not(self):
        """M2DADV-4: while the link is still re-reading its firmware or model string, the
        capture link and its other riders are up at once; only the drain orchestrator
        waits, and it is then given the final identity, never the partial one."""
        link = self.link
        partial = SimpleNamespace(name="Omi", codec_id=21, firmware_revision="3.0.19",
                                  model_number=None)
        final = SimpleNamespace(name="Omi", codec_id=21, firmware_revision="3.0.19",
                                model_number="Omi CV 1")
        link.device_info = partial
        connect = link.connect

        async def connect_with_a_pending_identity():
            link.identity_retry = asyncio.get_running_loop().create_future()
            return await connect()

        link.connect = connect_with_a_pending_identity
        rt = self._start()

        self.assertTrue(_wait_for(lambda: self.haptics.client is link.client))
        self.assertTrue(_wait_for(lambda: BUTTON_CHAR in link.notify_cbs))
        self.assertTrue(rt.standby.connected)
        time.sleep(0.05)
        kinds = [name for name, _ in self.orchestrator.calls]
        self.assertNotIn("set_device", kinds)    # nothing published yet
        self.assertNotIn("set_client", kinds)
        self.assertNotIn("reconcile_pending", kinds)

        def settle():
            link.device_info = final
            link.identity_retry.set_result(None)

        rt._loop.call_soon_threadsafe(settle)
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))
        self.assertIs(self.orchestrator.device, final)
        kinds = [name for name, _ in self.orchestrator.calls]
        self.assertLess(kinds.index("set_device"), kinds.index("set_client"))
        self.assertTrue(_wait_for(
            lambda: ("reconcile_pending", True) in self.orchestrator.calls))

    def test_an_identity_that_settles_after_the_link_dropped_wires_nothing(self):
        link = self.link
        connect = link.connect

        async def connect_with_a_pending_identity():
            link.identity_retry = asyncio.get_running_loop().create_future()
            return await connect()

        link.connect = connect_with_a_pending_identity
        rt = self._start()
        self.assertTrue(_wait_for(lambda: self.haptics.client is link.client))

        rt.stop(timeout_s=5.0)
        self.runtime = None

        self.assertNotIn(("set_device", True), self.orchestrator.calls)
        self.assertNotIn(("set_client", True), self.orchestrator.calls)

    def test_lost_retires_every_rider(self):
        rt = self._start()
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))

        self._teardown_link(rt)

        self.assertTrue(_wait_for(lambda: self.orchestrator.client is None))
        self.assertIsNone(self.haptics.client)

    def test_link_without_a_raw_client_wires_no_riders(self):
        self.link.client = None
        self._start()
        # The manager still connects and holds the link; the riders simply get nothing,
        # which is honest -- riders speak raw GATT.
        self.assertTrue(_wait_for(lambda: self.runtime.standby.connected))
        time.sleep(0.05)
        self.assertIsNone(self.orchestrator.client)

    def test_button_subscribe_failure_is_reported_as_taps_unavailable(self):
        """Taps are a convenience surface; a device that will not deliver them still
        records. The connection surviving is guaranteed by the task supervisor regardless,
        so what this asserts is the DIAGNOSIS: a specific 'taps unavailable' warning
        rather than an anonymous 'task died' traceback that reads like a capture fault."""
        self.link.button_subscribe_error = RuntimeError("no button service")
        with self.assertLogs(device_runtime.log.name, level="WARNING") as logs:
            self._start()
            self.assertTrue(_wait_for(
                lambda: any("taps unavailable" in line for line in logs.output), 3.0))

        self.assertTrue(self.runtime.standby.connected)
        self.assertFalse(any("died" in line for line in logs.output), logs.output)

    def _teardown_link(self, rt):
        future = asyncio.run_coroutine_threadsafe(
            rt.standby._teardown_link("test"), rt._loop
        )
        future.result(5.0)


class TapQueueTest(RuntimeTestBase):
    def test_taps_cross_to_the_main_thread_with_their_timestamp(self):
        rt = self._start(now_fn=lambda: 1234.5)
        self.assertTrue(_wait_for(lambda: BUTTON_CHAR in self.link.notify_cbs))

        self.link.press_button(1)  # SINGLE_TAP

        self.assertTrue(_wait_for(lambda: rt._events.qsize() == 1))
        taps = _taps(rt)
        self.assertEqual([t.tap for t in taps], [Tap.SINGLE])
        self.assertEqual(taps[0].at_monotonic, 1234.5)
        self.assertEqual(_taps(rt), [])  # drained, not replayed

    def test_non_actionable_payload_queues_nothing(self):
        rt = self._start()
        self.assertTrue(_wait_for(lambda: BUTTON_CHAR in self.link.notify_cbs))

        self.link.press_button(5)  # RELEASE trailer
        time.sleep(0.05)
        self.assertEqual(_taps(rt), [])

    def test_a_short_payload_is_classified_as_nothing_actionable(self):
        rt = self._start()
        self.assertTrue(_wait_for(lambda: BUTTON_CHAR in self.link.notify_cbs))

        self.link.press_button(None)  # too short to carry a code
        self.link.press_button(1)     # a real tap still gets through

        self.assertTrue(_wait_for(lambda: rt._events.qsize() == 1))

    def test_a_raising_classifier_does_not_kill_the_notify_path(self):
        """The short-payload case never reaches this guard -- parse_event returns UNKNOWN
        rather than raising -- so the guard has to be exercised with a classifier that
        actually throws. A notify callback that propagates would take the BLE stack's
        dispatch down with it, costing every subsequent tap on the connection."""
        class _ExplodingClassifier:
            def __init__(self):
                self.calls = 0

            def feed(self, data, now):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("classifier exploded")
                return Tap.SINGLE

        classifier = _ExplodingClassifier()
        rt = self._start(classifier=classifier)
        self.assertTrue(_wait_for(lambda: BUTTON_CHAR in self.link.notify_cbs))

        self.link.press_button(1)  # raises inside the classifier; must not escape
        self.link.press_button(1)  # the path still works afterwards

        self.assertTrue(_wait_for(lambda: rt._events.qsize() == 1))
        self.assertEqual(classifier.calls, 2)


class LinkDeathTest(RuntimeTestBase):
    def test_death_is_reported_only_while_a_capture_binding_is_live(self):
        rt = self._start()
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))

        # No binding: an ordinary disconnect is not a capture death.
        self._teardown(rt)
        self.assertEqual(_deaths(rt), [])

    def test_death_carries_the_segment_and_nonce_failover_requires(self):
        rt = self._start()
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))
        rt.bind_capture(42, "nonce-abc")

        self._teardown(rt)

        deaths = _deaths(rt)
        self.assertEqual(len(deaths), 1)
        self.assertEqual((deaths[0].segment_id, deaths[0].nonce), (42, "nonce-abc"))

    def test_a_second_drop_after_a_death_does_not_report_the_same_capture_again(self):
        """The binding is cleared as the death is queued, so the NEXT drop -- after a
        reconnect, with no new capture bound -- reports nothing. Without that, failover
        would be handed a stale segment identity on every subsequent disconnect for the
        rest of the run.

        (An immediate second teardown of the SAME link is a weaker case: standby's own
        announce/lost pairing already makes that a no-op, so it would pass with or
        without this clear. The reconnect is what actually exercises it.)"""
        rt = self._start()
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))
        rt.bind_capture(7, "nonce-7")

        self._teardown(rt)
        self.assertEqual(len(_deaths(rt)), 1)

        # Reconnect, then lose the link again with no capture bound.
        self._reconnect(rt)
        self._teardown(rt)

        self.assertEqual(_deaths(rt), [])

    def test_cleared_binding_means_a_later_disconnect_is_not_a_death(self):
        rt = self._start()
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))
        rt.bind_capture(9, "nonce-9")
        rt.clear_capture_binding()

        self._teardown(rt)
        self.assertEqual(_deaths(rt), [])

    def _teardown(self, rt):
        future = asyncio.run_coroutine_threadsafe(
            rt.standby._teardown_link("test"), rt._loop
        )
        future.result(5.0)

    def _reconnect(self, rt):
        future = asyncio.run_coroutine_threadsafe(
            rt.standby._attempt_connect(), rt._loop
        )
        future.result(5.0)
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))


class VitalsTest(RuntimeTestBase):
    def test_one_timer_drives_both_consumers(self):
        self._start()
        self.assertTrue(_wait_for(
            lambda: any(k == "on_vitals_cycle" for k, _ in self.orchestrator.calls)))
        self.assertTrue(_wait_for(lambda: self.read_meta(standby._M_BATTERY) == "88"))

    def test_storage_numbers_are_persisted_for_the_guard(self):
        self.link.status = json.dumps({"storage_used": 11_706_640, "storage_files": 51})
        self._start()

        self.assertTrue(_wait_for(lambda: self.read_meta(M_STORAGE_USED) == "11706640"))
        self.assertEqual(self.read_meta(M_STORAGE_FILES), "51")
        self.assertIsNotNone(self.read_meta(M_LAST_SEEN_AT))

    def test_a_status_without_storage_numbers_still_stamps_last_seen(self):
        """The guard's staleness clock is what keeps working when BLE is down, so
        last_seen must not depend on the storage read succeeding."""
        self.link.status = "ready"  # not the storage JSON
        self._start()

        self.assertTrue(_wait_for(lambda: self.read_meta(M_LAST_SEEN_AT) is not None))
        self.assertIsNone(self.read_meta(M_STORAGE_USED))

    def test_a_stale_reading_is_kept_rather_than_overwritten_with_zero(self):
        """A cycle that reports SOME fields but not the storage ones must leave the old
        numbers alone. A stale number is recoverable; a fabricated 'empty device' would
        tell the storage guard the opposite of the truth at exactly the moment the device
        is filling up."""
        self.link.status = json.dumps({"storage_used": 5000, "storage_files": 3})
        self._start()
        self.assertTrue(_wait_for(lambda: self.read_meta(M_STORAGE_USED) == "5000"))

        # Present, parseable, but missing the storage keys -- the case that actually
        # reaches the write. (status=None skips the block entirely and proves nothing.)
        self.link.status = json.dumps({"battery": 88})
        time.sleep(0.15)

        self.assertEqual(self.read_meta(M_STORAGE_USED), "5000")
        self.assertEqual(self.read_meta(M_STORAGE_FILES), "3")

    def test_malformed_storage_status_does_not_crash_or_advance_timestamp(self):
        self.link.status = json.dumps({"storage_used": 5000, "storage_files": 3})
        self._start()
        self.assertTrue(_wait_for(lambda: self.read_meta(M_STORAGE_UPDATED_AT) is not None))
        before = self.read_meta(M_STORAGE_UPDATED_AT)
        self.link.status = "[NaN]"
        time.sleep(0.15)
        self.assertEqual(self.read_meta(M_STORAGE_UPDATED_AT), before)
        self.assertEqual(self.read_meta(M_STORAGE_USED), "5000")

    def test_an_orchestrator_error_does_not_end_the_vitals_loop(self):
        self.orchestrator.vitals_error = RuntimeError("drain exploded")
        self._start()

        self.assertTrue(_wait_for(
            lambda: sum(1 for k, _ in self.orchestrator.calls if k == "on_vitals_cycle") >= 3),
            "the loop stopped after the first failing cycle",
        )


class BridgeTest(RuntimeTestBase):
    def test_request_capture_returns_false_when_no_frame_is_seen(self):
        rt = self._start(standby_factory=_short_watchdog_standby)
        self.assertTrue(_wait_for(lambda: rt.standby.connected))

        self.assertFalse(rt.request_capture(timeout_s=5.0))

    def test_request_capture_returns_true_once_a_frame_lands(self):
        rt = self._start(standby_factory=_framing_standby(self.link))
        self.assertTrue(_wait_for(lambda: rt.standby.connected))

        self.assertTrue(rt.request_capture(timeout_s=5.0))

    def test_a_wedged_loop_does_not_hang_the_caller(self):
        """The supervisor tick is the only thing dispatching commands, sweeping idle
        sessions and expiring failover offers. A tick blocked on a wedged GATT op stops
        all three, so a bridged call must give up and report failure instead."""
        rt = self._start(standby_factory=_wedged_standby)
        self.assertTrue(_wait_for(lambda: rt.standby is not None))

        started = time.monotonic()
        self.assertFalse(rt.request_capture(timeout_s=0.2))
        self.assertLess(time.monotonic() - started, 3.0)

    def test_an_abandoned_call_stays_accounted_for(self):
        """A timed-out bridged call leaves work running by design (cancelling BLE work is
        cooperative). It must not leave it ANONYMOUS: asyncio would otherwise destroy it
        at loop close and print an unattributed pending-task warning, which is the exact
        undiagnosable symptom standby's detached-task accounting exists to remove."""
        rt = self._start(standby_factory=_wedged_standby)
        self.assertTrue(_wait_for(lambda: rt.standby is not None))

        tracked = []
        original_track = rt._track
        rt._track = lambda task: (tracked.append(task), original_track(task))[1]

        rt.request_capture(timeout_s=0.2)

        bridged = [t for t in tracked if t.get_name() == "bridged:request_capture"]
        self.assertEqual(len(bridged), 1, "the abandoned call was not tracked by name")
        self.assertTrue(_wait_for(lambda: bridged[0].cancelled()),
                        "the abandoned call was never cancelled")

    def test_sync_now_and_cancel_reach_the_orchestrator(self):
        rt = self._start()
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))

        dispatched = rt.sync_now()
        self.assertTrue(
            _wait_for(lambda: ("manual_drain", True) in self.orchestrator.calls)
        )
        rt.sync_cancel()

        self.assertEqual(self.orchestrator.cancelled, 1)
        self.assertIs(dispatched, True, "a drain handed to the loop reports dispatch")

    def test_a_drain_far_longer_than_the_call_bound_is_never_cancelled(self):
        """The defect this method exists to prevent, and why it is not bridged.

        A real drain of dozens of BLE files takes MINUTES; the bounded bridge's default
        is 8 seconds and it CANCELS on timeout. So every guard-triggered drain under
        storage pressure -- the FR-56 obligation, and the remedy for the 2026-07-14
        device-fill incident -- was killed about eight seconds in, never reached
        _finish_idle, and so record_drain_success never fired either.

        The bound here is 50ms and the drain runs many multiples of it. Route sync_now
        back through `_call` and the drain is cancelled and this fails. The assertions
        are on CANCELLATION and COMPLETION rather than on the return value, because the
        return value was truthful under the old code too and would not have caught this.
        """
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        cancelled: list = []

        async def _slow_drain():
            started.set()
            try:
                while not release.is_set():
                    await asyncio.sleep(0.005)
            except asyncio.CancelledError:
                cancelled.append("cancelled")
                raise
            finished.set()

        self.orchestrator.manual_drain = _slow_drain
        rt = self._start(call_timeout_s=0.05)
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))

        self.assertIs(rt.sync_now(), True)
        self.assertTrue(started.wait(2.0), "the drain must actually start")
        # Well past the 50ms bound: under the bridge it would already be cancelled.
        time.sleep(0.4)
        self.assertEqual(cancelled, [], "nothing may cancel an in-flight drain")
        self.assertFalse(finished.is_set(), "still running, as intended")

        release.set()
        self.assertTrue(finished.wait(2.0), "the drain must run to its own completion")
        self.assertEqual(cancelled, [])

    def test_sync_now_does_not_block_the_calling_thread(self):
        """The bound moved from the WORK to the WAITING; it did not disappear.

        The supervisor tick dispatches commands, sweeps idle sessions and expires
        failover offers, so it cannot sit behind a drain. This must return promptly even
        though the drain it starts runs indefinitely.
        """
        release = threading.Event()

        async def _slow_drain():
            while not release.is_set():
                await asyncio.sleep(0.005)

        self.orchestrator.manual_drain = _slow_drain
        rt = self._start(call_timeout_s=5.0)
        self.assertTrue(_wait_for(lambda: self.orchestrator.client is not None))

        before = time.monotonic()
        dispatched = rt.sync_now()
        elapsed = time.monotonic() - before

        release.set()
        self.assertIs(dispatched, True)
        self.assertLess(elapsed, 0.5, "sync_now must not wait for the drain it starts")

    def test_sync_now_reports_false_when_there_is_no_orchestrator(self):
        rt = self._start(orchestrator_factory=lambda conn: None)
        self.assertIs(rt.sync_now(), False)

    def test_buzz_is_fire_and_forget(self):
        rt = self._start()
        rt.buzz("marker")
        self.assertTrue(_wait_for(lambda: self.haptics.fired == ["marker"]))

    def test_unknown_buzz_is_a_programming_error(self):
        rt = self._start()
        with self.assertRaises(ValueError):
            rt.buzz("wobble")

    def test_frame_sink_is_installed_without_the_bridge(self):
        seen = []
        rt = self._start(standby_factory=_framing_standby(self.link))
        self.assertTrue(_wait_for(lambda: rt.standby.connected))
        rt.set_frame_sink(seen.append)
        rt.request_capture(timeout_s=5.0)

        self.link.emit_audio(b"\x01\x00\x00AUDIO")
        self.assertIn(b"\x01\x00\x00AUDIO", seen)


class ShutdownHygieneTest(unittest.TestCase):
    """A daemon shutdown must not print asyncio's unattributed
    "Task was destroyed but it is pending!". That warning names nothing, so it makes a
    wedged BLE adapter undiagnosable -- the exact condition standby's detached-task
    accounting was added to remove. Asserted in a SUBPROCESS because the warning is
    emitted by the garbage collector at interpreter exit, not by anything a test can
    catch in-process."""

    def test_a_full_start_reconnect_stop_cycle_leaves_no_pending_tasks(self):
        script = """
import asyncio, struct, sys, tempfile
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, %r)
from escuchito_core.capture import standby
from escuchito_core.capture.device_runtime import DeviceRuntime
from escuchito_core.config import Paths

class Link:
    def __init__(self):
        self.on_disconnect = None
        self.client = SimpleNamespace(name="c")
        self.device_info = SimpleNamespace(name="Omi")
    async def connect(self): return True
    async def disconnect(self): pass
    async def start_notify(self, char, cb): pass
    async def stop_notify(self, char): pass
    async def read_gatt_char(self, char):
        if char == standby.RTC_READ_CHAR: return struct.pack("<I", 1800000000)
        return b"\\x00"
    async def read_rssi(self): return -50
    async def read_status(self): return None

tmp = tempfile.TemporaryDirectory()
home = Path(tmp.name)
paths = Paths(home=home, transcripts_dir=home / "t")
paths.ensure_dirs()
link = Link()
rt = DeviceRuntime(paths, link_factory=lambda: link, vitals_interval_s=0.02)
rt.start()
import time
time.sleep(0.2)
fut = asyncio.run_coroutine_threadsafe(rt.standby._teardown_link("x"), rt._loop)
fut.result(5)
fut = asyncio.run_coroutine_threadsafe(rt.standby._attempt_connect(), rt._loop)
fut.result(5)
rt.stop(timeout_s=5)
tmp.cleanup()
""" % str(Path(__file__).resolve().parents[1])
        import subprocess
        import sys as _sys

        proc = subprocess.run(
            [_sys.executable, "-c", script], capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("Task was destroyed", proc.stderr, proc.stderr)


class ThrottleTest(RuntimeTestBase):
    """FR-56's pacing seam. It may SLOW the drain; it may never stall it. Awaiting a
    capture-end signal here would reintroduce exactly the starvation that let the flash
    fill to 100% with a week of audio on it in the 2026-07-14 incident."""

    def test_the_throttle_returns_immediately_when_not_capturing(self):
        rt = self._start(throttle_pause_s=5.0)
        self.assertTrue(_wait_for(lambda: rt.standby.connected))

        started = time.monotonic()
        future = asyncio.run_coroutine_threadsafe(rt.drain_throttle(), rt._loop)
        future.result(2.0)

        self.assertLess(time.monotonic() - started, 1.0)

    def test_the_throttle_pauses_while_capturing_and_still_returns(self):
        rt = self._start(standby_factory=_framing_standby(self.link), throttle_pause_s=0.2)
        self.assertTrue(_wait_for(lambda: rt.standby.connected))
        self.assertTrue(rt.request_capture(timeout_s=5.0))

        started = time.monotonic()
        future = asyncio.run_coroutine_threadsafe(rt.drain_throttle(), rt._loop)
        future.result(5.0)          # it RETURNS: this is the load-bearing assertion
        elapsed = time.monotonic() - started

        self.assertGreaterEqual(elapsed, 0.15)
        self.assertLess(elapsed, 3.0)

    def test_the_throttle_is_safe_before_the_manager_exists(self):
        rt = DeviceRuntime(self.paths, link_factory=lambda: self.link)
        # No loop yet; calling the coroutine directly must not raise.
        asyncio.run(rt.drain_throttle())


class ConcurrentWriteTest(RuntimeTestBase):
    """Plan risk 2: two connections in one process, contending. WAL plus the 30 s busy
    timeout is the same class the supervisor/worker split already relies on, but that is
    an argument, not evidence, so this writes from both sides at once."""

    def test_main_and_runtime_connections_write_concurrently(self):
        rt = self._start()
        self.assertTrue(_wait_for(lambda: rt.conn is not None))
        main_conn = open_db(self.paths.store)
        errors = []
        done = threading.Event()

        def _hammer_main():
            # Its OWN connection, for the same reason the runtime opens one: sqlite3
            # refuses a connection used off its creating thread.
            conn = open_db(self.paths.store)
            try:
                for i in range(200):
                    conn.execute(
                        "INSERT INTO meta (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (f"test.main.{i % 20}", str(i)),
                    )
            except Exception as e:  # noqa: BLE001 - the thing under test
                errors.append(e)
            finally:
                conn.close()
                done.set()

        writer = threading.Thread(target=_hammer_main)
        writer.start()
        try:
            # The runtime thread is meanwhile writing meta on every vitals cycle.
            self.assertTrue(done.wait(30.0), "main-thread writer did not finish")
            writer.join(5.0)
            self.assertEqual(errors, [])
            rows = main_conn.execute(
                "SELECT COUNT(*) AS n FROM meta WHERE key LIKE 'test.main.%'"
            ).fetchone()
            self.assertEqual(rows["n"], 20)
            # And the runtime's own writes are visible from the main connection.
            self.assertTrue(_wait_for(
                lambda: _meta(main_conn, standby._M_PRESENCE) is not None))
        finally:
            main_conn.close()


def _meta(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _short_watchdog_standby(conn, link_factory, **kw):
    return standby.StandbyManager(conn, link_factory, first_frame_timeout_s=0.05, **kw)


def _framing_standby(link):
    """A manager whose fake link delivers a frame the moment audio is subscribed."""
    def _factory(conn, link_factory, **kw):
        original = link.start_notify

        async def _start_notify(char, callback):
            await original(char, callback)
            if char == protocol.AUDIO_CHAR:
                callback(char, b"\x00\x00\x00FRAME")

        link.start_notify = _start_notify
        return standby.StandbyManager(conn, link_factory, first_frame_timeout_s=1.0, **kw)

    return _factory


def _wedged_standby(conn, link_factory, **kw):
    class _Wedged(standby.StandbyManager):
        async def request_capture(self):
            await asyncio.Event().wait()  # never returns

    return _Wedged(conn, link_factory, first_frame_timeout_s=0.05, **kw)


if __name__ == "__main__":
    unittest.main()

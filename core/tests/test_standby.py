"""Standby-link manager tests (plan task 58, FR-55).

Stdlib unittest, no live device: a deterministic fake ``BleLink`` drives the whole
presence FSM, backoff loop, vitals poll, RTC-delta read, and the first-frame watchdog.
The fake is synchronous and scripted -- connect() returns a fixed bool, start_notify()
either delivers a frame immediately (frame_on_subscribe) or stays silent -- so every
transition and every timeout is exact, with no wall-clock sleeps: the reconnect and
vitals-loop backoff are captured through the injectable ``_sleep`` seam.
"""
import asyncio
import json
import struct
import unittest

from escuchito_core.capture import protocol, standby
from escuchito_core.capture.standby import (
    CAPTURING,
    CONNECTING,
    OUT_OF_RANGE,
    STANDBY,
    StandbyManager,
)
from escuchito_core.db import open_db


# -- deterministic fake BLE link -------------------------------------------------

class _FakeLink:
    """A scripted, synchronous stand-in for the BleLink seam.

    connectable: whether connect() reports the device in range.
    frame_on_subscribe: if True, start_notify(AUDIO_CHAR) synchronously invokes the
        notify callback with one frame (models a healthy stream); if False, no frame
        ever flows (models the wedged-subscribe the watchdog must catch).
    device_epoch/battery/rssi/status: the values the vitals + RTC reads return.
    """

    def __init__(
        self,
        *,
        connectable=True,
        frame_on_subscribe=False,
        connect_yields=False,
        device_epoch=1_800_000_000,
        battery=87,
        rssi=-55,
        status="ready",
        notify_gate=None,
        notify_entered=None,
        stop_notify_gate=None,
        stop_notify_entered=None,
        resist_stop_notify_cancellation=False,
        stop_notify_cancelled=None,
    ):
        self.connectable = connectable
        self.frame_on_subscribe = frame_on_subscribe
        self.connect_yields = connect_yields
        self.device_epoch = device_epoch
        self.battery = battery
        self.rssi = rssi
        self.status = status
        # notify_gate: if set (an asyncio.Event), start_notify(AUDIO_CHAR) parks until the
        # gate is set, modelling a start_notify still PENDING at the GATT layer. notify_entered
        # (an asyncio.Event) is set the moment start_notify parks, so a test can drive a
        # stop_capture() precisely while the subscribe is in flight.
        self.notify_gate = notify_gate
        self.notify_entered = notify_entered
        self.stop_notify_gate = stop_notify_gate
        self.stop_notify_entered = stop_notify_entered
        self.resist_stop_notify_cancellation = resist_stop_notify_cancellation
        self.stop_notify_cancelled = stop_notify_cancelled
        self.on_disconnect = None
        self.started = []
        self.stopped = []
        self.disconnected = False
        self.notify_cbs = {}
        self.active_notify_cbs = {}
        self.connect_calls = 0

    async def connect(self):
        self.connect_calls += 1
        if self.connect_yields:
            # Suspend mid-connect so a concurrent caller (a real async connect does
            # this) can interleave: models the connect-on-demand double-connect window.
            await asyncio.sleep(0)
        return self.connectable

    async def disconnect(self):
        self.disconnected = True

    async def start_notify(self, char, callback):
        # Optionally park BEFORE the subscribe "returns" so a test can interleave a stop
        # while start_notify is still pending. started/notify_cbs are recorded only on
        # completion, so a gated (still-pending) subscribe is not yet visible as started.
        if char == protocol.AUDIO_CHAR and self.notify_entered is not None:
            self.notify_entered.set()
        if char == protocol.AUDIO_CHAR and self.notify_gate is not None:
            await self.notify_gate.wait()
        self.started.append(char)
        self.notify_cbs[char] = callback
        self.active_notify_cbs[char] = callback
        if self.frame_on_subscribe and char == protocol.AUDIO_CHAR:
            # 2-byte counter + 1-byte index-0 + payload; the manager only needs to see
            # that *a* notification arrived, so the exact bytes are irrelevant here.
            callback(char, b"\x00\x00\x00FRAME")

    async def stop_notify(self, char):
        if char == protocol.AUDIO_CHAR and self.stop_notify_entered is not None:
            self.stop_notify_entered.set()
        if char == protocol.AUDIO_CHAR and self.stop_notify_gate is not None:
            while not self.stop_notify_gate.is_set():
                try:
                    await self.stop_notify_gate.wait()
                except asyncio.CancelledError:
                    if self.stop_notify_cancelled is not None:
                        self.stop_notify_cancelled.set()
                    if not self.resist_stop_notify_cancellation:
                        raise
        self.stopped.append(char)
        self.active_notify_cbs.pop(char, None)

    def emit_audio_frame(self, data=b"\x00\x00\x00FRAME"):
        callback = self.active_notify_cbs.get(protocol.AUDIO_CHAR)
        if callback is None:
            return False
        callback(protocol.AUDIO_CHAR, data)
        return True

    async def read_gatt_char(self, char):
        if char == standby.RTC_READ_CHAR:
            return struct.pack("<I", self.device_epoch)
        if char == standby.BATTERY_CHAR:
            return bytes([self.battery])
        return b""

    async def read_rssi(self):
        return self.rssi

    async def read_status(self):
        return self.status


class _Factory:
    """A link_factory that either replays a scripted list of links or builds a fresh
    one from a template each call, recording every link it hands out."""

    def __init__(self, links=None, template=None):
        self._links = list(links) if links is not None else None
        self._template = template
        self.made = []

    def __call__(self):
        link = self._links.pop(0) if self._links is not None else self._template()
        self.made.append(link)
        return link


def _meta(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _events(conn, kind=None):
    if kind is None:
        rows = conn.execute("SELECT kind, payload FROM events ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT kind, payload FROM events WHERE kind=? ORDER BY id", (kind,)
        ).fetchall()
    return [(r["kind"], json.loads(r["payload"]) if r["payload"] else None) for r in rows]


async def _wait_until(predicate, timeout=3.0):
    import time as _t

    deadline = _t.monotonic() + timeout
    while _t.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


class StandbyTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = open_db(":memory:")

    def tearDown(self):
        self.conn.close()


# -- presence FSM + backoff ------------------------------------------------------

class PresenceFsmTest(StandbyTestBase):
    async def test_default_on_connects_to_standby(self):
        factory = _Factory(template=lambda: _FakeLink())
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True,
            first_frame_timeout_s=0.01, now_fn=lambda: 2_000_000_000.0,
        )
        ok = await mgr._attempt_connect()

        self.assertTrue(ok)
        self.assertEqual(mgr.state, STANDBY)          # connected, warm, not capturing
        self.assertTrue(mgr.connected)
        self.assertFalse(mgr.audio_subscribed)
        self.assertEqual(_meta(self.conn, standby._M_PRESENCE), STANDBY)
        self.assertIsNotNone(_meta(self.conn, standby._M_LAST_CONNECT))
        # out_of_range -> connecting -> standby
        transitions = [(p["from"], p["to"]) for k, p in _events(self.conn, standby._E_PRESENCE)]
        self.assertEqual(transitions, [(OUT_OF_RANGE, CONNECTING), (CONNECTING, STANDBY)])

    async def test_failed_connect_returns_to_out_of_range(self):
        factory = _Factory(template=lambda: _FakeLink(connectable=False))
        mgr = StandbyManager(self.conn, factory, standby_enabled=True)
        ok = await mgr._attempt_connect()

        self.assertFalse(ok)
        self.assertEqual(mgr.state, OUT_OF_RANGE)
        self.assertFalse(mgr.connected)
        transitions = [(p["from"], p["to"]) for k, p in _events(self.conn, standby._E_PRESENCE)]
        self.assertEqual(transitions, [(OUT_OF_RANGE, CONNECTING), (CONNECTING, OUT_OF_RANGE)])

    async def test_backoff_schedule_1_to_60_no_busyspin(self):
        # Every attempt fails, so run() stays in the backoff path; the injected _sleep
        # records the schedule and stops the loop after the cap is proven twice.
        factory = _Factory(template=lambda: _FakeLink(connectable=False))
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True,
            reconnect_initial_s=1.0, reconnect_max_s=60.0,
        )
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 8:
                mgr._stopped_evt.set()

        mgr._sleep = fake_sleep
        await asyncio.wait_for(mgr.run(), timeout=5.0)

        # 1 -> 2 -> 4 -> 8 -> 16 -> 32 -> 60 (capped) -> 60.
        self.assertEqual(sleeps, [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0])
        # No busy-spin: exactly one connect attempt per backoff sleep.
        self.assertEqual(len(factory.made), len(sleeps))
        self.assertEqual(mgr.state, OUT_OF_RANGE)

    async def test_run_holds_standby_then_stops_cleanly(self):
        factory = _Factory(template=lambda: _FakeLink())
        mgr = StandbyManager(self.conn, factory, standby_enabled=True)
        task = asyncio.ensure_future(mgr.run())
        try:
            self.assertTrue(await _wait_until(lambda: mgr.state == STANDBY))
            self.assertTrue(mgr.connected)
            await mgr.stop()
            await asyncio.wait_for(task, timeout=3.0)
        finally:
            if not task.done():
                task.cancel()


# -- default-ON vs connect-on-demand preference ---------------------------------

class PreferenceTest(StandbyTestBase):
    async def test_connect_on_demand_no_proactive_link_then_capture_then_drop(self):
        factory = _Factory(template=lambda: _FakeLink(frame_on_subscribe=True))
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=False, first_frame_timeout_s=0.01,
        )
        # Standby OFF and nothing requested: the manager must NOT hold a link.
        self.assertFalse(mgr._should_hold_link())
        self.assertFalse(mgr.connected)
        self.assertEqual(mgr.state, OUT_OF_RANGE)

        # Requesting capture is what brings the link up (connect-on-demand).
        ok = await mgr.request_capture()
        self.assertTrue(ok)
        self.assertEqual(mgr.state, CAPTURING)
        self.assertTrue(mgr.connected)
        self.assertEqual(len(factory.made), 1)

        # Ending capture drops the link entirely (standby OFF).
        await mgr.stop_capture()
        self.assertFalse(mgr.connected)
        self.assertEqual(mgr.state, OUT_OF_RANGE)

    async def test_connect_on_demand_run_active_single_connect(self):
        # Regression: connect-on-demand double-connect race. With run() active and
        # standby OFF, request_capture() connects inline AND wakes run(), which would
        # also connect -- two link_factory() calls, a leaked link. The _connecting guard
        # must make run()'s concurrent attempt a no-op: exactly ONE connect, ONE link.
        factory = _Factory(
            template=lambda: _FakeLink(frame_on_subscribe=True, connect_yields=True)
        )
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=False, first_frame_timeout_s=0.5,
        )
        task = asyncio.ensure_future(mgr.run())
        try:
            # run() parks on the wake event (standby OFF, nothing requested yet).
            self.assertTrue(await _wait_until(lambda: not mgr.connected))
            self.assertEqual(len(factory.made), 0)

            ok = await mgr.request_capture()
            self.assertTrue(ok)
            self.assertEqual(mgr.state, CAPTURING)
            self.assertTrue(mgr.connected)

            # Give run() a chance to (wrongly) spawn its own concurrent connect.
            await asyncio.sleep(0.05)
            self.assertEqual(len(factory.made), 1)      # exactly one link_factory call
            self.assertEqual(factory.made[0].connect_calls, 1)  # exactly one connect
        finally:
            await mgr.stop()
            await asyncio.wait_for(task, timeout=3.0)

    async def test_default_on_keeps_link_on_stop_capture(self):
        factory = _Factory(template=lambda: _FakeLink(frame_on_subscribe=True))
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True, first_frame_timeout_s=0.01,
        )
        mgr._capture_requested = True
        await mgr._attempt_connect()
        self.assertEqual(mgr.state, CAPTURING)

        await mgr.stop_capture()
        # Standby ON: the link is held warm, only the audio subscription drops.
        self.assertTrue(mgr.connected)
        self.assertEqual(mgr.state, STANDBY)
        self.assertFalse(mgr.audio_subscribed)


# -- meta keys + vitals + RTC-delta ---------------------------------------------

class MetaAndVitalsTest(StandbyTestBase):
    async def test_meta_keys_on_connect_and_disconnect(self):
        factory = _Factory(template=lambda: _FakeLink())
        mgr = StandbyManager(self.conn, factory, standby_enabled=True, now_fn=lambda: 1234.0)
        await mgr._attempt_connect()
        self.assertIsNotNone(_meta(self.conn, standby._M_LAST_CONNECT))
        self.assertEqual(_meta(self.conn, standby._M_PRESENCE), STANDBY)

        await mgr._teardown_link("test")
        self.assertIsNotNone(_meta(self.conn, standby._M_LAST_DISCONNECT))
        self.assertEqual(_meta(self.conn, standby._M_PRESENCE), OUT_OF_RANGE)

    async def test_rtc_delta_recorded_valid(self):
        factory = _Factory(template=lambda: _FakeLink(device_epoch=1_800_000_123))
        mgr = StandbyManager(self.conn, factory, now_fn=lambda: 1_800_000_223.0)
        await mgr._attempt_connect()
        self.assertEqual(_meta(self.conn, standby._M_RTC_DELTA), "100")   # host - device
        self.assertEqual(_meta(self.conn, standby._M_DEVICE_RTC), "1800000123")
        self.assertEqual(_meta(self.conn, standby._M_RTC_VALID), "1")

    async def test_rtc_delta_flags_unset_clock(self):
        factory = _Factory(template=lambda: _FakeLink(device_epoch=5))  # below RTC_MIN_EPOCH
        mgr = StandbyManager(self.conn, factory, now_fn=lambda: 1_800_000_000.0)
        await mgr._attempt_connect()
        self.assertEqual(_meta(self.conn, standby._M_RTC_VALID), "0")

    async def test_vitals_poll_writes_battery_rssi_status(self):
        factory = _Factory(template=lambda: _FakeLink(battery=91, rssi=-42, status="ready"))
        mgr = StandbyManager(self.conn, factory, standby_enabled=True, now_fn=lambda: 7.0)
        await mgr._attempt_connect()

        vitals = await mgr.poll_vitals_once()
        self.assertEqual(vitals, {"battery": 91, "rssi": -42, "status": "ready"})
        self.assertEqual(_meta(self.conn, standby._M_BATTERY), "91")
        self.assertEqual(_meta(self.conn, standby._M_RSSI), "-42")
        self.assertEqual(_meta(self.conn, standby._M_STATUS), "ready")
        self.assertIsNotNone(_meta(self.conn, standby._M_VITALS_AT))
        battery_at = _meta(self.conn, standby.M_BATTERY_UPDATED_AT)
        factory.made[0].battery = 101
        self.assertEqual(await mgr.poll_vitals_once(), {"rssi": -42, "status": "ready"})
        self.assertEqual(_meta(self.conn, standby._M_BATTERY), "91")
        self.assertEqual(_meta(self.conn, standby.M_BATTERY_UPDATED_AT), battery_at)

        # No live link -> no read, returns None.
        await mgr._teardown_link("test")
        self.assertIsNone(await mgr.poll_vitals_once())

    async def test_vitals_loop_polls_at_cadence(self):
        factory = _Factory(template=lambda: _FakeLink())
        mgr = StandbyManager(self.conn, factory, standby_enabled=True, vitals_interval_s=60.0)
        await mgr._attempt_connect()

        polls = {"n": 0}
        original = mgr.poll_vitals_once

        async def counting():
            polls["n"] += 1
            return await original()

        mgr.poll_vitals_once = counting
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                mgr._stopped_evt.set()

        mgr._sleep = fake_sleep
        await asyncio.wait_for(mgr.vitals_loop(), timeout=5.0)

        self.assertEqual(polls["n"], 3)
        self.assertEqual(sleeps, [60.0, 60.0, 60.0])


# -- first-frame watchdog --------------------------------------------------------

class FirstFrameWatchdogTest(StandbyTestBase):
    async def test_frame_arrives_enters_capturing(self):
        factory = _Factory(template=lambda: _FakeLink(frame_on_subscribe=True))
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True, first_frame_timeout_s=0.5,
        )
        mgr._capture_requested = True
        ok = await mgr._attempt_connect()

        self.assertTrue(ok)
        self.assertEqual(mgr.state, CAPTURING)
        self.assertTrue(mgr.audio_subscribed)
        link = factory.made[0]
        self.assertIn(protocol.AUDIO_CHAR, link.started)
        self.assertNotIn(protocol.AUDIO_CHAR, link.stopped)  # never torn down
        self.assertFalse(link.disconnected)
        # No watchdog failure event on the happy path.
        self.assertEqual(_events(self.conn, standby._E_FIRST_FRAME_TIMEOUT), [])

    async def test_no_frame_times_out_clears_stops_emits_and_reconnects(self):
        # A subscribe that yields NO frame: the watchdog must NOT enter capturing.
        factory = _Factory(template=lambda: _FakeLink(frame_on_subscribe=False))
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True, first_frame_timeout_s=0.01,
        )
        mgr._capture_requested = True
        ok = await mgr._attempt_connect()

        self.assertFalse(ok)                       # treated as a failed attempt
        self.assertNotEqual(mgr.state, CAPTURING)  # never entered capturing
        self.assertEqual(mgr.state, OUT_OF_RANGE)  # forced reconnect: link torn down
        self.assertFalse(mgr.connected)
        self.assertFalse(mgr.audio_subscribed)     # subscribed state cleared

        link = factory.made[0]
        self.assertIn(protocol.AUDIO_CHAR, link.started)   # it did subscribe
        self.assertIn(protocol.AUDIO_CHAR, link.stopped)   # ... then stopped notifications
        self.assertTrue(link.disconnected)                 # ... and forced a reconnect

        failures = _events(self.conn, standby._E_FIRST_FRAME_TIMEOUT)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0][1]["reason"], "no_first_frame")

    async def test_stop_interrupts_first_frame_wait(self):
        # Regression: stop() must interrupt an in-flight first-frame wait promptly rather
        # than blocking the full first_frame_timeout_s. A silent link with a long (5s)
        # watchdog timeout; stop() should unblock the wait well before that, WITHOUT
        # emitting a watchdog-timeout event (this is a shutdown, not a genuine timeout).
        import time as _t

        factory = _Factory(template=lambda: _FakeLink(frame_on_subscribe=False))
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True, first_frame_timeout_s=5.0,
        )
        await mgr._attempt_connect()
        self.assertEqual(mgr.state, STANDBY)

        sub = asyncio.ensure_future(mgr._subscribe_audio_watchdog())
        self.assertTrue(await _wait_until(lambda: mgr.audio_subscribed))

        started = _t.monotonic()
        await mgr.stop()
        got = await asyncio.wait_for(sub, timeout=1.0)
        elapsed = _t.monotonic() - started

        self.assertFalse(got)                        # did not enter capturing
        self.assertNotEqual(mgr.state, CAPTURING)
        self.assertLess(elapsed, 4.0)                # unblocked well before the 5s timeout
        # No watchdog-timeout event: stop() is a clean shutdown, not a wedged link.
        self.assertEqual(_events(self.conn, standby._E_FIRST_FRAME_TIMEOUT), [])

    async def test_stop_capture_during_first_frame_wait_no_resurrection(self):
        # Regression (Codex flip): a late, ALREADY-QUEUED audio callback must NOT resurrect
        # CAPTURING after stop_capture() cleared intent while the watchdog was parked. With
        # standby ON, stop_capture() returns the manager to STANDBY (link held warm); the
        # straggler frame that fires afterward must be ignored -- no silent-recording state.
        factory = _Factory(template=lambda: _FakeLink(frame_on_subscribe=False))
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True, first_frame_timeout_s=5.0,
        )
        await mgr._attempt_connect()                 # -> STANDBY, link live, not subscribed
        self.assertEqual(mgr.state, STANDBY)

        mgr._capture_requested = True
        sub = asyncio.ensure_future(mgr._subscribe_audio_watchdog())
        self.assertTrue(await _wait_until(lambda: mgr.audio_subscribed))  # watchdog parked

        # Concurrent stop_capture(): clears intent, stops notify, returns to STANDBY.
        await mgr.stop_capture()

        # A late audio callback (queued before the stop) fires AFTER stop_capture().
        link = factory.made[0]
        link.notify_cbs[protocol.AUDIO_CHAR](protocol.AUDIO_CHAR, b"\x00\x00\x00LATE")

        got = await asyncio.wait_for(sub, timeout=1.0)

        self.assertFalse(got)                        # did NOT enter capturing
        self.assertNotEqual(mgr.state, CAPTURING)    # no resurrection
        self.assertEqual(mgr.state, STANDBY)         # standby ON: link held warm
        self.assertFalse(mgr._capture_requested)     # intent stayed cleared
        self.assertFalse(mgr.audio_subscribed)       # subscription stayed dropped
        self.assertTrue(mgr.connected)
        # Not a wedged link: stop_capture is a clean shutdown, no watchdog-timeout event.
        self.assertEqual(_events(self.conn, standby._E_FIRST_FRAME_TIMEOUT), [])

    async def test_stop_capture_during_first_frame_wait_standby_off_no_resurrection(self):
        # Same resurrection guard on the connect-on-demand path: with standby OFF,
        # stop_capture() also tears the link down, so the correct terminal state is
        # OUT_OF_RANGE. A late straggler frame must still NOT enter CAPTURING.
        factory = _Factory(template=lambda: _FakeLink(frame_on_subscribe=False))
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=False, first_frame_timeout_s=5.0,
        )
        req = asyncio.ensure_future(mgr.request_capture())   # connect-on-demand, watchdog parks
        self.assertTrue(await _wait_until(lambda: mgr.audio_subscribed))

        await mgr.stop_capture()                     # standby OFF: also drops the link

        link = factory.made[0]
        link.notify_cbs[protocol.AUDIO_CHAR](protocol.AUDIO_CHAR, b"\x00\x00\x00LATE")

        got = await asyncio.wait_for(req, timeout=1.0)

        self.assertFalse(got)
        self.assertNotEqual(mgr.state, CAPTURING)
        self.assertEqual(mgr.state, OUT_OF_RANGE)    # standby OFF: link dropped on stop
        self.assertFalse(mgr.connected)
        self.assertFalse(mgr._capture_requested)
        self.assertFalse(mgr.audio_subscribed)
        self.assertEqual(_events(self.conn, standby._E_FIRST_FRAME_TIMEOUT), [])

    async def test_stop_capture_during_pending_start_notify_tears_down_stale_sub(self):
        # Regression (Codex re-gate): stop_capture() called WHILE start_notify is still
        # PENDING must not leave a stale, live subscription. At the instant stop_capture
        # runs, _audio_subscribed is still False (start_notify has not returned), so
        # stop_capture does NOT call stop_notify itself. When start_notify LATER returns,
        # the subscribe path must revalidate, discover the attempt was superseded, tear the
        # just-established subscription down (stop_notify), and NOT set the shared
        # _audio_subscribed flag. Otherwise the device streams audio while the manager sits
        # in standby, and every future request_capture short-circuits on the stale flag.
        gate = asyncio.Event()
        entered = asyncio.Event()
        link = _FakeLink(frame_on_subscribe=True, notify_gate=gate, notify_entered=entered)
        factory = _Factory(links=[link])
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True, first_frame_timeout_s=5.0,
        )
        await mgr._attempt_connect()                 # -> STANDBY, link live, not subscribed
        self.assertEqual(mgr.state, STANDBY)

        mgr._capture_requested = True
        sub = asyncio.ensure_future(mgr._subscribe_audio_watchdog())
        self.assertTrue(await _wait_until(entered.is_set))  # parked inside start_notify
        self.assertFalse(mgr.audio_subscribed)              # flag not set while pending

        # stop_capture() runs WHILE start_notify is still pending. It sees _audio_subscribed
        # False, so it does not (cannot) call stop_notify itself.
        await mgr.stop_capture()
        self.assertNotIn(protocol.AUDIO_CHAR, link.stopped)

        # Release the pending start_notify: the subscribe path must now revalidate and tear
        # down the stale subscription rather than flag it live.
        gate.set()
        got = await asyncio.wait_for(sub, timeout=1.0)

        self.assertFalse(got)                        # did not enter capturing
        self.assertNotEqual(mgr.state, CAPTURING)
        self.assertEqual(mgr.state, STANDBY)         # standby ON: link held warm
        self.assertFalse(mgr.audio_subscribed)       # stale flag NOT set
        self.assertFalse(mgr._capture_requested)     # intent stayed cleared
        self.assertIn(protocol.AUDIO_CHAR, link.stopped)  # stale subscription torn down
        self.assertTrue(mgr.connected)
        # Not a wedged link: this is a clean stop, not a first-frame timeout.
        self.assertEqual(_events(self.conn, standby._E_FIRST_FRAME_TIMEOUT), [])

        # And a subsequent request_capture() is NOT blocked by a stale subscribed flag: the
        # link is warm and audio is unsubscribed, so it subscribes fresh and reaches capturing.
        ok = await mgr.request_capture()
        self.assertTrue(ok)
        self.assertEqual(mgr.state, CAPTURING)
        self.assertTrue(mgr.audio_subscribed)

    async def test_stale_cleanup_cannot_stop_newer_subscription(self):
        # Regression: a superseded subscribe's compensating stop_notify is global to the
        # characteristic. If a new generation starts while that stale stop is pending,
        # completion of the old stop silently disables the new stream even though the
        # manager still reports CAPTURING. The ownership handoff must keep the new request
        # from starting until the stale cleanup has completed.
        start_gate = asyncio.Event()
        start_entered = asyncio.Event()
        stop_gate = asyncio.Event()
        stop_entered = asyncio.Event()
        link = _FakeLink(
            frame_on_subscribe=True,
            notify_gate=start_gate,
            notify_entered=start_entered,
            stop_notify_gate=stop_gate,
            stop_notify_entered=stop_entered,
        )
        factory = _Factory(links=[link])
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True, first_frame_timeout_s=5.0,
        )
        await mgr._attempt_connect()

        mgr._capture_requested = True
        stale = asyncio.ensure_future(mgr._subscribe_audio_watchdog())
        self.assertTrue(await _wait_until(start_entered.is_set))
        await mgr.stop_capture()

        # Let the stale start complete and park its compensating stop_notify. A second
        # capture request arrives while that global unsubscribe is still in flight.
        start_gate.set()
        self.assertTrue(await _wait_until(stop_entered.is_set))
        current = asyncio.ensure_future(mgr.request_capture())
        await asyncio.sleep(0)
        self.assertEqual(len(link.started), 1)  # the new start waits for stale cleanup

        stop_gate.set()
        self.assertFalse(await asyncio.wait_for(stale, timeout=1.0))
        self.assertTrue(await asyncio.wait_for(current, timeout=1.0))
        self.assertEqual(mgr.state, CAPTURING)
        self.assertTrue(mgr.audio_subscribed)

        # A frame after the stale cleanup must still reach the live generation.
        self.assertTrue(link.emit_audio_frame(b"\x00\x00\x00AFTER"))
        self.assertIn(protocol.AUDIO_CHAR, link.active_notify_cbs)

    async def test_cancellation_resistant_stale_cleanup_releases_ownership(self):
        # MED durability finding: the compensating stop_notify of a SUPERSEDED subscribe runs
        # under _subscribe_lock. asyncio.wait_for is only a soft wall-clock bound: it cancels the
        # inner task and then waits for cancellation to finish. This fake deliberately CATCHES
        # CancelledError and stays wedged, modelling an uncancellable BLE section. Ownership must
        # still be released at ble_op_timeout_s, the old link abandoned, and a fresh generation
        # allowed to capture on a different link.
        start_gate = asyncio.Event()
        start_entered = asyncio.Event()
        stop_gate = asyncio.Event()          # NEVER set: the stale unsubscribe hangs forever
        stop_entered = asyncio.Event()
        stop_cancelled = asyncio.Event()
        wedged = _FakeLink(
            frame_on_subscribe=True,
            notify_gate=start_gate,
            notify_entered=start_entered,
            stop_notify_gate=stop_gate,
            stop_notify_entered=stop_entered,
            resist_stop_notify_cancellation=True,
            stop_notify_cancelled=stop_cancelled,
        )
        healthy = _FakeLink(frame_on_subscribe=True)
        factory = _Factory(links=[wedged, healthy])
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True,
            first_frame_timeout_s=5.0, ble_op_timeout_s=0.05,
        )
        await mgr._attempt_connect()                 # -> STANDBY on the wedged link

        mgr._capture_requested = True
        stale = asyncio.ensure_future(mgr._subscribe_audio_watchdog())
        self.assertTrue(await _wait_until(start_entered.is_set))  # parked in start_notify
        await mgr.stop_capture()                     # bumps the generation; link kept (standby ON)

        # Release the stale start_notify: its post-start ownership check sees itself superseded and
        # fires the compensating stop_notify, which now parks on the (never-set) stop_gate.
        start_gate.set()
        self.assertTrue(await _wait_until(stop_entered.is_set))
        self.assertTrue(mgr._subscribe_lock.locked())  # the hung cleanup holds the lock

        # A newer capture request arrives while the hung unsubscribe holds the lock. The inner
        # task acknowledges cancellation but keeps waiting, proving that cancellation alone did
        # not finish teardown. The ownership path must nevertheless return within the hard bound.
        mgr._capture_requested = True
        current = asyncio.ensure_future(mgr.request_capture())
        try:
            self.assertTrue(await _wait_until(stop_cancelled.is_set, timeout=0.5))
            self.assertFalse(stop_gate.is_set())  # the cancelled BLE op is still running

            # FAILS ON REVERT: wait_for itself remains parked on the cancellation-resistant
            # stop_notify, so `stale` cannot return and the ownership lock stays held.
            stale_result = await asyncio.wait_for(asyncio.shield(stale), timeout=0.5)
            current_result = await asyncio.wait_for(asyncio.shield(current), timeout=0.5)

            self.assertFalse(stale_result)                 # superseded attempt did not capture
            self.assertFalse(current_result)               # returned promptly (link abandoned)
            self.assertFalse(mgr._subscribe_lock.locked())  # ownership released at the bound
            self.assertEqual(mgr.state, OUT_OF_RANGE)       # wedged link abandoned
            self.assertIsNone(mgr._link)
            self.assertEqual(_events(self.conn, standby._E_FIRST_FRAME_TIMEOUT), [])

            # Recovery: reconnect a FRESH healthy client while the old client's detached
            # stop_notify is still wedged. The new generation reaches CAPTURING independently.
            second = await mgr._attempt_connect()
            self.assertTrue(second)
            self.assertEqual(mgr.state, CAPTURING)
            self.assertTrue(mgr.audio_subscribed)
            self.assertIs(mgr._link, healthy)
            self.assertIn(protocol.AUDIO_CHAR, healthy.active_notify_cbs)
        finally:
            # Let the cancellation-resistant fake finish so IsolatedAsyncioTestCase has no
            # intentionally pending task to reap. Its completion is isolated to `wedged`.
            stop_gate.set()
            await asyncio.gather(stale, current, return_exceptions=True)

    async def test_detached_ble_ops_are_counted_alarmed_and_published(self):
        # PRE-EXISTING DEFECT (Wave-4 carry-forward item 4). _detached_ble_tasks had
        # exactly one removal path -- the done-callback of a task that, by the whole
        # premise of the hard ownership bound, may never complete. So every wedged BLE
        # op left a permanent entry with no cap, no counter, no shutdown log, and no
        # surface in the meta publish two lines away. The only production symptom was
        # asyncio's unattributed "Task was destroyed but it is pending!" at loop close.
        #
        # A bare Future models this exactly and needs no BLE fake: it is retained work
        # that never finishes. The wedged-link path itself is covered above; what is
        # untested there is the ACCOUNTING, because that test releases its wedged fake
        # by hand in a finally block -- a drain production does not have.
        factory = _Factory(template=lambda: _FakeLink())
        mgr = StandbyManager(self.conn, factory, standby_enabled=True)
        loop = asyncio.get_running_loop()
        wedged = [loop.create_future() for _ in range(standby.DETACHED_BLE_TASKS_ALARM_THRESHOLD + 1)]
        try:
            for i, task in enumerate(wedged[:-1]):
                mgr._retain_detached_ble_task(task, f"stop_notify_{i}")

            # observable through the meta publish the UI already reads
            self.assertEqual(
                _meta(self.conn, standby._M_DETACHED_BLE),
                str(standby.DETACHED_BLE_TASKS_ALARM_THRESHOLD),
            )

            # crossing the threshold escalates to ERROR rather than absorbing silently
            with self.assertLogs(standby.log.name, level="ERROR") as logs:
                mgr._retain_detached_ble_task(wedged[-1], "stop_notify_over")
            self.assertTrue(any("exceeded alarm threshold" in line for line in logs.output))
            # STILL RETAINED, and the assertion says so plainly. This is an alarm, not a
            # cap: dropping the reference is what produces the unattributed pending-task
            # warning and would let a straggler run against a collected object. The test
            # was previously named "..._capped_..." while asserting exactly this, which
            # made the misnomer permanent.
            self.assertEqual(
                len(mgr._detached_ble_tasks), standby.DETACHED_BLE_TASKS_ALARM_THRESHOLD + 1
            )

            # shutdown ACCOUNTS for the pending work instead of leaving silently
            with self.assertLogs(standby.log.name, level="WARNING") as logs:
                await mgr.stop()
            self.assertTrue(
                any("detached BLE op" in line and "pending" in line
                    for line in logs.output),
                logs.output,
            )

            # and completion still retires an entry, republishing the lower count
            wedged[0].set_result(None)
            await asyncio.sleep(0)  # let the done-callback run
            self.assertEqual(
                _meta(self.conn, standby._M_DETACHED_BLE),
                str(standby.DETACHED_BLE_TASKS_ALARM_THRESHOLD),
            )
        finally:
            for task in wedged:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*wedged, return_exceptions=True)

    async def test_late_disconnect_from_superseded_link_does_not_drop_current_subscription(self):
        # MED identity finding: every link registers a disconnect callback. After gen-1 is
        # superseded, its callback may still arrive late. It must be bound to gen-1 rather than
        # setting gen-2's current disconnect event and making run() tear down a healthy stream.
        old = _FakeLink(frame_on_subscribe=True)
        healthy = _FakeLink(frame_on_subscribe=True)
        fallback = _FakeLink(connectable=False)
        factory = _Factory(links=[old, healthy, fallback])
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True, first_frame_timeout_s=0.5,
        )
        mgr._capture_requested = True

        self.assertTrue(await mgr._attempt_connect())
        old_disconnect = old.on_disconnect
        self.assertIsNotNone(old_disconnect)

        await mgr._teardown_link("supersede_gen_1")
        self.assertTrue(await mgr._attempt_connect())
        self.assertIs(mgr._link, healthy)
        self.assertEqual(mgr.state, CAPTURING)
        self.assertIn(protocol.AUDIO_CHAR, healthy.active_notify_cbs)

        runner = asyncio.ensure_future(mgr.run())
        try:
            await asyncio.sleep(0)  # park run() on gen-2's disconnect event
            old_disconnect()        # gen-1 reports its disconnect LATE
            await asyncio.sleep(0.05)

            # FAILS ON REVERT: the unbound callback sets gen-2's event, and run() disconnects
            # `healthy`, clearing its active notification and current ownership.
            self.assertIs(mgr._link, healthy)
            self.assertFalse(healthy.disconnected)
            self.assertEqual(mgr.state, CAPTURING)
            self.assertTrue(mgr.audio_subscribed)
            self.assertIn(protocol.AUDIO_CHAR, healthy.active_notify_cbs)
        finally:
            await mgr.stop()
            await asyncio.wait_for(runner, timeout=1.0)

    async def test_reconnect_after_watchdog_can_reach_capturing(self):
        # First link is silent (watchdog fires); a healthy link on the retry streams and
        # reaches capturing -- demonstrating the forced reconnect recovers.
        links = [_FakeLink(frame_on_subscribe=False), _FakeLink(frame_on_subscribe=True)]
        factory = _Factory(links=links)
        mgr = StandbyManager(
            self.conn, factory, standby_enabled=True, first_frame_timeout_s=0.01,
        )
        mgr._capture_requested = True

        first = await mgr._attempt_connect()
        self.assertFalse(first)
        self.assertEqual(mgr.state, OUT_OF_RANGE)

        second = await mgr._attempt_connect()   # the reconnect the run() loop would perform
        self.assertTrue(second)
        self.assertEqual(mgr.state, CAPTURING)
        self.assertTrue(mgr.audio_subscribed)


# -- Slice B additive seams: frame sink + rider announce -------------------------

class FrameSinkTest(StandbyTestBase):
    """The audio payload forwarding the device capture path rides on (Slice B, B1)."""

    async def test_frames_reach_the_sink_with_their_payload(self):
        link = _FakeLink(frame_on_subscribe=True)
        seen = []
        mgr = StandbyManager(
            self.conn, _Factory(links=[link]), standby_enabled=True,
            first_frame_timeout_s=0.5, now_fn=lambda: 2_000_000_000.0,
            frame_sink=seen.append,
        )
        mgr._capture_requested = True
        ok = await mgr._attempt_connect()

        self.assertTrue(ok)
        self.assertEqual(mgr.state, CAPTURING)
        # The subscribe-time frame, then a second one delivered on the live link.
        self.assertEqual(seen, [b"\x00\x00\x00FRAME"])
        link.emit_audio_frame(b"\x01\x00\x00SECOND")
        self.assertEqual(seen, [b"\x00\x00\x00FRAME", b"\x01\x00\x00SECOND"])

    async def test_no_sink_installed_is_not_an_error(self):
        """A warm link with no capture still delivers frames to the watchdog; they
        simply go nowhere else. This is the normal state between segments."""
        link = _FakeLink(frame_on_subscribe=True)
        mgr = StandbyManager(
            self.conn, _Factory(links=[link]), standby_enabled=True,
            first_frame_timeout_s=0.5, now_fn=lambda: 2_000_000_000.0,
        )
        mgr._capture_requested = True

        self.assertTrue(await mgr._attempt_connect())
        self.assertEqual(mgr.state, CAPTURING)

    async def test_sink_swap_takes_effect_without_resubscribing(self):
        """Segment rotation swaps the sink mid-attempt; the subscription is untouched."""
        link = _FakeLink(frame_on_subscribe=True)
        first, second = [], []
        mgr = StandbyManager(
            self.conn, _Factory(links=[link]), standby_enabled=True,
            first_frame_timeout_s=0.5, now_fn=lambda: 2_000_000_000.0,
            frame_sink=first.append,
        )
        mgr._capture_requested = True
        await mgr._attempt_connect()

        mgr.set_frame_sink(second.append)
        link.emit_audio_frame(b"\x02\x00\x00AFTER")

        self.assertEqual(first, [b"\x00\x00\x00FRAME"])
        self.assertEqual(second, [b"\x02\x00\x00AFTER"])
        self.assertEqual(link.started.count(protocol.AUDIO_CHAR), 1)  # no resubscribe

    async def test_raising_sink_does_not_break_the_watchdog(self):
        """A faulty writer must not present as a wedged characteristic. The watchdog
        event is set BEFORE the sink runs, so a raising sink still lets a real frame be
        recognised as a real frame and capture proceeds."""
        def _boom(_payload):
            raise RuntimeError("writer exploded")

        link = _FakeLink(frame_on_subscribe=True)
        mgr = StandbyManager(
            self.conn, _Factory(links=[link]), standby_enabled=True,
            first_frame_timeout_s=0.5, now_fn=lambda: 2_000_000_000.0,
            frame_sink=_boom,
        )
        mgr._capture_requested = True

        self.assertTrue(await mgr._attempt_connect())
        self.assertEqual(mgr.state, CAPTURING)
        self.assertEqual(_events(self.conn, standby._E_FIRST_FRAME_TIMEOUT), [])


class RiderAnnounceTest(StandbyTestBase):
    """The exactly-once [announce, lost] contract the drain/buttons/haptics ride on."""

    def _mgr(self, links, **kw):
        self.announced = []
        self.lost = 0

        def _lost():
            self.lost += 1

        return StandbyManager(
            self.conn, _Factory(links=links), standby_enabled=True,
            first_frame_timeout_s=0.05, now_fn=lambda: 2_000_000_000.0,
            on_client_announced=self.announced.append,
            on_client_lost=_lost,
            **kw,
        )

    async def test_idle_connect_announces_once_and_teardown_retires_it(self):
        link = _FakeLink()
        mgr = self._mgr([link])

        await mgr._attempt_connect()
        self.assertEqual(self.announced, [link])
        self.assertEqual(self.lost, 0)

        await mgr._teardown_link("ble_disconnect")
        self.assertEqual(self.lost, 1)
        # Idempotent: a second teardown owes nothing.
        await mgr._teardown_link("again")
        self.assertEqual(self.lost, 1)

    async def test_announce_happens_after_the_audio_subscribe(self):
        """Ordering is load-bearing (V1 finding B2): a rider that starts a storage READ
        before audio is primed saturates the link, the first frame never arrives, and the
        daemon settles into a connect/tear-down loop. Assert the subscribe is already
        recorded by the time the rider is handed the link."""
        link = _FakeLink(frame_on_subscribe=True)
        subscribed_at_announce = []
        mgr = self._mgr([link])
        mgr._on_client_announced = lambda lk: subscribed_at_announce.append(
            list(lk.started)
        )
        mgr._capture_requested = True

        self.assertTrue(await mgr._attempt_connect())
        self.assertEqual(subscribed_at_announce, [[protocol.AUDIO_CHAR]])

    async def test_failed_first_frame_never_announces(self):
        """The watchdog tore this connection down, so no rider ever saw it and none is
        owed a ``lost``."""
        link = _FakeLink(frame_on_subscribe=False)
        mgr = self._mgr([link])
        mgr._capture_requested = True

        self.assertFalse(await mgr._attempt_connect())
        self.assertEqual(self.announced, [])
        self.assertEqual(self.lost, 0)

    async def test_wedged_link_abandonment_retires_the_announcement(self):
        """_abandon_wedged_link bypasses _teardown_link entirely. A wedged link is
        exactly when riders must stop issuing GATT ops, so it owes its own ``lost``."""
        link = _FakeLink()
        mgr = self._mgr([link])
        await mgr._attempt_connect()
        self.assertEqual(self.announced, [link])

        await mgr._abandon_wedged_link(link, "test_wedge")
        self.assertEqual(self.lost, 1)
        self.assertEqual(mgr.state, OUT_OF_RANGE)

    async def test_stop_with_a_live_link_retires_the_announcement(self):
        """run() breaks out of the hold loop on stop WITHOUT tearing the link down, so
        stop() is the only place this can be retired."""
        link = _FakeLink()
        mgr = self._mgr([link])
        await mgr._attempt_connect()

        await mgr.stop()
        self.assertEqual(self.lost, 1)

    async def test_reconnect_announces_the_new_link_not_the_old(self):
        first, second = _FakeLink(), _FakeLink()
        mgr = self._mgr([first, second])

        await mgr._attempt_connect()
        await mgr._teardown_link("ble_disconnect")
        await mgr._attempt_connect()

        self.assertEqual(self.announced, [first, second])
        self.assertEqual(self.lost, 1)

    async def test_stop_and_restart_capture_keeps_the_link_and_the_announcement(self):
        """Ending capture leaves the link up for idle drains, and capture started again
        on it streams without the riders being told of a new link."""
        link = _FakeLink(frame_on_subscribe=True)
        frames = []
        mgr = self._mgr([link], frame_sink=frames.append)
        self.assertTrue(await mgr._attempt_connect())

        self.assertTrue(await mgr.request_capture())
        await mgr.stop_capture()
        self.assertEqual(link.stopped, [protocol.AUDIO_CHAR])
        self.assertFalse(mgr.audio_subscribed)
        self.assertTrue(mgr.connected)
        self.assertFalse(link.disconnected)

        frames.clear()
        self.assertTrue(await mgr.request_capture())
        self.assertEqual(mgr.state, CAPTURING)
        self.assertTrue(link.emit_audio_frame(b"\x01\x00\x00AGAIN"))
        self.assertEqual(frames, [b"\x00\x00\x00FRAME", b"\x01\x00\x00AGAIN"])
        self.assertEqual(link.started, [protocol.AUDIO_CHAR] * 2)
        self.assertEqual(self.announced, [link])
        self.assertEqual(self.lost, 0)

    async def test_drop_after_capture_stopped_reconnects_idle(self):
        """A link that drops once capture has ended comes back in standby: the new link is
        announced, and its audio is never subscribed."""
        first = _FakeLink(frame_on_subscribe=True)
        second = _FakeLink(frame_on_subscribe=True)
        mgr = self._mgr([first, second])
        task = asyncio.ensure_future(mgr.run())
        try:
            self.assertTrue(await _wait_until(lambda: self.announced == [first]))
            self.assertTrue(await mgr.request_capture())
            await mgr.stop_capture()

            first.on_disconnect()
            self.assertTrue(await _wait_until(lambda: self.announced == [first, second]))
            self.assertEqual(self.lost, 1)
            self.assertEqual(mgr.state, STANDBY)
            self.assertFalse(mgr.audio_subscribed)
            self.assertEqual(second.started, [])
        finally:
            await mgr.stop()
            await asyncio.wait_for(task, timeout=3.0)

    async def test_raising_disconnect_still_retires_the_announcement_once(self):
        link = _FakeLink()
        mgr = self._mgr([link])
        await mgr._attempt_connect()

        async def _boom():
            raise RuntimeError("link dropped during disconnect")

        link.disconnect = _boom
        await mgr._teardown_link("ble_disconnect")
        await mgr._teardown_link("again")
        self.assertEqual(self.announced, [link])
        self.assertEqual(self.lost, 1)
        self.assertEqual(mgr.state, OUT_OF_RANGE)

    async def test_raising_rider_does_not_break_the_link_loop(self):
        def _boom(_link):
            raise RuntimeError("rider exploded")

        link = _FakeLink()
        mgr = self._mgr([link])
        mgr._on_client_announced = _boom

        self.assertTrue(await mgr._attempt_connect())
        self.assertEqual(mgr.state, STANDBY)
        # Still counted as announced, so the pairing holds and ``lost`` still fires.
        await mgr._teardown_link("ble_disconnect")
        self.assertEqual(self.lost, 1)


if __name__ == "__main__":
    unittest.main()

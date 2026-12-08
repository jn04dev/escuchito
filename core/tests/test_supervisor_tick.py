"""Daemon timer-tick tests (plan task 18, Slice A unit 1).

The tick is where the two time-driven expiries are guaranteed to run as a PAIR.
``SessionEngine.sweep`` deliberately excludes ``live_state='waiting_source'`` because
``FailoverEngine`` owns failover expiry; that split is correct and it means a tick
calling only ``sweep`` leaves stale failover offers open forever. The regression test
below fails if ``expire_offers`` is dropped from the tick.

Stdlib unittest, no third-party deps.
"""
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from escuchito_core import commands, runtime, startup, supervisor
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.failover import GRACE_S_DEFAULT, FailoverEngine
from escuchito_core.pipeline.sessions import SessionEngine, Thresholds

BASE = datetime(2026, 7, 22, 9, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t = self.t + timedelta(seconds=seconds)
        return self


class RecordingController:
    """A CaptureController that records what it was asked to do."""

    def __init__(self):
        self.calls = []

    def pump_heartbeat(self):
        # Explicit no-op: the heartbeat pump is periodic infrastructure, not a
        # dispatched command, so it must NOT be recorded in ``calls`` (defined here
        # so __getattr__ does not turn it into a logged handler).
        pass

    def rotate_capture(self):
        # Explicit no-op for the same reason as pump_heartbeat: rotation is periodic
        # time-driven infrastructure, not a dispatched command. Returns None (nothing
        # rotated) so it never pollutes ``calls`` or the rotated_to assertions.
        return None

    def poll_device_events(self):
        # Same category again (Slice B): draining the device runtime's link-death queue
        # is periodic infrastructure, not a dispatched command. Returns an empty list so
        # it never pollutes ``calls`` or the links_died assertions. A test that cares
        # about device events supplies its own controller.
        return []

    def __getattr__(self, name):
        def handler(payload=None):
            self.calls.append((name, payload))

        return handler


class TickTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "state.db")
        self.conn = open_db(self.path)
        self.clock = FakeClock(BASE)
        self.sessions = SessionEngine(self.conn, self.clock, Thresholds())
        self.failover = FailoverEngine(
            self.conn, self.clock, session_engine=self.sessions
        )
        self.controller = RecordingController()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def tick(self):
        return supervisor.tick(
            self.conn, self.controller, self.sessions, self.failover
        )

    def test_tick_dispatches_pending_commands(self):
        commands.enqueue(self.conn, "start_capture", {"source": "mic"})
        result = self.tick()
        self.assertEqual(result.dispatched, 1)
        self.assertEqual(self.controller.calls, [("start_capture", {"source": "mic"})])

    def test_tick_reports_link_deaths(self):
        """Slice B: the tick is what turns a link death observed on the BLE thread into
        its DB transition. A tick that does not poll leaves deaths queued forever, so the
        session sits 'capturing' with no recorder and is never offered a continuation."""
        class _DyingController(RecordingController):
            def poll_device_events(self):
                return [7]

        self.controller = _DyingController()
        result = self.tick()

        self.assertEqual(result.links_died, [7])
        self.assertTrue(result.did_work)

    def test_tick_idle_closes_a_muted_session(self):
        self.sessions.start(source="mic")
        self.clock.advance(10)
        self.sessions.deliberate_stop()
        self.clock.advance(Thresholds().idle_close_s + 1)
        result = self.tick()
        self.assertEqual(len(result.idle_closed), 1)

    def test_tick_expires_a_stale_failover_offer(self):
        # THE PAIR REGRESSION. sweep() skips waiting_source by design, so if the tick
        # does not also call expire_offers the session hangs in waiting_source
        # forever and its meeting never publishes. Deleting the expire_offers call
        # from supervisor.tick fails this test.
        _, segment_id = self.sessions.start(source="omi")
        generation = self.failover.bind_capture_link(segment_id)
        self.assertIsNotNone(generation)
        self.clock.advance(30)
        session_id = self.failover.source_died(segment_id, generation)
        self.assertIsNotNone(session_id)

        row = self.conn.execute(
            "SELECT live_state FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertEqual(row["live_state"], "waiting_source")

        # a tick BEFORE the grace deadline must not close it
        result = self.tick()
        self.assertEqual(result.offers_expired, [])

        self.clock.advance(GRACE_S_DEFAULT + 1)
        result = self.tick()
        self.assertEqual(result.offers_expired, [session_id])
        row = self.conn.execute(
            "SELECT status, live_state FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertNotEqual(row["status"], "open")

    def test_sweep_alone_would_not_close_a_failover_offer(self):
        # Pins WHY the pair is needed rather than asserting it by assertion: sweep is
        # not merely incomplete here, it is required to leave waiting_source alone.
        _, segment_id = self.sessions.start(source="omi")
        generation = self.failover.bind_capture_link(segment_id)
        session_id = self.failover.source_died(segment_id, generation)
        self.clock.advance(GRACE_S_DEFAULT + 1)
        self.assertEqual(self.sessions.sweep(), [])
        self.assertEqual(self.failover.expire_offers(), [session_id])

    def test_dispatch_precedes_expiry_within_a_tick(self):
        # An accept sitting in the queue should win against its own deadline on the
        # same tick rather than lose a race to it.
        _, segment_id = self.sessions.start(source="omi")
        generation = self.failover.bind_capture_link(segment_id)
        session_id = self.failover.source_died(segment_id, generation)

        order = []
        real_expire = self.failover.expire_offers

        def spy_expire():
            order.append("expire")
            return real_expire()

        class OrderedController(RecordingController):
            def accept_failover(self_inner, payload=None):
                order.append("dispatch")

        self.failover.expire_offers = spy_expire
        commands.enqueue(self.conn, "accept_failover", {"segment_id": segment_id})
        self.clock.advance(GRACE_S_DEFAULT + 1)
        supervisor.tick(
            self.conn, OrderedController(), self.sessions, self.failover
        )
        self.assertEqual(order, ["dispatch", "expire"])
        self.assertIsNotNone(session_id)

    def test_tick_reports_rotation(self):
        # The controller's rotate_capture runs each tick; its returned new-segment id is
        # surfaced on the TickResult and counts as work.
        class RotatingController(RecordingController):
            def rotate_capture(self_inner):
                return 7

        result = supervisor.tick(
            self.conn, RotatingController(), self.sessions, self.failover
        )
        self.assertEqual(result.rotated_to, 7)
        self.assertTrue(result.did_work)

    def test_dispatch_precedes_rotation_within_a_tick(self):
        # A queued stop_capture must be dispatched BEFORE the rotation check, so a stop
        # drops the live source and a same-tick rotation finds nothing to roll.
        order = []

        class OrderedController(RecordingController):
            def stop_capture(self_inner, payload=None):
                order.append("dispatch")

            def rotate_capture(self_inner):
                order.append("rotate")
                return None

        commands.enqueue(self.conn, "stop_capture", None)
        supervisor.tick(self.conn, OrderedController(), self.sessions, self.failover)
        self.assertEqual(order, ["dispatch", "rotate"])


class RunLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = Paths(home=root / "state", transcripts_dir=root / "transcripts")
        self.paths.ensure_dirs()

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_loop_ticks_until_stopped_and_dispatches(self):
        stop = threading.Event()
        controller = RecordingController()
        with startup.role_startup(runtime.SUPERVISOR, self.paths) as state:
            commands.enqueue(state.conn, "start_capture", None)

            # stop after the first tick: the loop must terminate promptly rather than
            # wait out a full interval, which is what makes shutdown_for_update work.
            real_tick = supervisor.tick

            def tick_then_stop(*args, **kwargs):
                result = real_tick(*args, **kwargs)
                stop.set()
                return result

            supervisor.tick = tick_then_stop
            try:
                ticks = supervisor.run_loop(
                    state, controller, stop=stop, interval_s=0.01
                )
            finally:
                supervisor.tick = real_tick
        self.assertEqual(ticks, 1)
        self.assertEqual([name for name, _ in controller.calls], ["start_capture"])

    def test_run_loop_exits_immediately_if_already_stopped(self):
        stop = threading.Event()
        stop.set()
        with startup.role_startup(runtime.SUPERVISOR, self.paths) as state:
            self.assertEqual(
                supervisor.run_loop(
                    state, RecordingController(), stop=stop, interval_s=10.0
                ),
                0,
            )


if __name__ == "__main__":
    unittest.main()

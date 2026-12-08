"""Acting storage-pressure guard tests (FR-56 obligations 2 and 3).

Stdlib unittest only.  Every wall-clock boundary uses ``FakeClock``; no test sleeps
or reads a device.
"""
import json
import unittest
from pathlib import Path

from escuchito_core import supervisor
from escuchito_core.db import open_db
from escuchito_core.pipeline import storage_guard as guard


BASE = 1_774_252_800.0  # 2026-03-23T00:00:00Z; only differences matter


class FakeClock:
    def __init__(self, value=BASE):
        self.value = float(value)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += float(seconds)
        return self


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def event_payloads(conn, kind):
    return [
        json.loads(row["payload"])
        for row in conn.execute(
            "SELECT payload FROM events WHERE kind=? ORDER BY id", (kind,)
        )
    ]


class StorageGuardTests(unittest.TestCase):
    def setUp(self):
        self.conn = open_db(":memory:")
        self.clock = FakeClock()
        self.config = guard.GuardConfig(high_notice_repeat_s=60.0)
        self.engine = guard.StorageGuard(
            self.conn, clock=self.clock, config=self.config
        )
        set_meta(self.conn, guard.M_LAST_SEEN_AT, self.clock())

    def tearDown(self):
        self.conn.close()

    def set_storage(self, byte_fraction, files):
        set_meta(
            self.conn,
            guard.M_STORAGE_USED,
            round(byte_fraction * self.config.max_storage_bytes),
        )
        set_meta(self.conn, guard.M_STORAGE_FILES, files)

    def test_tier_engine_uses_both_byte_and_file_count_axes(self):
        cases = [
            (0.49, 19, guard.NORMAL),
            (0.50, 0, guard.ELEVATED),
            (0.70, 0, guard.HIGH),
            (0.85, 0, guard.CRITICAL),
            (0.95, 0, guard.EMERGENCY),
            (0.01, 20, guard.ELEVATED),
            (0.01, 30, guard.HIGH),
            (0.01, 40, guard.CRITICAL),
            (0.01, 46, guard.EMERGENCY),
        ]
        for byte_fraction, files, expected in cases:
            with self.subTest(
                byte_fraction=byte_fraction, files=files, expected=expected
            ):
                self.set_storage(byte_fraction, files)
                self.assertEqual(self.engine.tick().tier, expected)

    def test_count_wall_arrives_before_byte_wall_and_forces_audited_drain(self):
        self.set_storage(0.10, 30)

        result = self.engine.tick()

        self.assertEqual(result.tier, guard.HIGH)
        self.assertIsNotNone(result.sync_enqueued)
        command = self.conn.execute(
            "SELECT kind, payload, taken_at, done_at FROM commands WHERE id=?",
            (result.sync_enqueued,),
        ).fetchone()
        self.assertEqual(command["kind"], "sync_now")
        self.assertIsNone(command["taken_at"])
        self.assertIsNone(command["done_at"])
        payload = json.loads(command["payload"])
        self.assertEqual(payload["reason"], "storage_pressure")
        self.assertEqual(payload["target"]["file_count_below"], 20)

        events = event_payloads(self.conn, guard.E_PRESSURE)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["to"], guard.HIGH)
        self.assertTrue(events[0]["must_notify"])
        self.assertIn("en", events[0]["guidance"])
        self.assertIn("es", events[0]["guidance"])
        self.assertEqual(
            events[0]["guidance"]["notification"], "must_notify_repeated"
        )

    def test_guidance_notification_metadata_matches_which_tiers_actually_repeat(self):
        """The GUIDANCE table advertises repeat behaviour it does not implement.

        Nothing in production reads `notification`, so use cannot keep it honest; it is
        for a UI that does not exist yet. It disagreed with the emit path until
        2026-07-29, claiming CRITICAL and EMERGENCY fire once while only HIGH repeats,
        which is backwards in severity and would have silenced the two most urgent tiers
        in any consumer that trusted it. Bind the table to the tuple the emit path
        actually branches on, so the next divergence fails here instead of shipping.
        """
        for tier, entry in guard.GUIDANCE.items():
            repeats = entry["notification"] == "must_notify_repeated"
            self.assertEqual(
                repeats,
                tier in guard._REPEATING_TIERS,
                f"{tier} advertises notification={entry['notification']!r} but "
                f"{'does not repeat' if repeats else 'does repeat'} in the emit path",
            )

    def test_downward_tier_transitions_follow_a_drain_all_the_way_to_normal(self):
        observed = []
        for byte_fraction, files in [
            (0.96, 47),
            (0.86, 41),
            (0.71, 31),
            (0.51, 21),
            (0.10, 2),
        ]:
            self.set_storage(byte_fraction, files)
            observed.append(self.engine.tick().tier)
            self.clock.advance(1)

        self.assertEqual(
            observed,
            [
                guard.EMERGENCY,
                guard.CRITICAL,
                guard.HIGH,
                guard.ELEVATED,
                guard.NORMAL,
            ],
        )
        transitions = [
            (payload["from"], payload["to"])
            for payload in event_payloads(self.conn, guard.E_PRESSURE)
        ]
        self.assertEqual(
            transitions,
            [
                (None, guard.EMERGENCY),
                (guard.EMERGENCY, guard.CRITICAL),
                (guard.CRITICAL, guard.HIGH),
                (guard.HIGH, guard.ELEVATED),
                (guard.ELEVATED, guard.NORMAL),
            ],
        )
        # Gate 1 G. Falling observations are NOT evidence that a drain succeeded: a
        # power-cycle reformat (which this guard's own guidance warns destroys every
        # recording on the device) and the L8 all-zeros status read look exactly like
        # storage falling to nothing. The tier still follows the observations, because
        # that is what they measure -- but the drain timestamp is the drain layer's to
        # write, and nothing here reported one.
        self.assertIsNone(
            self.conn.execute(
                "SELECT value FROM meta WHERE key=?",
                (guard.M_LAST_DRAIN_OK_AT,),
            ).fetchone(),
            "an observed decrease must not stamp a drain nobody performed",
        )

    def test_only_the_drain_layer_can_report_a_drain(self):
        """The authoritative signal replaces the inference it used to stand in for."""
        # Two ticks with a real DECREASE between them, so the assertion below is about
        # the decrease rather than about a fresh store having no prior observation --
        # a single tick leaves `decreased` False and could not fail either way.
        self.set_storage(0.96, 47)
        self.engine.tick()
        self.clock.advance(1)
        self.set_storage(0.10, 2)
        self.engine.tick()
        self.assertIsNone(
            self.conn.execute(
                "SELECT value FROM meta WHERE key=?", (guard.M_LAST_DRAIN_OK_AT,)
            ).fetchone()
        )

        guard.record_drain_success(self.conn, clock=self.clock)

        self.assertEqual(
            float(
                self.conn.execute(
                    "SELECT value FROM meta WHERE key=?",
                    (guard.M_LAST_DRAIN_OK_AT,),
                ).fetchone()["value"]
            ),
            self.clock(),
        )

    def test_a_first_observation_that_is_already_bad_alarms_from_none(self):
        """The edge the emit-collapse rewrote (gate 3 L).

        Both the health and staleness emits were two verbatim payloads differing only in
        `from`; they are now one, with the unseen state seeded to the QUIET default. That
        must not swallow a first observation that is ALREADY bad, and `from` must still
        report None rather than the seeded value, because there really was no prior state.
        """
        # Nothing seen for days, and the very first tick observes it.
        set_meta(self.conn, guard.M_LAST_SEEN_AT, self.clock() - 5 * guard.DAY_S)
        self.set_storage(0.10, 2)

        result = self.engine.tick()

        self.assertNotEqual(result.staleness, guard.FRESH)
        stale = event_payloads(self.conn, guard.E_STALENESS)
        self.assertEqual(len(stale), 1, "a first observation that is stale must alarm")
        self.assertIsNone(stale[0]["from"])
        self.assertTrue(stale[0]["must_notify"])
        self.assertIn("en", stale[0]["guidance"])
        self.assertIn("es", stale[0]["guidance"])

    def test_a_first_observation_that_is_already_degraded_alarms_from_none(self):
        """The HEALTH half of the emit collapse, which the staleness test did not cover.

        Reviewer 5 killed the staleness mutation but not this one: restoring the
        pre-collapse `previous is not None and previous != current` left the suite green,
        so a daemon whose very first observation is a degraded device emitted no health
        alarm at all.
        """
        self.set_storage(0.10, 2)
        for _ in range(3):
            guard.record_storage_not_ready(self.conn, clock=self.clock)

        result = self.engine.tick()

        self.assertNotEqual(result.health, guard.HEALTHY)
        health = event_payloads(self.conn, guard.E_HEALTH)
        self.assertEqual(len(health), 1, "a first observation that is bad must alarm")
        self.assertIsNone(health[0]["from"])

    def test_a_first_observation_that_is_quiet_stays_silent(self):
        """The other half: seeding must not manufacture an alarm out of a clean start."""
        self.set_storage(0.10, 2)

        self.engine.tick()

        self.assertEqual(event_payloads(self.conn, guard.E_STALENESS), [])
        self.assertEqual(event_payloads(self.conn, guard.E_HEALTH), [])

    def test_pressure_enqueues_one_sync_not_one_per_tick(self):
        """Gate 1 C. Measured before the fix: 60 rows in 60 ticks, ~86,400 a day.

        One outstanding request already says "still under pressure"; a second adds
        nothing the first will not do, and nothing prunes the commands table.
        """
        self.set_storage(0.71, 31)
        first = self.engine.tick().sync_enqueued
        self.assertIsNotNone(first)

        for _ in range(59):
            self.clock.advance(1)
            self.assertIsNone(
                self.engine.tick().sync_enqueued,
                "a sync_now is already pending; the guard must not queue another",
            )

        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM commands WHERE kind='sync_now'"
            ).fetchone()[0],
            1,
        )

        # Once the outstanding request is finished AND the cooldown has passed, renewed
        # pressure may ask again. Both conditions matter and the loop above already spent
        # the cooldown, so this asserts the queue half.
        self.conn.execute(
            "UPDATE commands SET done_at=?, result='ok' WHERE id=?",
            ("2026-07-28T00:00:00+00:00", first),
        )
        self.clock.advance(1)
        self.assertIsNotNone(self.engine.tick().sync_enqueued)

    def test_finishing_the_row_does_not_by_itself_licence_another_drain(self):
        """The half the queue predicate cannot express, and the live defect it hid.

        `sync_now` only STARTS a drain -- it returns in milliseconds while the drain runs
        for minutes -- and `supervisor.tick` dispatches in the SAME pass that enqueues, so
        `done_at IS NULL` is false again one second later. The dedup window was therefore
        zero ticks in production, and the test above passes only because it never
        dispatches. Assert on a FINISHED row, which is the state every real tick sees.
        """
        self.set_storage(0.71, 31)
        first = self.engine.tick().sync_enqueued
        self.assertIsNotNone(first)

        # Exactly what dispatch does, one second later.
        self.conn.execute(
            "UPDATE commands SET done_at=?, result='ok' WHERE id=?",
            ("2026-07-28T00:00:00+00:00", first),
        )
        self.clock.advance(1)

        self.assertIsNone(
            self.engine.tick().sync_enqueued,
            "the drain this row started is still running; asking again cannot help",
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM commands WHERE kind='sync_now'"
            ).fetchone()[0],
            1,
        )

    def test_the_cooldown_expires_so_a_failed_drain_is_retried(self):
        """The cooldown must not become a latch. If the drain never started, the guard has
        to ask again -- pressure is still rising and nothing else will trigger it."""
        self.set_storage(0.71, 31)
        first = self.engine.tick().sync_enqueued
        self.conn.execute(
            "UPDATE commands SET done_at=?, result='error: no BLE runtime' WHERE id=?",
            ("2026-07-28T00:00:00+00:00", first),
        )

        self.clock.advance(guard.GuardConfig().sync_request_repeat_s)

        self.assertIsNotNone(
            self.engine.tick().sync_enqueued,
            "past the cooldown a still-pressured device must be asked again",
        )

    def test_a_backwards_clock_step_does_not_latch_the_cooldown_forever(self):
        """An NTP step or an RTC correction moving the clock BACK leaves a future-dated
        request stamp. `now - last` is then negative, and a naive `< repeat_s` test would
        read that as 'requested recently' for as long as the skew lasts -- disabling
        pressure drains on the one device whose clock is known to skew (the CV1's RTC)."""
        self.set_storage(0.71, 31)
        first = self.engine.tick().sync_enqueued
        self.conn.execute(
            "UPDATE commands SET done_at=?, result='ok' WHERE id=?",
            ("2026-07-28T00:00:00+00:00", first),
        )

        self.clock.advance(-3600)  # the stamp is now an hour in the future

        self.assertIsNotNone(
            self.engine.tick().sync_enqueued,
            "a future-dated stamp must read as 'not recent', never as a permanent block",
        )

    def test_high_tier_repeats_must_notification_but_not_before_interval(self):
        self.set_storage(0.71, 0)
        self.engine.tick()
        self.clock.advance(59)
        self.engine.tick()
        self.assertEqual(len(event_payloads(self.conn, guard.E_PRESSURE)), 1)

        self.clock.advance(1)
        self.engine.tick()
        events = event_payloads(self.conn, guard.E_PRESSURE)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["type"], "reminder")
        self.assertTrue(events[-1]["must_notify"])

    def test_staleness_is_strictly_past_24h_then_escalates_daily_past_48h(self):
        self.set_storage(0.10, 1)
        baseline = self.engine.tick()
        self.assertEqual(baseline.staleness, guard.FRESH)

        self.clock.advance(guard.DAY_S)
        at_24h = self.engine.tick()
        self.assertEqual(at_24h.staleness, guard.FRESH)
        self.assertEqual(event_payloads(self.conn, guard.E_STALENESS), [])

        self.clock.advance(0.001)
        past_24h = self.engine.tick()
        self.assertEqual(past_24h.staleness, guard.NOTICE)

        self.clock.advance(guard.DAY_S)
        past_48h = self.engine.tick()
        self.assertEqual(past_48h.staleness, "escalating:1")
        self.assertGreater(past_48h.projected_fill_percent, 90.0)
        self.assertGreater(past_48h.projected_file_count, 97.0)

        # The first daily escalation covers (48h, 72h]; the next starts past 72h.
        self.clock.advance(guard.DAY_S + 0.001)
        day_two = self.engine.tick()
        self.assertEqual(day_two.staleness, "escalating:2")
        stale_events = event_payloads(self.conn, guard.E_STALENESS)
        self.assertEqual(
            [event["to"] for event in stale_events],
            [guard.NOTICE, "escalating:1", "escalating:2"],
        )
        projected = stale_events[-1]
        self.assertIn("projected_fill_percent", projected)
        self.assertIn("projected_file_count", projected)
        self.assertTrue(projected["projection_assumes_worn"])

    def test_recent_connection_does_not_hide_a_stale_successful_drain(self):
        self.set_storage(0.10, 2)
        set_meta(self.conn, guard.M_LAST_DRAIN_OK_AT, self.clock() - guard.DAY_S - 1)

        result = self.engine.tick()

        self.assertEqual(result.staleness, guard.NOTICE)
        event = event_payloads(self.conn, guard.E_STALENESS)[0]
        self.assertIn("undrained", event["reasons"])

    def test_a_blocked_drain_says_so_in_the_log_not_only_in_the_row(self):
        """The last place a capture command reached a terminal state in total silence.

        `_suppress_pending_sync` stamps `done_at` and a `blocked:` result directly, so the
        row never reaches `supervisor.dispatch_capture_commands` and never got that loop's
        per-command line. That is the 2026-07-29 shape exactly -- an outcome existing only
        in a database column -- and it sits at the TOP of the ladder, on the wedged branch,
        where an operator waiting for a drain most needs to know it is not being attempted.
        """
        self.set_storage(0.75, 32)
        first = self.engine.tick()
        self.assertIsNotNone(first.sync_enqueued)
        guard.latch_command_timeout(self.conn, "DELETE", clock=self.clock)

        with self.assertLogs(guard.log.name, level="WARNING") as logs:
            degraded = self.engine.tick()

        self.assertEqual(degraded.suppressed_sync_ids, (first.sync_enqueued,))
        line = "\n".join(logs.output)
        self.assertIn(str(first.sync_enqueued), line, "the id, so the row can be found")
        self.assertIn("degraded", line, "and WHY it was blocked")

    def test_one_timeout_latches_degraded_and_never_retries(self):
        self.set_storage(0.75, 32)
        first = self.engine.tick()
        self.assertIsNotNone(first.sync_enqueued)

        guard.latch_command_timeout(
            self.conn, "DELETE", clock=self.clock
        )
        degraded = self.engine.tick()
        again = self.engine.tick()

        self.assertEqual(degraded.health, guard.DEGRADED)
        self.assertTrue(degraded.degraded)
        self.assertIsNone(degraded.sync_enqueued)
        self.assertEqual(degraded.suppressed_sync_ids, (first.sync_enqueued,))
        self.assertIsNone(again.sync_enqueued)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM commands WHERE kind='sync_now'"
            ).fetchone()[0],
            1,
        )
        command = self.conn.execute(
            "SELECT taken_by, done_at, result FROM commands WHERE id=?",
            (first.sync_enqueued,),
        ).fetchone()
        self.assertEqual(command["taken_by"], "storage_guard")
        self.assertIsNotNone(command["done_at"])
        self.assertIn("no device retry attempted", command["result"])
        health_event = event_payloads(self.conn, guard.E_HEALTH)[0]
        self.assertFalse(health_event["retry_allowed"])
        self.assertNotIn("success", command["result"].lower())

    def test_wedged_is_terminal_not_success_and_never_enqueues_or_retries(self):
        self.set_storage(0.995, 99)
        for _ in range(self.config.storage_not_ready_persistent_count):
            guard.record_storage_not_ready(self.conn, clock=self.clock)

        result = self.engine.tick()
        again = self.engine.tick()

        self.assertEqual(result.tier, guard.WEDGED)
        self.assertEqual(result.health, guard.WEDGED)
        self.assertTrue(result.terminal)
        self.assertIsNone(result.sync_enqueued)
        self.assertIsNone(again.sync_enqueued)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0], 0
        )
        persisted = self.conn.execute(
            "SELECT value FROM meta WHERE key=?", (guard.M_PRESSURE_TIER,)
        ).fetchone()["value"]
        self.assertEqual(persisted, guard.WEDGED)
        pressure = event_payloads(self.conn, guard.E_PRESSURE)[0]
        self.assertTrue(pressure["terminal"])
        self.assertFalse(pressure["sync_succeeded"])
        self.assertIn("DO NOT POWER CYCLE", pressure["guidance"]["en"])
        self.assertIn("NO APAGUES NI REINICIES", pressure["guidance"]["es"])

    def test_wedged_keeps_renotifying_because_its_instruction_must_survive_dismissal(self):
        """The severity inversion at the top of the ladder, fixed 2026-07-29.

        WEDGED was absent from `_REPEATING_TIERS` while EMERGENCY -- one rank LESS severe --
        was in it, so the terminal, unrepairable, DO-NOT-POWER-CYCLE state fired once on
        transition and then went silent for as long as it lasted. Concretely: the device
        wedges at 03:00, one notice fires and is dismissed or slept through, nothing re-fires
        for eight hours, and a morning power-cycle reformats full storage and destroys every
        recording (L10, the 2026-07-14 mechanism).

        This is the BEHAVIOURAL assertion. The metadata test next to it only proves the
        GUIDANCE table and the tuple agree with each other, which stayed true throughout the
        period when both were wrong.
        """
        self.set_storage(0.995, 99)
        for _ in range(self.config.storage_not_ready_persistent_count):
            guard.record_storage_not_ready(self.conn, clock=self.clock)

        first = self.engine.tick()
        self.assertEqual(first.tier, guard.WEDGED)
        self.assertEqual(len(event_payloads(self.conn, guard.E_PRESSURE)), 1)

        # Not before the interval: a terminal state must nag, not spam.
        self.clock.advance(59)
        self.engine.tick()
        self.assertEqual(len(event_payloads(self.conn, guard.E_PRESSURE)), 1)

        self.clock.advance(1)
        self.engine.tick()
        events = event_payloads(self.conn, guard.E_PRESSURE)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["type"], "reminder")
        self.assertTrue(events[-1]["must_notify"])
        self.assertTrue(events[-1]["terminal"])
        self.assertIn("DO NOT POWER CYCLE", events[-1]["guidance"]["en"])

    def test_persistent_not_ready_is_terminal_only_when_also_near_full(self):
        self.set_storage(0.80, 35)
        for _ in range(self.config.storage_not_ready_persistent_count):
            guard.record_storage_not_ready(self.conn, clock=self.clock)

        result = self.engine.tick()

        self.assertEqual(result.tier, guard.HIGH)
        self.assertEqual(result.health, guard.DEGRADED)
        self.assertFalse(result.terminal)
        self.assertIsNotNone(result.sync_enqueued)


class _NoDeviceController:
    def rotate_capture(self):
        return None

    def poll_device_events(self):
        return []

    def __getattr__(self, _name):
        return lambda _payload=None: None


class _Expiry:
    def __init__(self, method_name):
        setattr(self, method_name, lambda: [])


class _CountingMonitor:
    def __init__(self):
        self.calls = 0

    def tick(self):
        self.calls += 1
        return guard.GuardResult(
            tier=guard.UNKNOWN,
            measured_tier=guard.UNKNOWN,
            previous_tier=None,
            health=guard.HEALTHY,
            staleness=guard.FRESH,
        )


class SupervisorWiringTests(unittest.TestCase):
    def test_sustained_pressure_asks_for_ONE_drain_across_sixty_dispatching_ticks(self):
        """THE TEST WHOSE ABSENCE LET THE CHURN LIVE, and the reason it has to run the
        real ``supervisor.tick`` rather than the guard alone.

        ``test_pressure_enqueues_one_sync_not_one_per_tick`` asserts this property and
        passes, but it never dispatches, so it holds the `sync_now` row open forever and
        the queue-based dedup looks sufficient. Production runs the guard and
        ``dispatch_capture_commands`` in the SAME tick: the row is finalized within
        milliseconds, `done_at IS NULL` is false one second later, and the guard asked
        again every single tick. 60 rows in 60 ticks, ~86,400 a day, plus 2-3 log lines a
        second once every outcome was logged -- which is how it was finally noticed.

        Asserting through the dispatcher is the whole point: the projection the old test
        looked at (an unfinished row) is exactly the one dispatch discards.
        """
        conn = open_db(":memory:")
        clock = FakeClock()
        config = guard.GuardConfig()
        set_meta(conn, guard.M_LAST_SEEN_AT, clock())
        set_meta(
            conn, guard.M_STORAGE_USED, round(0.71 * config.max_storage_bytes)
        )
        set_meta(conn, guard.M_STORAGE_FILES, 31)
        controller = _NoDeviceController()
        monitor = guard.StorageGuard(conn, clock=clock, config=config)
        try:
            for _ in range(60):
                supervisor.tick(
                    conn,
                    controller,
                    _Expiry("sweep"),
                    _Expiry("expire_offers"),
                    storage_monitor=monitor,
                )
                clock.advance(1)

            rows = conn.execute(
                "SELECT COUNT(*) FROM commands WHERE kind='sync_now'"
            ).fetchone()[0]
            finished = conn.execute(
                "SELECT COUNT(*) FROM commands "
                "WHERE kind='sync_now' AND done_at IS NOT NULL"
            ).fetchone()[0]
        finally:
            conn.close()

        self.assertEqual(rows, 1, "one drain request per cooldown, not one per tick")
        self.assertEqual(
            finished, 1, "and it WAS dispatched -- the state the old test never reached"
        )

    def test_tick_calls_and_reports_guard_once_without_a_device_path(self):
        conn = open_db(":memory:")
        monitor = _CountingMonitor()
        try:
            result = supervisor.tick(
                conn,
                _NoDeviceController(),
                _Expiry("sweep"),
                _Expiry("expire_offers"),
                storage_monitor=monitor,
            )
        finally:
            conn.close()

        self.assertEqual(monitor.calls, 1)
        self.assertIsNotNone(result.storage_guard)
        self.assertEqual(result.storage_guard.tier, guard.UNKNOWN)

    def test_guard_runs_before_a_wedged_device_path_can_abort_the_tick(self):
        conn = open_db(":memory:")
        monitor = _CountingMonitor()

        class WedgedController(_NoDeviceController):
            def rotate_capture(self):
                raise RuntimeError("device path wedged")

        try:
            with self.assertRaisesRegex(RuntimeError, "device path wedged"):
                supervisor.tick(
                    conn,
                    WedgedController(),
                    _Expiry("sweep"),
                    _Expiry("expire_offers"),
                    storage_monitor=monitor,
                )
        finally:
            conn.close()

        self.assertEqual(monitor.calls, 1)

    def test_critical_guard_drain_dispatches_before_older_commands(self):
        conn = open_db(":memory:")
        clock = FakeClock()
        set_meta(conn, guard.M_LAST_SEEN_AT, clock())
        set_meta(
            conn,
            guard.M_STORAGE_USED,
            round(0.86 * guard.MAX_STORAGE_BYTES),
        )
        set_meta(conn, guard.M_STORAGE_FILES, 0)
        conn.execute(
            "INSERT INTO commands (kind, payload, created_at) VALUES (?,?,?)",
            ("stop_capture", None, "older"),
        )
        calls = []

        class RecordingController(_NoDeviceController):
            def sync_now(self, payload=None):
                calls.append(("sync_now", payload))

            def stop_capture(self, payload=None):
                calls.append(("stop_capture", payload))

        try:
            result = supervisor.tick(
                conn,
                RecordingController(),
                _Expiry("sweep"),
                _Expiry("expire_offers"),
                storage_monitor=guard.StorageGuard(conn, clock=clock),
            )
        finally:
            conn.close()

        self.assertEqual(result.storage_guard.tier, guard.CRITICAL)
        self.assertEqual([name for name, _payload in calls], ["sync_now", "stop_capture"])


if __name__ == "__main__":
    unittest.main()


class MetaKeyContractTests(unittest.TestCase):
    """Gate 3 F. The three observation keys are a contract between two modules that
    cannot import each other: device_runtime writes them and pulls the BLE stack;
    storage_guard reads them and is deliberately database-only, because its job is to
    keep alarming when BLE is down. They were string literals declared independently in
    both files, so renaming either side would have left the guard reading rows nobody
    writes -- it would find no observations, report NORMAL, and never alarm again. No
    test could catch it while each suite defined its own copies."""

    def test_the_writer_and_the_reader_share_one_declaration(self):
        from escuchito_core.capture import device_meta, device_runtime

        for name in ("M_STORAGE_USED", "M_STORAGE_FILES", "M_LAST_SEEN_AT"):
            with self.subTest(key=name):
                self.assertIs(getattr(device_runtime, name), getattr(device_meta, name))
                self.assertIs(getattr(guard, name), getattr(device_meta, name))

    def test_the_guard_does_not_import_the_ble_stack(self):
        """The database-only property is what makes the guard work when BLE is wedged.

        Run in a SUBPROCESS: checking it in-process would mean purging
        ``sys.modules``, which swaps the module objects every other test in this session
        already holds references to -- it broke the identity assertion above when I
        first wrote it that way.
        """
        import subprocess
        import sys

        probe = (
            "import sys; import escuchito_core.pipeline.storage_guard; "
            "print('escuchito_core.capture.standby' in sys.modules)"
        )
        out = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            out.stdout.strip(),
            "False",
            "importing the guard must not drag in the BLE chain",
        )

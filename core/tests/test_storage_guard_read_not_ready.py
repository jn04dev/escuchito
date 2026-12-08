"""Repeated READ refusals reach the storage guard (D69, round 1's DQ-2).

The firmware answers LIST from a copy it made at start-up (sd_card.c:2247-2260) while every
READ queues behind the SD worker. So a pendant whose SD worker never comes free (the L10
wedge: a full LittleFS stalls it at boot) can keep answering LIST while refusing every READ
with STORAGE_NOT_READY. Until now only a LIST refusal reached the guard, so that state
looked like a quiet device.

The ruling (D69, 2026-10-14): READ refusals are their own signal, cleared by a published
file like the LIST one; health is DEGRADED at 5 in a row (with the 90 s wait between
READs, about 7.5 minutes, past any measured start-up scan), with READ guidance; WEDGED only
when storage is also near full, the L10 signature.
"""
import unittest

from escuchito_core.capture.device_sync.storage_sync import ReadNotReadyError
from escuchito_core.db import open_db
from escuchito_core.pipeline import storage_guard as guard

from tests.test_device_sync import _Base, FakeSync
from tests.test_storage_guard import FakeClock, event_payloads, set_meta


READ_REFUSALS_FOR_DEGRADED = 5


class ReadNotReadyGuardTest(unittest.TestCase):
    def setUp(self):
        self.conn = open_db(":memory:")
        self.clock = FakeClock()
        self.config = guard.GuardConfig()
        self.engine = guard.StorageGuard(self.conn, clock=self.clock, config=self.config)
        set_meta(self.conn, guard.M_LAST_SEEN_AT, self.clock())

    def tearDown(self):
        self.conn.close()

    def set_storage(self, byte_fraction, files):
        set_meta(self.conn, guard.M_STORAGE_USED,
                 round(byte_fraction * self.config.max_storage_bytes))
        set_meta(self.conn, guard.M_STORAGE_FILES, files)

    def read_refused(self, times):
        for _ in range(times):
            guard.record_storage_not_ready(self.conn, operation="READ", clock=self.clock)

    def test_four_read_refusals_are_still_a_start_up_scan(self):
        """Three is the LIST threshold; READ refusals are counted on their own, to five."""
        self.set_storage(0.10, 2)
        self.read_refused(READ_REFUSALS_FOR_DEGRADED - 1)

        result = self.engine.tick()

        self.assertEqual(result.health, guard.HEALTHY)
        self.assertEqual(event_payloads(self.conn, guard.E_HEALTH), [])

    def test_five_read_refusals_in_a_row_degrade_with_read_guidance(self):
        self.set_storage(0.80, 35)
        self.read_refused(READ_REFUSALS_FOR_DEGRADED)

        result = self.engine.tick()

        self.assertEqual(result.tier, guard.HIGH)
        self.assertEqual(result.health, guard.DEGRADED)
        self.assertFalse(result.terminal)
        self.assertIsNotNone(result.sync_enqueued, "a degraded, not-full device still drains")
        health = event_payloads(self.conn, guard.E_HEALTH)
        self.assertEqual(len(health), 1)
        self.assertEqual(health[0]["to"], guard.DEGRADED)
        degraded = health[0]["guidance"]["degraded"]
        self.assertTrue(degraded["en"].startswith("READ has repeatedly returned STORAGE_NOT_READY"),
                        degraded)
        self.assertTrue(degraded["es"].startswith("READ ha devuelto STORAGE_NOT_READY"), degraded)
        self.assertNotIn("LIST", degraded["en"])

    def test_read_refusals_reach_wedged_only_when_storage_is_also_near_full(self):
        """The L10 signature: a full card whose SD worker never comes free."""
        self.set_storage(0.995, 99)
        self.read_refused(READ_REFUSALS_FOR_DEGRADED)

        result = self.engine.tick()

        self.assertEqual(result.health, guard.WEDGED)
        self.assertEqual(result.tier, guard.WEDGED)
        self.assertTrue(result.terminal)
        self.assertIsNone(result.sync_enqueued)

    def test_a_published_file_clears_the_read_refusals(self):
        self.set_storage(0.10, 2)
        self.read_refused(READ_REFUSALS_FOR_DEGRADED - 1)
        guard.record_drain_success(self.conn, clock=self.clock)
        self.read_refused(1)

        self.assertEqual(self.engine.tick().health, guard.HEALTHY)

    def test_read_and_list_refusals_do_not_add_up(self):
        """Two LIST and four READ refusals are neither signal's threshold."""
        self.set_storage(0.10, 2)
        guard.record_storage_not_ready(self.conn, clock=self.clock)
        guard.record_storage_not_ready(self.conn, operation="LIST", clock=self.clock)
        self.read_refused(READ_REFUSALS_FOR_DEGRADED - 1)

        self.assertEqual(self.engine.tick().health, guard.HEALTHY)


class ReadNotReadyDrainTest(_Base):
    """Seam: the orchestrator's drain, over a pendant that answers LIST but refuses READ."""

    async def test_every_refused_read_reaches_the_guard_and_a_publish_clears_it(self):
        refusing = True

        def refuse_every_read(entry):
            if refusing:
                raise ReadNotReadyError(entry.file_ts, 0, entry.size)

        fake = FakeSync([(1_792_001_566, 737_000, True)], on_pull=refuse_every_read)
        orch = self._make_orch(fake)
        set_meta(self.conn, guard.M_STORAGE_USED, 737_000)
        set_meta(self.conn, guard.M_STORAGE_FILES, 1)
        engine = guard.StorageGuard(self.conn, clock=FakeClock())

        await self._connect(orch)                      # refusal 1
        for _ in range(READ_REFUSALS_FOR_DEGRADED - 1):
            orch._reads_held_until = 0.0               # each wait is over
            await orch.manual_drain()                  # refusals 2 to 5
        self.assertEqual(orch.sync_state, "preparing")
        self.assertEqual(engine.tick().health, guard.DEGRADED)

        refusing = False                               # the SD worker comes free
        orch._reads_held_until = 0.0
        await orch.manual_drain()
        self.assertEqual(len(self._sessions()), 1)
        self.assertEqual(engine.tick().health, guard.HEALTHY)


if __name__ == "__main__":
    unittest.main()

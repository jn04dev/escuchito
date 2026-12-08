"""The `status` push carries the storage guard's three states (plan T0-2, rows W1 to W8).

The guard writes the pressure tier, the storage health and the staleness to `meta` on
every supervisor tick. The front end shows the warnings from the `event` push, which
fires on a change only, so after a restart a warning stays silent until the state
changes again unless `status` carries the state itself. Each test here runs the real
guard over the app's own store and reads `status`, so the value shown is the one the
guard wrote, never one the test placed. No Bluetooth.
"""
import json
import unittest

from escuchito_core.pipeline import storage_guard as guard

from tests import test_app_service as app_tests


BASE = 1_774_252_800.0  # 2026-03-23T00:00:00Z; the guard's clock, only differences matter
HOUR = 3600.0


class StatusStorageTests(unittest.TestCase):
    make_app = app_tests.AppServiceTests.make_app

    def setUp(self):
        self.app = self.make_app()

    def _tick(self, *, files=None, used_fraction=None, seen_hours_ago=0.0, signals=None):
        conn = self.app._conn()
        try:
            rows = {guard.M_LAST_SEEN_AT: BASE - seen_hours_ago * HOUR}
            if files is not None:
                rows[guard.M_STORAGE_FILES] = files
            if used_fraction is not None:
                rows[guard.M_STORAGE_USED] = round(used_fraction * guard.GuardConfig().max_storage_bytes)
            if signals is not None:
                rows[guard.M_WEDGE_SUSPECT] = json.dumps({"signals": signals})
            conn.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                             [(key, str(value)) for key, value in rows.items()])
            guard.StorageGuard(conn, clock=lambda: BASE).tick()
        finally:
            conn.close()
        return self.app._snapshot()["device"]

    def _tier(self, expected, **readings):
        self.assertEqual(self._tick(**readings)["storage_pressure_tier"], expected)

    def test_a_fresh_store_carries_all_three_as_null(self):
        device = self.app._snapshot()["device"]
        self.assertIn("storage_pressure_tier", device)
        self.assertIn("storage_health", device)
        self.assertIn("storage_staleness", device)
        self.assertIsNone(device["storage_pressure_tier"])
        self.assertIsNone(device["storage_health"])
        self.assertIsNone(device["storage_staleness"])

    # One test per tier the guard writes.
    def test_tier_unknown_with_no_storage_reading(self):
        self._tier("unknown")

    def test_tier_normal(self):
        self._tier("normal", files=19, used_fraction=0.10)

    def test_tier_elevated(self):
        self._tier("elevated", files=20)

    def test_tier_high(self):
        self._tier("high", files=30)

    def test_tier_critical(self):
        self._tier("critical", used_fraction=0.85)

    def test_tier_emergency(self):
        self._tier("emergency", files=46)

    def test_tier_wedged(self):
        self._tier("wedged", files=99, signals={"storage_not_ready": {"count": 3}})

    # One test per storage health the guard writes.
    def test_health_healthy(self):
        self.assertEqual(self._tick(files=5)["storage_health"], "healthy")

    def test_health_degraded(self):
        device = self._tick(files=5, signals={"command_timeout": {"count": 1}})
        self.assertEqual(device["storage_health"], "degraded")

    def test_health_wedged(self):
        device = self._tick(files=99, signals={"storage_not_ready": {"count": 3}})
        self.assertEqual(device["storage_health"], "wedged")

    # One test per staleness the guard writes: fresh, notice, and escalating by the day.
    def test_staleness_fresh(self):
        self.assertEqual(self._tick(files=5, seen_hours_ago=1)["storage_staleness"], "fresh")

    def test_staleness_notice(self):
        self.assertEqual(self._tick(files=5, seen_hours_ago=25)["storage_staleness"], "notice")

    def test_staleness_escalating_on_the_first_day(self):
        self.assertEqual(self._tick(files=5, seen_hours_ago=49)["storage_staleness"], "escalating:1")

    def test_staleness_escalating_on_the_second_day(self):
        self.assertEqual(self._tick(files=5, seen_hours_ago=73)["storage_staleness"], "escalating:2")

    def test_the_three_hold_with_no_device_claimed(self):
        # The guard runs on every supervisor tick with or without a claim (Appendix A,
        # Profile S), so the warning it raised is shown whether or not a pendant is paired.
        device = self._tick(files=30, seen_hours_ago=25)
        self.assertFalse(device["claimed"])
        self.assertEqual((device["storage_pressure_tier"], device["storage_health"],
                          device["storage_staleness"]), ("high", "healthy", "notice"))


if __name__ == "__main__":
    unittest.main()

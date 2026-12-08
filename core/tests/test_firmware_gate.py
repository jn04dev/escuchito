"""Firmware gate before any storage command (two-device goal item 4; Hub plan R1, R5).

Storage commands (LIST, READ, DELETE, STOP) go only to a pendant whose firmware string
is exactly ``3.0.19`` and whose model is ``Omi CV 1``. Any other pendant is refused with
a logged reason before a single storage command is written. Paired-Omi reports exactly
those strings, so its drain must be unaffected: that is the first test below.

Driven through ``SyncOrchestrator`` with the same FakeSync the drain tests use; no BLE.
"""
import asyncio
import json
import time
import unittest
from dataclasses import replace

from escuchito_core.capture.device_sync.manifest import marker_path_for, write_pending_marker
from escuchito_core.capture.device_sync.storage_sync import PullStalledError
from escuchito_core.capture.source import DeviceInfo

from tests.test_device_sync import CLIENT, FakeSync, _Base


def _paired_omi() -> DeviceInfo:
    # Supported Omi CV 1 identity.
    return DeviceInfo(
        name="Omi", address="paired-omi-local-uuid", codec_id=21, codec_name="opus-fs320",
        firmware_revision="3.0.19", hardware_revision="5.0", model_number="Omi CV 1",
    )


class FirmwareGateTest(_Base):
    async def test_paired_omi_on_3_0_19_still_drains(self):
        fake = FakeSync([(1_780_000_000, 880, True)])
        orch = self._make_orch(fake)
        await self._connect(orch, device=_paired_omi())
        self.assertEqual(fake.pulled_ts, [1_780_000_000])
        self.assertEqual(orch.sync_state, "idle")
        self.assertIsNone(orch.sync_error)

    async def _assert_refused(self, device, needle, code="firmware_refused"):
        fake = FakeSync([(1_780_000_000, 880, True)])
        orch = self._make_orch(fake)
        with self.assertLogs("escuchito_core", level="WARNING") as logs:
            await self._connect(orch, device=device)
            await orch.request_drain("manual")
        self.assertEqual(fake.list_calls, 0)        # no LIST, so no READ or DELETE either
        self.assertEqual(fake.pulled_ts, [])
        self.assertEqual(fake.stop_called, 0)
        self.assertEqual(orch.sync_state, "unsupported")
        self.assertEqual(orch.sync_error, code)
        self.assertTrue(any(needle in line for line in logs.output), logs.output)

    async def test_newer_firmware_gets_no_storage_command(self):
        await self._assert_refused(replace(_paired_omi(), firmware_revision="3.0.20"), "3.0.20")

    async def test_unreported_firmware_gets_no_storage_command(self):
        # Refused all the same, under its own code: the reading failed, not the firmware
        # (M2DFG2CR-01). The next connection reads it again.
        await self._assert_refused(replace(_paired_omi(), firmware_revision=None), "firmware",
                                   "identity_unread")

    async def test_other_model_gets_no_storage_command(self):
        await self._assert_refused(replace(_paired_omi(), model_number="Omi DevKit 2"), "Omi DevKit 2")

    async def test_unreported_model_gets_no_storage_command(self):
        await self._assert_refused(replace(_paired_omi(), model_number=None), "model",
                                   "identity_unread")

    async def test_a_wrong_firmware_with_no_model_read_is_still_the_wrong_firmware(self):
        await self._assert_refused(replace(_paired_omi(), firmware_revision="3.0.21", model_number=None),
                                   "3.0.21")

    async def test_reconcile_sends_no_list_to_a_refused_device(self):
        # A pending marker makes reconcile need an authoritative LIST, which is exactly the
        # storage command a refused pendant must never receive.
        staged = self.staging_dir / "pull-default-2100000100.blocks"
        staged.write_bytes(b"\x00" * 440)
        write_pending_marker(staged, device_id="default", file_ts=2_100_000_100)
        fake = FakeSync([], staging_dir=self.staging_dir)
        orch = self._make_orch(fake)
        await self._connect(orch, device=replace(_paired_omi(), firmware_revision="3.0.21"))
        await orch.reconcile_pending()
        self.assertEqual(fake.list_calls, 0)
        self.assertTrue(marker_path_for(staged).exists())  # left for a later, allowed visit


class RefusalCodeTest(unittest.TestCase):
    def test_the_code_refuses_exactly_what_the_gate_refuses(self):
        # M2DFG2CR-01 names an unread identity apart; it must never let one more device through.
        from escuchito_core.capture.device_sync.firmware_gate import refusal_code, storage_refusal
        for firmware in ("3.0.19", "3.0.21", "", None):
            for model in ("Omi CV 1", "Omi DevKit 2", "", None):
                found = replace(_paired_omi(), firmware_revision=firmware, model_number=model)
                with self.subTest(firmware=firmware, model=model):
                    self.assertEqual(refusal_code(found) is None, storage_refusal(found) is None)
        self.assertEqual(refusal_code(None), "identity_unread")


class RefusalStaysVisibleTest(_Base):
    """M2DCR-01: the app treats a sync status older than 60 seconds as stale and shows the
    resting text, so a refusal must be saved again for as long as the link stays refused."""

    def _status(self):
        return json.loads(self.conn.execute(
            "SELECT value FROM meta WHERE key='device.sync_status'").fetchone()[0])

    def _age_status(self, seconds):
        value = self._status()
        value["updated_at"] -= seconds
        self.conn.execute("UPDATE meta SET value=? WHERE key='device.sync_status'",
                          (json.dumps(value),))

    async def _refused(self):
        fake = FakeSync([(1_780_000_000, 880, True)])
        orch = self._make_orch(fake)
        await self._connect(orch, device=replace(_paired_omi(), firmware_revision="3.0.21"))
        self.assertEqual(self._status()["error"], "firmware_refused")
        self._age_status(120)                     # two minutes pass on the same link
        return fake, orch

    def _assert_fresh_refusal(self, fake):
        status = self._status()
        self.assertGreater(status["updated_at"], time.time() - 30)
        self.assertEqual((status["state"], status["error"]), ("unsupported", "firmware_refused"))
        self.assertEqual(fake.list_calls, 0)      # keeping it visible sends nothing

    async def test_a_later_vitals_cycle_saves_the_refusal_again(self):
        fake, orch = await self._refused()
        orch._last_vitals_t = 0.0                 # bypass the inter-read throttle
        await orch.on_vitals_cycle()
        self._assert_fresh_refusal(fake)

    async def test_check_device_on_a_refused_link_saves_the_refusal_again(self):
        fake, orch = await self._refused()
        await orch.manual_drain()
        self._assert_fresh_refusal(fake)

    async def test_a_drain_from_the_previous_link_does_not_hide_the_refusal(self):
        # The link drops mid-READ and comes back refused before the old drain has given
        # up. When that drain then ends as "stalled", the refusal must still be what shows:
        # here the new link's model was not read, so it shows as unread (M2DFG2CR-01).
        release = asyncio.Event()

        async def hold(_entry):
            await release.wait()

        fake = FakeSync([(1_780_000_000, 880, True)], on_pull=hold,
                        pull_error=PullStalledError("link gone"))
        orch = self._make_orch(fake)
        orch.set_device(_paired_omi())
        orch.set_client(CLIENT)
        for _ in range(200):
            if fake.pulled_ts:
                break
            await asyncio.sleep(0.01)
        orch.set_client(None)
        orch.set_device(replace(_paired_omi(), model_number=None))
        orch.set_client(object())
        for _ in range(200):
            if orch.sync_error == "identity_unread":
                break
            await asyncio.sleep(0.01)
        release.set()
        await asyncio.wait_for(asyncio.gather(*list(orch._bg_tasks)), timeout=5.0)

        self.assertEqual((orch.sync_state, orch.sync_error), ("unsupported", "identity_unread"))
        status = self._status()
        self.assertEqual((status["state"], status["error"]), ("unsupported", "identity_unread"))

    async def test_the_vitals_refresh_is_throttled_like_every_vitals_read(self):
        fake, orch = await self._refused()
        orch._last_vitals_t = time.monotonic()    # a cycle ran a moment ago
        await orch.on_vitals_cycle()
        self.assertLess(self._status()["updated_at"], time.time() - 60)


if __name__ == "__main__":
    unittest.main()

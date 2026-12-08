"""The claimed address is compared in one form everywhere (deferred row M2DRG1C-01).

CoreBluetooth names a pendant by a UUID it reports in upper case and matches in any case,
so the same device can be written two ways. The capture matcher, the snapshot's
``device.info`` match and the rename check compared the claim with a plain ``==``, and the
supervisor read the claim raw. The paired Empty pendant route's "is this the confirmed
device" check must not inherit that, so all four now compare through ``device_address``.
No Bluetooth.
"""
import json
import unittest
from datetime import datetime, timezone
from unittest import mock

from escuchito_core import supervisor
from escuchito_core.capture import device_runtime
from escuchito_core.capture.claim import Candidate, persist_claim

from tests import test_app_service as app_tests
from tests import test_omi_link as link_tests

PAIRED_OMI = "ABCDEF01-2345-4ABC-8DEF-0123456789A0"
OTHER = "FEDCBA98-7654-4321-8FED-CBA987654321"


class MatcherTest(unittest.IsolatedAsyncioTestCase):
    async def _found(self, claimed, advertised):
        scanner = link_tests._FakeScanner([(link_tests._device(address=OTHER), link_tests._adv()),
                                           (link_tests._device(address=advertised), link_tests._adv())])
        link, _, _ = link_tests._link(scanner=scanner, address=claimed)
        return await link._discover()

    async def test_a_lower_case_claim_still_matches_paired_omi_at_the_capture_matcher(self):
        self.assertEqual((await self._found(PAIRED_OMI.lower(), PAIRED_OMI)).address, PAIRED_OMI)
        self.assertEqual((await self._found(PAIRED_OMI, PAIRED_OMI.lower())).address, PAIRED_OMI.lower())
        self.assertIsNone(await self._found(PAIRED_OMI, "ABCDEF01"))   # not the device


class AppTest(unittest.TestCase):
    make_app = app_tests.AppServiceTests.make_app

    def _claim(self, app, address, **meta):
        conn = app._conn()
        try:
            persist_claim(conn, Candidate(address=address, name="Omi", rssi=None))
            conn.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", meta.items())
            conn.execute("UPDATE meta SET value='1' WHERE key='device.claimed_at'")
        finally:
            conn.close()

    def test_a_lower_case_claim_still_matches_paired_omi_in_the_snapshot(self):
        app = self.make_app()
        now = datetime.now(timezone.utc).isoformat()
        info = {"address": PAIRED_OMI, "firmware_revision": "3.0.19", "hardware_revision": "5.0",
                "model_number": "Omi CV 1", "checked_at": now}
        self._claim(app, PAIRED_OMI.lower(), **{"device.info": json.dumps(info)})
        shown = app._snapshot()["device"]["info"]
        self.assertEqual(shown["firmware_revision"], "3.0.19")
        self.assertEqual(shown["model_number"], "Omi CV 1")
        self._claim(app, PAIRED_OMI, **{"device.info": json.dumps(dict(info, address=OTHER))})
        self.assertIsNone(app._snapshot()["device"]["info"])

    def test_a_lower_case_claim_still_matches_paired_omi_at_the_rename_check(self):
        app = self.make_app()
        self._claim(app, PAIRED_OMI.lower())
        self.assertEqual(app._device_rename({"device_id": PAIRED_OMI, "name": "My Omi"})["name"], "My Omi")
        with self.assertRaises(ValueError):
            app._device_rename({"device_id": OTHER, "name": "Wrong"})


class SupervisorTest(unittest.TestCase):
    make_app = app_tests.AppServiceTests.make_app

    def test_the_supervisor_reads_the_claim_in_one_form(self):
        app = self.make_app()
        conn = app._conn()
        self.addCleanup(conn.close)
        persist_claim(conn, Candidate(address=PAIRED_OMI.lower(), name="Omi", rssi=None))
        built = {}

        class _Runtime:
            def __init__(self, paths, *, link_factory, **kw):
                built["link"] = link_factory()

            def start(self):
                return None

        with mock.patch.object(device_runtime, "DeviceRuntime", _Runtime), \
                mock.patch.object(supervisor, "_v1_daemon_pid", return_value=None):
            supervisor.build_device_side(conn, app.paths, None, None)
        self.assertEqual(built["link"]._address, PAIRED_OMI)

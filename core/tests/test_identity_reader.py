"""One reader for a pendant's identity (deferred row M2DTN-2).

The Device Information strings were decoded twice: by the paired link (``BleakOmiLink``)
into ``DeviceInfo`` and by the recognise check into ``Recognition``. The Empty pendant run on
a recognised device needs a third reading, on its own link, for the firmware gate. Now one
reader decodes every string by one rule, with the bound fix round 2 put on every read, into
one value; ``DeviceInfo`` and ``Recognition`` are projections of it, and the paired
device's stored ``device.info`` keeps the model. No Bluetooth.
"""
import asyncio
import inspect
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core.capture import identity, omi_link, protocol, recognise
from escuchito_core.capture.recognise import check_device

from tests import test_omi_link as link_tests
from tests.test_device_runtime import RuntimeTestBase
from tests.test_recognise import PAIRED_OMI, SECOND, _ReadOnlyClient

# Raw bytes as a pendant could send them, and what every route must make of them.
SAMPLES = {
    b"3.0.19": "3.0.19",
    b"3.0.19\x00\x00\x00": "3.0.19",          # NUL padding
    b"\x00\x003.0.19": "3.0.19",
    b"  Omi CV 1 \r\n": "Omi CV 1",            # whitespace
    b"5.\xff0": "5.�0",                   # invalid UTF-8 is replaced, not refused
    b"": None,                                 # an empty value is "not reported"
    b"\x00\x00": None,
    b"   ": None,
}


class DecodeAlikeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for module, name, value in ((omi_link, "IDENTITY_RETRY_DELAY_S", 0.0),
                                    (omi_link, "IDENTITY_TRIES", 1)):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _paired(self, raw):
        reads = {protocol.FIRMWARE_REV_CHAR: raw, protocol.HARDWARE_REV_CHAR: raw,
                 protocol.MODEL_NUMBER_CHAR: raw}
        link, _, _ = link_tests._link(client=link_tests._FakeClient(reads=reads))
        self.assertTrue(await link.connect())
        info = await link_tests._settled_identity(link)
        await link.disconnect()
        return info.firmware_revision, info.hardware_revision, info.model_number

    async def _recognised(self, raw):
        client = _ReadOnlyClient(reads={protocol.FIRMWARE_REV_CHAR: raw,
                                        protocol.HARDWARE_REV_CHAR: raw,
                                        protocol.MODEL_NUMBER_CHAR: raw,
                                        protocol.MANUFACTURER_CHAR: raw})
        result = await check_device(SECOND, client_factory=lambda a: client,
                                    claimed_address=PAIRED_OMI, name="Omi")
        return result.firmware_revision, result.hardware_revision, result.model_number, result.manufacturer

    async def _run_link(self, raw):
        client = _ReadOnlyClient(reads={protocol.FIRMWARE_REV_CHAR: raw,
                                        protocol.HARDWARE_REV_CHAR: raw,
                                        protocol.MODEL_NUMBER_CHAR: raw,
                                        protocol.MANUFACTURER_CHAR: raw})
        found = await identity.read_identity(client, address=SECOND, name="Omi",
                                             timeout=identity.READ_TIMEOUT_S, manufacturer=True)
        return found.firmware_revision, found.hardware_revision, found.model_number, found.manufacturer

    async def test_both_routes_decode_the_identity_bytes_alike(self):
        for raw, expected in SAMPLES.items():
            with self.subTest(raw=raw):
                self.assertEqual(await self._paired(raw), (expected,) * 3)
                self.assertEqual(await self._recognised(raw), (expected,) * 4)
                self.assertEqual(await self._run_link(raw), (expected,) * 4)

    def test_there_is_one_decoding_rule(self):
        self.assertEqual(identity.decode_string(bytearray(b"3.0.19\x00")), "3.0.19")
        for module in (omi_link, recognise):
            source = inspect.getsource(module)
            self.assertNotIn(".decode(", source, module.__name__)

    def test_every_read_is_bounded(self):
        for function in (identity.read_string, identity.read_identity):
            timeout = inspect.signature(function).parameters["timeout"]
            self.assertIs(timeout.default, inspect.Parameter.empty, function.__name__)

    async def test_an_unanswered_read_is_none_and_logged(self):
        client = link_tests._FakeClient(reads={protocol.MODEL_NUMBER_CHAR: link_tests.NEVER})
        with self.assertLogs("escuchito_core.capture", level="WARNING") as caught:
            value = await asyncio.wait_for(identity.read_string(
                client, protocol.MODEL_NUMBER_CHAR, timeout=0.05), 2.0)
        self.assertIsNone(value)
        self.assertTrue(any(protocol.MODEL_NUMBER_CHAR in line for line in caught.output))

    async def test_the_projections_carry_the_identity(self):
        found = await identity.read_identity(
            _ReadOnlyClient(), address=SECOND, name="Omi", timeout=1.0, manufacturer=True)
        info = found.device_info(rssi=-50)
        self.assertEqual((info.address, info.firmware_revision, info.model_number, info.rssi,
                          info.codec_id, info.codec_name),
                         (SECOND, "3.0.19", "Omi CV 1", -50, 21, "opus-fs320"))
        self.assertEqual(found.manufacturer, "Based Hardware")


class DeviceInfoModelTest(RuntimeTestBase):
    def test_device_info_persists_the_model(self):
        self.link.device_info = SimpleNamespace(
            name="Omi", codec_id=21, address="test-device", firmware_revision="3.0.19",
            hardware_revision="5.0", model_number="Omi CV 1")
        self._start()
        deadline = time.monotonic() + 3
        while not self.read_meta("device.info") and time.monotonic() < deadline:
            time.sleep(0.01)
        info = json.loads(self.read_meta("device.info"))
        self.assertEqual(info["model_number"], "Omi CV 1")
        self.assertEqual(info["firmware_revision"], "3.0.19")

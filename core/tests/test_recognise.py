"""Recognise a second Omi without claiming it (two-device goal items 1 and 2).

Recognition is a READ-ONLY visit: connect, read the Device Information strings, the
codec, the battery and the GATT service list, disconnect. No storage command, no clock
write, no settings write, no audio subscription, no vibration. The fake client below
records every forbidden call, so "read-only" is asserted, not assumed.

The result is stored per device under ``device.registry.<address>.*`` and never under
the unkeyed ``device.*`` keys Paired-Omi's claim and runtime use.

No Bluetooth: scripted scanner and client.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core.capture import protocol, recognise
from escuchito_core.capture.claim import Candidate, persist_claim
from escuchito_core.capture.device_sync import protocol as storage_protocol
from escuchito_core.capture.device_registry import (
    forget_device,
    list_recognised,
    record_check_failure,
    save_recognition,
)
from escuchito_core.capture.recognise import (
    RecogniseError,
    Recognition,
    check_device,
    scan_second_devices,
)
from escuchito_core.db import open_db

NEVER = object()  # a read the device never answers
# Each hang test bounds itself, so a missing read bound fails the test, never the suite.
TEST_BOUND_S = 2.0

# CoreBluetooth identifiers as macOS reports them: UUIDs, in upper case.
PAIRED_OMI = "6F1C2A9E-0B7D-4E15-9C3A-5D2E8F4B1A00"
SECOND = "FEDCBA98-7654-4321-8FED-CBA987654321"
THIRD = "C2E85B17-6D40-4A9F-B3C8-1E7F0A2D5B22"

SERVICES = (
    protocol.SERVICE_UUID,
    storage_protocol.SERVICE_UUID,
    "0000180a-0000-1000-8000-00805f9b34fb",   # Device Information
    "0000180f-0000-1000-8000-00805f9b34fb",   # Battery
)

ALLOWED_READS = {
    protocol.FIRMWARE_REV_CHAR, protocol.HARDWARE_REV_CHAR, protocol.MODEL_NUMBER_CHAR,
    protocol.MANUFACTURER_CHAR, protocol.CODEC_CHAR, storage_protocol.BATTERY_CHAR,
}


class _ReadOnlyClient:
    """A BleakClient stand-in that answers reads and records anything that is not one.
    A read mapped to ``NEVER`` is never answered."""

    def __init__(self, *, reads=None, connect_error=None, services=SERVICES):
        self.reads = {
            protocol.FIRMWARE_REV_CHAR: b"3.0.19",
            protocol.HARDWARE_REV_CHAR: b"5.0",
            protocol.MODEL_NUMBER_CHAR: b"Omi CV 1",
            protocol.MANUFACTURER_CHAR: b"Based Hardware",
            protocol.CODEC_CHAR: bytes([21]),
            storage_protocol.BATTERY_CHAR: bytes([87]),
        }
        self.reads.update(reads or {})
        self.connect_error = connect_error
        self.services = [SimpleNamespace(uuid=u) for u in services]
        self.read_log: list[str] = []
        self.forbidden: list[tuple] = []
        self.connects = 0
        self.disconnects = 0

    async def connect(self):
        self.connects += 1
        if self.connect_error is not None:
            raise self.connect_error

    async def disconnect(self):
        self.disconnects += 1

    async def read_gatt_char(self, char):
        self.read_log.append(char)
        value = self.reads.get(char, b"")
        if value is NEVER:
            await asyncio.Event().wait()
        if isinstance(value, Exception):
            raise value
        return bytearray(value)

    async def write_gatt_char(self, char, data, response=True):
        self.forbidden.append(("write", char, bytes(data)))

    async def start_notify(self, char, cb):
        self.forbidden.append(("start_notify", char))


def _adv(rssi, name="Omi"):
    return (SimpleNamespace(name=name, address=None), SimpleNamespace(
        service_uuids=[protocol.SERVICE_UUID], local_name=name, rssi=rssi))


def _scanner(*entries):
    """entries: (address, rssi). Every unit advertises the same name, 'Omi'."""
    items = []
    for address, rssi in entries:
        dev, adv = _adv(rssi)
        dev.address = address
        items.append((dev, adv))

    async def scan(timeout=None):
        return items
    return scan


class _Db(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = open_db(str(Path(self._tmp.name) / "state.db"))
        persist_claim(self.conn, Candidate(address=PAIRED_OMI, name="Omi", rssi=None))

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()


class ScanTest(_Db):
    def test_scan_excludes_the_claimed_device_and_lists_the_rest_by_signal(self):
        import asyncio
        found = asyncio.run(scan_second_devices(
            self.conn, scanner=_scanner((PAIRED_OMI, -40), (THIRD, -80), (SECOND, -55))))
        self.assertEqual([c.address for c in found], [SECOND, THIRD])
        self.assertEqual([c.rssi for c in found], [-55, -80])

    def test_the_claimed_device_in_lower_case_is_never_offered(self):
        # M2DADV-2: macOS matches a device identifier in any case.
        import asyncio
        found = asyncio.run(scan_second_devices(
            self.conn, scanner=_scanner((PAIRED_OMI.lower(), -40), (SECOND.lower(), -55))))
        self.assertEqual([c.address for c in found], [SECOND])   # and in canonical case

    def test_a_scan_result_that_is_not_an_address_is_not_offered(self):
        import asyncio
        found = asyncio.run(scan_second_devices(
            self.conn, scanner=_scanner(("not-an-address", -40), (SECOND, -55))))
        self.assertEqual([c.address for c in found], [SECOND])


class CheckTest(unittest.IsolatedAsyncioTestCase):
    async def test_check_reads_identity_codec_battery_and_services_only(self):
        client = _ReadOnlyClient()
        result = await check_device(SECOND, client_factory=lambda a: client,
                                    claimed_address=PAIRED_OMI, name="Omi")
        self.assertEqual(client.forbidden, [])
        self.assertTrue(set(client.read_log) <= ALLOWED_READS, client.read_log)
        self.assertEqual((client.connects, client.disconnects), (1, 1))
        self.assertEqual(result.address, SECOND)
        self.assertEqual(result.firmware_revision, "3.0.19")
        self.assertEqual(result.hardware_revision, "5.0")
        self.assertEqual(result.model_number, "Omi CV 1")
        self.assertEqual(result.manufacturer, "Based Hardware")
        self.assertEqual((result.codec_id, result.codec_name), (21, "opus-fs320"))
        self.assertEqual(result.battery, 87)
        self.assertEqual(result.services, sorted(SERVICES))
        self.assertTrue(result.checked_at)

    async def test_check_refuses_the_claimed_device_without_connecting(self):
        client = _ReadOnlyClient()
        with self.assertRaises(RecogniseError):
            await check_device(PAIRED_OMI, client_factory=lambda a: client,
                               claimed_address=PAIRED_OMI, name="Omi")
        self.assertEqual(client.connects, 0)

    async def test_the_claimed_device_in_lower_case_is_never_connected_to(self):
        made = []

        def factory(address):
            made.append(address)
            return _ReadOnlyClient()

        with self.assertRaises(RecogniseError):
            await check_device(PAIRED_OMI.lower(), client_factory=factory,
                               claimed_address=PAIRED_OMI, name="Omi")
        self.assertEqual(made, [])

    async def test_an_address_that_does_not_validate_is_refused_without_connecting(self):
        made = []
        for bad in ("not-an-address", SECOND + ".check", SECOND + "\n", SECOND[:-1], " " + SECOND):
            with self.assertRaises(RecogniseError, msg=bad):
                await check_device(bad, client_factory=made.append,
                                   claimed_address=PAIRED_OMI, name="Omi")
        self.assertEqual(made, [])

    async def test_a_check_connects_and_records_under_the_canonical_address(self):
        made = []

        def factory(address):
            made.append(address)
            return _ReadOnlyClient()

        result = await check_device(SECOND.lower(), client_factory=factory,
                                    claimed_address=PAIRED_OMI, name="Omi")
        self.assertEqual(made, [SECOND])
        self.assertEqual(result.address, SECOND)

    async def test_connect_failure_is_a_clean_message(self):
        client = _ReadOnlyClient(connect_error=OSError("peripheral busy"))
        with self.assertRaises(RecogniseError) as caught:
            await check_device(SECOND, client_factory=lambda a: client,
                               claimed_address=PAIRED_OMI, name="Omi")
        self.assertIn("could not connect", str(caught.exception))
        self.assertIn("paired device", str(caught.exception))
        self.assertEqual(client.forbidden, [])

    async def test_a_failed_read_still_disconnects(self):
        client = _ReadOnlyClient(reads={protocol.CODEC_CHAR: OSError("gatt error")})
        with self.assertRaises(RecogniseError):
            await check_device(SECOND, client_factory=lambda a: client,
                               claimed_address=PAIRED_OMI, name="Omi")
        self.assertEqual(client.disconnects, 1)

    async def test_absent_optional_fields_are_recorded_as_unknown(self):
        client = _ReadOnlyClient(reads={storage_protocol.BATTERY_CHAR: OSError("no battery"),
                                        protocol.MANUFACTURER_CHAR: b""})
        result = await check_device(SECOND, client_factory=lambda a: client,
                                    claimed_address=PAIRED_OMI, name="Omi")
        self.assertIsNone(result.battery)
        self.assertIsNone(result.manufacturer)


class CheckReadBoundTest(unittest.IsolatedAsyncioTestCase):
    """A device that connects and then never answers a read must not hold the check for
    ever (M2DFGADV-2): each read is bounded by READ_TIMEOUT_S, and the client is still
    disconnected."""

    def setUp(self):
        patcher = mock.patch.object(recognise, "READ_TIMEOUT_S", 0.05)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _check(self, client):
        return await asyncio.wait_for(
            check_device(SECOND, client_factory=lambda a: client,
                         claimed_address=PAIRED_OMI, name="Omi"),
            timeout=TEST_BOUND_S)

    async def test_a_codec_read_that_never_answers_is_a_failed_check(self):
        client = _ReadOnlyClient(reads={protocol.CODEC_CHAR: NEVER})
        with self.assertRaises(RecogniseError) as caught:
            await self._check(client)
        self.assertIn("did not report its audio codec", str(caught.exception))
        self.assertEqual(client.disconnects, 1)

    async def test_a_firmware_read_that_never_answers_is_unknown(self):
        client = _ReadOnlyClient(reads={protocol.FIRMWARE_REV_CHAR: NEVER})
        result = await self._check(client)
        self.assertIsNone(result.firmware_revision)
        self.assertEqual(result.model_number, "Omi CV 1")   # the reads after it still ran
        self.assertEqual(client.disconnects, 1)

    async def test_a_battery_read_that_never_answers_is_unknown(self):
        client = _ReadOnlyClient(reads={storage_protocol.BATTERY_CHAR: NEVER})
        result = await self._check(client)
        self.assertIsNone(result.battery)
        self.assertEqual(client.disconnects, 1)


def _recognition(address=SECOND, **over):
    values = dict(address=address, name="Omi", firmware_revision="3.0.19",
                  hardware_revision="5.0", model_number="Omi CV 1",
                  manufacturer="Based Hardware", codec_id=21, codec_name="opus-fs320",
                  battery=87, services=sorted(SERVICES),
                  checked_at="2026-10-13T20:00:00+00:00")
    values.update(over)
    return Recognition(**values)


class RegistryTest(_Db):
    def _meta(self):
        return dict(self.conn.execute("SELECT key, value FROM meta").fetchall())

    def test_saving_adds_only_registry_keys_for_that_address(self):
        before = self._meta()
        save_recognition(self.conn, _recognition())
        after = self._meta()
        added = set(after) - set(before)
        self.assertTrue(added)
        self.assertTrue(all(k.startswith(f"device.registry.{SECOND}.") for k in added), added)
        self.assertEqual({k: after[k] for k in before}, before)   # claim and device.* untouched

    def test_saved_device_lists_with_its_check(self):
        save_recognition(self.conn, _recognition())
        [entry] = list_recognised(self.conn)
        self.assertEqual(entry["address"], SECOND)
        self.assertEqual(entry["name"], "Omi")
        self.assertEqual(entry["check"]["firmware_revision"], "3.0.19")
        self.assertEqual(entry["check"]["model_number"], "Omi CV 1")
        self.assertEqual(entry["check"]["battery"], 87)
        self.assertEqual(entry["check"]["services"], sorted(SERVICES))
        self.assertEqual(entry["check"]["checked_at"], "2026-10-13T20:00:00+00:00")
        self.assertTrue(entry["added_at"])
        self.assertIsNone(entry["last_error"])

    def test_the_claimed_device_is_never_saved(self):
        with self.assertRaises(ValueError):
            save_recognition(self.conn, _recognition(address=PAIRED_OMI))
        self.assertEqual(list_recognised(self.conn), [])

    def test_the_claimed_device_in_lower_case_is_never_saved(self):
        with self.assertRaises(ValueError):
            save_recognition(self.conn, _recognition(address=PAIRED_OMI.lower()))
        self.assertFalse(any(k.startswith("device.registry.") for k in self._meta()))

    def test_one_device_has_one_set_of_keys_whatever_case_it_is_named_in(self):
        save_recognition(self.conn, _recognition(address=SECOND.lower()))
        save_recognition(self.conn, _recognition(address=SECOND, battery=60))
        [entry] = list_recognised(self.conn)
        self.assertEqual(entry["address"], SECOND)
        self.assertEqual(entry["check"]["battery"], 60)
        self.assertTrue(record_check_failure(self.conn, SECOND.lower(), "could not connect"))
        self.assertTrue(forget_device(self.conn, SECOND.lower()))
        self.assertFalse(any(k.startswith("device.registry.") for k in self._meta()))

    def test_an_address_that_does_not_validate_is_never_a_registry_key(self):
        for bad in ("not-an-address", SECOND + ".check", "", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                save_recognition(self.conn, _recognition(address=bad))
            with self.assertRaises(ValueError, msg=repr(bad)):
                forget_device(self.conn, bad)
        self.assertFalse(any(k.startswith("device.registry.") for k in self._meta()))

    def test_a_failed_recheck_keeps_the_last_good_reading(self):
        save_recognition(self.conn, _recognition())
        self.assertTrue(record_check_failure(self.conn, SECOND, "could not connect"))
        [entry] = list_recognised(self.conn)
        self.assertEqual(entry["check"]["firmware_revision"], "3.0.19")
        self.assertEqual(entry["last_error"]["message"], "could not connect")
        save_recognition(self.conn, _recognition(battery=60))
        [entry] = list_recognised(self.conn)
        self.assertIsNone(entry["last_error"])
        self.assertEqual(entry["check"]["battery"], 60)

    def test_a_failure_for_an_unknown_device_stores_nothing(self):
        self.assertFalse(record_check_failure(self.conn, THIRD, "could not connect"))
        self.assertEqual(list_recognised(self.conn), [])

    def test_forget_removes_only_that_device(self):
        save_recognition(self.conn, _recognition())
        save_recognition(self.conn, _recognition(address=THIRD))
        claim_before = {k: v for k, v in self._meta().items() if k.startswith("device.claimed_")}
        self.assertTrue(forget_device(self.conn, SECOND))
        self.assertEqual([e["address"] for e in list_recognised(self.conn)], [THIRD])
        self.assertFalse(any(k.startswith(f"device.registry.{SECOND}.") for k in self._meta()))
        self.assertEqual({k: v for k, v in self._meta().items()
                          if k.startswith("device.claimed_")}, claim_before)
        self.assertFalse(forget_device(self.conn, SECOND))

    def test_a_device_later_claimed_is_not_listed_as_recognised(self):
        save_recognition(self.conn, _recognition())
        persist_claim(self.conn, Candidate(address=SECOND, name="Omi", rssi=None))
        self.assertEqual(list_recognised(self.conn), [])


if __name__ == "__main__":
    unittest.main()

"""Tests for reusing the discovered BLEDevice during claim and logging scan timeouts."""
import asyncio
import struct
import unittest
from types import SimpleNamespace

from escuchito_core.capture import omi_link, protocol
from escuchito_core.capture.claim import Candidate, claim_device, read_claim, scan_candidates
from escuchito_core.capture.device_control import BUTTON_CHAR
from escuchito_core.capture.omi_link import BleakOmiLink
from escuchito_core.db import open_db

ADDR_A = "ABCDEF01-2345-4ABC-8DEF-0123456789A1"
ADDR_B = "ABCDEF01-2345-4ABC-8DEF-0123456789A2"
OPUS_FS320 = 21
SINGLE_TAP = struct.pack("<ii", 1, 0)
DOUBLE_TAP = struct.pack("<ii", 2, 0)


def _adv(address, name="Omi", rssi=-58, service=True):
    dev = SimpleNamespace(address=address, name=name)
    adv = SimpleNamespace(
        local_name=name,
        rssi=rssi,
        service_uuids=[protocol.SERVICE_UUID] if service else [],
    )
    return dev, adv


class _FakeClient:
    def __init__(self, *, tap=None, connect_error=None):
        self.tap = tap
        self.connect_error = connect_error
        self.connected = False
        self.disconnect_calls = 0
        self.reads = {
            protocol.CODEC_CHAR: bytes([OPUS_FS320]),
            protocol.FIRMWARE_REV_CHAR: b"3.0.19",
            protocol.HARDWARE_REV_CHAR: b"5.0",
            protocol.MODEL_NUMBER_CHAR: b"Omi CV 1",
        }

    async def connect(self):
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def disconnect(self):
        self.disconnect_calls += 1
        self.connected = False

    async def read_gatt_char(self, char):
        return bytearray(self.reads.get(char, b""))

    async def start_notify(self, char, callback):
        if char == BUTTON_CHAR and self.tap is not None:
            asyncio.get_running_loop().call_soon(
                callback, SimpleNamespace(uuid=char), bytearray(self.tap)
            )

    async def stop_notify(self, _char):
        pass


class _FakeHaptics:
    async def capture_started(self):
        pass


class _RecordingScanner:
    def __init__(self, seen=()):
        self.seen = list(seen)
        self.calls = 0

    async def __call__(self, matcher, timeout=None):
        self.calls += 1
        for dev, adv in self.seen:
            if matcher(dev, adv):
                return dev
        return None


class ClaimReuseTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = open_db(":memory:")

    def tearDown(self):
        self.conn.close()

    async def test_scan_candidates_keeps_device_without_affecting_equality_or_repr(self):
        dev, adv = _adv(ADDR_B, rssi=-58)

        async def _scan(timeout=None):
            return [(dev, adv)]

        found = await scan_candidates(_scan)
        self.assertEqual(len(found), 1)
        self.assertIs(found[0].device, dev)
        self.assertEqual(found[0], Candidate(address=ADDR_B, name="Omi", rssi=-58))
        self.assertNotIn("device=", repr(found[0]))

    async def test_claim_device_connects_using_discovered_device_without_second_scan(self):
        dev_b, adv_b = _adv(ADDR_B, name="Omi", rssi=-59)
        seen_devices = []
        scanners = []

        async def _scan(timeout=None):
            return [(dev_b, adv_b)]

        def _link_factory(address):
            scanner = _RecordingScanner([])
            scanners.append(scanner)
            return BleakOmiLink(
                "/tmp/escuchito-test-staging",
                address=address,
                scanner=scanner,
                client_factory=lambda device, _cb: (
                    seen_devices.append(device),
                    _FakeClient(tap=SINGLE_TAP),
                )[1],
            )

        claimed = await claim_device(
            self.conn, _link_factory, scanner=_scan, haptics=_FakeHaptics()
        )
        self.assertEqual(claimed.address, ADDR_B)
        self.assertEqual(read_claim(self.conn).address, ADDR_B)
        self.assertEqual([s.calls for s in scanners], [0])
        self.assertEqual(seen_devices, [dev_b])

    async def test_second_candidate_reuses_discovered_device_after_double_tap_skip(self):
        dev_a, adv_a = _adv(ADDR_A, name="Omi", rssi=-45)
        dev_b, adv_b = _adv(ADDR_B, name="Omi", rssi=-60)
        seen_devices = []
        scanners = []
        clients = {}

        async def _scan(timeout=None):
            return [(dev_a, adv_a), (dev_b, adv_b)]

        def _link_factory(address):
            scanner = _RecordingScanner([])
            scanners.append(scanner)
            tap = DOUBLE_TAP if address == ADDR_A else SINGLE_TAP

            def _make_client(device, _cb):
                seen_devices.append(device)
                client = _FakeClient(tap=tap)
                clients[address] = client
                return client

            return BleakOmiLink(
                "/tmp/escuchito-test-staging",
                address=address,
                scanner=scanner,
                client_factory=_make_client,
            )

        claimed = await claim_device(
            self.conn, _link_factory, scanner=_scan, haptics=_FakeHaptics()
        )
        self.assertEqual(claimed.address, ADDR_B)
        self.assertEqual([s.calls for s in scanners], [0, 0])
        self.assertEqual(seen_devices, [dev_a, dev_b])
        self.assertEqual(clients[ADDR_A].disconnect_calls, 1)
        self.assertEqual(clients[ADDR_B].disconnect_calls, 1)

    async def test_stale_cached_device_falls_back_to_discover_once(self):
        stale_dev, _ = _adv(ADDR_B, rssi=-61)
        fresh_dev, fresh_adv = _adv(ADDR_B, rssi=-52)
        scanner = _RecordingScanner([(fresh_dev, fresh_adv)])
        attempts = []

        def _make_client(device, _cb):
            attempts.append(device)
            if device is stale_dev:
                return _FakeClient(connect_error=TimeoutError("stale handle"))
            return _FakeClient()

        link = BleakOmiLink(
            "/tmp/escuchito-test-staging",
            address=ADDR_B,
            scanner=scanner,
            client_factory=_make_client,
        )
        link.use_discovered(stale_dev, rssi=-61)

        self.assertTrue(await link.connect())
        self.assertEqual(scanner.calls, 1)
        self.assertEqual(attempts, [stale_dev, fresh_dev])
        self.assertEqual(link.last_rssi, -52)

    async def test_use_discovered_rejects_mismatched_claimed_address(self):
        wrong_dev, _ = _adv(ADDR_A, rssi=-40)
        right_dev, right_adv = _adv(ADDR_B, rssi=-60)
        scanner = _RecordingScanner([(right_dev, right_adv)])
        attempts = []

        link = BleakOmiLink(
            "/tmp/escuchito-test-staging",
            address=ADDR_B,
            scanner=scanner,
            client_factory=lambda device, _cb: (attempts.append(device), _FakeClient())[1],
        )
        link.use_discovered(wrong_dev, rssi=-40)

        self.assertTrue(await link.connect())
        self.assertEqual(scanner.calls, 1)
        self.assertEqual(attempts, [right_dev])

    async def test_use_discovered_accepts_case_insensitive_claimed_address(self):
        dev_upper, _ = _adv(ADDR_B.upper(), rssi=-57)
        scanner = _RecordingScanner([])
        attempts = []

        link = BleakOmiLink(
            "/tmp/escuchito-test-staging",
            address=ADDR_B.lower(),
            scanner=scanner,
            client_factory=lambda device, _cb: (attempts.append(device), _FakeClient())[1],
        )
        link.use_discovered(dev_upper, rssi=-57)

        self.assertTrue(await link.connect())
        self.assertEqual(scanner.calls, 0)
        self.assertEqual(attempts, [dev_upper])
        self.assertEqual(link.last_rssi, -57)

    async def test_discover_timeout_logs_warning_naming_target_and_timeout(self):
        scanner = _RecordingScanner([])
        link = BleakOmiLink(
            "/tmp/escuchito-test-staging",
            address=ADDR_B,
            scan_timeout=15.0,
            scanner=scanner,
            client_factory=lambda _d, _cb: _FakeClient(),
        )
        with self.assertLogs(omi_link.log.name, level="WARNING") as logs:
            self.assertFalse(await link.connect())
        self.assertTrue(
            any(ADDR_B in line and "15s" in line for line in logs.output),
            logs.output,
        )

    async def test_stale_cached_device_with_rescan_miss_returns_false_and_logs_warning(self):
        stale_dev, _ = _adv(ADDR_B, rssi=-61)
        scanner = _RecordingScanner([])
        link = BleakOmiLink(
            "/tmp/escuchito-test-staging",
            address=ADDR_B,
            scan_timeout=15.0,
            scanner=scanner,
            client_factory=lambda _d, _cb: _FakeClient(connect_error=TimeoutError("gone")),
        )
        link.use_discovered(stale_dev, rssi=-61)

        with self.assertLogs(omi_link.log.name, level="WARNING") as logs:
            self.assertFalse(await link.connect())
        self.assertEqual(scanner.calls, 1)
        self.assertIsNone(link.client)
        self.assertTrue(
            any(ADDR_B in line and "15s" in line for line in logs.output),
            logs.output,
        )


if __name__ == "__main__":
    unittest.main()

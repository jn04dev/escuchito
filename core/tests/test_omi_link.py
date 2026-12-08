"""BleakOmiLink adapter tests (Slice B, B1a).

Stdlib unittest, no Bluetooth stack: a fake scanner drives the REAL matcher (the
filtering rule is the thing worth testing, so it is never stubbed out) and a fake
client records every GATT op. Same seam discipline as test_standby.py's _FakeLink.
"""
import asyncio
import inspect
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from escuchito_core.capture import omi_link, protocol
from escuchito_core.capture.omi_link import BleakOmiLink
from escuchito_core.capture.device_sync.firmware_gate import storage_refusal
from escuchito_core.capture.standby import StandbyManager
from escuchito_core.db import open_db

OPUS_FS320 = 21  # protocol.CODEC_MAP: the codec the CV1 actually reports (0x15)
NEVER = object()  # a read the device never answers
# Each hang test bounds itself, so a missing read bound fails the test, never the suite.
TEST_BOUND_S = 2.0


def _device(name="Omi", address="AAAA-BBBB"):
    return SimpleNamespace(name=name, address=address)


def _adv(service_uuids=(protocol.SERVICE_UUID,), local_name=None, rssi=-55):
    return SimpleNamespace(service_uuids=list(service_uuids), local_name=local_name, rssi=rssi)


class _FakeClient:
    """Records GATT traffic. ``reads`` maps characteristic -> bytes or an Exception to
    raise, or ``NEVER`` for a read that never answers; anything unmapped reads empty (an
    absent DIS field is not an error). A list is answered one item per read, staying on
    its last item."""

    def __init__(self, *, codec_id=OPUS_FS320, connect_error=None, reads=None):
        self.connected = False
        self.disconnect_calls = 0
        self.connect_error = connect_error
        self.reads = {
            protocol.CODEC_CHAR: bytes([codec_id]),
            protocol.FIRMWARE_REV_CHAR: b"3.0.19",
            protocol.HARDWARE_REV_CHAR: b"5.0",
            protocol.MODEL_NUMBER_CHAR: b"Omi CV 1",
        }
        self.reads.update(reads or {})
        self.read_log = []
        self.notify_started = []
        self.notify_stopped = []
        self.notify_cbs = {}

    async def connect(self):
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def disconnect(self):
        self.disconnect_calls += 1
        self.connected = False

    async def read_gatt_char(self, char):
        self.read_log.append(char)
        value = self.reads.get(char, b"")
        if isinstance(value, list):
            value = value.pop(0) if len(value) > 1 else value[0]
        if value is NEVER:
            await asyncio.Event().wait()
        if isinstance(value, Exception):
            raise value
        return bytearray(value)

    async def start_notify(self, char, callback):
        self.notify_started.append(char)
        self.notify_cbs[char] = callback

    async def stop_notify(self, char):
        self.notify_stopped.append(char)
        self.notify_cbs.pop(char, None)

    def emit(self, char, data):
        self.notify_cbs[char](SimpleNamespace(uuid=char), bytearray(data))


class _FakeScanner:
    """Runs the adapter's REAL matcher against a scripted advertisement list."""

    def __init__(self, seen=((None, None),), error=None):
        self.seen = list(seen)
        self.error = error
        self.calls = 0

    async def __call__(self, matcher, timeout=None):
        self.calls += 1
        if self.error is not None:
            raise self.error
        for dev, adv in self.seen:
            if dev is not None and matcher(dev, adv):
                return dev
        return None


def _link(client=None, scanner=None, **kw):
    client = client if client is not None else _FakeClient()
    scanner = scanner if scanner is not None else _FakeScanner([(_device(), _adv())])
    link = BleakOmiLink(
        "/tmp/escuchito-test-staging",
        scanner=scanner,
        client_factory=lambda device, on_disconnect: client,
        **kw,
    )
    return link, client, scanner


class ConnectTest(unittest.IsolatedAsyncioTestCase):
    async def test_connect_reads_device_info_and_holds_the_client(self):
        link, client, _ = _link()

        self.assertTrue(await link.connect())
        self.assertIs(link.client, client)
        self.assertTrue(client.connected)
        self.assertEqual(link.device_info.codec_id, OPUS_FS320)
        self.assertEqual(link.device_info.codec_name, "opus-fs320")
        self.assertEqual(link.device_info.firmware_revision, "3.0.19")
        self.assertEqual(link.device_info.hardware_revision, "5.0")
        self.assertEqual(link.device_info.rssi, -55)  # advertisement RSSI from discovery
        self.assertFalse(link.unsupported_codec)

    async def test_connect_reads_the_model_string_the_storage_gate_needs(self):
        # Without it the firmware gate would refuse Paired-Omi's own drain (goal item 4).
        link, _client, _ = _link()

        self.assertTrue(await link.connect())
        self.assertEqual(link.device_info.model_number, "Omi CV 1")
        self.assertIsNone(storage_refusal(link.device_info))

    async def test_out_of_range_returns_false_without_a_client(self):
        link, client, scanner = _link(scanner=_FakeScanner([]))

        self.assertFalse(await link.connect())
        self.assertIsNone(link.client)
        self.assertFalse(client.connected)
        self.assertEqual(scanner.calls, 1)

    async def test_scan_failure_is_a_failed_attempt_not_a_crash(self):
        link, _, _ = _link(scanner=_FakeScanner(error=RuntimeError("bluetooth off")))

        self.assertFalse(await link.connect())
        self.assertIsNone(link.client)

    async def test_connect_error_is_a_failed_attempt(self):
        link, client, _ = _link(client=_FakeClient(connect_error=OSError("no route")))

        self.assertFalse(await link.connect())
        self.assertIsNone(link.client)

    async def test_unsupported_codec_refuses_and_disconnects(self):
        """FR-2: a device streaming something we cannot decode must not be captured, and
        must not be left occupying our single-central slot."""
        link, client, _ = _link(client=_FakeClient(codec_id=0))  # pcm16

        self.assertFalse(await link.connect())
        self.assertTrue(link.unsupported_codec)
        self.assertIsNone(link.client)
        self.assertEqual(client.disconnect_calls, 1)

    async def test_device_info_read_failure_disconnects(self):
        client = _FakeClient(reads={protocol.CODEC_CHAR: RuntimeError("gatt error")})
        link, client, _ = _link(client=client)

        self.assertFalse(await link.connect())
        self.assertIsNone(link.client)
        self.assertEqual(client.disconnect_calls, 1)

    async def test_absent_dis_fields_are_not_an_error(self):
        client = _FakeClient(reads={protocol.FIRMWARE_REV_CHAR: RuntimeError("no such char")})
        link, _, _ = _link(client=client)

        self.assertTrue(await link.connect())
        self.assertIsNone(link.device_info.firmware_revision)
        self.assertEqual(link.device_info.hardware_revision, "5.0")


async def _settled_identity(link):
    """The DeviceInfo the storage riders are given: after the identity retry, if one runs."""
    pending = getattr(link, "identity_retry", None)
    if pending is not None:
        await asyncio.wait_for(pending, timeout=5.0)
    return link.device_info


class IdentityRetryTest(unittest.IsolatedAsyncioTestCase):
    """One failed read of the firmware or model string must not turn imports off for the
    whole connection (M2DADV-4, M2DCR-02). The strings are re-read, bounded; when every
    try fails the error is logged and the firmware gate still refuses."""

    def setUp(self):
        patcher = mock.patch.object(omi_link, "IDENTITY_RETRY_DELAY_S", 0.01, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_a_model_read_that_fails_once_then_succeeds_passes_the_gate(self):
        client = _FakeClient(reads={
            protocol.MODEL_NUMBER_CHAR: [TimeoutError("gatt timeout"), b"Omi CV 1"]})
        link, _, _ = _link(client=client)

        self.assertTrue(await link.connect())
        info = await _settled_identity(link)

        self.assertEqual(info.model_number, "Omi CV 1")
        self.assertIsNone(storage_refusal(info))

    async def test_a_firmware_read_that_fails_once_then_succeeds_passes_the_gate(self):
        client = _FakeClient(reads={
            protocol.FIRMWARE_REV_CHAR: [OSError("gatt error"), b"3.0.19"]})
        link, _, _ = _link(client=client)

        self.assertTrue(await link.connect())
        info = await _settled_identity(link)

        self.assertEqual(info.firmware_revision, "3.0.19")
        self.assertIsNone(storage_refusal(info))

    async def test_three_failed_reads_refuse_and_log_the_characteristic(self):
        client = _FakeClient(reads={protocol.MODEL_NUMBER_CHAR: OSError("gatt error")})
        link, _, _ = _link(client=client)

        with self.assertLogs(omi_link.log.name, level="ERROR") as logs:
            self.assertTrue(await link.connect())
            info = await _settled_identity(link)

        self.assertEqual(client.read_log.count(protocol.MODEL_NUMBER_CHAR), 3)
        self.assertEqual(client.read_log.count(protocol.FIRMWARE_REV_CHAR), 1)  # it was read
        self.assertIsNone(info.model_number)
        self.assertIn("model", storage_refusal(info))     # fail closed (ruling 9b)
        self.assertTrue(any(protocol.MODEL_NUMBER_CHAR in line and "OSError" in line
                            for line in logs.output), logs.output)

    async def test_connect_does_not_wait_for_the_retry(self):
        # The capture link must not be held up: connect returns with the client while
        # the re-read is still a second away.
        client = _FakeClient(reads={protocol.MODEL_NUMBER_CHAR: OSError("gatt error")})
        link, _, _ = _link(client=client)

        with mock.patch.object(omi_link, "IDENTITY_RETRY_DELAY_S", 30.0, create=True):
            self.assertTrue(await asyncio.wait_for(link.connect(), timeout=1.0))
            self.assertIs(link.client, client)
            self.assertFalse(link.identity_retry.done())
            await link.disconnect()
            await asyncio.sleep(0)
            self.assertTrue(link.identity_retry.done())
        self.assertEqual(client.read_log.count(protocol.MODEL_NUMBER_CHAR), 1)

    async def test_a_complete_identity_starts_no_retry(self):
        link, client, _ = _link()

        self.assertTrue(await link.connect())

        self.assertIsNone(link.identity_retry)
        self.assertEqual(client.read_log.count(protocol.MODEL_NUMBER_CHAR), 1)

    async def test_connect_log_line_names_the_model(self):
        link, _, _ = _link()
        with self.assertLogs(omi_link.log.name, level="INFO") as logs:
            self.assertTrue(await link.connect())
        self.assertTrue(any("connected" in line and "model=Omi CV 1" in line
                            for line in logs.output), logs.output)


class ConnectReadBoundTest(unittest.IsolatedAsyncioTestCase):
    """A connect-time read that never answers must not hold connect() (M2DFGADV-1,
    M2DFGTN-1). Each read is bounded by IDENTITY_READ_TIMEOUT_S: an unanswered firmware or
    model read leaves the string to the background retry and the link is announced; an
    unanswered codec read is a failed connect attempt."""

    def setUp(self):
        for name, value in (("IDENTITY_READ_TIMEOUT_S", 0.05), ("IDENTITY_RETRY_DELAY_S", 0.01)):
            patcher = mock.patch.object(omi_link, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _announce_through_standby(self, client):
        conn = open_db(":memory:")
        self.addCleanup(conn.close)
        link, _, _ = _link(client=client)
        announced = []
        mgr = StandbyManager(conn, lambda: link, standby_enabled=True,
                             on_client_announced=announced.append)
        ok = await asyncio.wait_for(mgr._attempt_connect(), timeout=TEST_BOUND_S)
        self.addAsyncCleanup(link.disconnect)
        return ok, link, announced

    async def test_a_model_read_that_never_answers_still_announces_the_link(self):
        client = _FakeClient(reads={protocol.MODEL_NUMBER_CHAR: [NEVER, b"Omi CV 1"]})
        ok, link, announced = await self._announce_through_standby(client)

        self.assertTrue(ok)
        self.assertEqual(announced, [link])
        self.assertIs(link.client, client)
        info = await _settled_identity(link)          # the retry ran and read it
        self.assertEqual(info.model_number, "Omi CV 1")
        self.assertIsNone(storage_refusal(info))
        self.assertEqual(client.read_log.count(protocol.MODEL_NUMBER_CHAR), 2)

    async def test_a_firmware_read_that_never_answers_still_announces_the_link(self):
        client = _FakeClient(reads={protocol.FIRMWARE_REV_CHAR: [NEVER, b"3.0.19"]})
        ok, link, announced = await self._announce_through_standby(client)

        self.assertTrue(ok)
        self.assertEqual(announced, [link])
        info = await _settled_identity(link)
        self.assertEqual(info.firmware_revision, "3.0.19")
        self.assertIsNone(storage_refusal(info))
        self.assertEqual(client.read_log.count(protocol.FIRMWARE_REV_CHAR), 2)

    async def test_a_hardware_read_that_never_answers_is_unknown(self):
        link, client, _ = _link(client=_FakeClient(reads={protocol.HARDWARE_REV_CHAR: NEVER}))

        self.assertTrue(await asyncio.wait_for(link.connect(), timeout=TEST_BOUND_S))
        self.assertIsNone(link.device_info.hardware_revision)
        self.assertIsNone(link.identity_retry)        # not a gate string: nothing to retry

    async def test_a_codec_read_that_never_answers_fails_the_connect(self):
        link, client, _ = _link(client=_FakeClient(reads={protocol.CODEC_CHAR: NEVER}))

        self.assertFalse(await asyncio.wait_for(link.connect(), timeout=TEST_BOUND_S))
        self.assertIsNone(link.client)
        self.assertEqual(client.disconnect_calls, 1)

    def test_a_gate_string_read_cannot_be_called_without_a_bound(self):
        timeout = inspect.signature(BleakOmiLink._read_gate_str).parameters["timeout"]
        self.assertIs(timeout.default, inspect.Parameter.empty)


class DiscoveryFilterTest(unittest.IsolatedAsyncioTestCase):
    """FR-7: once claimed, ONLY the claimed device may match. A second Omi in the room
    must never be picked up silently."""

    async def test_claimed_address_rejects_another_omi(self):
        other = (_device(name="Omi", address="FEDCBA98-7654-4321-8FED-CBA987654321"), _adv())
        mine = (_device(name="Omi", address="ABCDEF01-2345-4ABC-8DEF-0123456789A0"), _adv())
        scanner = _FakeScanner([other, mine])
        link, _, _ = _link(scanner=scanner, address="ABCDEF01-2345-4ABC-8DEF-0123456789A0")

        self.assertTrue(await link.connect())
        self.assertEqual(link.device_info.address, "ABCDEF01-2345-4ABC-8DEF-0123456789A0")

    async def test_claimed_address_absent_means_out_of_range(self):
        scanner = _FakeScanner([(_device(address="C2E85B17-6D40-4A9F-B3C8-1E7F0A2D5B22"), _adv())])
        link, _, _ = _link(scanner=scanner, address="ABCDEF01-2345-4ABC-8DEF-0123456789A0")

        self.assertFalse(await link.connect())

    async def test_unclaimed_matches_the_service_uuid(self):
        scanner = _FakeScanner([(_device(name="Unknown"), _adv())])
        link, _, _ = _link(scanner=scanner)

        self.assertTrue(await link.connect())

    async def test_unclaimed_matches_a_name_hint_with_no_service_uuid(self):
        scanner = _FakeScanner([(_device(name="My Omi"), _adv(service_uuids=()))])
        link, _, _ = _link(scanner=scanner)

        self.assertTrue(await link.connect())

    async def test_unclaimed_ignores_an_unrelated_device(self):
        scanner = _FakeScanner([(_device(name="Someone's Headphones"), _adv(service_uuids=()))])
        link, _, _ = _link(scanner=scanner)

        self.assertFalse(await link.connect())


class NotifyTest(unittest.IsolatedAsyncioTestCase):
    async def test_audio_subscribe_primes_first(self):
        """FR-1 cold start: the priming READ must precede start_notify, or a device woken
        from idle delivers no notifications at all."""
        link, client, _ = _link()
        await link.connect()
        client.read_log.clear()

        await link.start_notify(protocol.AUDIO_CHAR, lambda *_: None)

        self.assertEqual(client.read_log, [protocol.AUDIO_CHAR])
        self.assertEqual(client.notify_started, [protocol.AUDIO_CHAR])

    async def test_priming_read_failure_still_subscribes(self):
        """The prime is a side effect, not a query: its failure must not block capture."""
        client = _FakeClient(reads={protocol.AUDIO_CHAR: RuntimeError("no read prop")})
        link, client, _ = _link(client=client)
        await link.connect()

        await link.start_notify(protocol.AUDIO_CHAR, lambda *_: None)
        self.assertEqual(client.notify_started, [protocol.AUDIO_CHAR])

    async def test_non_audio_subscribe_does_not_prime(self):
        link, client, _ = _link()
        await link.connect()
        client.read_log.clear()

        await link.start_notify("19b10011-e8f2-537e-4f6c-d104768a1214", lambda *_: None)
        self.assertEqual(client.read_log, [])

    async def test_callback_is_adapted_to_the_blelink_contract(self):
        """bleak hands (characteristic, bytearray); BleLink promises (char: str, bytes)."""
        link, client, _ = _link()
        await link.connect()
        seen = []
        await link.start_notify(protocol.AUDIO_CHAR, lambda c, d: seen.append((c, d)))

        client.emit(protocol.AUDIO_CHAR, b"\x00\x00\x00PAYLOAD")

        self.assertEqual(seen, [(protocol.AUDIO_CHAR, b"\x00\x00\x00PAYLOAD")])
        self.assertIsInstance(seen[0][1], bytes)

    async def test_stop_notify_delegates(self):
        link, client, _ = _link()
        await link.connect()
        await link.start_notify(protocol.AUDIO_CHAR, lambda *_: None)

        await link.stop_notify(protocol.AUDIO_CHAR)
        self.assertEqual(client.notify_stopped, [protocol.AUDIO_CHAR])

    async def test_gatt_op_without_a_client_raises(self):
        link, _, _ = _link()
        with self.assertRaises(RuntimeError):
            await link.read_gatt_char(protocol.CODEC_CHAR)


class StatusAndVitalsTest(unittest.IsolatedAsyncioTestCase):
    class _Reader:
        def __init__(self, result=(11_706_640, 51)):
            self.result = result

        async def read_status(self):
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    async def test_read_status_returns_the_storage_pair_as_json(self):
        reader = self._Reader()
        link, _, _ = _link(status_reader_factory=lambda _c: reader)
        await link.connect()

        self.assertEqual(
            json.loads(await link.read_status()),
            {"storage_used": 11_706_640, "storage_files": 51},
        )

    async def test_read_status_without_a_link_is_none(self):
        link, _, _ = _link(status_reader_factory=lambda _c: self._Reader())
        self.assertIsNone(await link.read_status())

    async def test_read_status_failure_is_none_not_an_exception(self):
        """A vitals chip is best-effort; the manager treats None as 'device omits it'."""
        reader = self._Reader(result=RuntimeError("storage not ready"))
        link, _, _ = _link(status_reader_factory=lambda _c: reader)
        await link.connect()

        self.assertIsNone(await link.read_status())

    async def test_read_rssi_returns_the_discovery_value(self):
        link, _, _ = _link()
        await link.connect()
        self.assertEqual(await link.read_rssi(), -55)

    async def test_read_rssi_is_none_before_a_successful_scan(self):
        link, _, _ = _link(scanner=_FakeScanner([]))
        await link.connect()
        self.assertIsNone(await link.read_rssi())


class DisconnectTest(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_clears_the_client_and_is_idempotent(self):
        link, client, _ = _link()
        await link.connect()

        await link.disconnect()
        self.assertIsNone(link.client)
        self.assertEqual(client.disconnect_calls, 1)

        await link.disconnect()  # no live client: a no-op, not a crash
        self.assertEqual(client.disconnect_calls, 1)

    async def test_disconnect_swallows_a_raising_client(self):
        """Teardown runs on already-failing paths; an exception here would replace a
        diagnosable state with a crash in the recovery path itself."""
        client = _FakeClient()

        async def _boom():
            raise RuntimeError("already gone")

        client.disconnect = _boom
        link, _, _ = _link(client=client)
        await link.connect()

        await link.disconnect()
        self.assertIsNone(link.client)

    async def test_spontaneous_drop_fires_the_blelink_callback_and_clears_the_client(self):
        captured = {}

        def _factory(device, on_disconnect):
            captured["cb"] = on_disconnect
            return client

        client = _FakeClient()
        link = BleakOmiLink(
            "/tmp/escuchito-test-staging",
            scanner=_FakeScanner([(_device(), _adv())]),
            client_factory=_factory,
        )
        dropped = []
        link.on_disconnect = lambda: dropped.append(True)
        await link.connect()

        captured["cb"](client)

        self.assertEqual(dropped, [True])
        self.assertIsNone(link.client)

    async def test_raising_drop_callback_is_swallowed(self):
        """A disconnect notification must never propagate into bleak's internals."""
        captured = {}
        client = _FakeClient()
        link = BleakOmiLink(
            "/tmp/escuchito-test-staging",
            scanner=_FakeScanner([(_device(), _adv())]),
            client_factory=lambda d, cb: (captured.setdefault("cb", cb), client)[1],
        )

        def _boom():
            raise RuntimeError("rider exploded")

        link.on_disconnect = _boom
        await link.connect()

        captured["cb"](client)  # must not raise
        self.assertIsNone(link.client)

    async def test_drop_without_a_callback_assigned_is_safe(self):
        captured = {}
        client = _FakeClient()
        link = BleakOmiLink(
            "/tmp/escuchito-test-staging",
            scanner=_FakeScanner([(_device(), _adv())]),
            client_factory=lambda d, cb: (captured.setdefault("cb", cb), client)[1],
        )
        await link.connect()

        captured["cb"](client)
        self.assertIsNone(link.client)


if __name__ == "__main__":
    unittest.main()

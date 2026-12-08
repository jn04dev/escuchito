"""BLE reconnect / priming / mutable-subscription tests (plan task 19).

Ported wholesale from V1 `omi-scribe/tests/test_capture_plumbing.py`, keeping the two
classes that exercise the BLE source's connection lifecycle: the on_client announce
(settled vs failed priming vs exception-after-announce) and the mute / resubscribe /
reconnect-while-muted era logic. The V1 file's IsCapturingTest and OnSessionClosedTest
depend on CaptureService + the segmenter, which are NOT part of the task-19 port
(separate V2 tasks), so they are deliberately excluded here.

Only the import paths are changed from V1 (omi_scribe.* -> escuchito_core.capture.*);
the test bodies and assertions are byte-for-byte the V1 logic. One V2-added
deterministic backoff test (BackoffTest) is appended, clearly marked; it exercises the
already-ported events() backoff and asserts no ported behaviour changed.

Stdlib unittest, no live device.
"""

import asyncio
import unittest
import unittest.mock

from escuchito_core.capture import omi_ble
from escuchito_core.capture.omi_ble import OmiBleSource
from escuchito_core.capture.source import Disconnected, FrameReceived


class _FakeDevice:
    name = "omi"
    address = "local-uuid"


class _FakeClient:
    """Minimal async-context stand-in for BleakClient.

    Returns a supported codec so the real _read_device_info / codec check pass. Priming is
    stubbed per-test (return True/False) to model a settled vs never-settled stream, since
    B2 moved the on_client announce to AFTER priming succeeds.
    """

    def __init__(self, device, disconnected_callback=None) -> None:
        self._disconnected_callback = disconnected_callback

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def read_gatt_char(self, char):
        from escuchito_core.capture import protocol

        if char == protocol.CODEC_CHAR:
            return bytearray([20])  # supported codec id
        return bytearray()

    async def start_notify(self, char, cb) -> None:
        return None

    async def stop_notify(self, char) -> None:
        return None


class _RaisingExitClient(_FakeClient):
    """Fails on context exit, to exercise the events() exception path AFTER an announce."""

    async def __aexit__(self, *exc):
        raise RuntimeError("link dropped during context exit")


class OnClientCallbackTest(unittest.IsolatedAsyncioTestCase):
    """B2: on_client is surfaced ONLY once priming settles, and on_client(None) fires
    exactly once per announced connection (never for a connection that never streamed)."""

    def _make_source(self, recorded, *, stop_on_announce=True):
        def on_client(client):
            recorded.append(client)
            # End the connection right after the announce so the real teardown (finally)
            # runs deterministically; a never-announced connection is stopped by the driver.
            if stop_on_announce and client is not None:
                source._stopped.set()

        source = OmiBleSource(
            first_frame_timeout=0.01,
            prime_attempts=1,
            reconnect_initial_s=0.01,
            reconnect_max_s=0.01,
            on_client=on_client,
        )
        return source

    async def _drive(self, source) -> None:
        async for _event in source.events():
            pass

    async def _drive_until_disconnect(self, source) -> None:
        # For paths where on_client(None) never fires (priming failed): stop the source at
        # the first Disconnected so events() unwinds instead of reconnecting forever.
        async for event in source.events():
            if isinstance(event, Disconnected):
                await source.stop()

    @staticmethod
    def _patches(fake_client):
        async def fake_find(matcher, timeout):
            return _FakeDevice()

        return (
            unittest.mock.patch.object(omi_ble, "BleakClient", fake_client),
            unittest.mock.patch.object(omi_ble.BleakScanner, "find_device_by_filter", fake_find),
        )

    async def test_settled_stream_announces_client_then_none(self) -> None:
        recorded = []
        source = self._make_source(recorded)

        async def prime_ok(*a, **k):  # priming settles -> a stream is flowing
            return True

        source._subscribe_with_priming = prime_ok
        p_client, p_scan = self._patches(_FakeClient)
        with p_client, p_scan:
            await asyncio.wait_for(self._drive(source), timeout=5.0)

        self.assertEqual(_seq(recorded), ["client", None])

    async def test_failed_priming_never_announces_client(self) -> None:
        recorded = []
        source = self._make_source(recorded)

        async def prime_fail(*a, **k):  # priming never settles -> connection torn down
            return False

        source._subscribe_with_priming = prime_fail
        p_client, p_scan = self._patches(_FakeClient)
        with p_client, p_scan:
            await asyncio.wait_for(self._drive_until_disconnect(source), timeout=5.0)

        # B2: a connection that never streamed is NEVER surfaced to the sync layer, and so
        # no on_client(None) fires either -> empty sequence, not [client] or [None].
        self.assertEqual(recorded, [])

    async def test_exception_after_announce_still_single_none(self) -> None:
        recorded = []
        source = self._make_source(recorded)

        async def prime_ok(*a, **k):
            return True

        source._subscribe_with_priming = prime_ok
        # _RaisingExitClient raises on context exit -> the events() except path runs AFTER
        # the announce; the finally must still emit exactly one None.
        p_client, p_scan = self._patches(_RaisingExitClient)
        with p_client, p_scan:
            await asyncio.wait_for(self._drive(source), timeout=5.0)

        self.assertEqual(_seq(recorded), ["client", None])


class _RecordingClient:
    """Async-context BleakClient stand-in that records notify subscribe/unsubscribe calls
    and lets a test push audio packets through a captured notify callback. Every constructed
    instance appends itself to the class-level INSTANCES list so a test can inspect connection
    N after a reconnect."""

    INSTANCES: list["_RecordingClient"] = []

    def __init__(self, device, disconnected_callback=None) -> None:
        self._disconnected_callback = disconnected_callback
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.notify_cbs: dict[str, object] = {}
        _RecordingClient.INSTANCES.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def read_gatt_char(self, char):
        from escuchito_core.capture import protocol

        if char == protocol.CODEC_CHAR:
            return bytearray([20])  # supported codec id
        return bytearray()

    async def start_notify(self, char, cb) -> None:
        self.started.append(char)
        self.notify_cbs[char] = cb

    async def stop_notify(self, char) -> None:
        self.stopped.append(char)


def _audio_packet(counter: int, payload: bytes) -> bytes:
    # 2-byte LE counter + 1-byte fragment index (0 = frame start) + Opus payload.
    return counter.to_bytes(2, "little") + b"\x00" + payload


class MutableAudioSubscriptionTest(unittest.IsolatedAsyncioTestCase):
    """Task 3 (FR-2): unsubscribe_audio()/subscribe_audio() on the OPEN client, without a
    reconnect, without re-firing the on_client announce, and with a reconnect-while-muted
    landing back in connected-idle rather than capturing."""

    def setUp(self) -> None:
        _RecordingClient.INSTANCES = []

    @staticmethod
    def _patches():
        async def fake_find(matcher, timeout):
            return _FakeDevice()

        return (
            unittest.mock.patch.object(omi_ble, "BleakClient", _RecordingClient),
            unittest.mock.patch.object(omi_ble.BleakScanner, "find_device_by_filter", fake_find),
        )

    @staticmethod
    async def _prime_ok(client, on_notify, frames, disconnected):
        # Stand in for the cold-start priming loop: register the real notify callback (so a
        # test can push frames) and report the stream as settled.
        from escuchito_core.capture import protocol

        await client.start_notify(protocol.AUDIO_CHAR, on_notify)
        return True

    async def _wait(self, predicate, timeout=3.0):
        import time as _t

        deadline = _t.monotonic() + timeout
        while _t.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    async def test_mute_keeps_client_connected_without_reannounce(self) -> None:
        from escuchito_core.capture import protocol

        recorded: list = []
        announced = asyncio.Event()
        source = OmiBleSource(first_frame_timeout=0.01, prime_attempts=1,
                              reconnect_initial_s=0.01, reconnect_max_s=0.01,
                              on_client=lambda c: (recorded.append(c), announced.set()))
        source._subscribe_with_priming = self._prime_ok

        p_client, p_scan = self._patches()
        with p_client, p_scan:
            task = asyncio.ensure_future(self._drive(source))
            self.assertTrue(await self._wait(announced.is_set))

            # A live, capturing connection: audio subscribed, client held.
            self.assertTrue(source._audio_subscribed)
            self.assertIsNotNone(source._client)

            muted = await source.unsubscribe_audio()
            self.assertTrue(muted)
            client = _RecordingClient.INSTANCES[0]
            self.assertIn(protocol.AUDIO_CHAR, client.stopped)   # audio unsubscribed
            self.assertFalse(source._audio_subscribed)           # ... but still connected
            self.assertIsNotNone(source._client)
            self.assertEqual(_seq(recorded), ["client"])         # NO re-announce, no None

            await source.stop()
            await asyncio.wait_for(task, timeout=3.0)
        # Exactly one announce + one teardown None across the whole life of the link.
        self.assertEqual(_seq(recorded), ["client", None])

    async def test_resubscribe_from_idle_restarts_frames(self) -> None:
        from escuchito_core.capture import protocol

        recorded: list = []
        announced = asyncio.Event()
        frames_out: list = []
        source = OmiBleSource(first_frame_timeout=0.01, prime_attempts=1,
                              reconnect_initial_s=0.01, reconnect_max_s=0.01,
                              on_client=lambda c: (recorded.append(c), announced.set()))
        # Come up muted/idle: no audio subscription on connect (models a reconnect-while-muted
        # or a start-from-idle substrate). The priming branch is skipped entirely.
        source._audio_wanted = False

        p_client, p_scan = self._patches()
        with p_client, p_scan:
            task = asyncio.ensure_future(self._drive(source, sink=frames_out))
            self.assertTrue(await self._wait(announced.is_set))
            self.assertFalse(source._audio_subscribed)       # idle: nothing streaming
            client = _RecordingClient.INSTANCES[0]
            self.assertNotIn(protocol.AUDIO_CHAR, client.started)

            started = await source.subscribe_audio()         # start-from-idle
            self.assertTrue(started)
            self.assertTrue(source._audio_subscribed)
            self.assertIn(protocol.AUDIO_CHAR, client.started)

            # Push two frame-start packets; the second completes the first frame -> it must
            # surface as a FrameReceived out of the running events() loop.
            cb = client.notify_cbs[protocol.AUDIO_CHAR]
            cb(None, _audio_packet(0, b"AUDIO1"))
            cb(None, _audio_packet(1, b"AUDIO2"))
            self.assertTrue(await self._wait(
                lambda: any(isinstance(e, FrameReceived) and e.payload == b"AUDIO1"
                            for e in frames_out)))

            await source.stop()
            await asyncio.wait_for(task, timeout=3.0)

    async def test_reconnect_while_muted_lands_in_idle_not_capturing(self) -> None:
        from escuchito_core.capture import protocol

        recorded: list = []
        source = OmiBleSource(first_frame_timeout=0.01, prime_attempts=1,
                              reconnect_initial_s=0.01, reconnect_max_s=0.01,
                              on_client=lambda c: recorded.append(c))
        source._subscribe_with_priming = self._prime_ok

        p_client, p_scan = self._patches()
        with p_client, p_scan:
            task = asyncio.ensure_future(self._drive(source))
            # First connection comes up capturing (audio subscribed) and announces.
            self.assertTrue(await self._wait(
                lambda: source._audio_subscribed and source._client is not None))

            await source.unsubscribe_audio()          # mute: _audio_wanted -> False
            self.assertFalse(source._audio_wanted)

            # Force a BLE disconnect on connection 1; events() tears down and reconnects.
            source._disconnected.set()

            # Wait for connection 2 to come up and re-announce (two non-None announces total).
            self.assertTrue(await self._wait(
                lambda: len([c for c in recorded if c is not None]) >= 2))

            # Connection 2 is IDLE: no audio subscription, and priming was skipped so the 2nd
            # client never received a start_notify(AUDIO_CHAR).
            self.assertFalse(source._audio_subscribed)
            self.assertFalse(source._audio_wanted)
            second = _RecordingClient.INSTANCES[1]
            self.assertNotIn(protocol.AUDIO_CHAR, second.started)

            await source.stop()
            await asyncio.wait_for(task, timeout=3.0)

    async def _drive(self, source, sink=None) -> None:
        async for event in source.events():
            if sink is not None:
                sink.append(event)


class BackoffTest(unittest.IsolatedAsyncioTestCase):
    """V2-added (no V1 counterpart): deterministic assertion of the already-ported
    events() reconnect backoff. Exercises the real backoff arithmetic in the ported
    omi_ble.events() with discovery forced to keep failing; asserts the exponential
    doubling and the reconnect_max_s cap, so any future edit that changes the backoff
    schedule is caught. Ports no behaviour; only pins it."""

    async def test_discovery_failure_backoff_doubles_and_caps(self) -> None:
        source = OmiBleSource(reconnect_initial_s=1.0, reconnect_max_s=8.0)
        sleeps: list[float] = []
        calls = {"n": 0}

        async def fake_discover():
            calls["n"] += 1
            if calls["n"] >= 6:          # stop before the 6th sleep so the loop unwinds
                source._stopped.set()
            return None                  # discovery always fails -> backoff path each pass

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        source._discover = fake_discover
        source._sleep = fake_sleep

        async for _event in source.events():
            pass

        # 1 -> 2 -> 4 -> 8 -> 8 (capped at reconnect_max_s), then stopped before sleeping again.
        self.assertEqual(sleeps, [1.0, 2.0, 4.0, 8.0, 8.0])


def _seq(recorded):
    return ["client" if c is not None else None for c in recorded]


if __name__ == "__main__":
    unittest.main()

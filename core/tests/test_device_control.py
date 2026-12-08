"""Device-control unit tests (plan task 20): button parse/classify/FSM and the haptic writer.

Stdlib unittest only (pytest is not installed). No BLE: the button side is pure byte
parsing, and the haptic side drives a recording stub client so every write can be asserted
`response=True` (L3). Button payloads use the EXACT on-wire format from the probe logs:
int32[2] little-endian, 8 bytes, first int = event code.

The ParseTest / ClassifierTest / HapticWriterTest classes are ported from V1's
`tests/test_device_control.py` (behaviour-identical). There is no capture-coordinator test:
FR-8's pending-capture-start is superseded by FR-56 (capture and drain run concurrently; a
capture-start is never deferred), so no coordinator layer exists by design.
"""

import struct
import unittest

from escuchito_core.capture.device_control import protocol
from escuchito_core.capture.device_control.buttons import ButtonClassifier, Tap
from escuchito_core.capture.device_control.haptics import HapticWriter


def _payload(code: int) -> bytes:
    """Build a real-probe-format button payload: int32[2] LE, 8 bytes."""
    return struct.pack("<ii", code, 0)


# The literal bytes the probe logged, to prove we parse the real wire format.
_SINGLE_RAW = bytes.fromhex("0100000000000000")
_DOUBLE_RAW = bytes.fromhex("0200000000000000")
_RELEASE_RAW = bytes.fromhex("0500000000000000")


class ParseTest(unittest.TestCase):
    def test_parses_probe_log_literals(self) -> None:
        self.assertEqual(protocol.parse_event(_SINGLE_RAW), 1)
        self.assertEqual(protocol.parse_event(_DOUBLE_RAW), 2)
        self.assertEqual(protocol.parse_event(_RELEASE_RAW), 5)

    def test_parse_matches_struct_unpack_semantics(self) -> None:
        # Identical to the spike: struct.unpack("<i", data[:4]).
        for code in (0, 1, 2, 3, 4, 5):
            self.assertEqual(protocol.parse_event(_payload(code)), code)

    def test_short_payload_is_unknown_not_raise(self) -> None:
        self.assertEqual(protocol.parse_event(b"\x01\x00"), int(protocol.ButtonEvent.UNKNOWN))
        self.assertEqual(protocol.parse_event(b""), int(protocol.ButtonEvent.UNKNOWN))

    def test_classify_maps_codes(self) -> None:
        self.assertEqual(protocol.classify(1), protocol.ButtonEvent.SINGLE_TAP)
        self.assertEqual(protocol.classify(2), protocol.ButtonEvent.DOUBLE_TAP)
        self.assertEqual(protocol.classify(5), protocol.ButtonEvent.RELEASE)
        self.assertEqual(protocol.classify(4), protocol.ButtonEvent.PRESS)
        self.assertEqual(protocol.classify(99), protocol.ButtonEvent.UNKNOWN)


class ClassifierTest(unittest.TestCase):
    def test_single_tap_then_release_trailer_ignored(self) -> None:
        # Every tap in the probe log is followed by a RELEASE 30-255ms later; it MUST be
        # ignored while the tap itself surfaces.
        c = ButtonClassifier()
        self.assertEqual(c.feed(_SINGLE_RAW, now=10.000), Tap.SINGLE)
        for trailer_dt in (0.030, 0.045, 0.166, 0.255):  # the observed trailer window
            self.assertIsNone(c.feed(_RELEASE_RAW, now=10.000 + trailer_dt))

    def test_double_tap_then_release_trailer_ignored(self) -> None:
        c = ButtonClassifier()
        self.assertEqual(c.feed(_DOUBLE_RAW, now=55.466), Tap.DOUBLE)
        self.assertIsNone(c.feed(_RELEASE_RAW, now=55.706))  # +0.240s trailer (run3.log)

    def test_press_and_long_and_unknown_never_actionable(self) -> None:
        c = ButtonClassifier()
        self.assertIsNone(c.feed(_payload(4), now=1.0))   # PRESS never handled (FR-1)
        self.assertIsNone(c.feed(_payload(3), now=2.0))   # LONG_TAP dead code (C-2)
        self.assertIsNone(c.feed(_payload(99), now=3.0))  # unmapped -> UNKNOWN
        self.assertIsNone(c.feed(b"\x01", now=4.0))       # short payload -> UNKNOWN

    def test_two_singles_450ms_apart_are_two_taps_not_debounced(self) -> None:
        # SAT-8 unit analog: two deliberate SINGLEs ~450-480ms apart must BOTH surface
        # (the firmware only emits two SINGLEs when they are too far apart to be a DOUBLE).
        c = ButtonClassifier()
        self.assertEqual(c.feed(_SINGLE_RAW, now=149.756), Tap.SINGLE)
        self.assertEqual(c.feed(_SINGLE_RAW, now=150.236), Tap.SINGLE)  # +0.450s

    def test_duplicate_same_tap_within_window_is_debounced(self) -> None:
        # A stray re-notification of the same value within the debounce window is dropped.
        c = ButtonClassifier(debounce_window_s=0.3)
        self.assertEqual(c.feed(_SINGLE_RAW, now=1.000), Tap.SINGLE)
        self.assertIsNone(c.feed(_SINGLE_RAW, now=1.100))  # +0.100s duplicate -> dropped
        self.assertEqual(c.feed(_SINGLE_RAW, now=1.500), Tap.SINGLE)  # +0.400s -> real

    def test_release_between_two_taps_does_not_block_second_tap(self) -> None:
        # The real stream is TAP, RELEASE, TAP, RELEASE ... the interposed RELEASE must not
        # reset or block the debounce accounting for the next actionable tap.
        c = ButtonClassifier()
        self.assertEqual(c.feed(_SINGLE_RAW, now=0.000), Tap.SINGLE)
        self.assertIsNone(c.feed(_RELEASE_RAW, now=0.045))
        self.assertEqual(c.feed(_DOUBLE_RAW, now=0.100), Tap.DOUBLE)  # different tap -> passes
        self.assertIsNone(c.feed(_RELEASE_RAW, now=0.300))

    def test_full_probe_run3_head_stream_classifies(self) -> None:
        # Replay the head of run3.log (SINGLE+RELEASE x5, then a DOUBLE+RELEASE) and assert
        # exactly the actionable taps survive, in order.
        stream = [
            (_SINGLE_RAW, 14.830), (_RELEASE_RAW, 14.875),
            (_SINGLE_RAW, 26.260), (_RELEASE_RAW, 26.290),
            (_SINGLE_RAW, 34.105), (_RELEASE_RAW, 34.151),
            (_SINGLE_RAW, 42.043), (_RELEASE_RAW, 42.086),
            (_SINGLE_RAW, 47.218), (_RELEASE_RAW, 47.246),
            (_DOUBLE_RAW, 55.466), (_RELEASE_RAW, 55.706),
        ]
        c = ButtonClassifier()
        got = [c.feed(raw, now=t) for raw, t in stream]
        actionable = [g for g in got if g is not None]
        self.assertEqual(actionable, [Tap.SINGLE] * 5 + [Tap.DOUBLE])


class _RecordingHapticClient:
    """Records every write_gatt_char to the haptic char with its payload + response flag."""

    def __init__(self) -> None:
        self.writes: list[tuple[str, bytes, bool]] = []

    async def write_gatt_char(self, char, data, response=False) -> None:
        self.writes.append((char, bytes(data), response))


class HapticWriterTest(unittest.IsolatedAsyncioTestCase):
    def _writer(self):
        client = _RecordingHapticClient()
        # No real sleeping: record the gap the stopped pattern requests instead.
        gaps: list[float] = []

        async def fake_sleep(s):
            gaps.append(s)

        return client, gaps, HapticWriter(client, gap_s=0.3, sleep=fake_sleep)

    async def test_capture_started_is_one_long_buzz(self) -> None:
        client, _gaps, w = self._writer()
        await w.capture_started()
        self.assertEqual([d for _c, d, _r in client.writes], [bytes([protocol.HAPTIC_LONG])])
        self.assertEqual(client.writes[0][0], protocol.HAPTIC_CHAR)

    async def test_marker_ack_is_one_short_buzz(self) -> None:
        client, _gaps, w = self._writer()
        await w.marker_ack()
        self.assertEqual([d for _c, d, _r in client.writes], [bytes([protocol.HAPTIC_SHORT])])

    async def test_capture_stopped_is_two_short_buzzes_with_a_gap(self) -> None:
        client, gaps, w = self._writer()
        await w.capture_stopped()
        self.assertEqual(
            [d for _c, d, _r in client.writes],
            [bytes([protocol.HAPTIC_SHORT]), bytes([protocol.HAPTIC_SHORT])],
        )
        self.assertEqual(gaps, [0.3])  # ~300ms between the two buzzes

    async def test_every_write_uses_response_true(self) -> None:
        # L3: response=False is silently dropped by macOS/bleak; EVERY haptic write MUST be
        # write-with-response. Exercise the whole vocabulary and assert it on all of them.
        client, _gaps, w = self._writer()
        await w.capture_started()
        await w.capture_stopped()
        await w.marker_ack()
        self.assertTrue(client.writes)  # something was actually written
        self.assertTrue(all(response is True for _c, _d, response in client.writes))
        self.assertTrue(all(char == protocol.HAPTIC_CHAR for char, _d, _r in client.writes))

    async def test_no_client_is_silent_noop(self) -> None:
        # Muted no-ops (and a missing link) write nothing and never raise (silence is the signal).
        w = HapticWriter(client=None)
        await w.capture_started()
        await w.capture_stopped()
        await w.marker_ack()  # no exception


if __name__ == "__main__":
    unittest.main()

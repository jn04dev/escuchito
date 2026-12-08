"""Device claim flow tests (Slice B, B2 / plan task 22).

No Bluetooth: a scripted scanner returns advertisement tuples and a fake link delivers
button notifications on demand, so ranking, confirmation, decline, timeout, re-claim and
the discovery filter are all exercised deterministically. The live half (an actual buzz
and an actual tap) is a task-26 runbook step, not a unit test.
"""
import asyncio
import struct
import unittest
from types import SimpleNamespace

from escuchito_core.capture import claim as claim_mod
from escuchito_core.capture.claim import (
    Candidate,
    ClaimAborted,
    claim_device,
    clear_claim,
    confirm_candidate,
    is_omi,
    persist_claim,
    read_claim,
    scan_candidates,
)
from escuchito_core.capture.device_control import BUTTON_CHAR
from escuchito_core.capture import protocol
from escuchito_core.db import open_db

SINGLE_TAP = struct.pack("<ii", 1, 0)
DOUBLE_TAP = struct.pack("<ii", 2, 0)
RELEASE = struct.pack("<ii", 5, 0)


def _adv(address="AA", name="Omi", rssi=-50, service=True):
    device = SimpleNamespace(address=address, name=name)
    advert = SimpleNamespace(
        local_name=name,
        rssi=rssi,
        service_uuids=[protocol.SERVICE_UUID] if service else [],
    )
    return device, advert


class _FakeLink:
    """A BleLink whose button notify can be driven by the test."""

    def __init__(self, address, *, connectable=True, tap=None, notify_error=None):
        self.address = address
        self.connectable = connectable
        self.tap = tap
        self.notify_error = notify_error
        self.client = SimpleNamespace(name="fake")
        self.connected = False
        self.disconnected = False
        self.stopped = []
        self.notify_ready = False

    async def connect(self):
        self.connected = self.connectable
        return self.connectable

    async def disconnect(self):
        self.disconnected = True

    async def start_notify(self, char, callback):
        if self.notify_error is not None:
            raise self.notify_error
        if char == BUTTON_CHAR and self.tap is not None:
            self.notify_ready = True
            # Deliver the scripted tap on the next loop turn, the way a real
            # notification arrives after start_notify returns.
            asyncio.get_running_loop().call_soon(callback, char, self.tap)

    async def stop_notify(self, char):
        self.stopped.append(char)


class _FakeHaptics:
    def __init__(self, error=None):
        self.buzzes = 0
        self.error = error

    def set_client(self, client):
        pass

    async def capture_started(self):
        self.buzzes += 1
        if self.error is not None:
            raise self.error


def _scanner(items):
    async def _scan(timeout=None):
        return items

    return _scan


class MatchRuleTest(unittest.TestCase):
    def test_service_uuid_or_name_hint_matches(self):
        self.assertTrue(is_omi("anything", [protocol.SERVICE_UUID]))
        self.assertTrue(is_omi("My Omi", []))
        self.assertTrue(is_omi("friend device", None))

    def test_an_unrelated_device_does_not_match(self):
        self.assertFalse(is_omi("Someone's Headphones", []))


class ScanTest(unittest.IsolatedAsyncioTestCase):
    async def test_candidates_are_ranked_strongest_first(self):
        items = [_adv("A", rssi=-80), _adv("B", rssi=-40), _adv("C", rssi=-60)]
        found = await scan_candidates(_scanner(items))
        self.assertEqual([c.address for c in found], ["B", "C", "A"])

    async def test_an_unknown_rssi_sorts_last_not_first(self):
        """'Unknown' must never outrank a measured reading."""
        items = [_adv("A", rssi=None), _adv("B", rssi=-90)]
        found = await scan_candidates(_scanner(items))
        self.assertEqual([c.address for c in found], ["B", "A"])

    async def test_non_omi_advertisements_are_filtered_out(self):
        items = [_adv("A"), _adv("B", name="Headphones", service=False)]
        found = await scan_candidates(_scanner(items))
        self.assertEqual([c.address for c in found], ["A"])

    async def test_an_empty_room_returns_nothing(self):
        self.assertEqual(await scan_candidates(_scanner([])), [])


class ClaimTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = open_db(":memory:")
        self.links = {}

    def tearDown(self):
        self.conn.close()

    def _factory(self, **kw):
        def _make(address):
            link = _FakeLink(address, **kw.get(address, kw.get("_default", {})))
            self.links[address] = link
            return link

        return _make

    async def test_a_single_tap_claims_that_device(self):
        found = await claim_device(
            self.conn,
            self._factory(_default={"tap": SINGLE_TAP}),
            scanner=_scanner([_adv("MINE", name="My Omi", rssi=-40)]),
            haptics=_FakeHaptics(),
        )

        self.assertEqual(found.address, "MINE")
        stored = read_claim(self.conn)
        self.assertEqual(stored.address, "MINE")
        self.assertEqual(stored.name, "My Omi")

    async def test_structured_states_wait_for_button_ready_and_pair(self):
        states = []
        link = None

        def factory(address):
            nonlocal link
            link = _FakeLink(address, tap=SINGLE_TAP)
            return link

        await claim_device(
            self.conn,
            factory,
            scanner=_scanner([_adv("MINE", name="My Omi")]),
            haptics=_FakeHaptics(),
            on_state=lambda state: states.append((dict(state), link.notify_ready if link else False)),
        )

        self.assertEqual([state[0]["phase"] for state in states],
                         ["scanning", "connecting", "confirming", "paired"])
        confirming = next(state for state in states if state[0]["phase"] == "confirming")
        self.assertTrue(confirming[1])
        self.assertEqual(confirming[0]["candidate_name"], "My Omi")
        self.assertEqual(confirming[0]["index"], 1)
        self.assertEqual(confirming[0]["total"], 1)
        self.assertEqual(confirming[0]["timeout_s"], claim_mod.DEFAULT_CONFIRM_TIMEOUT_S)

    async def test_structured_failure_states_report_not_found(self):
        states = []
        with self.assertRaises(ClaimAborted):
            await claim_device(self.conn, self._factory(), scanner=_scanner([]), on_state=states.append)
        self.assertEqual(states, [
            {"phase": "scanning"},
            {"phase": "failed", "reason": "not_found"},
        ])

    async def test_structured_failure_states_report_not_confirmed(self):
        states = []
        with self.assertRaises(ClaimAborted):
            await claim_device(
                self.conn,
                self._factory(_default={"tap": None}),
                scanner=_scanner([_adv("A")]),
                haptics=_FakeHaptics(),
                confirm_timeout_s=0.01,
                on_state=states.append,
            )
        self.assertEqual([state["phase"] for state in states],
                         ["scanning", "connecting", "confirming", "not_confirmed", "failed"])
        self.assertEqual(states[-1], {"phase": "failed", "reason": "not_confirmed"})

    async def test_raising_confirmation_state_callback_does_not_break_cleanup(self):
        link = _FakeLink("A", tap=SINGLE_TAP)

        def raising_callback(_state):
            raise RuntimeError("UI closed")

        confirmed = await confirm_candidate(
            link,
            haptics=_FakeHaptics(),
            on_state=raising_callback,
        )

        self.assertTrue(confirmed)
        self.assertEqual(link.stopped, [BUTTON_CHAR])

    async def test_the_claim_is_what_the_supervisor_reads(self):
        """The meta key IS the contract with the daemon's discovery filter."""
        await claim_device(
            self.conn,
            self._factory(_default={"tap": SINGLE_TAP}),
            scanner=_scanner([_adv("MINE")]),
            haptics=_FakeHaptics(),
        )
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='device.claimed_address'"
        ).fetchone()
        self.assertEqual(row["value"], "MINE")

    async def test_a_double_tap_declines_and_the_next_candidate_is_offered(self):
        """A double tap is a deliberate 'not this one', so a user can move the flow
        along instead of waiting out the timeout."""
        def _make(address):
            link = _FakeLink(address, tap=DOUBLE_TAP if address == "FIRST" else SINGLE_TAP)
            self.links[address] = link
            return link

        found = await claim_device(
            self.conn, _make,
            scanner=_scanner([_adv("FIRST", rssi=-30), _adv("SECOND", rssi=-70)]),
            haptics=_FakeHaptics(),
        )

        self.assertEqual(found.address, "SECOND")
        self.assertTrue(self.links["FIRST"].disconnected)

    async def test_no_tap_within_the_timeout_moves_on(self):
        with self.assertRaises(ClaimAborted):
            await claim_device(
                self.conn,
                self._factory(_default={"tap": None}),
                scanner=_scanner([_adv("A")]),
                haptics=_FakeHaptics(),
                confirm_timeout_s=0.05,
            )
        self.assertIsNone(read_claim(self.conn))

    async def test_a_release_trailer_is_not_a_confirmation(self):
        with self.assertRaises(ClaimAborted):
            await claim_device(
                self.conn,
                self._factory(_default={"tap": RELEASE}),
                scanner=_scanner([_adv("A")]),
                haptics=_FakeHaptics(),
                confirm_timeout_s=0.05,
            )

    async def test_an_empty_room_aborts_with_an_actionable_message(self):
        with self.assertRaises(ClaimAborted) as caught:
            await claim_device(self.conn, self._factory(), scanner=_scanner([]))
        self.assertIn("phone app", str(caught.exception))

    async def test_a_candidate_that_will_not_connect_is_skipped(self):
        def _make(address):
            link = _FakeLink(
                address,
                connectable=(address == "SECOND"),
                tap=SINGLE_TAP,
            )
            self.links[address] = link
            return link

        found = await claim_device(
            self.conn, _make,
            scanner=_scanner([_adv("FIRST", rssi=-30), _adv("SECOND", rssi=-70)]),
            haptics=_FakeHaptics(),
        )
        self.assertEqual(found.address, "SECOND")

    async def test_a_device_with_no_button_service_cannot_be_claimed(self):
        """Without buttons there is no way to confirm, and proximity alone must never
        be enough to bind a device."""
        with self.assertRaises(ClaimAborted):
            await claim_device(
                self.conn,
                self._factory(_default={"notify_error": RuntimeError("no button char")}),
                scanner=_scanner([_adv("A")]),
                haptics=_FakeHaptics(),
                confirm_timeout_s=0.05,
            )

    async def test_a_silent_buzz_still_allows_confirmation(self):
        """The buzz is a prompt, not a precondition: a device that will not buzz can
        still be tapped."""
        found = await claim_device(
            self.conn,
            self._factory(_default={"tap": SINGLE_TAP}),
            scanner=_scanner([_adv("A")]),
            haptics=_FakeHaptics(error=RuntimeError("no haptic char")),
        )
        self.assertEqual(found.address, "A")

    async def test_every_link_is_disconnected_even_when_nothing_is_claimed(self):
        with self.assertRaises(ClaimAborted):
            await claim_device(
                self.conn,
                self._factory(_default={"tap": None}),
                scanner=_scanner([_adv("A"), _adv("B")]),
                haptics=_FakeHaptics(),
                confirm_timeout_s=0.05,
            )
        self.assertTrue(all(link.disconnected for link in self.links.values()))

    async def test_a_failed_reclaim_leaves_the_previous_claim_intact(self):
        """Re-claiming and failing must not strand the user with no device at all."""
        persist_claim(self.conn, Candidate(address="OLD", name="Old Omi", rssi=None))

        with self.assertRaises(ClaimAborted):
            await claim_device(
                self.conn,
                self._factory(_default={"tap": None}),
                scanner=_scanner([_adv("NEW")]),
                haptics=_FakeHaptics(),
                confirm_timeout_s=0.05,
            )

        self.assertEqual(read_claim(self.conn).address, "OLD")

    async def test_a_successful_reclaim_replaces_the_previous_claim(self):
        persist_claim(self.conn, Candidate(address="OLD", name="Old Omi", rssi=None))

        await claim_device(
            self.conn,
            self._factory(_default={"tap": SINGLE_TAP}),
            scanner=_scanner([_adv("NEW", name="New Omi")]),
            haptics=_FakeHaptics(),
        )

        stored = read_claim(self.conn)
        self.assertEqual(stored.address, "NEW")
        self.assertEqual(stored.name, "New Omi")


class ClaimStoreTest(unittest.TestCase):
    def setUp(self):
        self.conn = open_db(":memory:")

    def tearDown(self):
        self.conn.close()

    def test_no_claim_reads_as_none(self):
        self.assertIsNone(read_claim(self.conn))

    def test_release_forgets_the_device_and_reports_whether_there_was_one(self):
        persist_claim(self.conn, Candidate(address="A", name="Omi", rssi=-40))
        self.assertTrue(clear_claim(self.conn))
        self.assertIsNone(read_claim(self.conn))
        self.assertFalse(clear_claim(self.conn))

    def test_release_touches_only_the_claim_keys(self):
        """Releasing a device is a pairing decision, never a data decision."""
        persist_claim(self.conn, Candidate(address="A", name="Omi", rssi=-40))
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('device.storage_files', '12')"
        )

        clear_claim(self.conn)

        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='device.storage_files'"
        ).fetchone()
        self.assertEqual(row["value"], "12")

    def test_the_rssi_is_not_persisted(self):
        """Signal strength is a property of a moment, not of the device."""
        persist_claim(self.conn, Candidate(address="A", name="Omi", rssi=-40))
        self.assertIsNone(read_claim(self.conn).rssi)


if __name__ == "__main__":
    unittest.main()

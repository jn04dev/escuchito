"""App-level recognise flow (two-device goal items 1 and 3).

Driven through ``AppService``: the RPC handlers, the status snapshot the UI renders, and
the two invariants that matter most for Paired-Omi: recognition never stops the supervisor
and never changes the claim. Bluetooth is replaced by the same scripted scanner and
read-only client as ``test_recognise``; work runs inline instead of on a thread.
"""
import threading
import unittest
from unittest import mock

from escuchito_core.capture import protocol, recognise
from escuchito_core.capture.claim import Candidate, persist_claim
from escuchito_core.recognition_service import RecognitionService

from tests import test_app_service as _app_tests
from tests.test_app_service import FakeServer
from tests.test_recognise import (
    PAIRED_OMI, NEVER, SECOND, TEST_BOUND_S, THIRD, _ReadOnlyClient, _scanner)


class _FlowBase(unittest.TestCase):
    make_app = _app_tests.AppServiceTests.make_app

    def setUp(self):
        self.app = self.make_app(consent=True)
        self.app._start_children()
        # A claim that a broken refusal lets through must not reach real Bluetooth: the real
        # worker scans with bleak (MEPCR-12). Record it instead.
        self.claims = []
        self.app._claim_worker = lambda: self.claims.append("claim")
        self.supervisor = next(p for p in self.app._test_procs if p.argv[-1] == "supervisor")
        conn = self.app._conn()
        try:
            persist_claim(conn, Candidate(address=PAIRED_OMI, name="Omi", rssi=None))
        finally:
            conn.close()
        self.clients = {}

        def client_factory(address):
            return self.clients.setdefault(address, _ReadOnlyClient())

        self.app.recognition = RecognitionService(
            self.app._conn,
            blocked_reason=self.app._recognition_blocked,
            runner=lambda work: work(),
            scanner=_scanner((THIRD, -80), (SECOND, -55)),
            client_factory=client_factory,
        )
        self.server = FakeServer()
        self.app._register(self.server)

    def _claim_rows(self):
        conn = self.app._conn()
        try:
            return conn.execute(
                "SELECT key, value FROM meta WHERE key LIKE 'device.claimed_%' ORDER BY key"
            ).fetchall()
        finally:
            conn.close()

    def _rpc(self, name, params=None):
        return self.server.handlers[name](params)


class RecognitionFlowTest(_FlowBase):
    def test_scan_offers_other_omis_by_signal_and_leaves_paired_omi_alone(self):
        claim = [tuple(r) for r in self._claim_rows()]
        self._rpc("device.recognise.scan", {})
        state = self.app._snapshot()["recognition"]
        self.assertEqual(state["phase"], "choose")
        self.assertEqual([c["address"] for c in state["candidates"]], [SECOND, THIRD])
        self.assertEqual([c["rssi"] for c in state["candidates"]], [-55, -80])
        self.assertFalse(self.supervisor.terminated)
        self.assertEqual([tuple(r) for r in self._claim_rows()], claim)

    def test_check_stores_the_device_and_the_snapshot_shows_it(self):
        claim = [tuple(r) for r in self._claim_rows()]
        self._rpc("device.recognise.scan", {})
        self._rpc("device.recognise.check", {"address": SECOND})
        snap = self.app._snapshot()
        self.assertEqual(snap["recognition"]["phase"], "recognised")
        [entry] = snap["recognised_devices"]
        self.assertEqual(entry["address"], SECOND)
        self.assertEqual(entry["check"]["firmware_revision"], "3.0.19")
        self.assertEqual(entry["check"]["model_number"], "Omi CV 1")
        self.assertEqual(entry["check"]["codec_name"], "opus-fs320")
        self.assertEqual(entry["check"]["battery"], 87)
        self.assertEqual(self.clients[SECOND].forbidden, [])
        self.assertFalse(self.supervisor.terminated)
        self.assertEqual([tuple(r) for r in self._claim_rows()], claim)
        self.assertEqual(snap["device"]["id"], PAIRED_OMI)   # Paired-Omi is still the claimed device

    def test_a_failed_connect_is_reported_and_stores_nothing(self):
        self.clients[SECOND] = _ReadOnlyClient(connect_error=OSError("busy"))
        self._rpc("device.recognise.check", {"address": SECOND})
        snap = self.app._snapshot()
        self.assertEqual(snap["recognition"]["phase"], "failed")
        self.assertIn("could not connect", snap["recognition"]["message"])
        self.assertEqual(snap["recognised_devices"], [])
        self.assertFalse(self.supervisor.terminated)

    def test_a_failed_recheck_keeps_the_device_with_its_error(self):
        self._rpc("device.recognise.check", {"address": SECOND})
        self.clients[SECOND] = _ReadOnlyClient(connect_error=OSError("busy"))
        self._rpc("device.recognise.check", {"address": SECOND})
        [entry] = self.app._snapshot()["recognised_devices"]
        self.assertEqual(entry["check"]["firmware_revision"], "3.0.19")
        self.assertIn("could not connect", entry["last_error"]["message"])

    def test_forget_removes_the_device(self):
        self._rpc("device.recognise.check", {"address": SECOND})
        self.assertEqual(self._rpc("device.recognise.forget", {"address": SECOND}), {"forgotten": True})
        self.assertEqual(self.app._snapshot()["recognised_devices"], [])

    def test_the_claimed_device_cannot_be_recognised(self):
        self._rpc("device.recognise.check", {"address": PAIRED_OMI})
        state = self.app._snapshot()["recognition"]
        self.assertEqual(state["phase"], "failed")
        self.assertNotIn(PAIRED_OMI, self.clients)   # never connected

    def test_the_claimed_device_in_lower_case_is_never_connected_to_or_stored(self):
        # M2DADV-2: a hand-made RPC call naming Paired-Omi in lower case.
        self._rpc("device.recognise.check", {"address": PAIRED_OMI.lower()})
        snap = self.app._snapshot()
        self.assertEqual(snap["recognition"]["phase"], "failed")
        self.assertEqual(self.clients, {})               # never connected
        self.assertEqual(snap["recognised_devices"], [])
        conn = self.app._conn()
        try:
            stored = conn.execute(
                "SELECT key FROM meta WHERE key LIKE 'device.registry.%'").fetchall()
        finally:
            conn.close()
        self.assertEqual(stored, [])

    def test_a_scan_never_offers_the_claimed_device_in_lower_case(self):
        self.app.recognition = RecognitionService(
            self.app._conn, blocked_reason=self.app._recognition_blocked,
            runner=lambda work: work(), scanner=_scanner((PAIRED_OMI.lower(), -40), (SECOND, -55)),
            client_factory=lambda address: self.clients.setdefault(address, _ReadOnlyClient()))
        self.app.recognition.handlers()["device.recognise.scan"]({})
        state = self.app._snapshot()["recognition"]
        self.assertEqual([c["address"] for c in state["candidates"]], [SECOND])

    def test_an_rpc_address_that_does_not_validate_is_refused(self):
        for method in ("device.recognise.check", "device.recognise.forget"):
            for bad in ("not-an-address", SECOND + ".check", "", None, 7):
                with self.assertRaises(ValueError, msg=(method, bad)):
                    self._rpc(method, {"address": bad})
        self.assertEqual(self.clients, {})
        self.assertFalse(self.app.recognition.busy)

    def test_a_lower_case_rpc_address_reaches_the_same_device(self):
        self._rpc("device.recognise.check", {"address": SECOND.lower()})
        [entry] = self.app._snapshot()["recognised_devices"]
        self.assertEqual(entry["address"], SECOND)
        self.assertEqual(list(self.clients), [SECOND])
        self.assertEqual(self._rpc("device.recognise.forget", {"address": SECOND.lower()}),
                         {"forgotten": True})

    def test_recognising_and_pairing_exclude_each_other(self):
        self.app._claiming = True
        with self.assertRaises(ValueError):
            self._rpc("device.recognise.scan", {})
        self.app._claiming = False
        self.app.recognition._busy = True
        with self.assertRaises(ValueError):
            self._rpc("device.claim", {})
        self.assertFalse(self.supervisor.terminated)
        self.assertEqual(self.claims, [])

    def test_recognition_needs_consent_and_the_desktop_app(self):
        from escuchito_core.settings import Settings
        self.app.settings = Settings(consent_accepted=False)
        with self.assertRaises(ValueError):
            self._rpc("device.recognise.scan", {})
        self.app.settings = Settings(consent_accepted=True)
        self.app._client_mode = True
        with self.assertRaises(ValueError):
            self._rpc("device.recognise.check", {"address": SECOND})


class RecognitionHangTest(_FlowBase):
    """M2DFGADV-2: a device that connects and never answers its codec read must not leave
    the service busy, or the panel, a re-check and "Pair another device" stay refused."""

    def test_an_unanswered_codec_read_ends_failed_and_not_busy(self):
        self.clients[SECOND] = _ReadOnlyClient(reads={protocol.CODEC_CHAR: NEVER})
        workers = []

        def thread_runner(work):   # a real thread, so a hang cannot hold the suite
            workers.append(threading.Thread(target=work, daemon=True))
            workers[-1].start()

        self.app.recognition._runner = thread_runner
        with mock.patch.object(recognise, "READ_TIMEOUT_S", 0.05):
            self._rpc("device.recognise.check", {"address": SECOND})
            workers[0].join(TEST_BOUND_S)

        self.assertFalse(workers[0].is_alive(), "the check is still waiting on the read")
        state = self.app._snapshot()["recognition"]
        self.assertEqual(state["phase"], "failed")
        self.assertIn("did not report its audio codec", state["message"])
        self.assertFalse(self.app.recognition.busy)
        self.assertEqual(self.clients[SECOND].disconnects, 1)
        self.assertEqual(self._rpc("device.recognise.scan", {}), {"started": True})
        workers[1].join(TEST_BOUND_S)    # let the scan finish before the store is removed


class RecognitionGuardTest(_FlowBase):
    """M2DTN-3, M2DCR-04: every device RPC of the recognition service passes one guard."""

    RPCS = {
        "device.recognise.scan": {},
        "device.recognise.check": {"address": SECOND},
        "device.recognise.forget": {"address": SECOND},
        "device.recognise.dismiss": {},
    }

    def setUp(self):
        super().setUp()
        self._rpc("device.recognise.check", {"address": SECOND})   # one device, phase "recognised"
        self.before = self._recognition_state()

    def _recognition_state(self):
        snap = self.app._snapshot()
        return snap["recognition"], snap["recognised_devices"]

    def _assert_every_rpc_refused(self, needle):
        self.assertEqual(sorted(self.app.recognition.handlers()), sorted(self.RPCS))
        for name, params in self.RPCS.items():
            with self.assertRaises(ValueError, msg=name) as refused:
                self._rpc(name, params)
            self.assertIn(needle, str(refused.exception), name)
        self.assertEqual(self._recognition_state(), self.before)   # nothing forgotten or cleared
        self.assertEqual(list(self.clients), [SECOND])
        self.assertEqual(self.clients[SECOND].connects, 1)          # no second connect

    def test_every_rpc_is_refused_in_client_mode(self):
        self.app._client_mode = True
        self._assert_every_rpc_refused("desktop app")

    def test_every_rpc_is_refused_without_consent(self):
        from escuchito_core.settings import Settings
        self.app.settings = Settings(consent_accepted=False)
        self._assert_every_rpc_refused("consent")

    def test_every_rpc_is_refused_while_a_claim_is_in_progress(self):
        self.app._claiming = True
        self._assert_every_rpc_refused("pairing")

    def test_every_rpc_runs_when_nothing_blocks(self):
        self.assertEqual(self._rpc("device.recognise.dismiss", {}), {"ok": True})
        self.assertEqual(self.app._snapshot()["recognition"], {"phase": "idle"})
        self.assertEqual(self._rpc("device.recognise.forget", {"address": SECOND}),
                         {"forgotten": True})
        self.assertEqual(self._rpc("device.recognise.scan", {}), {"started": True})


if __name__ == "__main__":
    unittest.main()

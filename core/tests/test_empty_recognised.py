"""Empty pendant on a recognised device, from the app process (rulings 2, 4, 7 and 11).

A recognised device is emptied as the recognise check reads it: its own client, in the app
process, never the paired device's link and never the command bus. ``device.empty.prepare``
connects, reads the identity fresh, passes the firmware gate, sends the one LIST probe,
reads the count and holds the link for the confirm; ``device.empty.confirm`` with that
link's token starts the run on it. Everything else ends the hold with no delete. No
Bluetooth: scripted pendants, the real ``StorageSync`` and run driver.
"""
import json
import threading
import time
import unittest
from unittest import mock

from escuchito_core import empty_service
from escuchito_core.capture import protocol as capture_protocol
from escuchito_core.capture.claim import Candidate, persist_claim
from escuchito_core.capture.device_registry import save_recognition
from escuchito_core.capture.device_sync import empty_run as er
from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture.recognise import Recognition
from escuchito_core.empty_service import EmptyPendantService
from escuchito_core.recognition_service import Radio, RecognitionService

from tests import test_app_service as app_tests
from tests._empty_fakes import PAIRED_OMI, SECOND, THIRD, EmptyPendant, speed_up
from tests.test_app_service import FakeServer

BOUND_S = 10.0


def wait_for(predicate, timeout=BOUND_S):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _recognition(address, firmware="3.0.19"):
    return Recognition(address=address, name="Omi", firmware_revision=firmware,
                       hardware_revision="5.0", model_number="Omi CV 1",
                       manufacturer="Based Hardware", codec_id=21, codec_name="opus-fs320",
                       battery=80, services=[], checked_at="2026-10-13T20:00:00+00:00")


class _Base(unittest.TestCase):
    make_app = app_tests.AppServiceTests.make_app

    def setUp(self):
        for name, value in (("REPLY_DEADLINE_S", 0.5), ("STATUS_DEADLINE_S", 0.5)):
            patcher = mock.patch.object(er, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        speed_up(self)
        self.app = self.make_app(consent=True)
        self.app._start_children()
        conn = self.app._conn()
        try:
            persist_claim(conn, Candidate(address=PAIRED_OMI, name="Omi", rssi=None))
            save_recognition(conn, _recognition(SECOND))
            save_recognition(conn, _recognition(THIRD))
        finally:
            conn.close()
        self.pendants = {SECOND: EmptyPendant(4), THIRD: EmptyPendant(2)}
        self.made = []
        self.workers = []
        self.radio = Radio()
        # A recognise scan or check that a broken refusal lets through must not reach real
        # Bluetooth (MEPCR-12): both are recorded here, and find nothing.
        self.recognise_reached = []
        self.app.recognition = RecognitionService(
            self.app._conn, blocked_reason=self.app._recognition_blocked, radio=self.radio,
            runner=self._runner, scanner=self._recognise_scan, client_factory=self._recognise_client)
        self.app.empty = self.service()
        self.server = FakeServer()
        self.app._register(self.server)
        self.addCleanup(self._join)

    def service(self, **kw):
        kw.setdefault("client_factory", self._client)
        kw.setdefault("runner", self._runner)
        return EmptyPendantService(
            self.app._conn, blocked_reason=self.app._recognition_blocked, radio=self.radio,
            status=self.app._snapshot, claiming=lambda: self.app._claiming,
            staging_dir=self.app.paths.staging_dir, **kw)

    def _client(self, address, on_disconnect):
        self.made.append(address)
        pendant = self.pendants[address]
        pendant.disconnected_callback = on_disconnect
        return pendant

    async def _recognise_scan(self, timeout=None):
        self.recognise_reached.append("scan")
        return []

    def _recognise_client(self, address):
        self.recognise_reached.append(("check", address))
        raise OSError("no Bluetooth in these tests")

    def _runner(self, work):
        worker = threading.Thread(target=work, daemon=True)
        self.workers.append(worker)
        worker.start()

    def _join(self):
        session = self.app.empty
        if session._session.get("phase") in ("connecting", "confirm", "running", "stopping"):
            self.rpc("device.empty.cancel", {"address": session._session.get("address")})
        for worker in self.workers:
            worker.join(BOUND_S)

    def rpc(self, name, params=None):
        return self.server.handlers[name](params)

    def session(self):
        return self.app._snapshot()["empty"]["session"]

    def prepared(self, address=SECOND):
        self.assertEqual(self.rpc("device.empty.prepare", {"address": address}), {"started": True})
        self.assertTrue(wait_for(lambda: self.session()["phase"] not in ("connecting",)), self.session())
        return self.session()

    def events(self):
        conn = self.app._conn()
        try:
            return [json.loads(r[0]) for r in conn.execute(
                "SELECT payload FROM events WHERE kind='device_emptied' ORDER BY id")]
        finally:
            conn.close()


class PrepareAndConfirmTest(_Base):
    def test_prepare_reads_the_count_on_the_runs_own_link_and_holds_it(self):
        state = self.prepared()
        self.assertEqual(state["phase"], "confirm")
        self.assertEqual((state["address"], state["count"]), (SECOND, 4))
        self.assertRegex(state["link"], r"^[0-9a-f]{16,}$")
        self.assertTrue(state["read_at"])
        pendant = self.pendants[SECOND]
        self.assertEqual(pendant.commands(), [p.CMD_LIST])     # the one probe, nothing else
        self.assertEqual(pendant.connects, 1)
        self.assertEqual(pendant.disconnects, 0)                 # held for the confirm

    def test_a_confirmed_run_empties_the_recognised_device_and_lets_go(self):
        state = self.prepared()
        self.assertEqual(self.rpc("device.empty.confirm", {"address": SECOND, "link": state["link"]}),
                         {"started": True})
        self.assertTrue(wait_for(lambda: self.session()["phase"] == "ended"))
        final = self.session()
        self.assertEqual((final["outcome"], final["deleted"], final["remaining"]), ("emptied", 4, 0))
        pendant = self.pendants[SECOND]
        self.assertEqual(pendant.storage_writes(), [bytes([p.CMD_LIST])] + [b"\x12\x00"] * 4)
        self.assertTrue(wait_for(lambda: pendant.disconnects == 1))
        [row] = self.events()
        self.assertEqual((row["route"], row["address"], row["outcome"], row["deleted"]),
                         ("recognised", SECOND, "emptied", 4))
        self.assertTrue(wait_for(lambda: self.radio.holder is None))

    def test_the_claimed_address_in_any_case_is_refused(self):
        for address in (PAIRED_OMI, PAIRED_OMI.lower()):
            self.assertEqual(self.rpc("device.empty.prepare", {"address": address}),
                             {"started": False, "reason": "paired_device"})
        self.assertEqual(self.made, [])
        self.assertIsNone(self.radio.holder)

    def test_a_device_that_only_appeared_in_a_scan_is_refused(self):
        other = "1B2C3D4E-5F60-4718-9A2B-3C4D5E6F7A80"
        self.assertEqual(self.rpc("device.empty.prepare", {"address": other}),
                         {"started": False, "reason": "not_recognised"})
        self.assertEqual(self.made, [])

    def test_the_gate_uses_the_identity_read_on_the_runs_own_link(self):
        # The registry's last check read 3.0.19; the device now reports 3.0.21.
        self.pendants[SECOND] = EmptyPendant(4, firmware=b"3.0.21")
        state = self.prepared()
        self.assertEqual((state["phase"], state["reason"]), ("failed", "refused_firmware"))
        pendant = self.pendants[SECOND]
        self.assertFalse(pendant.touched_storage())              # no storage byte at all
        self.assertTrue(wait_for(lambda: pendant.disconnects == 1))
        self.assertTrue(wait_for(lambda: self.radio.holder is None))

    def test_a_firmware_read_that_fails_is_refused_as_unread_not_as_wrong(self):
        # M2DFG2CR-01: the gate refuses it all the same, under its own code.
        self.pendants[SECOND] = EmptyPendant(4)
        self.pendants[SECOND].reads[capture_protocol.FIRMWARE_REV_CHAR] = OSError("no answer")
        state = self.prepared()
        self.assertEqual((state["phase"], state["reason"]), ("failed", "identity_unread"))
        self.assertFalse(self.pendants[SECOND].touched_storage())   # no storage byte at all
        self.assertTrue(wait_for(lambda: self.pendants[SECOND].disconnects == 1))

    def test_a_refused_list_shape_gets_no_delete(self):
        self.pendants[SECOND] = EmptyPendant(4, list_reply=bytes([0x02]) + bytes(range(1, 31)))
        state = self.prepared()
        self.assertEqual((state["phase"], state["reason"]), ("failed", "refused_shape"))
        self.assertEqual(self.pendants[SECOND].commands(), [p.CMD_LIST])
        self.assertTrue(wait_for(lambda: self.pendants[SECOND].disconnects == 1))

    def test_an_empty_device_is_not_offered(self):
        self.pendants[SECOND] = EmptyPendant(0)
        state = self.prepared()
        self.assertEqual((state["phase"], state["reason"]), ("failed", "count_zero"))
        self.assertTrue(wait_for(lambda: self.pendants[SECOND].disconnects == 1))

    def test_a_failed_connect_is_reported_and_touches_nothing(self):
        self.pendants[SECOND] = EmptyPendant(4, connect_error=OSError("busy"))
        state = self.prepared()
        self.assertEqual((state["phase"], state["reason"]), ("failed", "connect_failed"))
        self.assertFalse(self.pendants[SECOND].touched_storage())
        self.assertTrue(wait_for(lambda: self.radio.holder is None))

    def test_an_unconfirmed_prepare_times_out_and_disconnects_with_no_delete(self):
        with mock.patch.object(empty_service, "EMPTY_PREPARE_HOLD_S", 0.2):
            state = self.prepared()
            self.assertEqual(state["phase"], "confirm")
            self.assertTrue(wait_for(lambda: self.session()["phase"] == "failed"))
        self.assertEqual(self.session()["reason"], "confirmation_expired")
        pendant = self.pendants[SECOND]
        self.assertTrue(wait_for(lambda: pendant.disconnects == 1))
        self.assertNotIn(p.CMD_DELETE, pendant.commands())
        # A confirm that comes after the hold changes nothing.
        self.assertEqual(self.rpc("device.empty.confirm", {"address": SECOND, "link": state["link"]}),
                         {"started": False, "reason": "confirmation_expired"})
        time.sleep(0.2)
        self.assertNotIn(p.CMD_DELETE, pendant.commands())
        self.assertEqual(self.events(), [])

    def test_a_confirm_with_another_link_token_is_refused(self):
        state = self.prepared()
        self.assertEqual(self.rpc("device.empty.confirm", {"address": SECOND, "link": "0" * 16}),
                         {"started": False, "reason": "link_changed"})
        pendant = self.pendants[SECOND]
        self.assertTrue(wait_for(lambda: pendant.disconnects == 1))   # the hold ends
        self.assertEqual(self.session()["phase"], "failed")
        # The right token is no good now either: that link is gone.
        self.assertEqual(self.rpc("device.empty.confirm", {"address": SECOND, "link": state["link"]})["started"],
                         False)
        time.sleep(0.2)
        self.assertNotIn(p.CMD_DELETE, pendant.commands())

    def test_a_disconnect_during_the_hold_ends_it(self):
        state = self.prepared()
        self.pendants[SECOND].drop()
        self.assertTrue(wait_for(lambda: self.session()["phase"] == "failed"))
        self.assertEqual(self.session()["reason"], "link_lost")
        self.assertEqual(self.rpc("device.empty.confirm", {"address": SECOND, "link": state["link"]})["started"],
                         False)
        self.assertNotIn(p.CMD_DELETE, self.pendants[SECOND].commands())


class RunTest(_Base):
    def _running(self, pendant):
        self.pendants[SECOND] = pendant
        state = self.prepared()
        self.rpc("device.empty.confirm", {"address": SECOND, "link": state["link"]})
        self.assertTrue(wait_for(lambda: pendant.deletes() == 1))

    def test_a_disconnect_mid_run_ends_it_with_no_reconnect(self):
        pendant = EmptyPendant(5, replies=[None])
        self._running(pendant)
        pendant.drop()
        self.assertTrue(wait_for(lambda: self.session()["phase"] == "ended"))
        final = self.session()
        self.assertEqual((final["outcome"], final["delete_unanswered"]), ("link_lost", True))
        time.sleep(0.7)                                   # past every deadline
        self.assertEqual((pendant.connects, pendant.deletes()), (1, 1))
        self.assertEqual(self.events()[0]["outcome"], "link_lost")

    def test_cancel_stops_after_the_delete_in_flight(self):
        pendant = EmptyPendant(5, reply_delay=0.2)
        self._running(pendant)
        self.assertEqual(self.rpc("device.empty.cancel", {"address": SECOND}), {"ok": True})
        self.assertTrue(wait_for(lambda: self.session()["phase"] == "ended"))
        self.assertEqual((self.session()["outcome"], pendant.deletes()), ("cancelled", 1))
        self.assertTrue(wait_for(lambda: pendant.disconnects == 1))

    def test_dismiss_clears_an_ended_run_only(self):
        pendant = EmptyPendant(5, reply_delay=0.2)
        self._running(pendant)
        self.rpc("device.empty.dismiss", {})
        self.assertEqual(self.session()["phase"], "running")      # a run is not dismissed
        self.rpc("device.empty.cancel", {"address": SECOND})
        self.assertTrue(wait_for(lambda: self.session()["phase"] == "ended"))
        self.rpc("device.empty.dismiss", {})
        self.assertEqual(self.session(), {"phase": "idle"})


class PairedLinkUntouchedTest(_Base):
    def test_a_recognised_run_never_writes_to_the_paired_link(self):
        from tests.test_empty_bus import paired_ready, start_paired_runtime
        # A real supervisor-side runtime and orchestrator holding Paired-Omi's link, beside the
        # app's run on the recognised device.
        conn = self.app._conn()
        self.addCleanup(conn.close)
        paired = EmptyPendant(3)
        rt = start_paired_runtime(self.app.paths, paired)
        self.addCleanup(rt.stop, 5.0)
        self.assertTrue(wait_for(lambda: paired_ready(conn)))
        calls_before = list(paired.calls)
        rows_before = conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
        state = self.prepared()
        self.rpc("device.empty.confirm", {"address": SECOND, "link": state["link"]})
        self.assertTrue(wait_for(lambda: self.session()["phase"] == "ended"))
        self.assertEqual(self.session()["outcome"], "emptied")
        new = [c for c in paired.calls[len(calls_before):] if c[0] in ("write", "start_notify", "stop_notify")]
        self.assertEqual(new, [])
        self.assertEqual(paired.files, 3)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0], rows_before)
        self.assertNotIn(PAIRED_OMI, self.made)


class GuardAndOneRunTest(_Base):
    RPCS = {
        "device.empty.start": {"address": PAIRED_OMI, "link": "x", "count": 1},
        "device.empty.prepare": {"address": SECOND},
        "device.empty.confirm": {"address": SECOND, "link": "x"},
        "device.empty.cancel": {"address": SECOND},
        "device.empty.dismiss": {},
    }

    def _every_rpc_refused(self, needle):
        self.assertEqual(sorted(self.app.empty.handlers()), sorted(self.RPCS))
        for name, params in self.RPCS.items():
            with self.assertRaises(ValueError, msg=name) as refused:
                self.rpc(name, params)
            self.assertIn(needle, str(refused.exception), name)
        self.assertEqual(self.made, [])
        conn = self.app._conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0], 0)
        finally:
            conn.close()

    def test_every_empty_rpc_passes_the_one_guard(self):
        self.app._client_mode = True
        self._every_rpc_refused("desktop app")
        self.app._client_mode = False
        from escuchito_core.settings import Settings
        self.app.settings = Settings(consent_accepted=False)
        self._every_rpc_refused("consent")
        self.app.settings = Settings(consent_accepted=True)
        self.app._claiming = True
        self._every_rpc_refused("pairing")

    def test_both_services_share_the_one_guard_function(self):
        import inspect
        from escuchito_core import recognition_service
        for service in (recognition_service.RecognitionService, EmptyPendantService):
            self.assertIn("guarded_handlers(", inspect.getsource(service.handlers))

    def test_a_claim_is_refused_while_a_run_is_active(self):
        # Should the refusal ever regress, the claim must still not reach real Bluetooth:
        # its worker scans with bleak.
        self.app._claim_worker = lambda: None
        state = self.prepared()                                   # the hold counts
        with self.assertRaises(ValueError):
            self.app._claim({})
        self.rpc("device.empty.confirm", {"address": SECOND, "link": state["link"]})
        with self.assertRaises(ValueError):
            self.app._claim({})
        self.assertTrue(wait_for(lambda: self.session()["phase"] == "ended"))
        self.assertTrue(wait_for(lambda: self.radio.holder is None))
        self.assertFalse(self.app.empty.active)

    def test_only_one_run_at_a_time(self):
        self.prepared(SECOND)
        self.assertEqual(self.rpc("device.empty.prepare", {"address": THIRD}),
                         {"started": False, "reason": "run_active"})
        self.assertEqual(self.app._snapshot()["empty"]["recognised"][THIRD]["reason"], "run_active")
        with self.assertRaises(ValueError):
            self.rpc("device.recognise.scan", {})                # the one radio
        self.assertEqual(self.made, [SECOND])
        self.assertEqual(self.recognise_reached, [])

    def test_a_recognise_check_makes_the_rows_busy(self):
        self.assertTrue(self.radio.take("recognise"))
        try:
            self.assertEqual(self.app._snapshot()["empty"]["recognised"][SECOND]["reason"], "busy")
            self.assertEqual(self.rpc("device.empty.prepare", {"address": SECOND}),
                             {"started": False, "reason": "busy"})
        finally:
            self.radio.give_back("recognise")
        self.assertIsNone(self.app._snapshot()["empty"]["recognised"][SECOND]["reason"])

    def test_a_device_whose_last_check_fails_the_gate_is_unsupported(self):
        conn = self.app._conn()
        try:
            save_recognition(conn, _recognition(THIRD, firmware="3.0.21"))
        finally:
            conn.close()
        self.assertEqual(self.app._snapshot()["empty"]["recognised"][THIRD]["reason"], "firmware_unsupported")
        self.assertEqual(self.rpc("device.empty.prepare", {"address": THIRD}),
                         {"started": False, "reason": "firmware_unsupported"})
        self.assertEqual(self.made, [])

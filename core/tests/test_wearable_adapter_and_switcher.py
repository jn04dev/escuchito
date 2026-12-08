"""Tests for Phase 2A: WearableAdapter seam, Omi DevKit 2 / OpenGlass live BLE,
fail-closed firmware_gate, capability-aware claim, and multi-pendant switcher."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from escuchito_core import pendant_service, services
from escuchito_core.app_service import AppService
from escuchito_core.capture import claim, protocol
from escuchito_core.capture.capture_router import CaptureRouter
from escuchito_core.capture.adapter import (
    M_CLAIMED_ADAPTER,
    OmiWearableAdapter,
    get_adapter,
    read_claimed_adapter,
    source_detail_for_device,
)
from escuchito_core.capture.device_names import get_display_name, set_display_name
from escuchito_core.capture.device_sync.firmware_gate import storage_refusal
from escuchito_core.capture.pendant_registry import (
    forget_paired,
    list_paired,
    remember_paired,
    switch_active_pendant,
)
from escuchito_core.capture.standby import StandbyManager
from escuchito_core.db import open_db

ADDR_CV1 = "11111111-2222-3333-4444-555555555555"
ADDR_DK2 = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"


class WearableAdapterCapabilityTests(unittest.TestCase):
    def test_omi_adapter_capabilities_fail_closed_for_devkit2_and_openglass(self):
        adapter = OmiWearableAdapter()
        # Omi CV 1 @ 3.0.19: full live + offline drain
        cv1 = SimpleNamespace(model_number="Omi CV 1", firmware_revision="3.0.19", name="Omi")
        caps_cv1 = adapter.capabilities_for(cv1)
        self.assertTrue(caps_cv1.live_audio)
        self.assertTrue(caps_cv1.offline_drain)
        self.assertEqual(caps_cv1.confirm_mode, "button")
        self.assertIsNone(storage_refusal(cv1))

        # Omi DevKit 2: live capture works, destructive storage sync STRICTLY fail-closed!
        dk2 = SimpleNamespace(model_number="Omi DevKit 2", firmware_revision="2.0.10", name="Omi DevKit 2")
        caps_dk2 = adapter.capabilities_for(dk2)
        self.assertTrue(caps_dk2.live_audio)
        self.assertFalse(caps_dk2.offline_drain)
        self.assertIsNotNone(storage_refusal(dk2))

        # OpenGlass: live capture works, buttonless explicit_pick confirm, storage fail-closed!
        og = SimpleNamespace(model_number="OpenGlass", firmware_revision="1.0.0", name="OpenGlass")
        caps_og = adapter.capabilities_for(og)
        self.assertTrue(caps_og.live_audio)
        self.assertFalse(caps_og.offline_drain)
        self.assertFalse(caps_og.buttons)
        self.assertEqual(caps_og.confirm_mode, "explicit_pick")
        self.assertIsNotNone(storage_refusal(og))

        # Default adapter lookup & advertising match
        self.assertEqual(get_adapter(None).adapter_id, "omi")
        self.assertTrue(adapter.matches_adv("OpenGlass", []))
        self.assertTrue(adapter.matches_adv("DevKit", [protocol.SERVICE_UUID]))

    def test_claimed_adapter_defaults_to_omi_with_zero_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = open_db(Path(tmp) / "state.db")
            self.addCleanup(conn.close)
            self.assertEqual(read_claimed_adapter(conn), "omi")
            self.assertEqual(source_detail_for_device(conn), "omi:Omi")
            conn.execute("INSERT INTO meta(key,value) VALUES ('device.claimed_name','Omi DevKit 2')")
            self.assertEqual(source_detail_for_device(conn), "omi:Omi DevKit 2")


class ButtonlessClaimTests(unittest.TestCase):
    def test_confirm_candidate_falls_back_to_explicit_ui_confirm_when_button_char_absent(self):
        class _ButtonlessLink:
            client = None

            async def start_notify(self, char, _cb):
                raise RuntimeError(f"characteristic {char} not found")

            async def stop_notify(self, _char):
                pass

        states = []

        async def _run():
            # Without allow_explicit_confirm (e.g. Omi CV 1 transient GATT failure): MUST fail closed
            ok_disallowed = await claim.confirm_candidate(
                _ButtonlessLink(),
                timeout_s=1.0,
                explicit_confirm=lambda _t: True,
                allow_explicit_confirm=False,
            )
            self.assertFalse(ok_disallowed)

            # With allow_explicit_confirm=True: arms BEFORE emitting confirming_ui with confirm_token
            armed_tokens = []
            cleared = []
            def _arm():
                tok = "tok-candidate-1"
                armed_tokens.append(tok)
                return tok

            ok_yes = await claim.confirm_candidate(
                _ButtonlessLink(),
                timeout_s=1.0,
                on_state=lambda s: (self.assertEqual(armed_tokens, ["tok-candidate-1"]), states.append(s)),
                explicit_confirm=lambda _t: True,
                allow_explicit_confirm=True,
                arm_explicit_confirm=_arm,
                clear_explicit_confirm=lambda: cleared.append(True),
            )
            self.assertTrue(ok_yes)
            self.assertEqual(cleared, [True])
            ok_no = await claim.confirm_candidate(
                _ButtonlessLink(),
                timeout_s=1.0,
                explicit_confirm=lambda _t: False,
                allow_explicit_confirm=True,
            )
            self.assertFalse(ok_no)

        asyncio.run(_run())
        self.assertTrue(
            any(
                s.get("phase") == "confirming_ui"
                and s.get("confirm_mode") == "explicit_pick"
                and s.get("confirm_token") == "tok-candidate-1"
                for s in states
            )
        )

        # OpenGlass resolves to explicit_pick even when device_info has no .name attribute
        cand_og = claim.Candidate(address=ADDR_DK2, name="OpenGlass", rssi=-50, adapter_id="omi")
        link_with_info = SimpleNamespace(device_info=SimpleNamespace(model_number="BLE-Generic", firmware_revision="1.0.0"))
        self.assertEqual(claim._candidate_confirm_mode(cand_og, link_with_info), "explicit_pick")


class StandbyLinkPropertiesTests(unittest.TestCase):
    def test_standby_uses_link_audio_and_rtc_char_properties(self):
        subscribed = []
        read_chars = []

        class _CustomLink:
            on_disconnect = None
            audio_char = "custom-audio-uuid"
            rtc_read_char = None  # no RTC char: must skip without error

            async def connect(self):
                return True

            async def disconnect(self):
                pass

            async def start_notify(self, char, cb):
                subscribed.append(char)
                cb(char, b"\x00\x00\x00opus")

            async def stop_notify(self, char):
                subscribed.append(f"stop:{char}")

            async def read_gatt_char(self, char):
                read_chars.append(char)
                return b"\x00"

            async def read_rssi(self):
                return -55

            async def read_status(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            conn = open_db(Path(tmp) / "state.db")
            self.addCleanup(conn.close)

            async def _run():
                mgr = StandbyManager(conn, lambda: _CustomLink(), standby_enabled=True, first_frame_timeout_s=1.0)
                await mgr._record_connect(_CustomLink())
                self.assertEqual(read_chars, [])
                mgr._link = _CustomLink()
                mgr._capture_requested = True
                ok = await mgr._subscribe_audio_watchdog()
                self.assertTrue(ok)
                self.assertIn("custom-audio-uuid", subscribed)

            asyncio.run(_run())


class MultiPendantSwitcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = open_db(Path(self.tmp.name) / "state.db")
        self.addCleanup(self.conn.close)

    def test_switch_preserves_both_pairings_and_nicknames_and_refuses_while_busy(self):
        # Claim CV 1, nickname it "Office Omi"
        claim.persist_claim(
            self.conn,
            claim.Candidate(address=ADDR_CV1, name="Omi", rssi=-50, adapter_id="omi"),
            device_info=SimpleNamespace(model_number="Omi CV 1", firmware_revision="3.0.19"),
        )
        set_display_name(self.conn, ADDR_CV1, "Office Omi")

        # Claim DevKit 2, nickname it "Travel DevKit"
        claim.persist_claim(
            self.conn,
            claim.Candidate(address=ADDR_DK2, name="Omi DevKit 2", rssi=-48, adapter_id="omi"),
            device_info=SimpleNamespace(model_number="Omi DevKit 2", firmware_revision="2.0.10"),
        )
        set_display_name(self.conn, ADDR_DK2, "Travel DevKit")

        paired = list_paired(self.conn)
        self.assertEqual(len(paired), 2)
        self.assertEqual(paired[0]["address"], ADDR_DK2)
        self.assertTrue(paired[0]["active"])
        self.assertEqual(paired[1]["address"], ADDR_CV1)
        self.assertFalse(paired[1]["active"])
        self.assertEqual(paired[1]["display_name"], "Office Omi")

        # Switch back to CV 1 without wiping DevKit 2
        switch_active_pendant(self.conn, ADDR_CV1)
        active = claim.read_claim(self.conn)
        self.assertEqual(active.address, ADDR_CV1)
        self.assertEqual(get_display_name(self.conn, ADDR_DK2), "Travel DevKit")
        self.assertEqual(len(list_paired(self.conn)), 2)

        # Service layer enforces single-active-capture busy refusal and restarts supervisor
        restarts = []
        busy = {"reason": "stop capture before switching wearables"}
        waiter = pendant_service.ClaimConfirmWaiter()
        ctx = services.ServiceContext(
            conn=lambda: open_db(Path(self.tmp.name) / "state.db"),
            paths=lambda: None, settings=lambda: None, jobs=None,
            push=lambda *a: None, blocked_reason=lambda: None, stop=None,
        )
        def _fake_handoff(fn):
            out = fn()
            restarts.append(True)
            return out

        pendant_service.bind(ctx, pendant_service.PendantHooks(
            restart_supervisor=lambda: restarts.append(True),
            switch_blocked_reason=lambda: busy["reason"],
            confirm_claim=waiter.submit,
            handoff_active=_fake_handoff,
        ))
        h = pendant_service.handlers(ctx)

        with self.assertRaisesRegex(pendant_service.PendantError, "stop capture"):
            h["device.pendants.switch"]({"device_id": ADDR_DK2})

        busy["reason"] = None
        res = h["device.pendants.switch"]({"device_id": ADDR_DK2})
        self.assertTrue(res["switched"])
        self.assertEqual(res["active_id"], ADDR_DK2)
        self.assertEqual(len(restarts), 1)

        # Forget CV 1 leaves DevKit 2 active and intact
        res_forget = h["device.pendants.forget"]({"device_id": ADDR_CV1})
        self.assertTrue(res_forget["forgotten"])
        self.assertEqual(res_forget["active_id"], ADDR_DK2)
        self.assertEqual(len(res_forget["pendants"]), 1)

        # Claim confirm waiter enforces per-candidate confirm_token
        token = waiter.arm()
        with self.assertRaises(pendant_service.PendantError):
            h["device.claim.confirm"]({"confirm": True, "token": "stale-token-from-earlier-candidate"})
        self.assertEqual(
            h["device.claim.confirm"]({"confirm": True, "token": token}),
            {"accepted": True, "confirm": True},
        )
        self.assertTrue(waiter.wait(0.1))

    def test_capture_router_routes_to_mic_when_device_has_no_live_audio(self):
        class _StubCtrl:
            def __init__(self, label):
                self.label = label
                self.calls = []
                self.active_session_id = None

            def start_capture(self, *a, **kw):
                self.calls.append(("start", a, kw))
                self.active_session_id = 1
                return 1

            def switch_source(self, *a, **kw):
                self.calls.append(("switch", a, kw))
                return 1

        mic = _StubCtrl("mic")
        dev = _StubCtrl("dev")
        router = CaptureRouter(mic=mic, device=dev, device_supports_live=False)
        router.start_capture()
        self.assertEqual(len(mic.calls), 1)
        self.assertEqual(len(dev.calls), 0)
        with self.assertRaisesRegex(RuntimeError, "does not support live audio"):
            router.start_capture({"source": "omi"})

    def test_adapter_builtins_init_is_thread_safe_and_explicit_pick_skips_button_notify(self):
        from escuchito_core.capture import adapter as adapter_mod
        # Verify concurrent _ensure_builtins publishes both omi and limitless atomically
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            conn = open_db(db_path)
            conn.execute("INSERT INTO meta(key,value) VALUES ('device.claimed_adapter','limitless')")
            conn.close()
            results = []
            import threading as _thr
            barrier = _thr.Barrier(8)
            def _reader():
                tconn = open_db(db_path)
                try:
                    barrier.wait()
                    results.append(adapter_mod.read_claimed_adapter(tconn))
                finally:
                    tconn.close()
            orig_loaded = adapter_mod._BUILTINS_LOADED
            orig_adapters = dict(adapter_mod._ADAPTERS)
            adapter_mod._ADAPTERS.clear()
            adapter_mod._BUILTINS_LOADED = False
            try:
                threads = [_thr.Thread(target=_reader) for _ in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=3.0)
                self.assertEqual(results, ["limitless"] * 8)
            finally:
                adapter_mod._ADAPTERS.update(orig_adapters)
                adapter_mod._BUILTINS_LOADED = orig_loaded

        # Verify explicit_pick enters confirming_ui directly even when start_notify would succeed!
        class _SubscribableLink:
            def __init__(self):
                self.notify_called = False
                self.client = None
            async def start_notify(self, _char, _cb):
                self.notify_called = True
            async def stop_notify(self, _char):
                pass
        link = _SubscribableLink()
        states = []
        ok = asyncio.run(
            claim.confirm_candidate(
                link,
                timeout_s=1.0,
                on_state=states.append,
                explicit_confirm=lambda _t: True,
                allow_explicit_confirm=True,
                arm_explicit_confirm=lambda: "tok-direct",
            )
        )
        self.assertTrue(ok)
        self.assertFalse(link.notify_called)
        self.assertEqual(states[0]["phase"], "confirming_ui")
        self.assertEqual(states[0]["confirm_token"], "tok-direct")

        # Recognized Omi CV 1 model takes precedence over an OpenGlass advertised name
        cv1_caps = adapter_mod.get_adapter("omi").capabilities_for(
            SimpleNamespace(model_number="Omi CV 1", firmware_revision="3.0.19", name="OpenGlass Spoof")
        )
        self.assertEqual(cv1_caps.confirm_mode, "button")
        self.assertTrue(cv1_caps.buttons)


if __name__ == "__main__":
    unittest.main()

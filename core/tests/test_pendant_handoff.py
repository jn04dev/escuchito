"""Tests for two-phase DB-backed supervisor quiesce handoff during wearable switches."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from escuchito_core import pendant_service
from escuchito_core.app_service import AppService
from escuchito_core.capture import claim

ADDR_CV1 = "11111111-2222-3333-4444-555555555555"


class PendantHandoffTests(unittest.TestCase):
    def test_pendant_switch_blocked_while_sync_is_active_and_quiesce_serializes_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = AppService(home=root / "home", transcripts_dir=root / "tx")
            conn = app._conn()
            self.addCleanup(conn.close)
            claim.persist_claim(conn, claim.Candidate(address=ADDR_CV1, name="Omi", rssi=-50))
            now_iso = datetime.now(timezone.utc).isoformat()
            conn.executemany(
                "INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [
                    ("standby.presence", "connected"),
                    ("device.last_seen_at", now_iso),
                    ("device.sync_status", json.dumps({"state": "syncing", "updated_at": now_iso})),
                ],
            )
            app.children["supervisor"] = SimpleNamespace(poll=lambda: None)
            reason = app._pendant_switch_blocked()
            self.assertIsNotNone(reason)
            self.assertIn("sync", reason)

            # Active handoff quiesces running supervisor before stop, blocks start_capture mid-handoff, and restarts after
            events = []
            app.settings = app.settings.__class__(**{**app.settings.to_dict(), "consent_accepted": True})
            app._stop_child = lambda role, timeout=5.0: events.append(f"stop:{role}")
            app._start_child = lambda role: events.append(f"start:{role}")
            conn.execute("DELETE FROM meta WHERE key='device.sync_status'")
            fake_ctrl = SimpleNamespace(is_capturing=False)
            stop_tick = threading.Event()

            def _tick_loop():
                tconn = app._conn()
                try:
                    while not stop_tick.is_set():
                        if pendant_service.supervisor_handoff_quiesced(tconn, fake_ctrl):
                            events.append("quiesced")
                            return
                        stop_tick.wait(0.01)
                finally:
                    tconn.close()

            ticker = threading.Thread(target=_tick_loop, daemon=True)
            ticker.start()
            try:
                def _commit():
                    events.append("commit")
                    with self.assertRaisesRegex(Exception, "wearable switch"):
                        app._command({"kind": "start_capture", "payload": {"source": "mic"}})
                    return {"ok": True}

                self.assertEqual(app._handoff_active_pendant(_commit), {"ok": True})
            finally:
                stop_tick.set()
                ticker.join(timeout=1.0)
            self.assertEqual(events, ["quiesced", "stop:supervisor", "commit", "start:supervisor"])

            # External capture start racing before supervisor quiesce causes supervisor to reply 'busy'
            # and PendantHandoffGate MUST refuse WITHOUT stopping the supervisor!
            events.clear()
            busy_ctrl = SimpleNamespace(is_capturing=True)
            stop_tick2 = threading.Event()

            def _busy_tick_loop():
                tconn = app._conn()
                try:
                    while not stop_tick2.is_set():
                        pendant_service.supervisor_handoff_quiesced(tconn, busy_ctrl)
                        stop_tick2.wait(0.01)
                finally:
                    tconn.close()

            ticker2 = threading.Thread(target=_busy_tick_loop, daemon=True)
            ticker2.start()
            try:
                with self.assertRaisesRegex(pendant_service.PendantError, "stop capture"):
                    app._handoff_active_pendant(lambda: events.append("commit"))
            finally:
                stop_tick2.set()
                ticker2.join(timeout=1.0)
            self.assertEqual(events, [])

            # Stale device.sync_status row (>60s old) with idle controller MUST NOT block supervisor handoff!
            stale_iso = "2020-01-01T00:00:00+00:00"
            conn.execute(
                "INSERT INTO meta(key,value) VALUES ('device.sync_status',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps({"state": "syncing", "updated_at": stale_iso}),),
            )
            events.clear()
            idle_with_orch = SimpleNamespace(
                is_capturing=False,
                device=SimpleNamespace(runtime=SimpleNamespace(orchestrator=SimpleNamespace(transfer_active=lambda: False))),
            )
            stop_tick3 = threading.Event()

            def _stale_tick_loop():
                tconn = app._conn()
                try:
                    while not stop_tick3.is_set():
                        if pendant_service.supervisor_handoff_quiesced(tconn, idle_with_orch):
                            events.append("quiesced")
                            return
                        stop_tick3.wait(0.01)
                finally:
                    tconn.close()

            ticker3 = threading.Thread(target=_stale_tick_loop, daemon=True)
            ticker3.start()
            try:
                self.assertEqual(app._handoff_active_pendant(lambda: {"ok": True}), {"ok": True})
            finally:
                stop_tick3.set()
                ticker3.join(timeout=1.0)
            self.assertEqual(events, ["quiesced", "stop:supervisor", "start:supervisor"])
            conn.execute("DELETE FROM meta WHERE key='device.sync_status'")

            # Pending sync_now command in DB blocks switching until consumed
            conn.execute("INSERT INTO commands(kind, payload, created_at) VALUES ('sync_now', NULL, datetime('now'))")
            blocked_cmd = app._pendant_switch_blocked()
            self.assertIsNotNone(blocked_cmd)
            self.assertIn("command", blocked_cmd)

            # Acknowledged supervisor MUST stay quiesced even past 15s TTL while requester PID is alive
            conn.execute("DELETE FROM commands")
            import os as _os
            old_ts = "2020-01-01T00:00:00+00:00"
            req_val = json.dumps({"token": "tok-ack-hold", "pid": _os.getpid(), "ts": old_ts})
            fresh_req = json.dumps({"token": "tok-ack-hold", "pid": _os.getpid(), "ts": datetime.now(timezone.utc).isoformat()})
            conn.execute(
                "INSERT INTO meta(key,value) VALUES ('device.handoff_request',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (fresh_req,),
            )
            hold_ctrl = SimpleNamespace(is_capturing=False)
            self.assertTrue(pendant_service.supervisor_handoff_quiesced(conn, hold_ctrl))
            # Now backdate ts past 15s TTL while requester PID is still alive: MUST stay quiesced!
            conn.execute(
                "UPDATE meta SET value=? WHERE key='device.handoff_request'",
                (req_val,),
            )
            self.assertTrue(pendant_service.supervisor_handoff_quiesced(conn, hold_ctrl))
            # While quiesced, ANY external process calling commands.enqueue for a wearable command MUST be refused!
            from escuchito_core import commands as _cmds
            with self.assertRaises(_cmds.WearableHandoffActiveError):
                _cmds.enqueue(conn, "start_capture", {"source": "omi"})
            with self.assertRaises(_cmds.WearableHandoffActiveError):
                _cmds.enqueue(conn, "sync_now", None)
            # Non-wearable worker commands remain permitted
            self.assertGreater(_cmds.enqueue(conn, "set_title", {"session_id": 1, "title": "t"}), 0)
            # Once requester clears request, supervisor resumes immediately and wearable enqueue works again
            conn.execute("DELETE FROM meta WHERE key IN ('device.handoff_request','device.handoff_ack')")
            self.assertFalse(pendant_service.supervisor_handoff_quiesced(conn, hold_ctrl))
            self.assertGreater(_cmds.enqueue(conn, "start_capture", {"source": "omi"}), 0)

            # Leftover request bound to a dead prior supervisor_pid MUST NOT wedge replacement supervisor!
            stale_sup_req = json.dumps({
                "token": "tok-old-sup",
                "pid": _os.getpid(),
                "supervisor_pid": 999_999_999,
                "ts": datetime.now(timezone.utc).isoformat(),
            })
            conn.execute(
                "INSERT INTO meta(key,value) VALUES ('device.handoff_request',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (stale_sup_req,),
            )
            self.assertFalse(pendant_service.supervisor_handoff_quiesced(conn, hold_ctrl))
            self.assertIsNone(
                conn.execute("SELECT value FROM meta WHERE key='device.handoff_request'").fetchone()
            )

            # Even when supervisor is absent/exited, PendantHandoffGate.run() MUST hold the
            # supervisor role lock AND persist status='quiesced' ack so external writers stay
            # blocked even past 15s TTL and no rogue supervisor can start during commit_fn!
            from escuchito_core import runtime as _rt
            conn.execute("DELETE FROM commands")
            gate = pendant_service.PendantHandoffGate(quiesce_timeout_s=0.2)
            fake_app = SimpleNamespace(
                _conn=app._conn,
                paths=app.paths,
                _pendant_switch_blocked=lambda: None,
                children={},
                _stop_child=lambda _r: None,
                _start_child=lambda _r: None,
                settings=SimpleNamespace(consent_accepted=False),
                _client_mode=False,
                _stop=threading.Event(),
            )
            saw_blocked = []

            def _commit_check():
                other = app._conn()
                try:
                    # Backdate request ts past 15s TTL: quiesced ack MUST still keep enqueue blocked!
                    req_row = other.execute("SELECT value FROM meta WHERE key='device.handoff_request'").fetchone()
                    req_obj = json.loads(req_row[0])
                    req_obj["ts"] = "2020-01-01T00:00:00+00:00"
                    other.execute("UPDATE meta SET value=? WHERE key='device.handoff_request'", (json.dumps(req_obj),))
                    with self.assertRaises(_cmds.WearableHandoffActiveError):
                        _cmds.enqueue(other, "sync_now", None)
                    # Supervisor role lock MUST already be held by gate.run()!
                    with self.assertRaises(_rt.AlreadyRunningError):
                        with _rt.single_instance_lock(app.paths.lock_file(_rt.SUPERVISOR), role=_rt.SUPERVISOR):
                            pass
                    saw_blocked.append(True)
                finally:
                    other.close()
                return "switched"

            self.assertEqual(gate.run(fake_app, _commit_check, ValueError), "switched")
            self.assertEqual(saw_blocked, [True])
            self.assertIsNone(
                conn.execute("SELECT value FROM meta WHERE key='device.handoff_request'").fetchone()
            )

            # persist_claim MUST refuse replacing OR setting an initial active address while a wearable command is pending!
            _cmds.enqueue(conn, "start_capture", {"source": "omi"})
            with self.assertRaises(claim.ClaimAborted):
                claim.persist_claim(conn, claim.Candidate(address="99999999-2222-3333-4444-555555555555", name="Other", rssi=-50))
            claim.clear_claim(conn)
            with self.assertRaises(claim.ClaimAborted):
                claim.persist_claim(conn, claim.Candidate(address="99999999-2222-3333-4444-555555555555", name="First", rssi=-50))
            conn.execute("DELETE FROM commands")

            # 1) Concurrent supervisor replacement during handoff MUST repeat handshake instead of stopping replacement!
            old_sup = SimpleNamespace(pid=999001, poll=lambda: 0)
            new_sup = SimpleNamespace(pid=999002, poll=lambda: None)
            quiesced_pids = []
            stopped_children = []
            fake_swap = SimpleNamespace(
                _conn=app._conn,
                paths=app.paths,
                _pendant_switch_blocked=lambda: None,
                children={"supervisor": old_sup},
                restarts=SimpleNamespace(lock=threading.Lock()),
                _end_child=lambda r, _t: stopped_children.append(fake_swap.children.pop(r, None)),
                _stop_child=lambda r: stopped_children.append(fake_swap.children.pop(r, None)),
                _start_child=lambda _r: None,
                settings=SimpleNamespace(consent_accepted=False),
                _client_mode=False,
                _stop=threading.Event(),
            )
            orig_quiesce = gate._quiesce_supervisor

            def _swap_during_quiesce(a, sup, refused_exc, *, token=None):
                quiesced_pids.append(getattr(sup, "pid", None))
                tok = orig_quiesce(a, sup if sup is old_sup else None, refused_exc, token=token)
                if sup is old_sup:
                    fake_swap.children["supervisor"] = new_sup
                return tok

            import unittest.mock as mock
            with mock.patch.object(gate, "_quiesce_supervisor", side_effect=_swap_during_quiesce):
                self.assertEqual(gate.run(fake_swap, lambda: "ok-after-swap", ValueError), "ok-after-swap")
            self.assertEqual(quiesced_pids, [999001, 999002])
            self.assertEqual(stopped_children, [new_sup])

            # 2) Failed immediate cleanup after commit MUST return the committed result, schedule
            #    deferred cleanup, AND still restart supervisor (supervisor_pid=0 clears stale token)!
            started = []
            deferred_tokens = []
            fake_fail_clean = SimpleNamespace(
                _conn=app._conn,
                paths=app.paths,
                _pendant_switch_blocked=lambda: None,
                children={},
                _stop_child=lambda _r: None,
                _start_child=lambda r: started.append(r),
                settings=SimpleNamespace(consent_accepted=True),
                _client_mode=False,
                _stop=threading.Event(),
            )
            with mock.patch.object(gate, "_cleanup_handoff_meta", return_value=False):
                with mock.patch.object(gate, "_schedule_deferred_cleanup", side_effect=lambda _a, t: deferred_tokens.append(t)):
                    self.assertEqual(gate.run(fake_fail_clean, lambda: "committed", ValueError), "committed")
            self.assertEqual(started, ["supervisor"])
            self.assertEqual(len(deferred_tokens), 1)
            # A newly started supervisor seeing leftover supervisor_pid=0 clears it and stays active!
            from escuchito_core.capture.pendant_handoff import supervisor_handoff_quiesced as _sup_q
            self.assertFalse(_sup_q(conn, SimpleNamespace(is_capturing=False)))
            self.assertIsNone(conn.execute("SELECT value FROM meta WHERE key='device.handoff_request'").fetchone())

            # 3) Retry attempt 2 timing out MUST clean up the attempt-2 token (never leaking it)!
            old2 = SimpleNamespace(pid=999011, poll=lambda: 0)
            new2 = SimpleNamespace(pid=999012, poll=lambda: None)
            fake_timeout = SimpleNamespace(
                _conn=app._conn,
                paths=app.paths,
                _pendant_switch_blocked=lambda: None,
                children={"supervisor": old2},
                restarts=SimpleNamespace(lock=threading.Lock()),
                _end_child=lambda r, _t: fake_timeout.children.pop(r, None),
                _stop_child=lambda r: fake_timeout.children.pop(r, None),
                _start_child=lambda _r: None,
                settings=SimpleNamespace(consent_accepted=False),
                _client_mode=False,
                _stop=threading.Event(),
            )
            short_gate = type(gate)(quiesce_timeout_s=0.05)
            orig_q2 = short_gate._quiesce_supervisor

            def _swap_then_timeout(a, sup, refused_exc, *, token=None):
                res = orig_q2(a, sup, refused_exc, token=token)
                if sup is old2:
                    fake_timeout.children["supervisor"] = new2
                return res

            with mock.patch.object(short_gate, "_quiesce_supervisor", side_effect=_swap_then_timeout):
                with self.assertRaises(ValueError):
                    short_gate.run(fake_timeout, lambda: "never", ValueError)
            self.assertIsNone(conn.execute("SELECT value FROM meta WHERE key='device.handoff_request'").fetchone())


if __name__ == "__main__":
    unittest.main()

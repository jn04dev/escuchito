"""The automatic install's idle gate (``updater/guards.py``) on a real app store.

Each condition that must hold an automatic install back is set up alone, on a fresh app, and
must give a reason; the same app with it cleared must read idle. The manual guard's
conditions come first (every one also holds the automatic path), then the worker-side ones
only the idle gate adds, which apply while the worker runs. The app's own wiring of both
guards and of the record path is checked last.
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from escuchito_core.app_service import AppService
from escuchito_core.empty_service import EmptyPendantService
from escuchito_core.updater import guards, idle_blocked_reason, service as updater_service, update_blocked_from_app


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Running:
    """A child process that is still running (``poll`` is None)."""

    returncode = None

    def poll(self):
        return None


class Exited(Running):
    returncode = 1

    def poll(self):
        return 1


class GateCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "home").mkdir()
        (root / "tx").mkdir()
        self.app = AppService(home=root / "home", transcripts_dir=root / "tx")
        self.addCleanup(self.app._stop.set)
        self.app.children["worker"] = Running()

    def sql(self, statement: str, args: tuple = ()) -> int:
        conn = self.app._conn()
        try:
            rowid = conn.execute(statement, args).lastrowid
            conn.commit()
            return rowid
        finally:
            conn.close()

    def session(self, status: str = "published", live_state=None, speakers_status=None) -> int:
        now = _now()
        return self.sql(
            "INSERT INTO sessions(uuid,kind,status,live_state,started_at,created_at,updated_at,speakers_status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, "live", status, live_state, now, now, now, speakers_status))

    def segment(self, session_id: int, status: str, seq: int = 1, kept=None) -> int:
        return self.sql(
            "INSERT INTO segments(session_id,seq,source,status,started_at,start_reason,kept_audio_state) "
            "VALUES (?,?,?,?,?,?,?)", (session_id, seq, "mic", status, _now(), "user_start", kept))

    def meta(self, key: str, value) -> None:
        self.sql("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, json.dumps(value)))

    def assertIdle(self):
        self.assertIsNone(idle_blocked_reason(self.app))

    def assertHeld(self, pattern: str, *, manual_too: bool):
        reason = idle_blocked_reason(self.app)
        self.assertIsNotNone(reason)
        self.assertRegex(reason.lower(), pattern)
        if manual_too:
            self.assertEqual(update_blocked_from_app(self.app), reason)
        else:
            self.assertIsNone(update_blocked_from_app(self.app), "only the automatic path waits for this")


class ManualConditionsTests(GateCase):
    """Everything the manual install refuses also holds the automatic one."""

    def test_a_fresh_app_is_idle(self):
        self.assertIdle()

    def test_recording_and_every_kind_of_paused_recording(self):
        for live_state in ("capturing", "muted", "waiting_source", None):
            with self.subTest(live_state=live_state):
                sid = self.session(status="open", live_state=live_state)
                self.assertHeld("recording", manual_too=True)
                self.sql("UPDATE sessions SET status='ended', live_state=NULL WHERE id=?", (sid,))
                self.assertIdle()

    def test_a_segment_recording_or_transcribing(self):
        sid = self.session(status="ended")
        for status in ("recording", "transcribing"):
            with self.subTest(status=status):
                seg = self.segment(sid, status, seq=1 if status == "recording" else 2)
                self.assertHeld("recording or transcription", manual_too=True)
                self.sql("UPDATE segments SET status='transcribed', kept_audio_state='kept' WHERE id=?", (seg,))
        self.assertIdle()

    def test_a_pending_command(self):
        cmd = self.sql("INSERT INTO commands(kind,created_at) VALUES ('sync_now',?)", (_now(),))
        self.assertHeld("background task", manual_too=True)
        self.sql("UPDATE commands SET done_at=?, result='ok' WHERE id=?", (_now(), cmd))
        self.assertIdle()

    def test_pendant_sync(self):
        now = _now()
        self.sql("INSERT OR REPLACE INTO meta(key,value) VALUES ('standby.presence','connected')")
        self.sql("INSERT OR REPLACE INTO meta(key,value) VALUES ('device.last_seen_at',?)", (now,))
        self.meta("device.sync_status", {"state": "syncing", "updated_at": now})
        self.app.children["supervisor"] = Running()
        self.assertHeld("sync", manual_too=True)
        self.meta("device.sync_status", {"state": "idle", "updated_at": now})
        self.assertIdle()

    def test_pairing_device_checks_and_emptying_the_pendant(self):
        self.app._claiming = True
        self.assertHeld("pairing", manual_too=True)
        self.app._claiming = False
        self.app.recognition._busy = True
        self.assertHeld("checking for devices", manual_too=True)
        self.app.recognition._busy = False
        with mock.patch.object(EmptyPendantService, "active", new_callable=mock.PropertyMock, return_value=True):
            self.assertHeld("emptying", manual_too=True)
        self.assertIdle()

    def test_model_downloads_and_exports_by_their_job_kinds(self):
        for kind in ("models.download", "export"):
            with self.subTest(kind=kind):
                release = threading.Event()
                started = threading.Event()
                self.app.jobs.submit(kind, lambda job: (started.set(), release.wait(5)))
                self.addCleanup(release.set)
                started.wait(5)
                self.assertHeld("model downloads or exports", manual_too=True)
                release.set()
                for _ in range(100):
                    if not self.app.jobs.has_active_kinds(guards.BLOCKING_JOB_KINDS):
                        break
                    threading.Event().wait(0.01)
                self.assertIdle()

    def test_a_client_app_never_installs(self):
        self.app._client_mode = True
        self.assertHeld("desktop app", manual_too=True)


class WorkerConditionsTests(GateCase):
    """What only the automatic path waits for: the worker's queued or running steps."""

    def test_a_recording_queued_for_transcription(self):
        sid = self.session(status="ended")
        seg = self.segment(sid, "captured")
        self.assertHeld("queued recordings", manual_too=False)
        self.sql("UPDATE segments SET status='transcribed', kept_audio_state='kept' WHERE id=?", (seg,))
        self.assertIdle()

    def test_a_segment_claimed_between_the_two_snapshots_is_still_seen(self):
        # The manual guard reads first and sees the segment only queued ("captured"); before
        # the automatic gate's own read, the worker claims it. One state per snapshot would
        # miss it; the automatic gate reads every working state again.
        sid = self.session(status="ended")
        seg = self.segment(sid, "captured")
        real = guards.update_blocked_from_app

        def manual_then_claim(app):
            reason = real(app)
            self.sql("UPDATE segments SET status='transcribing' WHERE id=?", (seg,))
            return reason
        with mock.patch.object(guards, "update_blocked_from_app", manual_then_claim):
            reason = idle_blocked_reason(self.app)
        self.assertIsNotNone(reason)
        self.assertRegex(reason.lower(), "transcription")

    def test_speaker_labelling_running_or_queued(self):
        for status in ("running", "pending"):
            with self.subTest(status=status):
                sid = self.session(speakers_status=status)
                self.assertHeld("speaker labelling", manual_too=False)
                self.sql("UPDATE sessions SET speakers_status='ready' WHERE id=?", (sid,))
                self.assertIdle()

    def test_queued_labelling_the_step_would_not_take_does_not_hold(self):
        deleted = self.session(speakers_status="pending")
        self.meta(f"review.{deleted}", {"deleted": True})
        self.assertIdle()
        waiting = self.session(speakers_status="pending")
        self.segment(waiting, "transcribed", kept=None)  # its audio not kept yet: the step waits
        self.assertIdle()

    def test_the_voiceprint_step_and_its_clip_cuts(self):
        for key in ("speakers.voice_job", "speakers.clip_job"):
            with self.subTest(key=key):
                self.meta(key, {"running": {"session": 1, "who": 1, "unit": "k"}, "failures": {}})
                self.assertHeld("voice matching", manual_too=False)
                self.meta(key, {"running": None, "failures": {"1": {"unit": "k", "n": 1}}})
                self.assertIdle()

    def test_an_unreadable_step_record_does_not_hold_forever(self):
        self.sql("INSERT OR REPLACE INTO meta(key,value) VALUES ('speakers.voice_job','{broken')")
        self.assertIdle()

    def test_without_a_running_worker_its_queue_does_not_hold_the_update(self):
        sid = self.session(status="ended", speakers_status="pending")
        self.segment(sid, "captured")
        self.meta("speakers.voice_job", {"running": {"session": sid, "who": 1, "unit": "k"}})
        self.assertIsNotNone(idle_blocked_reason(self.app))
        for worker in (Exited(), None):
            with self.subTest(worker=worker):
                if worker is None:
                    self.app.children.pop("worker", None)
                else:
                    self.app.children["worker"] = worker
                self.assertIdle()


class WiringTests(GateCase):
    def test_the_app_binds_both_guards_and_the_record_in_its_home(self):
        hooks = updater_service._HOOKS[self.app.ctx]
        sid = self.session(status="ended")
        self.segment(sid, "captured")
        self.assertIsNone(hooks.install_blocked_reason())
        self.assertEqual(hooks.idle_blocked_reason(), guards.TRANSCRIPTION_QUEUED)
        self.assertEqual(hooks.record_path(), self.app.paths.home / "updater.json")
        self.app._client_mode = True
        self.assertIsNone(hooks.record_path(), "a client keeps no record")

    def test_a_swap_refuses_new_export_jobs(self):
        self.assertIn("export", guards.BLOCKING_JOB_KINDS)
        self.app.jobs.block_kinds(guards.BLOCKING_JOB_KINDS)
        self.addCleanup(self.app.jobs.block_kinds, frozenset())
        with self.assertRaisesRegex(RuntimeError, "restarting to install an update"):
            self.app.jobs.submit("export", lambda job: None)


if __name__ == "__main__":
    unittest.main()

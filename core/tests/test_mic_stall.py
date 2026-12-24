"""ESC-2: a microphone that stops delivering audio is reopened once, and if that does not
help the recording ends as "Microphone stopped", with everything recorded kept."""
import tempfile
import unittest
import wave
from pathlib import Path

from escuchito_core import commands
from escuchito_core.app_service import AppService
from escuchito_core.capture.controller import DEFAULT_STALL_AFTER_S, MicCaptureController
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.failover import FailoverEngine
from escuchito_core.pipeline.sessions import SessionEngine
from escuchito_core.settings import Settings
from escuchito_core.supervisor import tick
from tests._fake_sounddevice import FakeSoundDevice

STALL_S = 10.0


class MicStallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = Paths(root / "state", root / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        self.mono = 1000.0
        self.sd = FakeSoundDevice(48000)
        installed = self.sd.installed()
        installed.__enter__()
        self.addCleanup(installed.__exit__, None, None, None)
        self.sessions = SessionEngine(self.conn)
        self.failover = FailoverEngine(self.conn, session_engine=self.sessions)
        self.controller = MicCaptureController(
            self.conn, self.paths, self.sessions, monotonic=lambda: self.mono, stall_after_s=STALL_S)

    def look(self, after=0.0):
        """One pass of the supervisor's loop, ``after`` seconds later."""
        self.mono += after
        tick(self.conn, self.controller, self.sessions, self.failover)
        self.controller.pump_heartbeat()

    def record(self, seconds):
        for _ in range(seconds):
            self.sd.deliver(1)
            self.look(after=1.0)

    def segments(self):
        return [dict(row) for row in self.conn.execute("SELECT * FROM segments ORDER BY id")]

    def session_statuses(self):
        return [row["status"] for row in self.conn.execute("SELECT status FROM sessions ORDER BY id")]

    def status(self):
        app = AppService(home=self.paths.home, transcripts_dir=self.paths.transcripts_dir,
                         settings=Settings(consent_accepted=True))
        snap = app._snapshot()
        return snap["state"], snap["mic_stopped"], "Microphone stopped" in snap["errors"]

    def wav_seconds(self, segment):
        with wave.open(segment["media_path"], "rb") as w:
            return w.getnframes() / w.getframerate()

    def test_default_threshold_is_ten_seconds(self):
        self.assertEqual(DEFAULT_STALL_AFTER_S, 10.0)

    def test_a_stall_reopens_the_mic_once_and_the_recording_goes_on(self):
        self.controller.start_capture(None)
        self.record(20)
        self.look(after=STALL_S - 0.1)
        self.assertEqual(len(self.sd.streams), 1, "not yet a stall")
        self.look(after=0.1)
        self.assertEqual((len(self.sd.streams), self.sd.refreshes), (2, 1))
        self.assertFalse(self.sd.streams[0].open)
        self.record(15)
        self.controller.add_marker()
        self.assertEqual(self.status(), ("recording", False, False))
        self.controller.stop_capture(None)
        self.controller.end_session(None)

        first, second = self.segments()
        self.assertEqual((first["status"], first["end_reason"]), ("captured", "source_failed"))
        self.assertEqual((second["status"], second["start_reason"], second["end_reason"]),
                         ("captured", "reconnect", "user_stop"))
        self.assertEqual(first["session_id"], second["session_id"])
        self.assertAlmostEqual(first["duration_s"], 20.0, delta=0.01)
        self.assertAlmostEqual(self.wav_seconds(first), 20.0, delta=0.01)
        self.assertAlmostEqual(self.wav_seconds(second), 15.0, delta=0.01)
        marker = self.conn.execute("SELECT segment_id, audio_offset_s FROM markers").fetchone()
        self.assertEqual(marker["segment_id"], second["id"])
        self.assertAlmostEqual(marker["audio_offset_s"], 15.0, delta=0.05)
        self.assertEqual(self.status()[1:], (False, False))

    def test_a_failed_reopen_ends_the_recording_as_microphone_stopped(self):
        self.controller.start_capture(None)
        self.record(20)
        self.sd.fail_open = True
        self.look(after=STALL_S)

        (only,) = self.segments()
        self.assertEqual((only["status"], only["end_reason"]), ("captured", "source_failed"))
        self.assertAlmostEqual(self.wav_seconds(only), 20.0, delta=0.01)
        self.assertEqual(self.session_statuses(), ["ended"])
        self.assertFalse(self.controller.is_capturing)
        state, *stopped = self.status()
        self.assertNotEqual(state, "recording")
        self.assertEqual(stopped, [True, True])
        self.look(after=STALL_S * 5)
        self.assertEqual(self.sd.refreshes, 1, "no second try")

        self.sd.fail_open = False   # the next recording works, and clears the error
        self.controller.start_capture(None)
        self.assertEqual(self.status(), ("recording", False, False))

    def test_a_reopened_mic_that_stalls_again_ends_the_recording(self):
        for heard in (0, 5):
            with self.subTest(seconds_heard_after_the_reopen=heard):
                before = len(self.sd.streams)
                self.controller.start_capture(None)
                self.record(20)
                self.look(after=STALL_S)
                self.record(heard)
                self.look(after=STALL_S)
                self.assertEqual(len(self.sd.streams) - before, 2, "one reopen only")
                self.assertFalse(self.controller.is_capturing)
                self.assertEqual(self.segments()[-1]["status"], "captured" if heard else "discarded")
                self.assertEqual(self.session_statuses()[-1], "ended")
                self.assertEqual(self.status()[1:], (True, True))

    def test_a_later_stall_of_a_recovered_mic_gets_its_own_reopen(self):
        self.controller.start_capture(None)
        self.record(20)
        self.look(after=STALL_S)
        self.record(20)
        self.look(after=STALL_S)
        self.assertEqual(len(self.sd.streams), 3)
        self.assertTrue(self.controller.is_capturing)

    def test_a_mic_that_never_delivers_leaves_no_empty_recording(self):
        self.controller.start_capture(None)
        self.look(after=STALL_S)
        self.look(after=STALL_S)
        self.assertEqual([s["status"] for s in self.segments()], ["discarded", "discarded"])
        self.assertEqual(self.session_statuses(), ["void"])
        self.assertEqual(self.status(), ("idle", True, True))

    def test_a_dead_stream_that_refuses_to_stop_still_keeps_its_audio(self):
        self.controller.start_capture(None)
        self.record(20)
        self.sd.fail_stop = True
        self.look(after=STALL_S)
        self.assertAlmostEqual(self.wav_seconds(self.segments()[0]), 20.0, delta=0.01)
        self.assertEqual(len(self.sd.streams), 2)

    def test_a_mic_chosen_by_index_is_reopened_without_rereading_the_devices(self):
        self.controller.start_capture({"device": 3})
        self.record(5)
        self.look(after=STALL_S)
        self.assertEqual((len(self.sd.streams), self.sd.refreshes), (2, 0))

    def test_a_late_look_is_no_stall_while_audio_landed(self):
        self.controller.start_capture(None)
        self.record(5)
        self.sd.deliver(1)
        self.look(after=300.0)   # the loop was held up, e.g. by a locked store
        self.assertEqual(len(self.sd.streams), 1)

    def test_pause_stop_and_a_queued_stop_never_look_like_a_stall(self):
        self.controller.start_capture(None)
        self.record(5)
        self.controller.stop_capture(None)   # Pause: the session stays open
        self.look(after=STALL_S * 3)
        self.assertEqual((len(self.sd.streams), self.session_statuses()), (1, ["open"]))

        self.controller.start_capture(None)  # Resume, which opens a session of its own
        self.record(5)
        commands.enqueue(self.conn, "stop_capture")
        commands.enqueue(self.conn, "end_session")
        self.look(after=STALL_S * 3)         # the stop leads the same pass
        self.assertEqual((len(self.sd.streams), self.session_statuses()), (2, ["ended", "ended"]))
        self.assertEqual([s["end_reason"] for s in self.segments()], ["user_stop", "user_stop"])
        self.assertEqual(self.status()[1:], (False, False))

    def test_a_stop_that_failed_is_not_undone_by_a_reopen(self):
        self.controller.start_capture(None)
        self.record(5)
        self.sd.fail_stop = True
        with self.assertRaises(OSError):
            self.controller.stop_capture(None)
        self.look(after=STALL_S * 3)
        self.assertEqual(len(self.sd.streams), 1)


if __name__ == "__main__":
    unittest.main()

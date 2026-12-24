import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from escuchito_core import commands
from escuchito_core.capture.controller import MicCaptureController
from escuchito_core.capture.device_controller import DeviceCaptureController
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.sessions import SessionEngine
from escuchito_core.supervisor import dispatch_capture_commands
from tests._fake_sounddevice import FakeSoundDevice


class _MicSource:
    def __init__(self, _device, on_frames):
        self.device = _device
        self.on_frames = on_frames
        self.writer = type("Writer", (), {"frames_written": 32000, "overflow_events": 0})()
        self.overflow_events = 0

    def start(self, path):
        self.path = Path(path)
        self.on_frames(32000)

    def stop(self):
        return self.path


class _DeviceRuntime:
    def __init__(self):
        self.buzzes = []

    def set_frame_sink(self, sink):
        self.sink = sink

    def request_capture(self, timeout_s=None):
        return True

    def bind_capture(self, *args):
        pass

    def clear_capture_binding(self):
        pass

    def stop_capture(self, timeout_s=None):
        pass

    def buzz(self, kind, timeout_s=None):
        self.buzzes.append(kind)


class _DeviceWriter:
    def __init__(self, path):
        self.path = path
        self.frames_written = 0
        self.frames_bad = 0

    def set_audio_clock(self, clock):
        self.clock = clock

    def close(self):
        return self.path

    def add_packet(self, packet):
        pass


class DesktopCaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = Paths(root / "state", root / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.sessions = SessionEngine(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_audited_mic_marker_uses_current_audio_offset(self):
        controller = MicCaptureController(
            self.conn, self.paths, self.sessions,
            source_factory=lambda device, cb: _MicSource(device, cb),
        )
        commands.enqueue(self.conn, "start_capture", {"source": "mic"})
        commands.enqueue(self.conn, "add_marker", {"source": "mic"})
        self.assertEqual(dispatch_capture_commands(self.conn, controller), 2)
        marker = self.conn.execute("SELECT audio_offset_s FROM markers").fetchone()
        self.assertAlmostEqual(marker["audio_offset_s"], 2.0)

    def test_mic_marker_lands_where_it_was_pressed_at_every_device_rate(self):
        # ESC-1: the device's own frame count, read as 16 kHz, put 5:00 at 15:00 on a
        # 48 kHz mic and at 13:47 on a 44.1 kHz one.
        for rate in (48000, 44100, 16000):
            with self.subTest(rate=rate), FakeSoundDevice(rate).installed() as sd:
                controller = MicCaptureController(self.conn, self.paths, self.sessions)
                controller.start_capture({"source": "mic"})
                sd.deliver(300)
                controller.add_marker()
                sd.deliver(5)
                controller.add_marker()
                controller.stop_capture(None)
                controller.end_session(None)
                offsets = [row["audio_offset_s"] for row in self.conn.execute(
                    "SELECT audio_offset_s FROM markers ORDER BY id DESC LIMIT 2")]
                self.assertAlmostEqual(offsets[1], 300.0, delta=0.05)
                self.assertAlmostEqual(offsets[0], 305.0, delta=0.05)

    def test_audited_device_marker_uses_device_clock_and_buzzes(self):
        runtime = _DeviceRuntime()
        controller = DeviceCaptureController(
            self.conn, self.paths, self.sessions, runtime,
            writer_factory=_DeviceWriter,
        )
        commands.enqueue(self.conn, "start_capture", {"source": "omi"})
        commands.enqueue(self.conn, "add_marker", {"source": "omi"})
        self.assertEqual(dispatch_capture_commands(self.conn, controller), 2)
        marker = self.conn.execute("SELECT audio_offset_s FROM markers").fetchone()
        self.assertAlmostEqual(marker["audio_offset_s"], 0.0)
        self.assertEqual(runtime.buzzes, ["started", "marker"])

    def test_marker_without_recording_is_audited_error(self):
        controller = MicCaptureController(self.conn, self.paths, self.sessions)
        commands.enqueue(self.conn, "add_marker", {"source": "mic"})
        self.assertEqual(dispatch_capture_commands(self.conn, controller), 1)
        row = self.conn.execute("SELECT result FROM commands").fetchone()
        self.assertIn("cannot add a marker", row["result"])

    def test_rotation_rebinds_marker_to_the_successor_segment(self):
        controller = MicCaptureController(
            self.conn, self.paths, self.sessions,
            source_factory=lambda device, cb: _MicSource(device, cb),
        )
        controller.start_capture({"source": "mic"})
        first = int(self.conn.execute(
            "SELECT id FROM segments WHERE status='recording'").fetchone()["id"])
        rec = self.conn.execute(
            "SELECT session_id, id FROM segments WHERE id=?", (first,)).fetchone()
        with patch.object(controller.sessions, "rotation_due", return_value=rec):
            second = controller.rotate_capture()
        self.assertNotEqual(first, second)
        commands.enqueue(self.conn, "add_marker", {"source": "mic"})
        dispatch_capture_commands(self.conn, controller)
        marker = self.conn.execute("SELECT segment_id FROM markers").fetchone()
        self.assertEqual(marker["segment_id"], second)


if __name__ == "__main__":
    unittest.main()

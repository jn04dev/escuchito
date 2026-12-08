import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from escuchito_core.capture.device_controller import DeviceCaptureController
from escuchito_core.capture.device_writer import DeviceSegmentWriter
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.sessions import SessionEngine, Thresholds
from escuchito_core.pipeline import segments

SAMPLES = 320


class _Decoder:
    sample_rate = 16000

    def decode(self, frame):
        return b"\x01\x02" * SAMPLES

    def close(self):
        pass


def packet(counter, index=0, payload=b"x"):
    return counter.to_bytes(2, "little") + bytes([index]) + payload


class _Runtime:
    def __init__(self):
        self.sink = None
        self.calls = []

    def set_frame_sink(self, sink):
        self.sink = sink
        self.calls.append(("sink", sink is not None))

    def request_capture(self, timeout_s=None):
        return True

    def bind_capture(self, *args):
        pass

    def clear_capture_binding(self):
        pass

    def stop_capture(self, timeout_s=None):
        self.calls.append(("stop", True))

    def buzz(self, *args, **kwargs):
        pass


class DeviceRotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = Paths(root / "state", root / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.sessions = SessionEngine(self.conn, thresholds=Thresholds(min_viable_s=0))
        self.runtime = _Runtime()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _controller(self):
        return DeviceCaptureController(
            self.conn, self.paths, self.sessions, self.runtime,
            writer_factory=lambda path: DeviceSegmentWriter(path, decoder=_Decoder()),
        )

    def test_writer_rotation_preserves_continuous_decoder_and_all_frames(self):
        old = self.paths.staging_dir / "old.wav"
        new = self.paths.staging_dir / "new.wav"
        writer = DeviceSegmentWriter(old, decoder=_Decoder())
        writer.add_packet(packet(1))
        writer.add_packet(packet(2))
        boundary = writer.rotate_to(new)
        writer.add_packet(packet(3))
        writer.add_packet(packet(4))
        writer.close()
        self.assertEqual(boundary.frames_written, SAMPLES)
        with wave.open(str(old), "rb") as first, wave.open(str(new), "rb") as second:
            self.assertEqual(first.getnframes() + second.getnframes(), 4 * SAMPLES)

    def test_controller_rotation_keeps_sink_and_creates_two_db_segments(self):
        controller = self._controller()
        controller.start_capture({"source": "omi"})
        self.runtime.sink(packet(1))
        self.runtime.sink(packet(2))
        current = self.conn.execute(
            "SELECT session_id, id FROM segments WHERE status='recording'"
        ).fetchone()
        with patch.object(self.sessions, "rotation_due", return_value=current):
            successor = controller.rotate_capture()
        self.runtime.sink(packet(3))
        self.runtime.sink(packet(4))
        controller.stop_capture()
        rows = self.conn.execute(
            "SELECT id, status, media_path, frame_count FROM segments ORDER BY id"
        ).fetchall()
        self.assertEqual([row["id"] for row in rows], [current["id"], successor])
        self.assertEqual([row["status"] for row in rows], ["captured", "captured"])
        self.assertEqual(sum(row["frame_count"] for row in rows), 4 * SAMPLES)
        self.assertEqual(self.runtime.calls.count(("sink", True)), 1)
        self.assertEqual(self.runtime.calls.count(("stop", True)), 1)

    def test_db_failure_at_boundary_retains_old_and_successor_audio(self):
        controller = self._controller()
        controller.start_capture({"source": "omi"})
        self.runtime.sink(packet(1))
        self.runtime.sink(packet(2))
        current = self.conn.execute(
            "SELECT session_id, id FROM segments WHERE status='recording'"
        ).fetchone()
        with patch.object(self.sessions, "rotation_due", return_value=current), \
             patch("escuchito_core.capture.device_controller.segments.start_segment",
                   side_effect=OSError("simulated boundary failure")):
            with self.assertRaises(OSError):
                controller.rotate_capture()
        paths = [Path(row["media_path"]) for row in self.conn.execute(
            "SELECT media_path FROM segments")]
        self.assertTrue(paths[0].is_file())
        self.assertTrue(any(p.is_file() for p in self.paths.staging_dir.glob("omi-*.wav")))
        self.assertIsNone(self.runtime.sink)

    def test_frames_arriving_before_successor_db_row_advance_successor_clock(self):
        controller = self._controller()
        controller.start_capture({"source": "omi"})
        self.runtime.sink(packet(1))
        current = self.conn.execute(
            "SELECT session_id, id FROM segments WHERE status='recording'"
        ).fetchone()

        def stop_old_then_callback(*args, **kwargs):
            # This is the adversarial window: rotate_to has exposed the new writer,
            # but the DB successor row is not committed yet.
            result = original_stop(*args, **kwargs)
            self.runtime.sink(packet(2))
            return result

        original_stop = segments.stop_segment
        with patch.object(self.sessions, "rotation_due", return_value=current), \
             patch("escuchito_core.capture.device_controller.segments.stop_segment", side_effect=stop_old_then_callback):
            successor = controller.rotate_capture()
        clock = controller._audio_clock
        self.assertEqual(clock.segment_id, successor)
        self.assertEqual(clock.decoded_samples, SAMPLES)


if __name__ == "__main__":
    unittest.main()

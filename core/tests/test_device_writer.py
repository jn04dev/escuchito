"""Device segment writer tests (Slice B, B1c).

No BLE and no libopus: a fake decoder turns each codec frame into a known PCM block, so
the assembler -> decode -> WAV -> counter chain is exercised exactly, and the WAV that
comes out is opened and inspected as a real file.
"""
import tempfile
import unittest
import wave
from pathlib import Path

from escuchito_core.capture.device_writer import DeviceSegmentWriter
from escuchito_core.pipeline.markers import SegmentAudioClock

SAMPLES_PER_FRAME = 320          # Opus FS320: 20 ms at 16 kHz
PCM_PER_FRAME = SAMPLES_PER_FRAME * 2  # 16-bit mono


class _FakeDecoder:
    """One codec frame -> a fixed-size PCM block. ``bad`` frames decode to None, and a
    frame in ``explode`` raises, which is the harsher case the writer must also absorb."""

    sample_rate = 16000

    def __init__(self, bad=(), explode=()):
        self.bad = set(bad)
        self.explode = set(explode)
        self.decoded = []
        self.closed = False

    def decode(self, frame: bytes):
        self.decoded.append(frame)
        if frame in self.explode:
            raise RuntimeError("decoder exploded")
        if frame in self.bad:
            return None
        return b"\x11\x22" * SAMPLES_PER_FRAME

    def close(self):
        self.closed = True


def _packet(counter: int, index: int, payload: bytes) -> bytes:
    """One BLE notification: 2-byte LE counter + 1-byte fragment index + payload."""
    return counter.to_bytes(2, "little") + bytes([index]) + payload


class WriterTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "omi-test.wav"
        self.decoder = _FakeDecoder()

    def tearDown(self):
        self._tmp.cleanup()

    def _writer(self, **kw):
        kw.setdefault("decoder", self.decoder)
        return DeviceSegmentWriter(self.path, **kw)


class AssembleAndWriteTest(WriterTestBase):
    def test_packets_become_decoded_audio_on_disk(self):
        writer = self._writer()
        # Three index-0 packets: the assembler completes a frame when the NEXT one
        # starts, so two frames are complete before close.
        writer.add_packet(_packet(1, 0, b"AAA"))
        writer.add_packet(_packet(2, 0, b"BBB"))
        writer.add_packet(_packet(3, 0, b"CCC"))

        self.assertEqual(self.decoder.decoded, [b"AAA", b"BBB"])
        self.assertEqual(writer.frames_ok, 2)
        self.assertEqual(writer.frames_written, 2 * SAMPLES_PER_FRAME)

        writer.close()
        with wave.open(str(self.path), "rb") as w:
            self.assertEqual(w.getnchannels(), 1)
            self.assertEqual(w.getsampwidth(), 2)
            self.assertEqual(w.getframerate(), 16000)
            self.assertEqual(w.getnframes(), 3 * SAMPLES_PER_FRAME)

    def test_close_flushes_the_final_in_flight_frame(self):
        """FrameAssembler only knows a frame is complete when the next index-0 packet
        arrives, so the last frame of EVERY segment is still held at stop. Dropping it
        would silently truncate every segment by its last 20 ms."""
        writer = self._writer()
        writer.add_packet(_packet(1, 0, b"ONLY"))
        self.assertEqual(writer.frames_written, 0)  # still in flight

        writer.close()

        self.assertEqual(self.decoder.decoded, [b"ONLY"])
        self.assertEqual(writer.frames_written, SAMPLES_PER_FRAME)

    def test_fragments_are_reassembled_into_one_frame(self):
        writer = self._writer()
        writer.add_packet(_packet(1, 0, b"HEAD"))
        writer.add_packet(_packet(2, 1, b"TAIL"))
        writer.close()

        self.assertEqual(self.decoder.decoded, [b"HEADTAIL"])

    def test_duration_reflects_decoded_audio_not_elapsed_time(self):
        writer = self._writer()
        for i in range(1, 6):
            writer.add_packet(_packet(i, 0, b"F%d" % i))
        writer.close()

        # 5 frames x 20 ms
        self.assertAlmostEqual(writer.duration_s, 0.1, places=6)


class DecodeFailureTest(WriterTestBase):
    def test_an_undecodable_frame_is_counted_and_skipped(self):
        """One bad Opus frame is 20 ms of audio. Taking the connection down over it would
        cost the rest of the meeting."""
        self.decoder = _FakeDecoder(bad={b"BAD"})
        writer = self._writer()
        writer.add_packet(_packet(1, 0, b"GOOD"))
        writer.add_packet(_packet(2, 0, b"BAD"))
        writer.add_packet(_packet(3, 0, b"ALSOGOOD"))
        writer.close()

        self.assertEqual(writer.frames_bad, 1)
        self.assertEqual(writer.frames_ok, 2)
        self.assertEqual(writer.frames_written, 2 * SAMPLES_PER_FRAME)

    def test_a_raising_decoder_is_absorbed(self):
        self.decoder = _FakeDecoder(explode={b"BOOM"})
        writer = self._writer()
        writer.add_packet(_packet(1, 0, b"BOOM"))
        writer.add_packet(_packet(2, 0, b"FINE"))
        writer.close()

        self.assertEqual(writer.frames_bad, 1)
        self.assertEqual(writer.frames_ok, 1)

    def test_a_short_packet_is_ignored_by_the_assembler(self):
        writer = self._writer()
        writer.add_packet(b"\x01")  # under the 3-byte header
        writer.add_packet(_packet(1, 0, b"REAL"))
        writer.close()

        self.assertEqual(self.decoder.decoded, [b"REAL"])


class AudioClockTest(WriterTestBase):
    def test_the_clock_advances_by_decoded_samples(self):
        clock = SegmentAudioClock(1, 1, 16000, 100.0)
        writer = self._writer(audio_clock=clock)

        writer.add_packet(_packet(1, 0, b"A"))
        writer.add_packet(_packet(2, 0, b"B"))

        self.assertEqual(clock.decoded_samples, SAMPLES_PER_FRAME)
        self.assertAlmostEqual(clock.audio_offset_s, 0.02, places=6)

    def test_packets_before_the_clock_is_attached_are_still_written(self):
        """Capture starts the audio BEFORE the segment row exists, so the clock cannot
        exist yet either. Those packets belong to the segment about to be created."""
        writer = self._writer()
        writer.add_packet(_packet(1, 0, b"EARLY"))
        writer.add_packet(_packet(2, 0, b"ALSOEARLY"))
        self.assertEqual(writer.frames_written, SAMPLES_PER_FRAME)

        clock = SegmentAudioClock(1, 1, 16000, 100.0)
        writer.set_audio_clock(clock)
        writer.add_packet(_packet(3, 0, b"LATER"))

        self.assertEqual(writer.frames_written, 2 * SAMPLES_PER_FRAME)
        self.assertEqual(clock.decoded_samples, SAMPLES_PER_FRAME)  # only the post-attach one


class ClosedWriterTest(WriterTestBase):
    def test_writing_to_a_closed_writer_is_refused_not_dropped(self):
        """Audio vanishing without a trace is the failure this path exists to prevent."""
        writer = self._writer()
        writer.close()

        with self.assertRaises(RuntimeError):
            writer.add_packet(_packet(1, 0, b"LATE"))

    def test_close_is_idempotent(self):
        writer = self._writer()
        writer.add_packet(_packet(1, 0, b"A"))
        first = writer.close()
        second = writer.close()

        self.assertEqual(first, second)
        self.assertEqual(writer.frames_ok, 1)  # the flush did not run twice

    def test_close_releases_the_decoder(self):
        writer = self._writer()
        writer.close()
        self.assertTrue(self.decoder.closed)

    def test_a_decoder_that_fails_to_close_does_not_fail_the_segment(self):
        class _StubbornDecoder(_FakeDecoder):
            def close(self):
                raise RuntimeError("libopus said no")

        self.decoder = _StubbornDecoder()
        writer = self._writer()
        writer.add_packet(_packet(1, 0, b"A"))

        writer.close()  # must not raise: the audio is already on disk
        self.assertTrue(self.path.exists())


if __name__ == "__main__":
    unittest.main()

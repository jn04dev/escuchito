"""Device capture controller + router tests (Slice B, B1c).

Real store, real SessionEngine, real segment/marker rows; fake device runtime and fake
segment writer, so the whole command -> audio -> DB ordering is exercised with no BLE and
no libopus. The ordering is the point: the audio must be proven live BEFORE any row is
written, because a row without audio brings the system down in a way that is silent.
"""
import logging
import tempfile
import unittest
import wave
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from escuchito_core.capture import device_controller
from escuchito_core.capture.device_controller import CaptureRouter, DeviceCaptureController
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.failover import FailoverEngine
from escuchito_core.pipeline.sessions import SessionEngine

NOW = datetime(2026, 7, 27, 12, 0, 0, tzinfo=timezone.utc)
SAMPLES_PER_FRAME = 320


class _FakeRuntime:
    """Stands in for DeviceRuntime: records the call ORDER, which is what matters."""

    def __init__(self, *, first_frame=True):
        self.first_frame = first_frame
        self.calls = []
        self.sink = None
        self.binding = None
        self.buzzes = []
        self.deaths = []

    def drain_events(self):
        drained, self.deaths = self.deaths, []
        return drained

    def set_frame_sink(self, sink):
        self.sink = sink
        self.calls.append(("set_frame_sink", sink is not None))

    def request_capture(self, timeout_s=None):
        self.calls.append(("request_capture", True))
        return self.first_frame

    def stop_capture(self, timeout_s=None):
        self.calls.append(("stop_capture", True))

    def bind_capture(self, segment_id, nonce):
        self.binding = (segment_id, nonce)
        self.calls.append(("bind_capture", segment_id))

    def clear_capture_binding(self):
        self.binding = None
        self.calls.append(("clear_capture_binding", True))

    def buzz(self, kind, timeout_s=None):
        self.buzzes.append(kind)

    def sync_now(self, timeout_s=None):
        self.calls.append(("sync_now", True))

    def sync_cancel(self):
        self.calls.append(("sync_cancel", True))


class _FakeWriter:
    """A DeviceSegmentWriter that counts frames without decoding or touching disk.

    It MODELS THE HELD FINAL FRAME, which is the property that makes close-before-cap
    ordering matter: FrameAssembler only completes a frame when the next packet arrives,
    so the last one lands on close(). A fake that counted every packet immediately would
    make the frame count identical whether or not the caller closed first, and any test
    of that ordering would pass while asserting nothing."""

    def __init__(self, path):
        self.path = Path(path)
        self.frames_written = 0
        self.frames_bad = 0
        self.closed = False
        self.audio_clock = None
        self.packets = []
        self._held = False

    def add_packet(self, packet):
        self.packets.append(packet)
        if self._held:
            self.frames_written += SAMPLES_PER_FRAME
        self._held = True

    def set_audio_clock(self, clock):
        self.audio_clock = clock

    def close(self):
        if not self.closed and self._held:
            self.frames_written += SAMPLES_PER_FRAME  # the flush
            self._held = False
        self.closed = True
        return self.path


class ControllerTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        self.paths = Paths(home=home, transcripts_dir=home / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(":memory:")
        self.sessions = SessionEngine(self.conn, lambda: NOW)
        self.failover = FailoverEngine(self.conn, session_engine=self.sessions)
        self.runtime = _FakeRuntime()
        self.writers = []

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _controller(self, **kw):
        def _factory(path):
            writer = _FakeWriter(path)
            self.writers.append(writer)
            return writer

        kw.setdefault("writer_factory", _factory)
        return DeviceCaptureController(
            self.conn, self.paths, self.sessions, self.runtime, self.failover,
            now=lambda: NOW, monotonic=lambda: 1000.0, **kw,
        )

    def _rows(self, table):
        return self.conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()


class StartCaptureTest(ControllerTestBase):
    def test_no_first_frame_means_no_session_and_no_segment(self):
        """THE invariant. A subscribe that never yields a frame must leave nothing to
        compensate: no open session, no 'recording' segment holding the global
        one_recording slot, and no row pointing at an empty WAV."""
        self.runtime.first_frame = False
        controller = self._controller()

        with self.assertRaises(RuntimeError):
            controller.start_capture({})

        self.assertEqual(self._rows("sessions"), [])
        self.assertEqual(self._rows("segments"), [])
        self.assertFalse(controller.is_capturing)
        self.assertIsNone(self.runtime.sink)          # sink detached again
        self.assertTrue(self.writers[0].closed)       # writer not left open
        self.assertEqual(self.runtime.buzzes, [])     # nothing to confirm to the user

    def test_audio_is_established_before_any_row_is_written(self):
        controller = self._controller()
        controller.start_capture({})

        kinds = [name for name, _ in self.runtime.calls]
        self.assertEqual(kinds[:2], ["set_frame_sink", "request_capture"])
        sessions = self._rows("sessions")
        segments = self._rows("segments")
        self.assertEqual(len(sessions), 1)
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0]["source"], "omi")
        self.assertEqual(sessions[0]["kind"], "live")

    def test_the_segment_points_at_the_staging_wav(self):
        controller = self._controller()
        controller.start_capture({})

        segment = self._rows("segments")[0]
        self.assertEqual(segment["media_format"], "wav")
        self.assertEqual(segment["media_path"], str(self.writers[0].path))
        self.assertTrue(Path(segment["media_path"]).name.startswith("omi-"))

    def test_a_failover_nonce_is_minted_and_handed_to_the_runtime(self):
        """Without the binding a link death has no identity to present, source_died
        correctly refuses it, and the meeting stops instead of moving to the mic."""
        controller = self._controller()
        controller.start_capture({})

        segment_id = self._rows("segments")[0]["id"]
        self.assertIsNotNone(self.runtime.binding)
        self.assertEqual(self.runtime.binding[0], segment_id)
        self.assertTrue(self.runtime.binding[1])

    def test_the_audio_clock_is_bound_to_the_new_segment(self):
        controller = self._controller()
        controller.start_capture({})

        clock = self.writers[0].audio_clock
        segment = self._rows("segments")[0]
        self.assertEqual(clock.segment_id, segment["id"])
        self.assertEqual(clock.session_id, segment["session_id"])
        self.assertEqual(clock.sample_rate, 16000)

    def test_capture_started_is_confirmed_to_the_user(self):
        controller = self._controller()
        controller.start_capture({})
        self.assertEqual(self.runtime.buzzes, ["started"])

    def test_duplicate_start_is_a_no_op(self):
        controller = self._controller()
        controller.start_capture({})
        controller.start_capture({})

        self.assertEqual(len(self._rows("segments")), 1)
        self.assertEqual(len(self.writers), 1)

    def test_a_db_failure_after_audio_starts_stops_the_source(self):
        controller = self._controller()
        original = self.sessions.start

        def _boom(*a, **kw):
            raise RuntimeError("store is gone")

        self.sessions.start = _boom
        try:
            with self.assertRaises(RuntimeError):
                controller.start_capture({})
        finally:
            self.sessions.start = original

        self.assertIn(("stop_capture", True), self.runtime.calls)
        self.assertIsNone(self.runtime.sink)
        self.assertTrue(self.writers[0].closed)
        self.assertFalse(controller.is_capturing)


class StopCaptureTest(ControllerTestBase):
    def test_stop_caps_the_segment_with_the_decoded_frame_count(self):
        """The decoded count, not elapsed time: dropped BLE packets mean the audio on
        disk is shorter than the wall clock, and a segment labelled with elapsed time
        would misplace every downstream offset."""
        controller = self._controller()
        controller.start_capture({})
        writer = self.writers[0]
        for i in range(200):  # 200 frames x 20 ms = 4 s, over the micro-viable floor
            writer.add_packet(b"packet-%d" % i)

        controller.stop_capture({})

        segment = self._rows("segments")[0]
        self.assertEqual(segment["status"], "captured")
        self.assertEqual(segment["frame_count"], 200 * SAMPLES_PER_FRAME)
        self.assertAlmostEqual(segment["duration_s"], 4.0, places=3)
        self.assertTrue(writer.closed)

    def test_the_failover_binding_is_cleared_before_the_sink(self):
        """A link that drops DURING the stop sequence must already not be treated as the
        death of a live capture."""
        controller = self._controller()
        controller.start_capture({})
        self.runtime.calls.clear()

        controller.stop_capture({})

        kinds = [name for name, _ in self.runtime.calls]
        self.assertEqual(kinds[:3], ["stop_capture", "clear_capture_binding", "set_frame_sink"])
        self.assertIsNone(self.runtime.binding)
        self.assertIsNone(self.runtime.sink)

    def test_stop_confirms_to_the_user_and_is_idempotent(self):
        controller = self._controller()
        controller.start_capture({})
        controller.stop_capture({})
        controller.stop_capture({})  # reclaimed/duplicate: a no-op, not a failure

        self.assertEqual(self.runtime.buzzes, ["started", "stopped"])
        self.assertFalse(controller.is_capturing)

    def test_stop_without_capture_is_a_no_op(self):
        controller = self._controller()
        controller.stop_capture({})
        self.assertEqual(self.runtime.calls, [])

    def test_undecodable_frames_are_recorded_on_the_segment(self):
        controller = self._controller()
        controller.start_capture({})
        writer = self.writers[0]
        for i in range(200):
            writer.add_packet(b"p%d" % i)
        writer.frames_bad = 3

        controller.stop_capture({})

        segment = self._rows("segments")[0]
        self.assertEqual(segment["error"], "opus_decode_failed x3")

    def test_end_session_finalizes(self):
        controller = self._controller()
        controller.start_capture({})
        writer = self.writers[0]
        for i in range(200):
            writer.add_packet(b"p%d" % i)
        controller.stop_capture({})

        controller.end_session({})
        self.assertEqual(self._rows("sessions")[0]["status"], "ended")


class HeartbeatTest(ControllerTestBase):
    def test_the_heartbeat_only_stamps_when_audio_advances(self):
        """A link that has gone quiet stops stamping, so the record cannot vouch for
        audio that is not landing."""
        stamps = []

        class _FakeHeartbeat:
            def __init__(self, conn, segment_id):
                self.segment_id = segment_id

            def beat(self, force=False):
                stamps.append(self.segment_id)
                return True

        controller = self._controller(heartbeat_factory=_FakeHeartbeat)
        controller.start_capture({})

        controller.pump_heartbeat()          # no frames yet
        self.assertEqual(stamps, [])

        # Two packets per completed frame: the assembler holds one until the next
        # arrives, which the fake writer models.
        self.writers[0].add_packet(b"one")
        self.writers[0].add_packet(b"two")
        controller.pump_heartbeat()
        self.assertEqual(len(stamps), 1)

        controller.pump_heartbeat()          # no further advance
        self.assertEqual(len(stamps), 1)

        self.writers[0].add_packet(b"three")
        controller.pump_heartbeat()
        self.assertEqual(len(stamps), 2)

    def test_no_heartbeat_without_capture(self):
        controller = self._controller()
        controller.pump_heartbeat()  # must not raise


class DrainCommandTest(ControllerTestBase):
    def test_sync_commands_reach_the_runtime(self):
        controller = self._controller()
        controller.sync_now({})
        controller.sync_cancel({})

        kinds = [name for name, _ in self.runtime.calls]
        self.assertEqual(kinds, ["sync_now", "sync_cancel"])

    def test_sync_now_is_not_gated_on_capture_state(self):
        """FR-56: a live capture never defers the drain."""
        controller = self._controller()
        controller.start_capture({})
        self.runtime.calls.clear()

        controller.sync_now({})
        self.assertIn(("sync_now", True), self.runtime.calls)

    def test_rotation_is_a_documented_no_op(self):
        controller = self._controller()
        controller.start_capture({})
        self.assertIsNone(controller.rotate_capture())

    def test_failover_commands_fail_loud_rather_than_silently_succeeding(self):
        controller = self._controller()
        for method in ("switch_source", "accept_failover", "decline_failover"):
            with self.assertRaises(NotImplementedError):
                getattr(controller, method)({})


class LinkDeathTest(ControllerTestBase):
    """The live producer the failover machinery has been waiting for since Wave 3:
    everything downstream was built and tested, but nothing ever reported a death."""

    def _die(self, controller, *, segment_id=None, nonce=None):
        binding = self.runtime.binding
        death = SimpleNamespace(
            segment_id=segment_id if segment_id is not None else binding[0],
            nonce=nonce if nonce is not None else binding[1],
        )
        self.runtime.deaths = [death]
        self.runtime.drain_events = lambda: self.runtime.deaths[:]
        return controller.poll_device_events()

    def test_a_death_stops_the_segment_and_opens_an_offer(self):
        controller = self._controller()
        controller.start_capture({})
        writer = self.writers[0]
        for i in range(200):
            writer.add_packet(b"p%d" % i)

        offered = self._die(controller)

        session = self._rows("sessions")[0]
        segment = self._rows("segments")[0]
        self.assertEqual(offered, [session["id"]])
        self.assertEqual(session["live_state"], "waiting_source")
        self.assertEqual(segment["end_reason"], "source_failed")
        self.assertEqual(segment["status"], "captured")
        self.assertFalse(controller.is_capturing)
        self.assertTrue(writer.closed)

    def test_the_dead_segment_carries_the_decoded_length_not_wall_clock(self):
        """A BLE link stops delivering audio some seconds before the drop is noticed, so
        elapsed time counts silence the recording does not contain -- and stop_segment
        decides captured-against-discarded on that number."""
        controller = self._controller()
        controller.start_capture({})
        for i in range(200):  # exactly 4 s of decoded audio
            self.writers[0].add_packet(b"p%d" % i)

        self._die(controller)

        segment = self._rows("segments")[0]
        self.assertEqual(segment["frame_count"], 200 * SAMPLES_PER_FRAME)
        self.assertAlmostEqual(segment["duration_s"], 4.0, places=3)

    def test_a_death_for_another_segment_is_dropped(self):
        controller = self._controller()
        controller.start_capture({})

        offered = self._die(controller, segment_id=9999)

        self.assertEqual(offered, [])
        self.assertTrue(controller.is_capturing)  # the live capture is untouched

    def test_a_wrong_nonce_is_refused_by_failover(self):
        """The identity check is what stops a delayed notice from an already-superseded
        link from killing a healthy successor."""
        controller = self._controller()
        controller.start_capture({})

        offered = self._die(controller, nonce="not-the-real-nonce")

        self.assertEqual(offered, [])
        self.assertEqual(self._rows("sessions")[0]["live_state"], "capturing")

    def test_no_deaths_is_a_cheap_no_op(self):
        controller = self._controller()
        self.runtime.drain_events = lambda: []
        self.assertEqual(controller.poll_device_events(), [])


class MicContinuationTest(ControllerTestBase):
    """The other half of failover: accepting an offer opens audio on the MIC."""

    def setUp(self):
        super().setUp()
        from escuchito_core.capture.controller import MicCaptureController

        self.mic_sources = []

        def _source_factory(device, on_frames):
            source = _FakeMicSource(on_frames)
            self.mic_sources.append(source)
            return source

        self.mic = MicCaptureController(
            self.conn, self.paths, self.sessions, self.failover,
            source_factory=_source_factory, now=lambda: NOW,
        )

    def _offer(self):
        """Drive a device capture to a link death so a real offer exists."""
        device = self._controller()
        device.start_capture({})
        for i in range(200):
            self.writers[0].add_packet(b"p%d" % i)
        segment_id = self.runtime.binding[0]
        nonce = self.runtime.binding[1]
        self.runtime.drain_events = lambda: [
            SimpleNamespace(segment_id=segment_id, nonce=nonce)
        ]
        device.poll_device_events()
        return segment_id

    def test_accept_opens_a_mic_continuation_in_the_same_session(self):
        dead_segment_id = self._offer()

        self.mic.accept_failover({"dead_segment_id": dead_segment_id})

        segments_rows = self._rows("segments")
        self.assertEqual(len(segments_rows), 2)
        continuation = segments_rows[1]
        self.assertEqual(continuation["source"], "mic")
        self.assertEqual(continuation["start_reason"], "failover_accept")
        self.assertEqual(continuation["status"], "recording")
        self.assertEqual(continuation["session_id"], segments_rows[0]["session_id"])
        self.assertEqual(continuation["media_path"], str(self.mic_sources[0].wav_path))
        self.assertEqual(self._rows("sessions")[0]["live_state"], "capturing")

    def test_a_mic_that_cannot_open_leaves_the_offer_answerable(self):
        """Source before DB: a failed mic must not leave a 'recording' continuation with
        no recorder, which would also hold the global one_recording slot forever."""
        dead_segment_id = self._offer()

        def _explode(device, on_frames):
            raise OSError("no input device")

        self.mic._source_factory = _explode
        with self.assertRaises(OSError):
            self.mic.accept_failover({"dead_segment_id": dead_segment_id})

        self.assertEqual(len(self._rows("segments")), 1)  # no continuation row
        self.assertEqual(self._rows("sessions")[0]["live_state"], "waiting_source")

    def test_a_late_accept_stops_the_mic_again(self):
        dead_segment_id = self._offer()
        self.failover.decline_failover(dead_segment_id)  # resolved before the accept

        self.mic.accept_failover({"dead_segment_id": dead_segment_id})

        self.assertEqual(len(self._rows("segments")), 1)
        self.assertTrue(self.mic_sources[0].stopped)
        self.assertFalse(self.mic.is_capturing)

    def test_decline_closes_the_session_without_a_continuation(self):
        dead_segment_id = self._offer()

        self.mic.decline_failover({"dead_segment_id": dead_segment_id})

        self.assertEqual(len(self._rows("segments")), 1)
        self.assertIn(self._rows("sessions")[0]["status"], ("ended", "void"))

    def test_a_response_without_an_identity_is_a_programming_error(self):
        for method in (self.mic.accept_failover, self.mic.decline_failover):
            with self.assertRaises(ValueError):
                method({})


class _FakeMicSource:
    """The minimum MicCaptureController drives: start(wav)/stop(), .writer, .device."""

    def __init__(self, on_frames):
        self.on_frames = on_frames
        self.wav_path = None
        self.stopped = False
        self.device = None
        self.overflow_events = 0
        self.writer = SimpleNamespace(frames_written=0, overflow_events=0)

    def start(self, wav_path):
        self.wav_path = Path(wav_path)
        self.wav_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(self.wav_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 16000)
        self.writer.frames_written = 16000

    def stop(self):
        self.stopped = True


class _StubController:
    def __init__(self, name):
        self.name = name
        self.calls = []
        self.is_capturing = False

    def _record(self, what, payload=None):
        self.calls.append(what)

    def start_capture(self, payload=None):
        self._record("start_capture")
        self.is_capturing = True

    def stop_capture(self, payload=None):
        self._record("stop_capture")
        self.is_capturing = False

    def end_session(self, payload=None):
        self._record("end_session")

    def switch_source(self, payload=None):
        self._record("switch_source")

    def accept_failover(self, payload=None):
        self._record("accept_failover")

    def decline_failover(self, payload=None):
        self._record("decline_failover")

    def sync_now(self, payload=None):
        self._record("sync_now")

    def sync_cancel(self, payload=None):
        self._record("sync_cancel")

    def pump_heartbeat(self):
        self._record("pump_heartbeat")

    def rotate_capture(self):
        self._record("rotate_capture")
        return None

    def poll_device_events(self):
        return []


class RouterTest(unittest.TestCase):
    def setUp(self):
        self.mic = _StubController("mic")
        self.device = _StubController("omi")
        self.router = CaptureRouter(self.mic, self.device)

    def test_start_routes_on_the_payload_source(self):
        self.router.start_capture({"source": "mic"})
        self.assertEqual(self.mic.calls, ["start_capture"])
        self.assertEqual(self.device.calls, [])

    def test_start_defaults_to_the_device(self):
        """The wearable is the product: a tap on it must not open a mic session."""
        self.router.start_capture({})
        self.assertEqual(self.device.calls, ["start_capture"])
        self.assertEqual(self.mic.calls, [])

    def test_start_falls_back_to_the_mic_with_no_device_path(self):
        router = CaptureRouter(self.mic, None)
        router.start_capture({})
        self.assertEqual(self.mic.calls, ["start_capture"])

    def test_a_device_command_with_no_device_path_fails_loudly(self):
        router = CaptureRouter(self.mic, None)
        with self.assertRaises(RuntimeError):
            router.start_capture({"source": "omi"})
        with self.assertRaises(RuntimeError):
            router.sync_now({})

    def test_stop_reaches_whichever_source_is_live(self):
        """A stop must reach the recording source even when the command was written by
        something that did not know which that was."""
        self.device.is_capturing = True
        self.router.stop_capture({"source": "mic"})  # payload says mic; device is live

        self.assertEqual(self.device.calls, ["stop_capture"])
        self.assertEqual(self.mic.calls, [])

    def test_stop_with_nothing_live_is_a_no_op(self):
        self.router.stop_capture({})
        self.assertEqual(self.mic.calls, [])
        self.assertEqual(self.device.calls, [])

    def test_end_session_reaches_the_live_source(self):
        self.mic.is_capturing = True
        self.router.end_session({})
        self.assertEqual(self.mic.calls, ["end_session"])

    def test_sync_always_routes_to_the_device(self):
        self.mic.is_capturing = True
        self.router.sync_now({"source": "mic"})
        self.router.sync_cancel({})

        self.assertEqual(self.device.calls, ["sync_now", "sync_cancel"])
        self.assertEqual(self.mic.calls, [])

    def test_failover_responses_go_to_the_mic(self):
        """The continuation runs on the source that did NOT die, so both responses go to
        the mic even while the device controller is the live one."""
        self.device.is_capturing = True
        self.router.accept_failover({"dead_segment_id": 1})
        self.router.decline_failover({"dead_segment_id": 1})

        self.assertEqual(self.mic.calls, ["accept_failover", "decline_failover"])
        self.assertEqual(self.device.calls, [])

    def test_device_events_are_polled_through_the_router(self):
        self.device.poll_device_events = lambda: [42]
        self.assertEqual(self.router.poll_device_events(), [42])

    def test_device_events_with_no_device_path_are_empty(self):
        router = CaptureRouter(self.mic, None)
        self.assertEqual(router.poll_device_events(), [])

    def test_heartbeat_and_rotation_fan_out_to_both(self):
        self.router.pump_heartbeat()
        self.router.rotate_capture()

        self.assertEqual(self.mic.calls, ["pump_heartbeat", "rotate_capture"])
        self.assertEqual(self.device.calls, ["pump_heartbeat", "rotate_capture"])

    def test_rotation_returns_the_first_segment_produced(self):
        self.mic.rotate_capture = lambda: 77
        self.assertEqual(self.router.rotate_capture(), 77)
        self.assertEqual(self.device.calls, [])  # short-circuits, no second rotation


class RouterLogsItsDecisionTest(unittest.TestCase):
    """The routing decision must be OBSERVABLE, not merely correct.

    Every assertion above proves where a command WENT. None of them could have told an
    operator where it went, and that is the gap that cost the 2026-07-29 session: the
    router silently sent ``record --mic`` to the Omi for the whole of Slice B and both role
    logs were empty, so a one-line defect was isolated by a permissions test, an
    in-process controller run and a staging-filename comparison.
    """

    # Taken from the module rather than spelled out, matching test_standby and
    # test_device_runtime. This module's logger is named through
    # ``_log.get("capture.device_controller")`` while ``get`` already prefixes
    # ``escuchito_core.capture.``, so the name carries a doubled ``capture.capture.``
    # segment. That is true of the 7 ``get()`` call sites whose argument starts with
    # ``capture.``; the other 8 use ``audio.``/``device_sync.``/``device_control.`` and
    # double nothing. Reading the name off the module avoids binding these tests to it.
    LOGGER = device_controller.log.name

    def setUp(self):
        self.mic = _StubController("mic")
        self.device = _StubController("omi")
        self.router = CaptureRouter(self.mic, self.device)

    def test_the_default_to_device_is_logged_with_its_reason(self):
        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            self.router.start_capture({})

        line = "\n".join(logs.output)
        self.assertIn("start_capture", line)
        self.assertIn("omi", line)
        # The REASON, not just the outcome: an operator reading "start_capture -> omi" for
        # a command they issued as `record --mic` needs to know a default chose it.
        self.assertIn("named NO source", line)

    def test_an_explicit_mic_request_is_logged_as_the_mic(self):
        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            self.router.start_capture({"source": "mic"})

        line = "\n".join(logs.output)
        self.assertIn("-> mic", line)
        self.assertNotIn("-> omi", line)

    def test_switch_source_is_instrumented_too(self):
        """The L17 twin: ``switch_source`` routes through the same branch, so instrumenting
        only ``start_capture`` would leave a second, silent way to reach the same default."""
        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            self.router.switch_source({})

        self.assertIn("switch_source", "\n".join(logs.output))

    def test_switch_source_ROUTES_and_not_merely_logs(self):
        """Asserting the label alone was this project's signature failure reproduced inside
        the test written to prevent it. A mutation making ``switch_source`` always route to
        the mic while still logging correctly passed the entire 839-test suite: the label is
        derived from what ``_route`` RETURNED, not from what ran, so the line stays plausible
        while the command goes to the wrong controller. Same shape as the drain tests that
        compared ``sorted(pulled_ts)`` and the CLI test that asserted command kinds and never
        the payload."""
        for payload, expected in (
            ({"source": "mic"}, self.mic),
            ({"source": "omi"}, self.device),
            ({}, self.device),
        ):
            with self.subTest(payload=payload):
                self.mic.calls.clear()
                self.device.calls.clear()

                self.router.switch_source(payload)

                other = self.device if expected is self.mic else self.mic
                self.assertEqual(expected.calls, ["switch_source"])
                self.assertEqual(other.calls, [])

    def test_the_routing_line_is_INFO_and_not_a_warning(self):
        """The level IS the risk argument. Before handlers existed, WARNING and above
        already reached stderr through ``logging.lastResort`` and INFO was the tier
        discarded outright -- so "this line is INFO" is the whole reason it was invisible.
        ``assertLogs(level="INFO")`` captures INFO and above and cannot tell them apart, so
        without this a promotion to WARNING would put a routing decision in the operator's
        error stream on every single capture, unopposed."""
        with self.assertLogs(self.LOGGER, level="DEBUG") as logs:
            self.router.start_capture({})

        levels = {record.levelno for record in logs.records}
        self.assertEqual(levels, {logging.INFO})

    def test_an_unrecognised_source_is_refused_rather_than_defaulted(self):
        """The false-witness case, and it is not hypothetical: ``{"source": "Mic"}`` used to
        run on the Omi while logging "the payload named NO source", because the unknown-source
        input fell through into the unspecified case's sentence. Every non-raising answer is
        wrong -- routing it to the device reproduces 2026-07-29 exactly, and routing it to the
        mic hides a client bug behind a plausible capture."""
        for source in ("Mic", "MIC", "microphone", "device", "omi_offline", "typo", ""):
            with self.subTest(source=source):
                self.mic.calls.clear()
                self.device.calls.clear()

                with self.assertRaises(ValueError) as caught:
                    self.router.start_capture({"source": source})

                self.assertIn(repr(source), str(caught.exception))
                # Nothing ran: refusing must not half-start a capture.
                self.assertEqual(self.mic.calls, [])
                self.assertEqual(self.device.calls, [])

    def test_the_mic_fallback_with_no_device_path_is_logged(self):
        """The branch that matters most on the machine most likely under diagnosis: a daemon
        whose BLE adapter failed to build runs mic-only. No test built
        ``CaptureRouter(mic, None)``, so this branch's line went unasserted and a garbage
        reason string survived the full suite."""
        router = CaptureRouter(self.mic, None)

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            router.start_capture({})

        line = "\n".join(logs.output)
        self.assertIn("-> mic", line)
        self.assertIn("no device path", line)
        self.assertEqual(self.mic.calls, ["start_capture"])

    def test_a_device_request_with_no_device_path_raises_before_logging(self):
        """``_require_device`` raises inside ``_route``, so no line is emitted. That is
        deliberate and worth pinning: the new INFO must never report a route that did not
        happen. The exception message is the trace for this case."""
        router = CaptureRouter(self.mic, None)

        with self.assertRaises(RuntimeError):
            with self.assertLogs(self.LOGGER, level="INFO"):
                router.start_capture({"source": "omi"})

    def test_the_logged_source_is_the_one_that_actually_ran(self):
        """Binds the line to the routing rather than to a restatement of it. A log that
        names a source the command did not reach is worse than no log: it is a false
        witness in exactly the situation someone is reading logs to resolve."""
        for payload, expected in (
            ({"source": "mic"}, self.mic),
            ({"source": "omi"}, self.device),
            ({}, self.device),
        ):
            with self.subTest(payload=payload):
                self.mic.calls.clear()
                self.device.calls.clear()
                with self.assertLogs(self.LOGGER, level="INFO") as logs:
                    self.router.start_capture(payload)

                ran = self.mic if self.mic.calls else self.device
                self.assertIs(ran, expected)
                label = "mic" if expected is self.mic else "omi"
                self.assertIn(f"-> {label}", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()

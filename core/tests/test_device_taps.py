"""Main-thread device tap routing through markers and the audited command bus."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from escuchito_core import commands
from escuchito_core.capture.device_control import Tap
from escuchito_core.capture.device_controller import DeviceCaptureController
from escuchito_core.capture.device_runtime import TapEvent
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.pipeline.sessions import SessionEngine
from escuchito_core.supervisor import dispatch_capture_commands


NOW = datetime(2026, 7, 27, 12, 0, 0, tzinfo=timezone.utc)


class _FakeRuntime:
    def __init__(self):
        self.events = []
        self.buzzes = []
        self.sink = None
        # The two BOUNDED bridge calls, counted rather than swallowed: each one crosses
        # to the BLE thread with a timeout, so a duplicate is not free. See
        # test_a_refused_start_makes_each_bounded_runtime_call_exactly_once.
        self.stop_capture_calls = 0
        self.clear_binding_calls = 0

    def drain_events(self):
        # One ordered stream, mirroring the real runtime: a test appends taps and deaths
        # to `events` in the order it wants them observed, exactly as the BLE thread
        # would queue them.
        drained, self.events = self.events, []
        return drained

    def set_frame_sink(self, sink):
        self.sink = sink

    def request_capture(self, timeout_s=None):
        return True

    def stop_capture(self, timeout_s=None):
        self.stop_capture_calls += 1

    def bind_capture(self, segment_id, nonce):
        pass

    def clear_capture_binding(self):
        self.clear_binding_calls += 1

    def buzz(self, kind, timeout_s=None):
        self.buzzes.append(kind)


class _FakeWriter:
    def __init__(self, path):
        self.path = Path(path)
        self.frames_written = 0
        self.frames_bad = 0
        self.audio_clock = None
        self.closed = False

    def add_packet(self, packet):
        pass

    def set_audio_clock(self, clock):
        self.audio_clock = clock

    def close(self):
        self.closed = True
        return self.path


class DeviceTapTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        self.paths = Paths(home=home, transcripts_dir=home / "transcripts")
        self.paths.ensure_dirs()
        self.conn = open_db(":memory:")
        self.sessions = SessionEngine(self.conn, lambda: NOW)
        self.runtime = _FakeRuntime()
        self.writers = []

        def writer_factory(path):
            writer = _FakeWriter(path)
            self.writers.append(writer)
            return writer

        self.controller = DeviceCaptureController(
            self.conn,
            self.paths,
            self.sessions,
            self.runtime,
            writer_factory=writer_factory,
            now=lambda: NOW,
            monotonic=lambda: 1000.0,
        )

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _commands(self):
        return self.conn.execute("SELECT * FROM commands ORDER BY id").fetchall()

    def _markers(self):
        return self.conn.execute("SELECT * FROM markers ORDER BY id").fetchall()

    def _tap(self, tap, at=1000.75):
        self.runtime.events.append(TapEvent(tap=tap, at_monotonic=at))

    def _session(self, *, live_state="capturing", mute_end=None, segments=()):
        """One open session with the given segments, as (source, status) pairs.

        Every shape these tests need is this one builder: a live capture is a
        'recording' segment, a paused session is live_state='muted' with a mute_end and
        no recorder, and a partially opened session is simply no segments at all. Two
        separate builders drifted into two unrelated signatures over the same two
        INSERTs, which is how the zero-segment case ended up written inline.
        """
        cur = self.conn.execute(
            "INSERT INTO sessions (uuid, kind, status, live_state, started_at, "
            "mute_end_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("s-1", "live", "open", live_state, NOW.isoformat(),
             None if mute_end is None else mute_end.isoformat(),
             NOW.isoformat(), NOW.isoformat()),
        )
        session_id = int(cur.lastrowid)
        for seq, (source, status) in enumerate(segments):
            self.conn.execute(
                "INSERT INTO segments (session_id, seq, source, status, started_at, "
                "start_reason, media_path, media_format) VALUES (?,?,?,?,?,?,?,?)",
                (session_id, seq, source, status, NOW.isoformat(), "user_start",
                 f"/tmp/seg{seq}.wav", "wav"),
            )
        return session_id

    def test_double_tap_stops_a_mic_continuation_of_this_devices_session(self):
        """Gate 1 E. After a failover the device holds no writer but still OWNS the
        session, so its double tap must stop the mic continuation rather than start a
        second capture that repoints the live segment at an empty device WAV."""
        self._session(segments=[("omi", "transcribed"), ("mic", "recording")])
        self.assertFalse(self.controller.is_capturing)

        self._tap(Tap.DOUBLE)
        self.controller.poll_device_events()

        self.assertEqual([r["kind"] for r in self._commands()], ["stop_capture"])

    def test_double_tap_does_not_stop_a_mic_session_the_device_never_joined(self):
        """The regression the first fix introduced.

        Asking "is ANYTHING recording" meant a pocketed double press enqueued
        stop_capture against a Mac mic recording the user had deliberately started and
        the device had nothing to do with, ending a live meeting. Ownership, not
        liveness, is the question.
        """
        self._session(segments=[("mic", "recording")])
        before = self.conn.execute(
            "SELECT id, media_path FROM segments WHERE status='recording'"
        ).fetchone()

        self._tap(Tap.DOUBLE)
        self.controller.poll_device_events()
        # DISPATCH, do not stop at the command row. The first version of this test
        # asserted `["start_capture"]` and stopped here -- so it locked in the very
        # regression it was named for: SessionEngine.start returns the already-recording
        # segment regardless of source, and start_capture then overwrites that live mic
        # segment's media_path with a device WAV.
        dispatch_capture_commands(self.conn, self.controller)

        self.assertEqual([r["kind"] for r in self._commands()], [])
        after = self.conn.execute(
            "SELECT id, media_path, status FROM segments WHERE id=?", (before["id"],)
        ).fetchone()
        self.assertEqual(after["status"], "recording", "the mic session must survive")
        self.assertEqual(
            after["media_path"],
            before["media_path"],
            "the live mic segment must not be repointed at a device WAV",
        )
        self.assertFalse(
            self.controller.is_capturing,
            "the device must not bind a second writer to another source's segment",
        )

    def test_start_capture_refuses_a_session_this_device_is_not_in(self):
        """FR-58 ruling 1 (raise on a live recorder), by the enqueue-to-dispatch race.

        The tap sees nothing recording and queues start_capture; a mic session goes live
        before the next tick dispatches it. `start` USED TO hand back that segment
        regardless of source, and the follow-up UPDATE then repointed its media_path at
        a device WAV. Five tap-level guards tried to close this race from the outside;
        the refusal belongs at the call that hands out the id.
        """
        commands.enqueue(
            self.conn, "start_capture", {"source": "omi", "start_reason": "device_tap"}
        )
        # The foreign capture goes live in the gap between enqueue and dispatch.
        self._session(segments=[("mic", "recording")])
        before = self.conn.execute(
            "SELECT id, media_path FROM segments WHERE status='recording'"
        ).fetchone()

        dispatch_capture_commands(self.conn, self.controller)

        after = self.conn.execute(
            "SELECT media_path, status FROM segments WHERE id=?", (before["id"],)
        ).fetchone()
        self.assertEqual(after["media_path"], before["media_path"])
        self.assertEqual(after["status"], "recording")
        self.assertFalse(self.controller.is_capturing)
        # The refusal is AUDITED rather than silent.
        result = self.conn.execute(
            "SELECT result FROM commands WHERE kind='start_capture'"
        ).fetchone()["result"]
        self.assertTrue(result.startswith("error:"), result)

    def _device_segments(self, session_id):
        return self.conn.execute(
            "SELECT * FROM segments WHERE session_id=? AND source='omi' ORDER BY id",
            (session_id,),
        ).fetchall()

    def _command_result(self):
        return self.conn.execute(
            "SELECT result FROM commands WHERE kind='start_capture'"
        ).fetchone()["result"]

    def test_start_capture_adopts_a_paused_session_inside_the_resume_window(self):
        """FR-58 ruling 2: inside mute_end_at this is still the SAME meeting.

        The device joins it with a segment of its own rather than being refused. Nothing
        is repointed: the paused mic segment keeps its media_path, and the new device
        segment carries the device WAV it was created with. The previous version of this
        path refused outright, which turned a deliberate user tap into no recording plus
        an audited error.
        """
        session_id = self._session(live_state="muted", mute_end=NOW + timedelta(seconds=60),
            segments=[("mic", "captured")])
        commands.enqueue(
            self.conn, "start_capture", {"source": "omi", "start_reason": "device_tap"}
        )

        dispatch_capture_commands(self.conn, self.controller)

        row = self.conn.execute(
            "SELECT status, live_state FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["live_state"], "capturing", "the meeting resumes")
        device = self._device_segments(session_id)
        self.assertEqual(len(device), 1, "the device joins with ONE segment of its own")
        self.assertEqual(device[0]["status"], "recording")
        self.assertEqual(device[0]["start_reason"], "reconnect")
        self.assertTrue(
            Path(device[0]["media_path"]).name.startswith("omi-"),
            device[0]["media_path"],
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT media_path FROM segments WHERE session_id=? AND source='mic'",
                (session_id,),
            ).fetchone()["media_path"],
            "/tmp/seg0.wav",
            "the paused mic segment must never be repointed",
        )
        self.assertTrue(self.controller.is_capturing)
        self.assertEqual(self._command_result(), "ok")

    def test_start_capture_splits_from_a_paused_session_past_the_resume_window(self):
        """FR-58 ruling 3: past mute_end_at the old meeting ends and a new one begins.

        The slice 7 guard refused EVERY foreign open session, so this legitimate split
        made the device subscribe, raise, and record nothing at all.
        """
        session_id = self._session(live_state="muted", mute_end=NOW - timedelta(seconds=60),
            segments=[("mic", "captured")])
        commands.enqueue(
            self.conn, "start_capture", {"source": "omi", "start_reason": "device_tap"}
        )

        dispatch_capture_commands(self.conn, self.controller)

        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM sessions WHERE id=?", (session_id,)
            ).fetchone()["status"],
            "ended",
            "the stale session is finalized, and its captured audio still publishes",
        )
        fresh = self.conn.execute(
            "SELECT id, live_state FROM sessions WHERE status='open'"
        ).fetchone()
        self.assertIsNotNone(fresh, "a NEW session must open")
        self.assertNotEqual(int(fresh["id"]), session_id)
        self.assertEqual(len(self._device_segments(int(fresh["id"]))), 1)
        self.assertTrue(self.controller.is_capturing)
        self.assertEqual(self._command_result(), "ok")

    def test_start_capture_retries_into_a_session_left_with_zero_segments(self):
        """FR-58 ruling 4: a partial _open_new must never deadlock the next attempt.

        A hard kill between the two autocommit statements in _open_new leaves an open,
        'capturing' session with NO segments and no deadlines. The slice 7 guard read
        that as a foreign session (it holds no device segment, trivially) and refused
        every retry, permanently.
        """
        stranded = self._session(segments=[])
        commands.enqueue(
            self.conn, "start_capture", {"source": "omi", "start_reason": "device_tap"}
        )

        dispatch_capture_commands(self.conn, self.controller)

        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM sessions WHERE id=?", (stranded,)
            ).fetchone()["status"],
            "void",
            "a session that captured nothing is micro-voided, not left to block retry",
        )
        fresh = self.conn.execute(
            "SELECT id FROM sessions WHERE status='open'"
        ).fetchone()
        self.assertIsNotNone(fresh)
        self.assertEqual(len(self._device_segments(int(fresh["id"]))), 1)
        self.assertTrue(self.controller.is_capturing)
        self.assertEqual(self._command_result(), "ok")

    def test_start_capture_refuses_a_live_mic_continuation_of_this_devices_session(self):
        """The case the ownership-based guard was BLIND to, and the worst of the set.

        After a failover the mic continues THIS device's session, so the session holds a
        historical 'omi' segment. A guard asking "does this device have a segment in the
        open session?" answers yes and steps aside, and the repoint then pointed a LIVE
        mic row at a device WAV while both controllers believed they were capturing.
        FR-58 removes the question: something is recording, so start raises, and the
        media columns were never separable from segment creation in the first place.
        """
        session_id = self._session(segments=[("omi", "transcribed"), ("mic", "recording")])
        before = self.conn.execute(
            "SELECT id, source, media_path FROM segments WHERE status='recording'"
        ).fetchone()
        self.assertEqual(before["source"], "mic")
        commands.enqueue(
            self.conn, "start_capture", {"source": "omi", "start_reason": "device_tap"}
        )

        dispatch_capture_commands(self.conn, self.controller)

        after = self.conn.execute(
            "SELECT source, status, media_path FROM segments WHERE id=?",
            (before["id"],),
        ).fetchone()
        self.assertEqual(after["media_path"], before["media_path"])
        self.assertEqual(after["source"], "mic")
        self.assertEqual(after["status"], "recording")
        self.assertEqual(
            len(self._device_segments(session_id)), 1,
            "no second device segment may be grafted in",
        )
        self.assertFalse(self.controller.is_capturing)
        self.assertTrue(self._command_result().startswith("error:"))

    def test_a_refused_start_makes_each_bounded_runtime_call_exactly_once(self):
        """The refusal path must not tear down and then let the handler tear down again.

        The slice 7 guard called _stop_source() and _abandon() itself and THEN raised
        into a surrounding handler that did both again, so every refusal ran
        stop_capture and clear_capture_binding twice. Against a stalled runtime loop each
        duplicate blocks dispatch for another full bounded-bridge timeout.

        Scoped to the BOUNDED calls deliberately, which is why the name is not "tears
        down exactly once": ``set_frame_sink(None)`` is still issued twice on this path
        (``_stop_source`` then ``_abandon``). That is a local, idempotent field write
        with no timeout behind it, so it costs nothing and is not what this guards.
        """
        self._session(segments=[("mic", "recording")])
        commands.enqueue(
            self.conn, "start_capture", {"source": "omi", "start_reason": "device_tap"}
        )

        dispatch_capture_commands(self.conn, self.controller)

        self.assertTrue(self._command_result().startswith("error:"))
        self.assertEqual(self.runtime.stop_capture_calls, 1)
        self.assertEqual(self.runtime.clear_binding_calls, 1)
        self.assertEqual(
            [w.closed for w in self.writers], [True],
            "exactly one writer is created and it is closed exactly once",
        )

    def test_a_tap_older_than_the_current_segment_is_dropped_not_fatal(self):
        """Gate 1 F. An unplaceable marker must not kill the supervisor.

        ``place_on_audio_clock`` raises on a tap that precedes the segment start, by
        design -- there is no honest offset for it. That raise used to escape
        ``poll_device_events`` into the supervisor tick, so a button press queued just
        before a rotation took the whole daemon down.
        """
        self.controller.start_capture({})
        self.runtime.buzzes.clear()
        clock = self.writers[-1].audio_clock
        self.assertIsNotNone(clock)

        stale = clock.segment_started_mono - 5.0
        self._tap(Tap.SINGLE, at=stale)

        self.controller.poll_device_events()  # must not raise

        self.assertEqual(self._markers(), [])
        self.assertEqual(self.runtime.buzzes, [])

    def test_a_tap_queued_before_a_death_is_handled_before_it(self):
        """Gate 1 M / gate 2. Taps and deaths are one ordered stream.

        They were two queues drained separately, with every death handled before any
        tap. A double tap that happened while capture was still live therefore arrived
        AFTER the death that ended it, and the toggle read it as "start a new capture"
        rather than "stop the one that was running".
        """
        self.controller.start_capture({})
        self.runtime.buzzes.clear()
        segment_id = self.controller._segment_id
        self.assertTrue(self.controller.is_capturing)

        # The user double-taps, and a beat later the link drops.
        self.runtime.events.append(TapEvent(tap=Tap.DOUBLE, at_monotonic=1000.5))
        self.runtime.events.append(
            SimpleNamespace(segment_id=segment_id, nonce="n")
        )

        self.controller.poll_device_events()

        self.assertEqual(
            [r["kind"] for r in self._commands()],
            ["stop_capture"],
            "the tap was queued while capture was live, so it must still read as a "
            "stop even though a death was drained in the same tick",
        )

    def test_a_runtime_that_cannot_start_a_drain_reports_failure_not_ok(self):
        """The real controller, not a hand-made outcome: a drain that was never even
        started must reach the bus as a failure (gate 2)."""
        self.runtime.sync_now = lambda: False
        commands.enqueue(self.conn, "sync_now")

        dispatch_capture_commands(self.conn, self.controller)

        result = self.conn.execute(
            "SELECT result FROM commands WHERE kind='sync_now'"
        ).fetchone()["result"]
        self.assertTrue(result.startswith("failed:"), result)

    def test_a_started_drain_is_recorded_as_started_not_as_a_bare_ok(self):
        """sync_now STARTS a drain that runs for minutes; it never waits for one.

        A bare `ok` on this row reads as "the device was drained", which is the same
        misreading gate 2 found on this command when a wedged bridge was logged as
        success. The row has to say what actually happened, so the assertion is that the
        result is qualified rather than bare -- if it degrades back to plain "ok" the
        audit bus is reassuring instead of auditable.
        """
        self.runtime.sync_now = lambda: True
        commands.enqueue(self.conn, "sync_now")

        dispatch_capture_commands(self.conn, self.controller)

        result = self.conn.execute(
            "SELECT result FROM commands WHERE kind='sync_now'"
        ).fetchone()["result"]
        self.assertNotEqual(result, "ok", "a bare ok overstates what this command did")
        self.assertTrue(result.startswith("ok: "), result)
        self.assertIn("started", result)
        self.assertIn("storage guard", result, "the row must say where completion is "
                      "actually reported, or the qualification is decoration")

    def test_single_tap_without_session_starts_only_via_command_dispatch(self):
        direct_calls = []
        real_start = self.controller.start_capture

        def observed_start(payload=None):
            direct_calls.append(payload)
            return real_start(payload)

        self.controller.start_capture = observed_start
        self._tap(Tap.SINGLE)

        self.controller.poll_device_events()

        rows = self._commands()
        self.assertEqual(direct_calls, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "start_capture")
        self.assertEqual(
            json.loads(rows[0]["payload"]),
            {"source": "omi", "start_reason": "device_tap"},
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            0,
        )
        self.assertEqual(self.runtime.buzzes, [])

        self.assertEqual(dispatch_capture_commands(self.conn, self.controller), 1)
        self.assertEqual(
            direct_calls,
            [{"source": "omi", "start_reason": "device_tap"}],
        )
        segment = self.conn.execute("SELECT * FROM segments").fetchone()
        self.assertIsNotNone(segment)
        self.assertEqual(segment["source"], "omi")
        self.assertEqual(segment["start_reason"], "device_tap")
        self.assertEqual(self.runtime.buzzes, ["started"])

    def test_live_single_tap_records_at_captured_time_and_buzzes_on_insert(self):
        self.controller.start_capture({})
        self.runtime.buzzes.clear()
        self._tap(Tap.SINGLE, at=1000.75)

        self.controller.poll_device_events()

        markers = self._markers()
        self.assertEqual(len(markers), 1)
        self.assertAlmostEqual(markers[0]["mono_offset_s"], 0.75)
        self.assertEqual(markers[0]["segment_id"], self.writers[0].audio_clock.segment_id)
        self.assertEqual(self.runtime.buzzes, ["marker"])
        self.assertEqual(self._commands(), [])

    def test_single_tap_does_not_buzz_when_atomic_marker_gate_rejects_it(self):
        self.controller.start_capture({})
        self.runtime.buzzes.clear()
        self.conn.execute(
            "UPDATE sessions SET status='ended', live_state=NULL, ended_at=? "
            "WHERE status='open'",
            (NOW.isoformat(),),
        )
        self._tap(Tap.SINGLE)

        self.controller.poll_device_events()

        self.assertEqual(self._markers(), [])
        self.assertEqual(self.runtime.buzzes, [])
        self.assertEqual(self._commands(), [])

    def test_tap_drained_after_capture_ended_neither_marks_nor_buzzes(self):
        self.controller.start_capture({})
        self._tap(Tap.SINGLE)
        self.controller.stop_capture({})
        self.runtime.buzzes.clear()

        self.controller.poll_device_events()

        self.assertEqual(self._markers(), [])
        self.assertEqual(self.runtime.buzzes, [])
        self.assertEqual(self._commands(), [])

    def test_double_tap_toggles_both_directions_only_through_command_rows(self):
        self.controller.start_capture({})
        self.runtime.buzzes.clear()
        self._tap(Tap.DOUBLE)

        self.controller.poll_device_events()

        rows = self._commands()
        self.assertEqual([row["kind"] for row in rows], ["stop_capture"])
        self.assertTrue(self.controller.is_capturing)
        self.assertEqual(self.runtime.buzzes, [])

        self.assertEqual(dispatch_capture_commands(self.conn, self.controller), 1)
        self.assertFalse(self.controller.is_capturing)
        self.assertEqual(self.runtime.buzzes, ["stopped"])
        self.runtime.buzzes.clear()
        self._tap(Tap.DOUBLE)

        self.controller.poll_device_events()

        rows = self._commands()
        self.assertEqual(
            [row["kind"] for row in rows],
            ["stop_capture", "start_capture"],
        )
        self.assertEqual(
            json.loads(rows[-1]["payload"]),
            {"source": "omi", "start_reason": "device_tap"},
        )
        self.assertFalse(self.controller.is_capturing)
        self.assertEqual(self.runtime.buzzes, [])

        self.assertEqual(dispatch_capture_commands(self.conn, self.controller), 1)
        self.assertTrue(self.controller.is_capturing)
        self.assertEqual(self.runtime.buzzes, ["started"])


if __name__ == "__main__":
    unittest.main()

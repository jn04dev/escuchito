"""Device capture controller + the router that sits in front of both sources (B1c).

``DeviceCaptureController`` is the Omi half of ``supervisor.CaptureController``: it turns
dispatched capture-lifecycle commands into real side effects on the device runtime, in
the SAME order ``MicCaptureController`` proved in Slice A. That ordering is the whole
safety argument and is worth restating, because the failure it prevents is silent:

  AUDIO FIRST, DB SECOND. The audio subscription is established and a real first frame
  observed BEFORE any session or segment row is written. A subscribe that never yields a
  frame therefore leaves NOTHING to compensate: no open session, no 'recording' segment
  holding the global one_recording slot (which would brick all future capture), and no
  row pointing at an empty WAV that end_session could push through publish. The staging
  WAV is named by a fresh uuid rather than the segment id precisely so the audio can
  start before the segment row exists.

WHAT IS DIFFERENT FROM THE MIC PATH, and why:

  - "The source started" is not the same question. A mic stream is open or it is not; a
    BLE audio subscription can succeed at the GATT layer while no frame ever flows (a
    wedged characteristic, a half-open link). So the go/no-go is the standby manager's
    FIRST-FRAME watchdog, not the return of a subscribe call.
  - Stopping does not drop the link. ``stop_capture`` unsubscribes audio and returns the
    manager to standby, holding the link warm -- FR-55, and the reason on-device flash
    does not grow while we are connected.
  - There is a failover identity to mint. A mic source that dies just ends the session;
    a device link that dies can hand the meeting to the mic mid-sentence, so capture
    binds a nonce that the death notice must present back (see ``pipeline.failover``).

``CaptureRouter`` implements the same ``CaptureController`` protocol over both, so
``supervisor.tick`` keeps dispatching to exactly one object and I8 is untouched.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Callable, Optional
from uuid import uuid4

from .. import commands
from ..config import Paths
from ..pipeline import segments
from ..pipeline._timeutil import now as _default_now
from ..pipeline.markers import SegmentAudioClock, record_single_tap
from ..pipeline.sessions import SessionEngine, open_session_row
from ._log import get
from .controller import SOURCE as MIC
from .device_control import Tap
from .device_runtime import TapEvent
from .device_writer import DeviceSegmentWriter
from .heartbeat import ThrottledHeartbeat
from .mic import TARGET_RATE

log = get("capture.device_controller")

SOURCE = "omi"


class DeviceCaptureController:
    """Drives Omi capture in response to dispatched capture-lifecycle commands."""

    def __init__(
        self,
        conn,
        paths: Paths,
        sessions: SessionEngine,
        runtime,
        failover=None,
        *,
        writer_factory: Optional[Callable[..., DeviceSegmentWriter]] = None,
        heartbeat_factory: Optional[Callable[[object, int], ThrottledHeartbeat]] = None,
        now: Optional[Callable[[], datetime]] = None,
        monotonic: Callable[[], float] = time.monotonic,
        request_timeout_s: Optional[float] = None,
    ) -> None:
        self.conn = conn
        self.paths = paths
        self.sessions = sessions
        self.runtime = runtime
        self.failover = failover
        self._writer_factory = writer_factory or (
            lambda path: DeviceSegmentWriter(path)
        )
        self._heartbeat_factory = heartbeat_factory or (
            lambda conn, seg_id: ThrottledHeartbeat(conn, seg_id)
        )
        self._now = now or _default_now
        self._monotonic = monotonic
        self._request_timeout_s = request_timeout_s

        self._writer: Optional[DeviceSegmentWriter] = None
        self._segment_id: Optional[int] = None
        self._audio_clock: Optional[SegmentAudioClock] = None
        self._heartbeat: Optional[ThrottledHeartbeat] = None
        self._hb_stamped_frames = 0

    @property
    def is_capturing(self) -> bool:
        return self._writer is not None

    # -- live commands ---------------------------------------------------------

    def start_capture(self, payload: Optional[dict] = None) -> None:
        """Subscribe device audio, then open the session + segment once a frame lands.

        Idempotent: a duplicate start while capture is live is a no-op.

        Raises when the device never produced a frame. Raising rather than returning
        quietly is deliberate: ``dispatch_capture_commands`` finalizes the command row
        with the error, so the attempt is AUDITED. A silent no-op would leave a user who
        tapped to record with no recording and no record of why."""
        if self._writer is not None:
            return
        self._hb_stamped_frames = 0
        # The monotonic origin is taken BEFORE audio starts. Marker offsets are measured
        # against decoded audio, not this, but reattach and the placement sanity check
        # both read it, and a later origin would make a tap look like it preceded the
        # segment.
        started_mono = self._monotonic()
        wav_path = self.paths.staging_dir / f"omi-{uuid4().hex}.wav"
        writer = self._writer_factory(wav_path)
        self.runtime.set_frame_sink(writer.add_packet)

        if not self._await_first_frame():
            try:
                self.runtime.stop_capture()
            finally:
                self._abandon(writer)
            raise RuntimeError(
                "device audio produced no frame; capture not started (the link is "
                "subscribed-but-silent or out of range, and the standby watchdog has "
                "already forced a reconnect)"
            )

        # Audio is landing. No guard here: `start` raises if anything is recording and
        # writes the media columns itself (spec FR-58), so there is no returned foreign
        # segment to guard, and no repoint to guard it against.
        try:
            session_id, segment_id = self.sessions.start(
                source=SOURCE,
                kind="live",
                start_reason=(payload or {}).get("start_reason", "user_start"),
                media=segments.SegmentMedia(str(wav_path)),
            )
            from .adapter import source_detail_for_device
            detail = source_detail_for_device(self.conn)
            if detail:
                self.conn.execute("UPDATE segments SET source_detail=? WHERE id=?", (detail, int(segment_id)))
        except BaseException:
            # Stop the stream rather than leak a live subscription with no segment.
            self._stop_source()
            self._abandon(writer)
            raise

        audio_clock = SegmentAudioClock(
            int(session_id), int(segment_id), TARGET_RATE, started_mono
        )
        writer.set_audio_clock(audio_clock)
        self._writer = writer
        self._segment_id = int(segment_id)
        self._audio_clock = audio_clock
        self._heartbeat = self._heartbeat_factory(self.conn, int(segment_id))
        self._bind_failover(int(segment_id))
        self.runtime.buzz("started")

    def stop_capture(self, payload: Optional[dict] = None) -> None:
        """Unsubscribe audio (the link stays warm) and cap the segment.

        Idempotent: a reclaimed or duplicate stop with no live capture is a no-op."""
        if self._writer is None:
            return
        writer = self._writer
        segment_id = int(self._segment_id)

        # Stop the audio FIRST, while the segment is still 'recording'. Clearing the
        # binding before the writer closes is what stops the ordinary post-stop
        # disconnect from being reported to failover as a capture death.
        self._stop_source()

        self._writer = None
        self._segment_id = None
        self._audio_clock = None
        self._heartbeat = None
        self._hb_stamped_frames = 0

        self._cap_segment(writer, segment_id, "user_stop")
        self.runtime.buzz("stopped")

    def end_session(self, payload: Optional[dict] = None) -> None:
        """Finalize the open session to 'ended' (or 'void' if nothing viable)."""
        self.sessions.close_session()

    def pump_heartbeat(self) -> None:
        """Stamp the capture heartbeat on the MAIN thread if audio has advanced.

        Gating on ADVANCE is what keeps it truthful: a link that has gone quiet stops
        stamping, so the record cannot vouch for audio that is not landing. The writer's
        decoded-frame count is the advance signal, so a subscription that is technically
        alive but decoding nothing does not produce a heartbeat either."""
        if self._heartbeat is None or self._writer is None:
            return
        frames = self._writer.frames_written
        if frames <= self._hb_stamped_frames:
            return
        if self._heartbeat.beat():
            self._hb_stamped_frames = frames

    def poll_device_events(self) -> list:
        """Consume runtime taps and link deaths on the MAIN thread. Returns session ids
        for which a failover offer was made.

        Called once per supervisor tick. This is the live producer the failover machinery
        has been waiting for since Wave 3: everything downstream (the 25 s grace, the
        offer, the mic continuation) was built and tested, but nothing ever reported a
        death, so it could never run in production.

        ORDER, per death: close the writer FIRST so the WAV on disk is complete and its
        decoded frame count is final, then hand that count to ``source_died`` inside its
        transaction. Doing it the other way round would stop the segment with a
        wall-clock duration and only then learn the real one.

        A death whose identity does not match the live capture is DROPPED, not repaired:
        ``source_died`` refuses a stale identity by design (that refusal is what stops a
        delayed notice from an already-superseded link from killing a healthy successor),
        so a mismatch here means the notice is late, and late is exactly the case the
        identity check exists for.

        TAPS AND DEATHS ARE ONE ORDERED STREAM. They were two queues, drained
        separately, with every death handled before any tap -- so a double tap that
        happened BEFORE its link dropped was replayed after the drop, turning "stop the
        capture that is live" into "start a new one". The runtime now queues both in one
        queue and this loop dispatches them in arrival order."""
        offered = []
        for event in self.runtime.drain_events():
            if isinstance(event, TapEvent):
                self._handle_tap(event)
            else:
                offered.extend(self._handle_death(event))
        return offered

    def _device_owns_live_capture(self) -> bool:
        """Whether the live recording belongs to a session this DEVICE is part of.

        Not "is anything recording". An earlier version asked the router for bare
        liveness, which made a pocketed double tap enqueue ``stop_capture`` against a Mac
        mic session the user had deliberately started and the device had nothing to do
        with -- ending a live meeting recording. Before that it asked only about its OWN
        writer, which was the opposite bug: after a failover the mic continuation is live,
        the device holds no writer, and the toggle read "nothing is recording" and
        enqueued a START that repointed the live segment at an empty device WAV.

        The question that is actually right is ownership, and the DB answers it: is there
        a recording segment whose session contains a device segment? That is true while
        the device captures, and stays true for a mic continuation adopted from this
        device's session (the earlier ``omi`` segment is still there), and is false for a
        mic session the device was never part of.

        Asking the store rather than taking an injected view also removes a real trap:
        the injected callable was set by CaptureRouter.__init__, so a
        DeviceCaptureController built without a router -- which supervisor.build_device_side
        does, before wrapping it -- silently fell back to the old broken predicate.
        """
        row = self.conn.execute(
            "SELECT 1 FROM segments live "
            "JOIN segments owned ON owned.session_id = live.session_id "
            "WHERE live.status='recording' AND owned.source=? LIMIT 1",
            (SOURCE,),
        ).fetchone()
        return row is not None

    def _handle_tap(self, event) -> None:
        if event.tap is Tap.DOUBLE:
            # Three states of the live recording, one query. Earlier versions asked two
            # overlapping predicates and got the ACTION wrong in opposite directions:
            # asking about this controller's own writer missed the post-failover mic
            # continuation and started a second capture over it; asking whether anything
            # at all is live made a pocketed tap STOP an unrelated mic session.
            # Ownership is the question, and only for the STOP: whether to start is
            # SessionEngine.start's to refuse (FR-58), not this predicate's.
            live = segments.recording_segment(self.conn)  # global; at most one
            if live is None:
                self._enqueue_tap_start()
            elif self._device_owns_live_capture():
                commands.enqueue(self.conn, "stop_capture")
            else:
                log.info(
                    "ignoring a device double tap: the live capture is not ours to touch"
                )
            return

        if event.tap is not Tap.SINGLE:
            return

        # Snapshot the clock only while this controller still owns the live writer.
        # record_single_tap performs the authoritative state check and insert in one
        # statement, covering a session/segment that ended between the tap and drain.
        audio_clock = self._audio_clock if self._writer is not None else None
        if audio_clock is not None:
            if event.at_monotonic < audio_clock.segment_started_mono:
                # The tap predates the segment it would be placed in -- it was queued
                # before a rotation or a restart and drained after. There is no honest
                # offset for it, and place_on_audio_clock says so by RAISING, which from
                # here would escape into the supervisor tick and kill the daemon over a
                # button press. A marker that cannot be placed is dropped, not fatal.
                log.info(
                    "dropping a tap stamped %.3fs before segment %s started; it "
                    "belongs to a segment that is already gone",
                    audio_clock.segment_started_mono - event.at_monotonic,
                    self._segment_id,
                )
                return
            marker_id = record_single_tap(
                self.conn,
                audio_clock,
                tap_mono=event.at_monotonic,
            )
            if marker_id is not None:
                self.runtime.buzz("marker")
            return

        # An open-but-muted session is neither a marker target nor the no-session
        # device-tap start case. Its existing lifecycle remains owned by the standby
        # and session FSMs.
        if open_session_row(self.conn) is None:
            self._enqueue_tap_start()

    def _enqueue_tap_start(self) -> int:
        return commands.enqueue(
            self.conn,
            "start_capture",
            {"source": SOURCE, "start_reason": "device_tap"},
        )

    def _handle_death(self, death) -> list:
        segment_id = int(death.segment_id)
        if self._writer is None or self._segment_id != segment_id:
            log.info(
                "link death for segment %s does not match the live capture (%s); "
                "dropping it -- failover would refuse the identity anyway",
                segment_id, self._segment_id,
            )
            return []

        writer = self._writer
        self._writer = None
        self._segment_id = None
        self._audio_clock = None
        self._heartbeat = None
        self._hb_stamped_frames = 0
        self.runtime.set_frame_sink(None)
        try:
            self.runtime.stop_capture()
        finally:
            writer.close()

        if self.failover is None:
            log.warning("link died with no failover engine; segment %d is closed but the "
                        "session cannot be offered a continuation", segment_id)
            return []
        frames = writer.frames_written
        session_id = self.failover.source_died(
            segment_id,
            death.nonce,
            duration_s=(frames / TARGET_RATE) if frames else None,
            frame_count=frames,
        )
        if session_id is None:
            log.info("failover declined the death of segment %d (stale or duplicate "
                     "identity)", segment_id)
            return []
        log.info("capture link died; session %d offered a continuation", session_id)
        return [int(session_id)]

    def rotate_capture(self) -> Optional[int]:
        """Rotate the WAV/DB segment while keeping the BLE sink subscribed."""
        if self._writer is None:
            return None
        rec = self.sessions.rotation_due()
        if rec is None:
            return None
        old_segment_id = int(self._segment_id)
        session_id = int(rec["session_id"])
        writer = self._writer
        new_path = self.paths.staging_dir / f"omi-{uuid4().hex}.wav"
        boundary = writer.rotate_to(new_path)
        now = self._now()
        try:
            status = segments.stop_segment(
                self.conn, old_segment_id, "rotation", now,
                self.sessions.thresholds.min_viable_s,
                duration_s=(boundary.frames_written / TARGET_RATE)
                if boundary.frames_written else None,
                frame_count=boundary.frames_written,
            )
            if boundary.frames_bad and status == "captured":
                self.conn.execute(
                    "UPDATE segments SET error=? WHERE id=?",
                    (f"opus_decode_failed x{boundary.frames_bad}", old_segment_id),
                )
            new_segment_id = segments.start_segment(
                self.conn, session_id, SOURCE, "rotation", now,
                media=segments.SegmentMedia(str(new_path)),
            )
        except BaseException:
            try:
                # Rotation exposes the successor writer before the DB commit.  If that
                # commit fails, detach the callback before closing it, otherwise the BLE
                # thread can call into a writer whose WAV is being closed.
                try:
                    self._stop_source()
                except Exception:
                    # A runtime teardown failure must not leave the callback attached.
                    self.runtime.set_frame_sink(None)
                    raise
            finally:
                try:
                    writer.close()
                finally:
                    self._writer = None
                    self._segment_id = None
                    self._audio_clock = None
                    self._heartbeat = None
                    self.sessions.close_session(session_id)
            raise

        self._segment_id = int(new_segment_id)
        self._audio_clock = SegmentAudioClock(
            session_id, int(new_segment_id), TARGET_RATE, self._monotonic()
        )
        writer.attach_audio_clock_with_existing_samples(self._audio_clock)
        self._heartbeat = self._heartbeat_factory(self.conn, int(new_segment_id))
        self._bind_failover(int(new_segment_id))
        return int(new_segment_id)

    def sync_now(self, payload: Optional[dict] = None):
        """Dispatch a drain (or reconnect wake when away); never waits for completion.

        The audit detail records dispatch, not drain completion (answered by the storage
        guard and FR-56 staleness alarms; FR-56 keeps drain and capture concurrent).
        """
        wake = bool((payload or {}).get("wake_reconnect"))
        started = self.runtime.sync_now(wake_reconnect=True) if wake else self.runtime.sync_now()
        if started is False:
            return commands.CommandOutcome(
                ok=False,
                detail=(
                    "the device runtime could not wake reconnect or start a drain "
                    "(no BLE runtime loop, or no drain orchestrator)"
                    if wake else
                    "the device runtime could not start a drain "
                    "(no BLE runtime loop, or no drain orchestrator)"
                ),
            )
        return commands.CommandOutcome(
            ok=True,
            detail=(
                "reconnect wake or drain dispatched on the device runtime "
                "(chosen on the runtime loop based on link state)"
                if wake else
                "drain started on the device runtime; completion is reported by the "
                "storage guard, not by this command"
            ),
        )

    def sync_cancel(self, payload: Optional[dict] = None) -> None:
        self.runtime.sync_cancel()

    def empty_pendant(self, payload: Optional[dict] = None):
        """Start Empty pendant on the paired link (the audited ``empty_pendant`` command).

        Like ``sync_now`` it starts the run and does not wait for it. A refusal comes back
        as its reason code, so the row reads ``failed: <reason>`` and nothing was sent."""
        reason = self.runtime.empty_pendant(payload)
        if reason is not None:
            return commands.CommandOutcome(ok=False, detail=reason)
        return commands.CommandOutcome(
            ok=True,
            detail="empty run started on the paired link; its end is recorded in events "
                   "(device_emptied) and device.empty_status",
        )

    def empty_pendant_cancel(self, payload: Optional[dict] = None) -> None:
        self.runtime.empty_pendant_cancel()

    def add_marker(self, payload: Optional[dict] = None) -> None:
        if self._writer is None or self._audio_clock is None:
            raise RuntimeError("cannot add a marker without a live device recording")
        marker_id = record_single_tap(self.conn, self._audio_clock)
        if marker_id is None:
            raise RuntimeError("device recording ended before the marker could be recorded")
        self.runtime.buzz("marker")

    # -- not yet in B1 (fail loud rather than silently succeed) ----------------

    def switch_source(self, payload: Optional[dict] = None) -> None:
        raise NotImplementedError(
            "deliberate source switching lands with task 27; failover_engine."
            "deliberate_switch exists but has no wired command path yet"
        )

    def accept_failover(self, payload: Optional[dict] = None) -> None:
        """Not the device's job. A continuation runs on the MIC (the device link is the
        thing that just died), so the router sends both responses to the mic controller;
        this exists only so a mis-routed command fails loudly rather than silently."""
        raise NotImplementedError(
            "a failover continuation runs on the mic, not the device; route this to "
            "MicCaptureController"
        )

    def decline_failover(self, payload: Optional[dict] = None) -> None:
        raise NotImplementedError(
            "a failover decline is resolved by the mic controller; route it there"
        )

    # -- internals -------------------------------------------------------------

    def _await_first_frame(self) -> bool:
        if self._request_timeout_s is None:
            return bool(self.runtime.request_capture())
        return bool(self.runtime.request_capture(timeout_s=self._request_timeout_s))

    def _stop_source(self) -> None:
        """Unsubscribe audio, retire the failover binding, and detach the sink.

        Order: the binding goes before the sink, so a link that drops DURING this
        sequence is already no longer treated as the death of a live capture."""
        self.runtime.stop_capture()
        self.runtime.clear_capture_binding()
        self.runtime.set_frame_sink(None)

    def _abandon(self, writer: DeviceSegmentWriter) -> None:
        """Tear down a writer that never became a segment: detach the sink, close the
        WAV, and leave the (empty) staging file for the staging sweep rather than
        unlinking it here. Nothing in the DB references it, so it is inert."""
        self.runtime.set_frame_sink(None)
        try:
            writer.close()
        except Exception as e:  # noqa: BLE001 - already on a failure path
            log.warning("closing an abandoned device writer raised: %s: %s",
                        type(e).__name__, e)

    def _bind_failover(self, segment_id: int) -> None:
        """Mint the capture-link nonce and hand it to the runtime.

        Without this, a link death has no identity to present and ``source_died``
        correctly refuses to act on it -- so the meeting would simply stop instead of
        being offered to the mic. A None here means the segment was not (or is no longer)
        the live recording segment, which is not an error worth failing a start over."""
        if self.failover is None:
            return
        nonce = self.failover.bind_capture_link(segment_id)
        if nonce is None:
            log.warning("failover declined to bind segment %d; a link death will not be "
                        "offered to the mic for this segment", segment_id)
            return
        self.runtime.bind_capture(segment_id, nonce)

    def _cap_segment(self, writer: DeviceSegmentWriter, segment_id: int, end_reason: str) -> str:
        """Close the WAV and move the segment to its terminal state using the writer's
        AUTHORITATIVE decoded-frame count.

        The decoded count, not a wall-clock duration: dropped BLE packets mean the audio
        on disk is shorter than the elapsed time, and a segment labelled with elapsed time
        would misplace every downstream offset."""
        writer.close()
        frames = writer.frames_written
        duration_s = (frames / TARGET_RATE) if frames else None
        status = segments.stop_segment(
            self.conn,
            segment_id,
            end_reason,
            self._now(),
            self.sessions.thresholds.min_viable_s,
            duration_s=duration_s,
            frame_count=frames,
        )
        if writer.frames_bad and status == "captured":
            # Undecodable frames are 20 ms holes. Recorded so publish can render a
            # partial note; never fatal, because the surviving audio still transcribes.
            self.conn.execute(
                "UPDATE segments SET error=? WHERE id=?",
                (f"opus_decode_failed x{writer.frames_bad}", segment_id),
            )
        return status


from .capture_router import CaptureRouter  # noqa: F401 - re-exported for callers

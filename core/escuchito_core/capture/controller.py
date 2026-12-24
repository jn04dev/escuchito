"""Mic capture controller (plan task 18, Slice A unit 4).

The concrete ``supervisor.CaptureController`` for the mic path. The supervisor
reaches these methods ONLY by dispatching an audited command row (invariant I8);
this class turns each capture-lifecycle command into the real side effects: driving
a ``MicCaptureSource``, moving the session/segment through ``SessionEngine`` /
``segments``, and stamping the capture heartbeat as audio lands.

SCOPE, as of Slice B. ``start_capture`` / ``stop_capture`` / ``end_session`` are live,
and so are ``accept_failover`` / ``decline_failover``: when a device link dies, the
continuation runs HERE, because the mic is the source that did not die. The drain
commands (``sync_now`` / ``sync_cancel``) and ``switch_source`` still raise a clear
NotImplementedError rather than silently no-op -- the mic has no drain, and
``CaptureRouter`` sends those to the device controller, so one arriving here is a
routing mistake that a silent success would hide.

LIFECYCLE, and how it maps onto the command bus:

  start_capture -> SessionEngine.start(source='mic', kind='live') opens the session
    and its first recording segment; the segment's media_path is stamped to a staging
    WAV under paths.staging_dir, and a MicCaptureSource streams 16 kHz mono PCM16 into
    that WAV as capture proceeds. A ThrottledHeartbeat stamps "audio still landing"
    on the on_frames callback so a crash mid-segment is judged by the last frame, not
    the segment start (capture.heartbeat / sessions.reattach).

  stop_capture -> stop the source (this closes the WAV and yields the AUTHORITATIVE
    16 kHz frame count, the decoder-equivalent length for a mic segment), then
    segments.stop_segment with that duration moves the segment to 'captured' (or
    'discarded' if it fell below the micro-viable floor). The session stays 'open'
    briefly, finalized by end_session next.

  end_session -> SessionEngine.close_session finalizes the session to 'ended' (or
    'void' if nothing viable was captured). The worker coordinator then transcribes
    the captured segment and publishes the ended session.

The MicCaptureSource is built through an injected factory so this controller is
testable with a fake source that writes a WAV without a real device; production uses
the default factory that constructs a real ``MicCaptureSource``.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Callable, Optional
from uuid import uuid4

from ..config import Paths
from ..pipeline import segments
from ..pipeline._timeutil import now as _default_now
from ..pipeline.sessions import SessionEngine
from ..pipeline.markers import SegmentAudioClock, record_single_tap
from .heartbeat import ThrottledHeartbeat
from .mic import TARGET_RATE, MicCaptureSource, refresh_input_devices

log = logging.getLogger(__name__)

# The mic's name on the wire, mirroring ``device_controller.SOURCE = "omi"``, and a
# constant for the same reason that one is: this string is a CONTRACT between a producer
# (``cli.run_record``'s start_capture payload) and a consumer (``CaptureRouter._route``)
# living in different modules. The 2026-07-29 incident was precisely those two disagreeing,
# and a bare literal on each side fails silently -- no raise, no type error, just a mic
# request arriving at the Omi. The router now refuses an unrecognised source, so a drifted
# spelling fails loudly rather than silently; one spelling is still better than a loud
# failure.
SOURCE = "mic"

# How long a live mic may deliver no audio before it counts as stalled. Blocks land about
# every 21 ms, and a Bluetooth headset can take a few seconds to start.
DEFAULT_STALL_AFTER_S = 10.0

# A factory (device, on_frames) -> object with start(wav_path)/stop()->path and a
# ``writer`` exposing frames_written / overflow_events. The real one builds a
# MicCaptureSource; a test injects a fake that writes a WAV with no device.
SourceFactory = Callable[[Optional[int], Callable[[int], None]], MicCaptureSource]
HeartbeatFactory = Callable[[object, int], ThrottledHeartbeat]


def _default_source_factory(
    device: Optional[int], on_frames: Callable[[int], None]
) -> MicCaptureSource:
    return MicCaptureSource(device=device, on_frames=on_frames)


class MicCaptureController:
    """Drives mic capture in response to dispatched capture-lifecycle commands."""

    def __init__(
        self,
        conn,
        paths: Paths,
        sessions: SessionEngine,
        failover=None,
        *,
        source_factory: Optional[SourceFactory] = None,
        heartbeat_factory: Optional[HeartbeatFactory] = None,
        now: Optional[Callable[[], datetime]] = None,
        monotonic: Callable[[], float] = time.monotonic,
        stall_after_s: float = DEFAULT_STALL_AFTER_S,
        refresh_devices: Callable[[], None] = refresh_input_devices,
    ) -> None:
        self.conn = conn
        self.paths = paths
        self.sessions = sessions
        # Present from Slice B: the mic is where a dead device link's session continues,
        # so this controller owns the accept/decline responses. None in a mic-only
        # daemon, where no failover offer can ever be made.
        self.failover = failover
        self._source_factory = source_factory or _default_source_factory
        self._heartbeat_factory = heartbeat_factory or (
            lambda conn, seg_id: ThrottledHeartbeat(conn, seg_id)
        )
        self._now = now or _default_now
        # In-flight capture state; all None between segments.
        self._source: Optional[MicCaptureSource] = None
        self._segment_id: Optional[int] = None
        self._session_id: Optional[int] = None
        self._audio_clock: Optional[SegmentAudioClock] = None
        self._heartbeat: Optional[ThrottledHeartbeat] = None
        # Frame counters for the MAIN-THREAD heartbeat pump. The audio callback writes
        # ``_latest_frames`` (a plain int store, atomic under the GIL); pump_heartbeat,
        # called from the supervisor loop on the main thread, reads it and stamps. It counts
        # frames at the DEVICE's rate, so it says only that audio is landing, never how much.
        self._latest_frames = 0
        self._hb_stamped_frames = 0
        # Stall detection, armed by _start_mic_source and read by _mic_stalled.
        self._monotonic = monotonic
        self._stall_after_s = float(stall_after_s)
        self._refresh_devices = refresh_devices
        self._stall_frames = 0
        self._last_audio_mono = 0.0
        self._stop_requested = False
        self._reopened = False

    @property
    def is_capturing(self) -> bool:
        """Whether this controller currently holds a live source.

        Read by ``CaptureRouter`` to send a stop to the source that is actually
        recording, rather than to whatever a command payload happened to name."""
        return self._source is not None

    # -- live commands ---------------------------------------------------------

    def start_capture(self, payload: Optional[dict]) -> None:
        """Begin streaming the mic to a staging WAV, then open the session + segment.

        Idempotent: if capture is already live this is a no-op (a duplicate
        start_capture must not open a second recorder).

        ORDER MATTERS. The audio source is started BEFORE any DB state is written, so a
        device-open failure -- the common failure on this path -- leaves NOTHING to
        compensate: no open session, no 'recording' segment holding the global
        one_recording slot (which would otherwise brick all future capture), and no row
        pointing at an empty WAV that end_session could push through publish. The staging
        WAV is named by a fresh uuid rather than the segment id precisely so the source
        can start before the segment row exists."""
        if self._source is not None:
            return
        device = (payload or {}).get("device")
        self._latest_frames = 0
        self._hb_stamped_frames = 0

        source, wav_path = self._start_mic_source(device)

        # Audio is landing. Open the session + segment WITH the WAV, in one call (FR-58).
        # If this DB step fails, stop the source rather than leak a live stream with no
        # segment.
        try:
            session_id, segment_id = self.sessions.start(
                source="mic",
                kind="live",
                media=segments.SegmentMedia(str(wav_path)),
            )
        except BaseException:
            source.stop()
            raise

        self._source = source
        self._session_id = int(session_id)
        self._segment_id = segment_id
        self._audio_clock = SegmentAudioClock(
            int(session_id), int(segment_id), TARGET_RATE, time.monotonic()
        )
        self._heartbeat = self._heartbeat_factory(self.conn, segment_id)

    def stop_capture(self, payload: Optional[dict]) -> None:
        """Stop the mic and move the segment to 'captured' with its true duration.

        Idempotent: with no live capture this is a no-op (a reclaimed/duplicate
        stop_capture must not fail)."""
        if self._source is None:
            return
        source = self._source
        # Even if the stop below raises: a mic the user stopped must never be reopened.
        self._stop_requested = True

        # Stop stream + close WAV FIRST, while the handle is still held and the segment
        # is still 'recording'. If stop/close raises, leave the state intact so a retry
        # can stop it again, rather than dropping the only handle to a possibly-live
        # stream and letting end_session finalize a segment whose audio is still open.
        source.stop()
        self._retire_source(source, "user_stop")

    def pump_heartbeat(self) -> None:
        """Stamp the capture heartbeat on the MAIN thread if audio has advanced.

        Called from the supervisor run loop each tick (main thread), NEVER the audio
        callback. The callback only records the running frame count; this turns that
        into a throttled DB stamp bound to the recording segment, so a crash
        mid-segment is judged by the last frame rather than the segment start.

        Gating on frame ADVANCE is what keeps the heartbeat truthful: a wedged capture
        (frames no longer advancing) stops stamping, so the record cannot vouch for
        audio that is not landing. ``ThrottledHeartbeat.beat`` bounds the write rate;
        ``_hb_stamped_frames`` only advances on an actual write, so a throttled tick
        simply retries next time rather than skipping the frames it saw.

        The same frame advance is what shows a stalled mic, so that is handled here too."""
        if self._mic_stalled():
            self._recover_stalled_mic()
            return
        if self._heartbeat is None:
            return
        frames = self._latest_frames
        if frames <= self._hb_stamped_frames:
            return
        if self._heartbeat.beat():
            self._hb_stamped_frames = frames

    def add_marker(self, payload: Optional[dict] = None) -> None:
        if self._source is None or self._audio_clock is None:
            raise RuntimeError("cannot add a marker without a live mic recording")
        # The 16 kHz frames in the WAV, not _latest_frames: that count is at the device's rate,
        # and read as 16 kHz it put a marker made at 5:00 on a 48 kHz mic at 15:00.
        written = self._source.writer.frames_written
        self._audio_clock.advance_samples(written - self._audio_clock.decoded_samples)
        marker_id = record_single_tap(self.conn, self._audio_clock)
        if marker_id is None:
            raise RuntimeError("mic recording ended before the marker could be recorded")

    # -- shared capture primitives ---------------------------------------------

    def _start_mic_source(self, device: Optional[int]):
        """Open a fresh mic source streaming into a new uuid-named staging WAV; return
        ``(source, wav_path)``. May RAISE on a bad device open, with nothing committed
        for the caller to roll back (the WAV is named before any DB row exists, so the
        source can start before the segment). The on_frames closure records the running
        frame count ONLY -- a plain int store, atomic under the GIL -- so the heartbeat
        DB write happens on the MAIN thread via pump_heartbeat, never on PortAudio's
        callback thread (a sqlite write there would use the main-thread connection
        cross-thread, which ThrottledHeartbeat silently swallows, and could block the
        audio callback on the writer lock). Shared by start_capture and rotate_capture."""
        wav_path = self.paths.staging_dir / f"mic-{uuid4().hex}.wav"

        def on_frames(frames: int) -> None:
            self._latest_frames = frames

        source = self._source_factory(device, on_frames)
        source.start(wav_path)  # may raise on a bad device: nothing committed to roll back
        self._stall_frames = 0
        self._last_audio_mono = self._monotonic()
        self._stop_requested = False
        self._reopened = False
        return source, wav_path

    def _mic_stalled(self) -> bool:
        """Whether the live mic has delivered no audio for ``stall_after_s``. One look per
        tick: a late tick finds that the frames moved meanwhile, so it is no stall."""
        if self._source is None or self._stop_requested:
            return False
        now = self._monotonic()
        if self._latest_frames != self._stall_frames:
            self._stall_frames = self._latest_frames
            self._last_audio_mono = now
            return False
        return now - self._last_audio_mono >= self._stall_after_s

    def _recover_stalled_mic(self) -> None:
        """Keep the stalled segment's audio and reopen the mic once, in the same session.

        If the reopen fails, or the reopened mic stalls before it has recorded
        ``stall_after_s`` of audio, the session ends. Its last segment then reads
        end_reason='source_failed', which the app shows as "Microphone stopped"."""
        source, session_id = self._source, int(self._session_id)
        log.error("mic delivered no audio for %.0f s; closing its segment", self._stall_after_s)
        try:
            source.stop()
        except Exception:  # noqa: BLE001 - a dead device may refuse to stop
            log.error("stalled mic source failed to stop; closing its WAV", exc_info=True)
            if source.writer is not None:
                source.writer.close()
        recorded = source.writer.frames_written if source.writer is not None else 0
        stalled_again = self._reopened and recorded < self._stall_after_s * TARGET_RATE
        self._retire_source(source, "source_failed")
        if stalled_again:
            log.error("Microphone stopped: the reopened mic stalled too; ending session %d", session_id)
            self.sessions.close_session(session_id)
            return
        if self._open_successor(session_id, source.device, "reconnect", refresh=True) is not None:
            self._reopened = True
            log.warning("mic reopened after a stall; session %d continues", session_id)

    def _retire_source(self, source, end_reason: str) -> None:
        """Drop the in-flight state of a source that is already stopped, then cap its segment.
        In that order, so a failure to cap leaves no dangling source."""
        segment_id = int(self._segment_id)
        self._source = None
        self._segment_id = None
        self._session_id = None
        self._audio_clock = None
        self._heartbeat = None
        self._latest_frames = 0
        self._hb_stamped_frames = 0
        self._cap_current_segment(source, segment_id, end_reason, self._now())

    def _cap_current_segment(
        self, source, segment_id: int, end_reason: str, now: datetime
    ) -> str:
        """Move the just-stopped recording segment to its terminal state using the
        source's AUTHORITATIVE frame count (the 16 kHz count IS the decoder stat for a
        mic segment, so there is no separate decode step), and record an input-overflow
        note only when the segment actually survived as 'captured'. Returns the terminal
        status.

        The CALLER stops the source first, because the stop ordering and the retry/error
        policy differ per caller (stop_capture proceeds unconditionally; rotate_capture
        retries next tick on a stop failure). This helper owns only the cap, so the
        frame-count math and the SINGLE overflow rule live in one place for both callers
        rather than drifting between copies. Shared by stop_capture and rotate_capture."""
        writer = source.writer
        frames = writer.frames_written if writer is not None else 0
        # None when nothing was captured, which lets stop_segment fall back to wall-clock
        # rather than record a zero length. Not for a stalled mic: its wall-clock is the
        # stall itself, and would keep an empty WAV as captured audio.
        known = frames or end_reason == "source_failed"
        duration_s = (frames / TARGET_RATE) if known else None
        status = segments.stop_segment(
            self.conn,
            int(segment_id),
            end_reason,
            now,
            self.sessions.thresholds.min_viable_s,
            duration_s=duration_s,
            frame_count=frames,
        )
        overflow = source.overflow_events
        if overflow and status == "captured":
            # PortAudio dropped input for this segment; record it so publish can render
            # a retained/partial note. Not fatal: the surviving audio still transcribes.
            self.conn.execute(
                "UPDATE segments SET error=? WHERE id=?",
                (f"input_overflow x{overflow}", int(segment_id)),
            )
        return status

    def rotate_capture(self) -> Optional[int]:
        """Roll the live mic segment over to a fresh one at the rotation interval,
        WITHOUT ending the session. Returns the new segment id, or None when there is no
        live capture or rotation is not yet due.

        NOT gapless. The mic source is per-segment by contract (mic.py: "rotate by
        stopping and constructing a fresh source"), so this stops the old PortAudio
        stream before opening the successor. Audio spoken in that teardown/reopen window
        (typically well under a second, once per rotation interval) lands in neither WAV.
        A truly gapless rotation would keep one input stream alive and swap writers at a
        block boundary; that is a larger mic-layer change. The device path (Slice B) did
        NOT solve it either: ``DeviceCaptureController.rotate_capture`` returns None and
        inherits this same caveat by an explicit plan decision, so rotation is now a
        tracked follow-up for BOTH paths rather than something one of them fixed. For the
        mic path a sub-second gap every 30 min is the accepted tradeoff.

        WHY THE CONTROLLER OWNS THIS. ``SessionEngine.rotate_if_due`` rotates the DB
        segment pair, but it cannot move the audio: the running ``MicCaptureSource``
        would keep writing the OLD WAV while the new segment had none, so a >40-min
        recording would collapse into one oversized WAV / ASR job (the mic writer only
        logs a warning at 40 min). Rotation must therefore be a controller operation
        that swaps the audio and the DB together.

        THE SWAP, in order (mirrors stop_capture then start_capture, but keeps the
        SAME session and uses end_reason/start_reason='rotation'):
          1. Stop the old stream + close its WAV FIRST, for the authoritative frame
             count, while the segment is still 'recording'. A stop failure leaves the
             in-flight state intact and returns; the next tick retries (rotation is
             best-effort infrastructure, never a reason to drop a live handle).
          2. Cap the rotated-out segment with that exact frame count.
          3. Open the successor: a fresh source into a NEW staging WAV, then the new
             segment pointed at it (source-before-DB, as start_capture). If the device
             fails to reopen at the boundary, finalize the session so the audio just
             captured still publishes rather than hang 'open'.
          4. Rebind the heartbeat to the successor segment.

        Driven from the supervisor tick, one check per tick (like sweep / expire).
        """
        if self._source is None:
            return None
        rec = self.sessions.rotation_due()
        if rec is None:
            return None
        session_id = int(rec["session_id"])

        old_source = self._source

        try:
            old_source.stop()
        except Exception:  # noqa: BLE001 - transient stop failure: retry next tick
            log.error(
                "rotation: failed to stop the current mic source; leaving capture "
                "in place to retry on the next tick",
                exc_info=True,
            )
            return None

        # The old audio is safely closed on disk. Clear in-flight state before opening
        # the successor so any failure below leaves no dangling source and a free
        # one_recording slot. end_reason='rotation' renders no user-visible boundary; the
        # segment is full-length so micro-discard never bites in practice.
        self._retire_source(old_source, "rotation")
        return self._open_successor(session_id, old_source.device, "rotation")

    def _open_successor(
        self, session_id: int, device: Optional[int], start_reason: str, *, refresh: bool = False
    ) -> Optional[int]:
        """Continue ``session_id`` on a fresh mic source and segment, after its previous
        source was retired. Returns the new segment id, or None when the mic would not open
        and the session was finalized. Shared by rotation and stall recovery.

        ``refresh`` rereads the devices first, only for the default input: a device chosen by
        index could be another microphone after a reread."""
        try:
            if refresh and device is None:
                self._refresh_devices()
            new_source, wav_path = self._start_mic_source(device)
        except BaseException:
            # The mic would not reopen, and there is nothing to fail over TO:
            # failover carries a dead DEVICE link to the mic, not a dead mic to anywhere.
            # (That path is wired now -- device link deaths reach FailoverEngine through
            # DeviceCaptureController.poll_device_events -- and it does not cover this
            # case.) So rather than hang the session 'open' with no recorder (a zombie
            # sweep would never close it, since sweep skips capturing sessions), FINALIZE:
            # the audio captured up to this boundary is already 'captured' and still
            # publishes, and the meeting simply ends here. A later start_capture opens a
            # fresh session. After a stall the app shows the loss; surfacing one at a
            # rotation boundary remains unbuilt.
            log.error(
                "%s: successor mic source failed to open; finalizing session %d "
                "so its captured audio still publishes (mic path has no failover)",
                start_reason,
                session_id,
                exc_info=True,
            )
            self.sessions.close_session(session_id)
            return None

        try:
            new_segment_id = segments.start_segment(
                self.conn,
                session_id,
                "mic",
                start_reason,
                self._now(),
                media=segments.SegmentMedia(str(wav_path)),
            )
        except BaseException:
            # A store-level failure opening the successor row: stop the fresh source
            # and finalize so the captured audio publishes, then let it propagate (the
            # tick treats a store failure as fatal, restart runs recovery).
            new_source.stop()
            self.sessions.close_session(session_id)
            raise

        self._source = new_source
        self._segment_id = new_segment_id
        self._session_id = session_id
        self._audio_clock = SegmentAudioClock(
            session_id, int(new_segment_id), TARGET_RATE, time.monotonic()
        )
        self._heartbeat = self._heartbeat_factory(self.conn, new_segment_id)
        return new_segment_id

    def end_session(self, payload: Optional[dict]) -> None:
        """Finalize the open session to 'ended' (or 'void' if nothing viable)."""
        self.sessions.close_session()

    # -- failover responses (the mic is where a dead device link continues) -----

    def accept_failover(self, payload: Optional[dict]) -> None:
        """Continue the offered session on the mic.

        ``FailoverEngine.accept_failover`` opens the continuation SEGMENT but cannot open
        audio, so this pairs the two. ORDER, and it is the same argument as start_capture:
        the mic opens FIRST, before the DB transition. A mic that fails to open then
        leaves the offer untouched and still answerable, instead of leaving a 'recording'
        continuation segment with no recorder behind it -- the phantom-recording state,
        which also holds the global one_recording slot against every future capture.

        A None from the engine means the offer was late, already resolved, or never
        existed. That is a no-op by design (a late accept resolves as expiry), so the
        just-opened mic is stopped again and nothing is written."""
        if self.failover is None:
            raise NotImplementedError(
                "this daemon has no failover engine, so no offer can exist to accept"
            )
        dead_segment_id = int((payload or {}).get("dead_segment_id") or 0)
        if not dead_segment_id:
            raise ValueError("accept_failover requires dead_segment_id in the payload")
        if self._source is not None:
            return  # already recording: this session is not waiting on us

        source, wav_path = self._start_mic_source((payload or {}).get("device"))
        try:
            result = self.failover.accept_failover(
                dead_segment_id,
                source="mic",
                media=segments.SegmentMedia(str(wav_path)),
            )
            if result is None:
                source.stop()
                log.info("failover accept for dead segment %d resolved as late or "
                         "duplicate; no continuation opened", dead_segment_id)
                return
            _session_id, segment_id = result
        except BaseException:
            source.stop()
            raise

        self._latest_frames = 0
        self._hb_stamped_frames = 0
        self._source = source
        self._segment_id = segment_id
        self._session_id = int(_session_id)
        self._audio_clock = SegmentAudioClock(
            int(_session_id), int(segment_id), TARGET_RATE, time.monotonic()
        )
        self._heartbeat = self._heartbeat_factory(self.conn, segment_id)

    def decline_failover(self, payload: Optional[dict]) -> None:
        """Decline the identified offer, preserving what was already captured."""
        if self.failover is None:
            raise NotImplementedError(
                "this daemon has no failover engine, so no offer can exist to decline"
            )
        dead_segment_id = int((payload or {}).get("dead_segment_id") or 0)
        if not dead_segment_id:
            raise ValueError("decline_failover requires dead_segment_id in the payload")
        self.failover.decline_failover(dead_segment_id)

    def poll_device_events(self) -> list:
        """No device events on the mic path. Present so the router can fan out without
        having to ask what kind of controller it is holding."""
        return []

    # -- commands not in Slice A (fail loud rather than silently succeed) -------

    def switch_source(self, payload: Optional[dict]) -> None:
        raise NotImplementedError(
            "deliberate source switching lands with task 27"
        )

    def sync_now(self, payload: Optional[dict]) -> None:
        raise NotImplementedError(
            "sync_now (device drain) lands with the BLE device path (plan task 26)"
        )

    def sync_cancel(self, payload: Optional[dict]) -> None:
        raise NotImplementedError(
            "sync_cancel lands with the BLE device path (plan task 26)"
        )

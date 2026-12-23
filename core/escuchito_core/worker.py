"""Worker role: transcription + publish coordinator (plan task 18, Slice A unit 4).

The worker owns the second half of the pipeline: it transcribes ``captured``
segments and publishes ``ended`` sessions once all their segments are terminal. It
is the analogue of ``supervisor.run_loop`` for the worker role -- a timer loop whose
one pass is ``WorkerCoordinator.tick``.

ORDER WITHIN A TICK, and why. Transcribe FIRST, then publish: draining transcription
moves a session's ``captured`` segments to ``transcribed``/``failed``, which is
exactly what makes the session publishable (``publish_session`` refuses while any
segment is still recording/captured/transcribing). Publishing after the drain in the
SAME tick means a mic session that just ended is transcribed and published without
waiting a whole extra interval.

PUBLISH SELECTION. Only ``ended`` sessions with NO non-terminal segment are
published; ``publish_session`` stamps them ``published`` (idempotent, so a crash
between the drain and the stamp just republishes next tick). A session still holding
a ``captured``/``transcribing`` segment is skipped this tick and picked up once the
driver finishes it. ``PublishRacedError`` (a concurrent state change) is treated as
"try again next tick", never as a failure.

The ASR backend is injected; production gets it from ``asr.worker_backend``, which
imports the engine lazily, so importing this module pulls no engine. Every tick ends
with one pass of the reconciler (``reconciler.py``, LIB-9).
"""
from __future__ import annotations

import logging
import os
import threading
import wave
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, List, Optional

from . import commands, reconciler, runtime, worker_idle
from .asr.backend import ASRBackend
from .config import Paths, load as load_paths
from .pipeline.ambient_classify import STANDBY_AMBIENT, classify_segment
from .pipeline.gated_transition import GATED_SOURCE
from .pipeline.junk_gate import quarantine_segment, record_energy_diagnostic
from .pipeline.transcript_gate import decide_transcript
from .pipeline.offline_media import StagedOfflineMedia, decode_segment
from .pipeline.publish import _NONTERMINAL_STATUSES, PublishRacedError, publish_session
from .pipeline.publish_intent import reconcile_publish_intents
from .pipeline.transcribe import TranscriptionDriver
from .pipeline.decode import prepare_decoded_audio
from .pipeline.worker_commands import dispatch as dispatch_worker_command
from .startup import role_startup
from .worker_watchers import _run_ingest_watcher, start_watchers

log = logging.getLogger(__name__)

# Poll interval when idle. Transcription/publish are not latency-critical the way a
# capture start/stop is, but a mic session that just ended should publish promptly,
# so this matches the supervisor's one-second cadence rather than a slow sweep.
DEFAULT_TICK_INTERVAL_S = 1.0

# In-run publish-intent recovery retry (see WorkerCoordinator._attempt_publish_recovery).
# When the startup reconcile pass raised, publishing starts gated off; the coordinator
# re-runs the pass on this exponential backoff and re-enables publishing the moment a
# pass completes without raising, so a transient failure (e.g. a briefly-unavailable
# staging dir) no longer needs a manual restart to recover.
PUBLISH_RETRY_BASE_S = 5.0
PUBLISH_RETRY_MAX_S = 300.0


def publish_intent_recovery_ok(summary: Optional[dict]) -> bool:
    """The single publish-safety bar, shared by startup (run_worker) and the in-run
    retry (WorkerCoordinator._attempt_publish_recovery).

    A publish-intent reconcile pass is trustworthy enough to (re-)enable publishing
    only when it COMPLETED (a raised pass has no summary -> None -> not ok) AND left NO
    unresolved intent (empty ``failed``). A retained intent is a revealed-but-unstamped
    transcript the reconciler could not adopt; publishing while one remains lets the
    worker re-publish that ended session under a fresh name, duplicating the orphan --
    the exact window the reconciler exists to close. Checking only "did not raise" is
    insufficient because the reconciler reports per-intent failures in ``failed``
    rather than raising."""
    return bool(summary) and not summary.get("failed")

# The set of segment statuses that block a session from publishing is owned by
# publish_session (its internal guard). The coordinator's prefilter MUST agree with
# that guard, so it imports the one canonical definition rather than keeping a twin
# copy that could silently drift if a new non-terminal status is ever added.


@dataclass(frozen=True)
class WorkerTickResult:
    """What one worker tick did, for the run log and for tests to assert against."""

    transcribed: List[int]
    published: List[int]

    @property
    def did_work(self) -> bool:
        return bool(self.transcribed or self.published)


class WorkerCoordinator:
    """Drives transcription then publish over one connection.

    ``backend`` is any ``ASRBackend`` (production passes ``asr.worker_backend``'s);
    ``settings`` and ``stop`` reach the reconciler. ``now`` is injectable for tests.
    """

    def __init__(
        self,
        conn,
        paths: Paths,
        backend: ASRBackend,
        *,
        now: Optional[Callable[[], datetime]] = None,
        publish_enabled: bool = True,
        ingestors=None,
        settings=None,
        stop: Optional[threading.Event] = None,
    ) -> None:
        self.conn = conn
        self.paths = paths
        self._now = now
        # Publishing is gated OFF when startup's publish-intent recovery failed, so a
        # crash's revealed-but-unstamped transcript is not republished under a new name.
        # Transcription still runs; the coordinator re-runs the reconcile in-run on a
        # backoff and re-enables publishing once a pass clears publish_intent_recovery_ok
        # (completed, no unresolved intent). See run_worker.
        self.publish_enabled = publish_enabled
        self.ingestors = list(ingestors or [])
        self._shutdown_requested = False
        self.reconciled: dict = {}
        # Backoff state for the in-run recovery retry. _publish_retry_at=None means
        # "attempt on the next disabled tick"; it is only consulted while publishing is
        # gated off, so an enabled coordinator never touches it.
        self._publish_retry_at: Optional[datetime] = None
        self._publish_retry_backoff_s = PUBLISH_RETRY_BASE_S
        self.driver = TranscriptionDriver(
            conn,
            backend,
            now=now,
            prepare=self._prepare_claim,
            judge=self._judge_transcript,
        )
        self._stop = stop if stop is not None else threading.Event()
        self.reconciler = reconciler.Reconciler(
            conn, paths, settings=settings, clock=self._clock,
            between_units=self._between_units, stop=self._stop)

    def _clock(self) -> datetime:
        return self._now() if self._now is not None else datetime.now().astimezone()

    def tick(self) -> WorkerTickResult:
        """One pass: (retry publish-intent recovery if gated off,) drain transcription,
        publish every ready ended session, then one reconciler pass, run even when an
        earlier part raises."""
        try:
            if not self.publish_enabled:
                self._attempt_publish_recovery()
            transcribed = self._drain_transcription_pipeline()
            published = self._publish_ready()
        finally:
            self.reconciled = self.reconciler.tick()   # the reconciler's work, for the idle rule
        result = WorkerTickResult(transcribed=transcribed, published=published)
        if result.did_work:
            log.info(
                "worker tick: transcribed=%s published=%s", transcribed, published
            )
        return result

    def _between_units(self) -> None:
        """Answer pending worker commands during a long reconciler step."""
        self.dispatch_commands()
        if self._shutdown_requested:
            self._stop.set()

    def dispatch_commands(self) -> int:
        """Consume and finalize every pending worker command, one at a time."""
        done = 0
        while True:
            row = commands.take_next(self.conn, commands.WORKER_COMMANDS,
                                     owner=f"worker:{os.getpid()}")
            if row is None:
                return done
            try:
                result = dispatch_worker_command(
                    self.conn, self.paths, self.ingestors[0] if self.ingestors else None,
                    row["kind"], commands.payload_of(row), now=self._clock()
                )
                if row["kind"] == "shutdown_for_update":
                    self._shutdown_requested = True
                commands.complete(self.conn, int(row["id"]), repr(result) if result is not None else None)
            except Exception as exc:  # command rows must not wedge later work
                log.exception("worker command %s id=%s failed", row["kind"], row["id"])
                commands.complete(self.conn, int(row["id"]), f"error: {type(exc).__name__}: {exc}")
            done += 1

    # NO QUARANTINE PURGE HERE, AND ITS ABSENCE IS A DECISION (2026-08-31).
    #
    # NFR-2 designed-exception (a) says gated audio is auto-purged at seven days, and
    # `pipeline.quarantine.purge_gated` implements it, is tested, and has no caller. It
    # was wired into this tick and then UNWIRED on review, because wiring it activates a
    # latent defect in it: it treats EVERY aged regular file or symlink in `gated/` as
    # disposable, applying no name filter, while `.reserved-*` and `.partial-*` live in
    # that same directory (`QuarantineCopy.evidence_path` puts them there with
    # `with_name`) and `quarantine_recovery` maintains a set of reservations that are
    # PROTECTED because an in-flight transition still needs them. An unresolved intent
    # older than seven days would have lost the durable copy reconcile depends on.
    #
    # Not purging is the safe state and running is not: audio accumulating costs disk,
    # deleting the wrong file costs a recording. The gate's own thresholds are also not
    # yet calibrated (FR-9, plan task 31), so a false positive is possible today.
    #
    # What this needs before it can be wired, from the review: eligibility driven by
    # authoritative gated SEGMENT records rather than directory contents; every intent,
    # reservation and partial name excluded; identity re-verified immediately before
    # unlink rather than trusting a stat from enumeration; and an audit that survives a
    # partial failure, since `purge_gated` can unlink one file and raise on the next while
    # returning nothing to the caller. `escuchito-core quarantine` ships now so the
    # accumulation is at least visible while that work is scoped.
    def _prepare_claim(self, row) -> Optional[StagedOfflineMedia]:
        """Decode -> FR-57 ambient -> FR-9 junk gate, for one segment being claimed.

        Runs inside ``TranscriptionDriver.claim_next``, between its SELECT and its
        conditional UPDATE, so the segment prepared here IS the segment claimed and the
        gates see the row while it is still ``captured`` -- the status they require.

        TWO EXITS RELEASE THE STAGING WAV, and both are load-bearing:

        * A gate that transitions the row out of ``captured`` still RETURNS the artefact.
          The claim's conditional UPDATE then matches nothing and ``claim_next`` releases
          it. This is the ordinary gated path.
        * Anything that RAISES releases it here, before propagating. An earlier version
          relied only on the first exit and called the FR-9 gate unconditionally after
          FR-57 -- so an ambient quarantine left the row ``gated``, junk_gate raised on
          its own status guard, and the raise escaped before the artefact was ever
          returned to an owner. Nothing else sweeps ``staging/``, so every ambient
          quarantine leaked a full decoded WAV (~57 MB for a 30-minute container) on
          what is the majority path for a worn device, and logged a spurious
          "preparation failed" against a segment that had been handled correctly.

        FR-57 runs FIRST and its verdict is checked: a quarantined segment is not offered
        to the FR-9 gate at all, because it is no longer a captured segment and the gate
        says so by raising. An expected outcome must not travel as an exception.

        Returns None for non-offline segments, whose ``media_path`` the ASR seam reads
        directly.
        """
        if row["source"] == "file":
            staged = prepare_decoded_audio(row["media_path"], self.paths.staging_dir)
            try:
                # The ingest row deliberately leaves these fields unset because the
                # original may be compressed. Decode is the authoritative point at
                # which the canonical sample count and duration exist. Persist them
                # before ASR while this same claimed row is still owned by us; retain
                # the original media_path/media_format as the durable source record.
                with wave.open(str(staged.wav_path), "rb") as decoded:
                    frames = int(decoded.getnframes())
                    rate = int(decoded.getframerate())
                if rate <= 0:
                    raise ValueError("decoded audio has no sample rate")
                self.conn.execute(
                    "UPDATE segments SET frame_count=?, duration_s=? "
                    "WHERE id=? AND status='captured'",
                    (frames, frames / rate, int(row["id"])),
                )
            except BaseException:
                staged.delete()
                raise
            return staged
        if row["source"] != "omi_offline":
            return None
        segment_id = int(row["id"])
        staged = decode_segment(self.conn, segment_id, self.paths.staging_dir)
        try:
            ambient = classify_segment(
                self.conn,
                segment_id,
                self.paths.home,
                vault_root=self.paths.transcripts_dir,
                duration_s=staged.duration_s,
                now=self._now() if self._now is not None else None,
            )
            if not ambient.quarantined:
                # FR-9 as amended 2026-08-31: MEASURE, do not decide. The energy gate is
                # retired -- on this project's own corpus the metric ranks the recordings
                # backwards -- but the measurement still lands on the row for task 31's
                # calibration. The junk verdict now happens after ASR, in `_judge_transcript`.
                record_energy_diagnostic(self.conn, segment_id, staged.wav_path)
        except BaseException:
            staged.delete()
            raise
        return staged

    def _judge_transcript(self, row, result) -> bool:
        """FR-9's junk gate, on the transcript. True means the audio was withheld.

        This coordinator owns it rather than the driver because the decision needs the
        quarantine layout and `TranscriptionDriver` deliberately knows nothing about it,
        the same split `_prepare_claim` makes on the other side of ASR.

        SCOPE, unchanged from the energy gate it replaces: `omi_offline` drain segments
        only. Live capture and deliberate file ingest are never gated. A quiet mic
        recording and a deliberately-dropped-in file are both user-intended audio.
        """
        if row["source"] != GATED_SOURCE:
            return False
        verdict = decide_transcript(result.text, row["duration_s"])
        if not verdict.junk:
            return False
        log.info("segment %s withheld on its transcript: %s", row["id"], verdict.reason)
        quarantine_segment(
            self.conn,
            int(row["id"]),
            Path(row["media_path"]),
            self.paths.home,
            vault_root=self.paths.transcripts_dir,
            withheld_reason=verdict.reason,
            source_status="transcribing",
            now=self._now() if self._now is not None else None,
        )
        return True

    def _drain_transcription_pipeline(self) -> List[int]:
        """Transcribe every claimable segment, in FR-19 order, until none remain.

        Preparation (decode / FR-57 / FR-9) is the driver's ``prepare`` seam now, so this
        is just the driver's own drain: one claim at a time, serial ASR, re-selecting each
        pass so work arriving mid-drain is picked up.
        """
        return self.driver.drain()

    def _attempt_publish_recovery(self) -> None:
        """Re-run the publish-intent reconcile in-run; re-enable publishing on success.

        Only reached while publishing is gated off. The reconcile is idempotent
        (per-intent, hash-based, retaining any sidecar it cannot resolve), so re-running
        is safe.

        THE SAFETY BAR (see publish_intent_recovery_ok): publishing is re-enabled ONLY
        after a pass that both completed WITHOUT raising AND left NO unresolved intent
        (empty ``failed``). An unresolved intent is a revealed-but-unstamped transcript
        the reconciler could not adopt; enabling publishing while one remains lets
        _publish_ready re-publish that ended session under a fresh name, duplicating the
        orphan -- exactly the window the gate exists to close. A pass that raises OR
        leaves ``failed`` non-empty schedules the next attempt with exponential backoff
        (capped), so a persistent cause is retried sparingly and a transient one (an
        unavailable staging dir, or a CAS-loss that settles next pass) recovers without
        a restart. run_worker applies the SAME bar at startup.
        """
        now = self._clock()
        if self._publish_retry_at is not None and now < self._publish_retry_at:
            return  # still backing off
        try:
            summary = reconcile_publish_intents(
                self.conn,
                self.paths.staging_dir,
                now=self._now() if self._now is not None else None,
            )
        except Exception:  # noqa: BLE001 - a still-failing pass just backs off and retries
            log.warning(
                "in-run publish-intent recovery raised; next attempt in %.0fs",
                self._publish_retry_backoff_s,
                exc_info=True,
            )
            self._schedule_publish_retry(now)
            return
        if not publish_intent_recovery_ok(summary):
            log.warning(
                "in-run publish-intent recovery left %d unresolved intent(s); publishing "
                "stays gated, next attempt in %.0fs",
                len(summary.get("failed") or []),
                self._publish_retry_backoff_s,
            )
            self._schedule_publish_retry(now)
            return
        self.publish_enabled = True
        self._publish_retry_at = None
        log.info("in-run publish-intent recovery succeeded; publishing re-enabled")

    def _schedule_publish_retry(self, now: datetime) -> None:
        """Arm the next recovery attempt on the exponential backoff (capped)."""
        self._publish_retry_at = now + timedelta(seconds=self._publish_retry_backoff_s)
        self._publish_retry_backoff_s = min(
            self._publish_retry_backoff_s * 2, PUBLISH_RETRY_MAX_S
        )

    def _publish_ready(self) -> List[int]:
        """Publish every ``ended`` session whose segments are all terminal and which is
        not an FR-57 ambient capture.

        TWO filters, and they are NOT the same rule. The first NOT EXISTS is the
        publishability rule ``publish_session`` enforces internally, applied up front so
        we neither call publish on a session that will refuse nor swallow a meaningful
        error. The second -- excluding a session whose segment is ``gated`` with
        ``STANDBY_AMBIENT`` -- is enforced HERE AND NOWHERE ELSE: ``publish_session``
        knows nothing about ambient classification and would publish such a session
        happily if called directly. That asymmetry is deliberate (publish stays a
        mechanical projection; what deserves publishing is this coordinator's policy)
        but it means this is a real gate, not a prefilter, and removing it does not
        merely cost a wasted call.

        Already-published sessions are excluded by ``status='ended'``. Returns nothing
        when publishing is gated off (a failed publish-intent recovery at startup).
        """
        if not self.publish_enabled:
            return []
        placeholders = ",".join("?" for _ in _NONTERMINAL_STATUSES)
        rows = self.conn.execute(
            f"SELECT id FROM sessions WHERE status='ended' AND NOT EXISTS ("
            f"  SELECT 1 FROM segments g WHERE g.session_id = sessions.id "
            f"  AND +g.status IN ({placeholders})) AND NOT EXISTS ("
            "  SELECT 1 FROM segments a WHERE a.session_id = sessions.id "
            "  AND +a.status='gated' AND a.error=?)",
            (*_NONTERMINAL_STATUSES, STANDBY_AMBIENT),
        ).fetchall()
        published: List[int] = []
        for r in rows:
            session_id = int(r["id"])
            try:
                publish_session(
                    self.conn,
                    session_id,
                    self.paths.library_dir,
                    self.paths.staging_dir,
                    now=self._now() if self._now is not None else None,
                )
            except PublishRacedError as exc:
                # Concurrent state change; the session will be re-evaluated next tick.
                log.info("publish of session %d raced, retrying next tick: %s",
                         session_id, exc)
                continue
            published.append(session_id)
        return published


def run_loop(
    state,
    coordinator: WorkerCoordinator,
    *,
    stop: threading.Event,
    interval_s: float = DEFAULT_TICK_INTERVAL_S,
    idle: Optional[worker_idle.IdleRecycle] = None,
) -> int:
    """Tick until ``stop`` is set, or until ``idle`` says the worker should start afresh.
    ``state`` is the ``startup.Startup`` handle.

    ``stop.wait(interval_s)`` rather than ``sleep`` so a shutdown request terminates
    the loop promptly instead of waiting out a full interval. Returns the tick count.
    """
    ticks = 0
    while not stop.is_set():
        answered = coordinator.dispatch_commands()
        result = coordinator.tick()
        if coordinator._shutdown_requested:
            stop.set()
        ticks += 1
        if idle is not None and not stop.is_set():
            if answered or result.did_work or any(coordinator.reconciled.values()):
                idle.worked()
            elif idle.due():
                break
        stop.wait(interval_s)
    log.info("worker run loop stopped after %d tick(s)", ticks)
    return ticks


def run_worker(args) -> int:
    """The ``worker`` argv role: start the recovery sequence, then the tick loop.

    This is the entry point the whole worker-side crash-recovery machinery
    (startup.role_startup for the worker: reconcile_all, reclaim_transcribing,
    command reclaim) was waiting for. Until it existed, those reconcilers had no
    caller reachable from a shipped binary; routing ``worker`` here is what wires them.
    """
    from .asr import worker_backend
    from .settings import load_settings

    paths = load_paths()
    settings = load_settings(paths.home)
    backend = worker_backend(settings, paths)
    stop = threading.Event()
    runtime.install_stop_signals(stop)
    with role_startup(runtime.WORKER, paths) as state:
        # Gate publishing OFF unless the startup publish-intent recovery pass is
        # trustworthy (completed without raising AND left no unresolved intent): a
        # crash-orphaned transcript could otherwise be republished under a new name.
        # Transcription still runs; the coordinator retries recovery in-run on a backoff
        # and re-enables publishing once a pass clears the same bar, so no manual restart
        # is needed. reconcile_all isolates each pass and records raises under errors,
        # while an unresolved intent is a non-raising per-intent failure in the summary.
        errors = (state.recovery or {}).get("errors") or {}
        summary = (state.recovery or {}).get("publish_intents")
        publish_enabled = (
            "publish_intents" not in errors and publish_intent_recovery_ok(summary)
        )
        if not publish_enabled:
            log.error(
                "publishing DISABLED at startup: publish-intent recovery not clean "
                "(error=%s, summary=%s). Transcription continues; the coordinator retries "
                "recovery in-run on a backoff and re-enables publishing once a pass "
                "completes with no unresolved intent.",
                errors.get("publish_intents"),
                summary,
            )
        # Watchers use their own SQLite connections because sqlite3 connections are
        # thread-affine. The command path keeps one foreground ingestor for explicit
        # drag/drop work and the configured watchers only poll their folders / USB drives.
        foreground_ingest = None
        watcher_threads = start_watchers(paths, settings, stop)
        # Explicit commands use the worker's foreground connection and a source
        # selected per path, so no thread-affine connection crosses the boundary.
        coordinator = WorkerCoordinator(
            state.conn, paths, backend,
            publish_enabled=publish_enabled,
            ingestors=[foreground_ingest] if foreground_ingest is not None else [],
            settings=settings, stop=stop,
        )
        log.info("worker started: %s", state.summary())
        idle = worker_idle.IdleRecycle(state.conn)
        try:
            # The first pass, then PD-4's marker cleared before any claim (ENG-7).
            coordinator.reconciler.first_pass()
            run_loop(state, coordinator, stop=stop, idle=idle)
        finally:
            stop.set()
            for thread in watcher_threads:
                thread.join(timeout=5)
    if idle.fired:
        worker_idle.leave()
    return 0

"""Transcription driver (plan task 18, Slice A unit 3).

The worker's transcription stage. It sits between segment capture and publish:
capture (mic / drain / ingest) leaves a segment in ``status='captured'`` with its
staged audio on disk; this driver claims that segment, runs it through the
``ASRBackend`` seam, records the result, and moves it to ``transcribed`` (or
``failed``). Publish (unit 4) then assembles a session's transcript from its
terminal segments. Nothing here knows which engine runs: the seam takes a WAV path
and returns a ``TranscriptionResult`` (see ``asr.backend``).

WHAT IT DOES, precisely
-----------------------
1. **Claim** the single highest-priority ``captured`` segment and flip it to
   ``transcribing`` with the command bus's proven conditional-UPDATE single-take
   (``UPDATE ... WHERE id=? AND status='captured'``), so a claim is exclusive and a
   lost race just tries the next candidate. Priority is FR-19: live > offline drain
   > ingest, strict classes, FIFO (oldest ``ended_at``) within a class, one segment
   at a time (serial ASR). The class is the owning session's ``kind``.

   An optional ``prepare`` seam runs INSIDE that claim, between the SELECT and the
   UPDATE, for segments whose ``media_path`` is not itself transcribable: an
   ``omi_offline`` container is decoded to a staging WAV there. Preparing inside the
   claim is what guarantees the prepared segment is the claimed one, and running
   before the flip is what lets the FR-9 / FR-57 gates act while the row is still
   ``captured`` (see ``PrepareFn``).

2. **Transcribe** the claim's ``audio_path`` -- the derived WAV when one was prepared,
   the row's own file otherwise -- through the injected backend, write ``asr_segments``
   (JSON ``[[start,end,"text","lang"],...]``), ``asr_language`` and ``asr_words`` (JSON
   ``[[start,end,"word"],...]``, or NULL from a backend without word times; ENG-2), then
   move the segment to ``transcribed`` -- or to ``failed`` with the error text recorded,
   audio retained, if the backend raises. One exception: a load that raised while the
   backend then reports itself unavailable (no usable model, MOD-6) puts the segment back
   to ``captured``, uncounted, with nothing recorded, and the drain stops (step 4).

3. **Keep the source.** The audio named by ``media_path`` stays after transcription
   (AUD-1; the delete-after-transcribe rule and its switch are gone). The worker's
   reconciler keeps it: the keep-audio step converts it, checks and records the copy,
   and only then removes the source (lane L09). Any derived WAV is released separately,
   by the claim that owns it, on every path.

4. **Nothing is claimed while the backend is unavailable** (no usable model, MOD-6):
   ``drain`` asks ``backend.available()`` before each claim, so recordings stay queued.

CRASH SAFETY (SAT-G6, ENG-7). A claim is a durable status flip, not an in-memory
lease, so a worker that dies mid-transcription leaves the segment in ``transcribing``
with its staged audio intact and ``asr_segments`` still NULL. At the next worker start
``reclaim_transcribing`` counts that crash (``asr.attempts``): the segment goes back to
``captured``, or at the second count to ``failed`` with its audio kept, so a part that
crashes the engine cannot crash every start. A stop the app made on purpose counts
nothing (PD-4). The count returns to 0 at ``transcribed``.

The backend is INJECTED rather than constructed here (``asr.worker_backend`` is the
production source; tests pass a fake), so this module never pulls an engine's imports
and stays headless-testable without real audio.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Protocol

from .. import runtime
from ..asr.backend import ASRBackend
from ..asr import attempts
from ..db.tx import immediate_transaction, require_autocommit
from ._timeutil import iso as _iso, now as _default_now

log = logging.getLogger(__name__)

NowFn = Callable[[], datetime]


class PreparedAudio(Protocol):
    """A derived, transcribable rendering of a segment whose ``media_path`` is not a WAV.

    An ``omi_offline`` segment's ``media_path`` names the drained Opus CONTAINER; ASR reads a
    decoded WAV instead. That is a permanent property of offline segments, not a workaround, so
    the driver models it directly: ``prepare`` hands back the derived file, the driver
    transcribes THAT, and releases it afterwards. ``pipeline.offline_media.StagedOfflineMedia``
    is the production implementation.
    """

    @property
    def wav_path(self) -> Path: ...

    def delete(self) -> None: ...


# Runs between the claim's SELECT and its UPDATE, so it sees the segment while it is still
# 'captured'. That ordering is load-bearing: the FR-9 junk gate and the FR-57 ambient classifier
# both transition the row out of 'captured', and the claim's conditional UPDATE then finds
# nothing to claim and moves on -- which is exactly the behaviour wanted, with no second
# code path for "prepared but must not be transcribed". Returning None means "nothing derived;
# transcribe media_path as-is" (every live and ingest segment).
PrepareFn = Callable[[sqlite3.Row], Optional[PreparedAudio]]


@dataclass(frozen=True)
class ClaimedSegment:
    """A segment claimed for transcription, plus any derived audio prepared for it.

    ``audio_path`` is what the ASR seam must read; ``row['media_path']`` remains the source of
    record for the delete-after-transcribe decision. Keeping both explicit is what removed the
    earlier ASRBackend proxy that accepted a container path and silently substituted a WAV.
    """

    row: sqlite3.Row
    prepared: Optional[PreparedAudio] = None

    @property
    def audio_path(self) -> Optional[str]:
        """What ASR must read. None when the row has no staged audio at all, which
        ``transcribe_claimed`` checks for and fails the segment on before using this."""
        if self.prepared is not None:
            return str(self.prepared.wav_path)
        return self.row["media_path"]

    def release(self) -> None:
        """Drop the derived artefact, never the source container."""
        if self.prepared is not None:
            self.prepared.delete()


# FR-19 work priority by the owning session's kind. Lower = transcribed first:
# live before offline drain before ingest. Any unexpected kind sorts last so it is
# still processed, just never ahead of a real class. Expressed as a SQL CASE so the
# claim's ORDER BY is one query, and kept here as the single source of that order.
_PRIORITY_CASE = (
    "CASE ss.kind "
    "WHEN 'live' THEN 0 "
    "WHEN 'offline' THEN 1 "
    "WHEN 'ingest' THEN 2 "
    "ELSE 3 END"
)


# ENG-7: the error of a part failed by its second crash (its audio is kept).
CRASH_ERROR = "the worker stopped twice while transcribing this part"


def reclaim_transcribing(
    conn: sqlite3.Connection, lock: runtime.InstanceLock
) -> List[int]:
    """Count and revert segments abandoned mid-transcription, at worker start (ENG-7).

    A worker that dies between the claim (``captured`` -> ``transcribing``) and the
    terminal move leaves the segment in ``transcribing``, where no claim looks. Each such
    segment is the one the last worker died on: its crash is counted, and it goes back to
    ``captured``, or at the second count to ``failed`` with its audio kept. After a stop
    the app made on purpose nothing is counted (PD-4's marker, which ``asr.attempts``
    finds from the store's own file). Only ``transcribing`` rows are touched, so a crash
    counts against no part that was not being transcribed, and all of it is one
    transaction, so a crash here counts nothing twice.

    The segment analogue of ``commands.reclaim_inflight``, with its safety contract: call
    it ONLY at worker startup, holding the worker's ``runtime.single_instance_lock``,
    before the first claim; the lock makes "abandoned by a dead predecessor" sound rather
    than "stolen from a live peer". ``asr_segments``/``asr_language``/``asr_words`` are
    only written at the terminal move, so an orphan carries none to clear.

    Returns the requeued segment ids, oldest first, for a FIFO recovery log.
    """
    runtime.require_lock(lock, "reclaim_transcribing", runtime.WORKER)
    require_autocommit(conn, "reclaim_transcribing")
    requeued: List[int] = []
    failed: List[int] = []
    with immediate_transaction(conn):
        for (segment_id,) in conn.execute(
            "SELECT id FROM segments WHERE status='transcribing' ORDER BY id"
        ).fetchall():
            if attempts.count_reclaim(conn, "segment", segment_id, None) == "failed":
                conn.execute("UPDATE segments SET status='failed', error=? WHERE id=?",
                             (CRASH_ERROR, segment_id))
                failed.append(segment_id)
            else:
                conn.execute("UPDATE segments SET status='captured' WHERE id=?", (segment_id,))
                requeued.append(segment_id)
    if requeued:
        log.info("reclaimed %d segment(s) stranded in transcribing: %s", len(requeued), requeued)
    if failed:
        log.warning("failed %d segment(s) at their second crash, audio kept: %s", len(failed), failed)
    return requeued


JudgeFn = Callable[[sqlite3.Row, "TranscriptionResult"], bool]
"""Post-ASR verdict on one transcribed segment (FR-9).

Returns True if the segment's audio was WITHHELD, in which case the callee has already
performed the quarantine transition and the driver must not mark it transcribed or
write asr_segments. Returns False to let the ordinary terminal path run.
"""


class TranscriptionDriver:
    """Claims and transcribes ``captured`` segments, one at a time, in FR-19 order.

    ``backend`` is any ``ASRBackend``; it is ``load``-ed once, lazily, before the
    first transcription of each batch and unloaded when the batch drains. All time
    reads go through ``now`` so behaviour is deterministic under test.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        backend: ASRBackend,
        *,
        now: Optional[NowFn] = None,
        prepare: Optional[PrepareFn] = None,
        judge: Optional[JudgeFn] = None,
    ) -> None:
        self.conn = conn
        self.backend = backend
        self._now: NowFn = now if now is not None else _default_now
        # Optional derived-audio seam, called inside the claim (see PrepareFn). None means every
        # segment transcribes its own media_path, which is the whole truth for mic and ingest.
        self._prepare = prepare
        # Optional post-ASR verdict seam (FR-9, see transcribe_claimed). A seam rather than
        # a direct call because the decision needs the quarantine layout and this module
        # deliberately knows nothing about it: the driver owns the segment lifecycle, the
        # worker owns policy and paths. Symmetric with `prepare`, which is the same split
        # on the other side of ASR. None means no segment is ever judged.
        self._judge = judge
        self._loaded = False

    # -- claim -----------------------------------------------------------------

    def claim_next(self) -> Optional[ClaimedSegment]:
        """Claim the highest-priority ``captured`` segment, flipping it to
        ``transcribing``. Returns the claim (the pre-flip row plus any derived audio
        prepared for it), or None when nothing is claimable.

        Single-take: the conditional UPDATE makes the claim exclusive; if a racing
        consumer took the chosen row first (rowcount 0) we re-select and try the next.
        With one worker (single-instance lock) the race never happens, but the idiom
        is the codebase's proven claim pattern and stays correct if that ever changes.

        PREPARATION HAPPENS INSIDE THE CLAIM, between the SELECT and the UPDATE, so the
        segment that was prepared is by construction the segment that gets claimed. The
        earlier arrangement -- a peek in the coordinator, then an independent re-select
        here -- could prepare one row and claim a different one, handing the ASR seam an
        undecoded Opus container. Preparing before the flip also lets the FR-9/FR-57
        gates run while the row is still 'captured' (the status they require); when one
        of them transitions the row out, this UPDATE simply claims nothing and the loop
        moves on, so a gated segment needs no separate exit path.
        """
        while True:
            row = self.conn.execute(
                "SELECT s.* FROM segments s "
                "JOIN sessions ss ON ss.id = s.session_id "
                "WHERE s.status='captured' "
                f"ORDER BY {_PRIORITY_CASE}, s.ended_at, s.id "
                "LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            try:
                prepared = self._prepare(row) if self._prepare is not None else None
            except Exception as exc:  # noqa: BLE001 - see _fail_unclaimed
                segment_id = int(row["id"])
                log.warning(
                    "preparation failed for segment %d: %r", segment_id, exc
                )
                self._fail_unclaimed(segment_id, f"preparation failed: {exc!r}")
                continue
            try:
                cur = self.conn.execute(
                    "UPDATE segments SET status='transcribing' "
                    "WHERE id=? AND status='captured'",
                    (row["id"],),
                )
            except BaseException:
                # The claim itself can fail (a SQLite lock, an IO error). Until this
                # UPDATE returns, nothing else owns the prepared artefact, so a raise
                # here leaked it -- the release below only covers a claim that was LOST,
                # and the handler above only covers a prepare that RAISED.
                if prepared is not None:
                    prepared.delete()
                raise
            if cur.rowcount == 1:
                return ClaimedSegment(row=row, prepared=prepared)
            # The row left 'captured' under us: either preparation gated it, or another
            # consumer claimed it. Either way this claim owns the derived artefact and
            # must not leak it before trying the next row.
            if prepared is not None:
                prepared.delete()

    # -- transcribe ------------------------------------------------------------

    def transcribe_claimed(self, claimed: ClaimedSegment) -> str:
        """Transcribe an already-claimed (``transcribing``) segment and finalize it.

        Returns the segment's final status: ``transcribed`` on success (with
        ``asr_segments``, ``asr_language`` and ``asr_words`` written; the audio kept), or
        ``failed`` if the backend raised (audio retained, error recorded). A load that raised
        while the backend then reports itself unavailable (MOD-6) puts the claim back to
        ``captured``, uncounted, and the drain stops on that answer.

        ASR reads ``claimed.audio_path`` (the derived WAV for an offline segment, the
        row's own file otherwise); ``media_path`` is always the source of record.
        """
        seg = claimed.row
        segment_id = int(seg["id"])
        media_path = seg["media_path"]
        if not media_path:
            # No staged audio is a defect upstream: fail it with a reason, not a crash.
            return self._mark_failed(segment_id, "no media_path on captured segment")

        try:
            self._ensure_loaded()
            result = self.backend.transcribe(claimed.audio_path)
        except Exception as exc:  # noqa: BLE001 - one bad segment must not kill the loop
            if not self._loaded and not self.backend.available():
                log.warning("model not loaded; segment %d stays queued: %r", segment_id, exc)
                self.conn.execute("UPDATE segments SET status='captured' WHERE id=? "
                                  "AND status='transcribing'", (segment_id,))
                return "captured"
            log.warning("transcription failed for segment %d: %r", segment_id, exc)
            return self._mark_failed(segment_id, repr(exc))

        # FR-9 (amended 2026-08-31): THE JUNK GATE RUNS HERE, on the transcript. It cannot
        # run earlier, and that is the whole amendment: the energy premise was refuted on
        # this project's own recordings (the clearest junk file scores HIGHER than three
        # real conversations); only the produced text separates them. SCOPE, unchanged:
        # omi_offline drain segments only; live capture and file ingest are never gated.
        #
        # ORDER IS LOAD-BEARING. This returns BEFORE the terminal UPDATE below: a junk
        # verdict sends the audio to the recoverable quarantine, whose transition takes
        # source_status='transcribing' (still claimed); its guarded UPDATE matches nothing
        # if a concurrent writer moved it on (the pre-ASR gate's CAS from `captured`).
        if self._judge is not None and self._judge(seg, result):
            return "gated"

        # Each line's language slot: the engine's dominant code (no per-line detection).
        lines = [
            [s.start, s.end, s.text, result.language] for s in result.segments
        ]
        asr_segments = json.dumps(lines, ensure_ascii=False)
        words = None if result.words is None else json.dumps(
            [[w.start, w.end, w.text] for w in result.words], ensure_ascii=False)
        # Terminal move is a single autocommit statement (atomic on its own), so the
        # segment is either fully captured or fully transcribed, never half-written; its
        # crash count returns to 0 in it (ENG-7). The source audio stays (AUD-1): the
        # reconciler's keep-audio step owns it now.
        self.conn.execute(
            "UPDATE segments SET status='transcribed', asr_segments=?, asr_language=?, "
            "asr_words=?, asr_attempts=0 WHERE id=?",
            (asr_segments, result.language, words, segment_id),
        )
        return "transcribed"

    def _fail_unclaimed(self, segment_id: int, error: str) -> None:
        """Move a segment that failed PREPARATION to ``failed``, before it was claimed.

        This is the isolation gate 1 scored 100. Preparation reads a file the device
        wrote: a truncated, garbage or missing container makes it raise, and an escaping
        raise here kills the worker. Worse, the row is still ``captured``, so the next
        worker start selects the same segment and dies on it again -- nothing transcribes
        or publishes ever again, live mic included. Reproduced against a real store for
        all three container shapes.

        So the segment must reach a TERMINAL state, not merely be skipped: skipping it
        leaves it first in FR-19 order and the loop re-selects it forever. ``failed`` is
        terminal for publish, keeps the audio (FR-39, this is retryable once the operator
        has looked at it), and records why. The UPDATE is conditional on ``captured``
        because this segment was never claimed -- if something else moved it meanwhile,
        that owner decides its state, not this handler.
        """
        self.conn.execute(
            "UPDATE segments SET status='failed', error=? "
            "WHERE id=? AND status='captured'",
            (error, segment_id),
        )

    def _mark_failed(self, segment_id: int, error: str) -> str:
        """Move a segment to ``failed`` with its error, keeping the audio (retryable;
        publish renders a retained-audio span for it)."""
        self.conn.execute(
            "UPDATE segments SET status='failed', error=? WHERE id=?",
            (error, segment_id),
        )
        return "failed"

    def _update_session_asr_metadata(self, session_id: int) -> None:
        """Roll the ASR engine and dominant language up to the session row so publish
        renders them in the transcript header instead of 'unknown' (publish reads
        ``sessions.model`` / ``sessions.language``, which nothing else sets).

        ``model`` is the backend's identity -- one engine per session. ``language`` is
        the dominant detected language across the session's transcribed segments,
        weighted by duration, recomputed as each segment lands (so a multi-language
        session settles on the language it actually contains the most of). A session
        whose segments all failed keeps language NULL but still records which engine
        ran. Runs on the autocommit connection, one statement, after the segment's own
        terminal write has committed."""
        rows = self.conn.execute(
            "SELECT asr_language, COALESCE(duration_s, 0) AS d FROM segments "
            "WHERE session_id=? AND +status='transcribed' AND asr_language IS NOT NULL",
            (session_id,),
        ).fetchall()
        weights: dict = {}
        for r in rows:
            weights[r["asr_language"]] = (
                weights.get(r["asr_language"], 0.0) + max(float(r["d"]), 0.1)
            )
        language = max(weights, key=weights.get) if weights else None
        self.conn.execute(
            "UPDATE sessions SET language=?, model=?, updated_at=? WHERE id=?",
            (language, self.backend.name, _iso(self._now()), session_id),
        )

    # -- coordinator entry points ----------------------------------------------

    def run_once(self) -> Optional[int]:
        """Claim and transcribe ONE segment. Returns its id, or None if there was
        nothing claimable or the claim went back to ``captured`` (MOD-6: nothing was
        transcribed, so nothing is recorded or listed). This is the unit the worker's
        coordinator loop calls; it keeps ASR serial (one segment per call) by construction.

        The claim owns its derived audio for exactly this call, so the release is in a
        ``finally``: a raising transcribe must not leak a staging WAV."""
        claimed = self.claim_next()
        if claimed is None:
            return None
        try:
            status = self.transcribe_claimed(claimed)
        finally:
            claimed.release()
        if status == "captured":
            return None
        self._update_session_asr_metadata(int(claimed.row["session_id"]))
        return int(claimed.row["id"])

    def drain(self) -> List[int]:
        """Transcribe every currently-claimable segment, in priority order, until
        none remain. Returns the ids processed. New work that arrives mid-drain is
        picked up because each iteration re-selects; the loop ends on an empty claim,
        or when the backend reports itself unavailable (MOD-6: the rest stay queued)."""
        done: List[int] = []
        try:
            while self.backend.available():
                seg_id = self.run_once()
                if seg_id is None:
                    return done
                done.append(seg_id)
            return done
        finally:
            if self._loaded:
                try:
                    self.backend.unload()
                finally:
                    self._loaded = False

    # -- internals -------------------------------------------------------------

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.backend.load()  # idempotent per the ASRBackend contract
            self._loaded = True

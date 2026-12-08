"""Offline-drain pipeline (FR-56): recovered device files -> kind='offline' sessions/segments.

Ported from V1 omi_scribe.device_sync.pipeline. Two things changed for V2, one structural,
one policy:

  1. PUBLISH TARGET (structural). V1's sink/store split (LocalSessionSink writing an
     `.omiopus` + a 'captured' row, StateStore holding the dedup set) is replaced by DIRECT
     inserts against the task-14 sqlite schema. An offline drain publishes a COMPLETE session
     in its FINAL state: a sessions row with kind='offline', status='ended', and one segments
     row with source='omi_offline', status='captured', start_reason='offline_drain'. The row
     is written straight to its terminal state and NEVER passes through 'open'/'recording'.

  2. NON-STARVABLE DRAIN (policy, the incident fix). Because the offline rows never touch the
     'open' or 'recording' states, they never contend for the one_open_session / one_recording
     partial-unique slots that the LIVE capture path owns. That disjointness is precisely what
     lets a drain publish CONCURRENTLY with a live session: publishing an offline file cannot
     collide with a live open session or a live recording segment. (The removed capture-defer
     policy lives in the orchestrator, not here; this module never knew about capture state.)

`drain` is the reusable device-drain loop: LIST -> pick the NEWEST un-synced, non-empty file
-> pull (destructive on the device) -> publish. The selection order has been all three of largest,
smallest and newest within 2026-07-29; the reasoning for each, and why recency is the one
that answers the binding question, is at the `max(candidates, ...)` call site. It writes only the offline session/segment rows;
sync meta-state (state flags, backoff) is the orchestrator's concern, kept out of here.
Dedup is derived from the store itself (existing offline session uuids), not a side table:
the DB is the single source of truth, and publish is an idempotent projection over it.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import struct
import time
import uuid as _uuid
from types import SimpleNamespace
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable, Iterator, Optional

from ...db.tx import immediate_transaction
from ...fs_durability import (
    DirectorySyncUnsupported,
    Unsupported,
    fsync_directory,
)
from ...pipeline._timeutil import now as _default_now
from .. import rtc_evidence
from .._log import get
from .. import protocol as capture_protocol
from ..opus_container import OpusContainerWriter, SUFFIX, read_header
from .manifest import (
    INTENT,
    STRANDED,
    UNPARSEABLE,
    iter_pending_markers,
    makedirs_durable,
    read_pending_marker,
    remove_pending_marker,
    validate_staged,
    write_pending_marker,
    write_pull_intent,
    write_stranded_marker,
    write_unparseable_marker,
)
from .storage_sync import (
    ListError,
    PullIncompleteError,
    PullStalledError,
    ReadNotReadyError,
    StorageNotReadyError,
    parse_block_file,
)

log = get("device_sync.pipeline")

# Offline sessions carry a DETERMINISTIC uuid derived from the device identity AND the device
# file timestamp: ``offline-<device_id>-<file_ts>``. This is the dedup key: a device READ is
# one-shot destructive, so a re-pull (or a re-run after a crash) that recovers the same file
# from the same device must NOT create a second session. The uuid unique index on sessions is
# the hard backstop; the pre-check below avoids writing a duplicate container in the common
# case. The prefix ("offline-") keeps it from colliding with a live session's uuid4().hex.
#
# The <device_id> segment is load-bearing for V2's org-wide/multi-device fleet: the file_ts is
# only a device-local epoch-SECOND, so two DIFFERENT devices can each stamp a file in the same
# wall-clock second. Without the device_id namespace those two files would share one uuid, the
# second device's pull would be dedup-suppressed, and its audio (already READ off the device,
# which auto-deletes) would be silently LOST. Namespacing the key by device makes the dedup set
# device-scoped, so cross-device same-second files never collide. Task 22's claim flow supplies
# the real persistent device_id; until then callers pass the "default" single-device sentinel.
_OFFLINE_UUID_PREFIX = "offline-"

# Per-round pacing cap (FR-56 non-starvability, STRUCTURAL). The injected ``throttle`` is meant
# to yield a BOUNDED slice of BLE airtime and RETURN, but it is a seam the daemon wires up, and
# a mis-wired throttle that awaited a capture-end signal would stall the drain forever -- the
# exact 2026-07-14 device-fill incident, reintroduced through the one surviving seam. So the
# await is bounded by this cap: if the throttle does not return within it, the drain LOGS and
# PROCEEDS (it never stops). This makes non-starvability structural, not merely conventional --
# it holds even against a broken throttle, not only a well-behaved one.
THROTTLE_CAP_S = 3.0

# A projection may change after its media has been validated but before its writer lock is taken.
# Four attempts tolerate ordinary contention without allowing a broken writer to livelock the
# drain. The short exponential backoff gives the competing projection a chance to settle while all
# filesystem validation remains outside SQLite's writer lock.
_OFFLINE_PROJECTION_MAX_ATTEMPTS = 4
_OFFLINE_PROJECTION_RETRY_BASE_S = 0.01

# READ stalls in a row, with no READ returning a whole file between them, that end a drain run as
# a stall always did before 2026-10-14. Each stall below the bound holds its file, so the first
# three are on different files. One stall is the stuck-file case the drain now steps past. Two
# could still be two files, for example one hit during the pendant's start-up scan. Three files
# going silent one after another is the link or the pendant's storage worker, not the files:
# carrying on would spend at least 10 s per file and hold back good files for the rest of the
# connection on the strength of a fault that is not theirs. The count carries across runs on one
# connection and the stall that ends a run holds nothing, so past the bound each later run's one
# stall is on the newest file not held: the same file again while the fault lasts.
MAX_STALLS_IN_A_ROW = 3

MediaDir = Path
NowFn = Callable[[], datetime]


def _offline_uuid(device_id: str, file_ts: int) -> str:
    return f"{_OFFLINE_UUID_PREFIX}{device_id}-{file_ts}"


def _validate_offline_media(media_path: Path, expected_frame_count: int) -> bool:
    """True iff ``media_path`` is a COMPLETE, durable offline container for ``expected_frame_count``.

    Existence is NOT completeness (durability re-gate): a zero-byte or truncated legacy container
    passes ``is_file()`` yet holds no recoverable audio, so an existence-only dedup no-op would then
    let drain/reconcile DELETE the valid staged copy that could still repair it -- destroying the
    last good bytes. This parses the container header and counts its frames, requiring an EXACT
    match against the segment row's frame_count (a truncated file yields fewer, an over-long one
    more), then fsyncs the verified container AND its directory so the media that will suppress the
    recovery copy is itself durable first. Any missing / zero-byte / unparseable / short / over-long
    container returns False, routing publish_file to REPAIR from the staged frames instead of
    no-op-and-deleting them.
    """
    try:
        with open(media_path, "rb") as fh:
            read_header(fh)  # raises ValueError/struct.error on a non-container or zero-byte file
            actual = 0
            while True:
                length_bytes = fh.read(2)
                if len(length_bytes) < 2:
                    break
                (length,) = struct.unpack("<H", length_bytes)
                if len(fh.read(length)) < length:
                    break  # truncated tail (crash mid-write): stop before counting a partial frame
                actual += 1
    except (OSError, ValueError, struct.error):
        return False
    if actual != expected_frame_count:
        return False
    # The verified-complete container must itself be durable before it may suppress the recovery
    # staging: fsync the media file AND its parent directory entry.
    try:
        media_fd = os.open(media_path, os.O_RDONLY)
        try:
            os.fsync(media_fd)
        finally:
            os.close(media_fd)
        # RAISE: this validation is what authorises deleting the recovery staging, so an
        # unprovable entry must not read as "durable". The except below converts that into
        # "not complete", which is the safe direction -- the drain re-publishes rather than
        # discarding its last copy.
        fsync_directory(media_path.parent, on_unsupported=Unsupported.RAISE)
    except (OSError, DirectorySyncUnsupported):
        return False
    return True


@dataclass(frozen=True)
class _OfflineSegmentRow:
    segment_id: int
    seq: int
    source: str
    media_path: Optional[str]
    media_format: Optional[str]
    start_reason: str
    frame_count: int


@dataclass(frozen=True)
class _OfflineProjectionState:
    session_kind: str
    segments: tuple[_OfflineSegmentRow, ...]


@dataclass(frozen=True)
class _LockedOfflineProjection:
    """A validated projection snapshot whose matching state is writer-locked."""

    session_id: Optional[int]
    complete: bool


def _offline_projection_state(
    conn: sqlite3.Connection, file_uuid: str,
) -> tuple[Optional[int], Optional[_OfflineProjectionState]]:
    """Return a cheap structural snapshot for one deterministic offline projection.

    A UUID row alone is NOT a committed dedup result: the autocommit implementation used to
    strand exactly that row when a crash landed before the segment INSERT. The returned snapshot
    contains every column that determines structural completeness, but performs NO media IO. It is
    therefore safe to re-read under BEGIN IMMEDIATE as a compare-and-swap token after the matching
    media was validated outside the writer lock.
    """
    session = conn.execute(
        "SELECT id, kind FROM sessions WHERE uuid=?", (file_uuid,)
    ).fetchone()
    if session is None:
        return None, None
    session_id = int(session["id"])
    session_kind = str(session["kind"])
    rows = conn.execute(
        "SELECT id, seq, source, media_path, media_format, start_reason, frame_count "
        "FROM segments WHERE session_id=? ORDER BY seq, id",
        (session_id,),
    ).fetchall()
    segments = tuple(
        _OfflineSegmentRow(
            segment_id=int(row["id"]),
            seq=int(row["seq"]),
            source=str(row["source"]),
            media_path=(None if row["media_path"] is None else str(row["media_path"])),
            media_format=(
                None if row["media_format"] is None else str(row["media_format"])
            ),
            start_reason=str(row["start_reason"]),
            frame_count=int(row["frame_count"]),
        )
        for row in rows
    )
    return session_id, _OfflineProjectionState(
        session_kind=session_kind,
        segments=segments,
    )


# Segment statuses in which the drained container has legitimately been RELEASED and may
# therefore be absent from disk. FR-38 deletes it after the transcribed commit; the FR-9 junk
# gate moves it into quarantine; a discarded segment's audio is gone by definition. In every
# OTHER status the container must still be there -- 'captured'/'transcribing' because the FR-25
# delete is gated on a commit that has not happened yet, 'failed' because FR-39 retains a failed
# segment's audio indefinitely for retry -- so an absent container in those states is real
# corruption and must still route to repair rather than read as a dedup success.
_AUDIO_RELEASED_STATUSES = frozenset({"transcribed", "discarded", "gated"})


def _offline_audio_released(
    conn: sqlite3.Connection, session_id: Optional[int]
) -> bool:
    """True iff this projection's segment has legitimately released its container.

    Dedup completeness asks "was this file_ts durably committed?". Media validation answers a
    DIFFERENT question, "is the staged audio still recoverable?". The two coincided only while
    drained containers were retained forever. Once FR-38 deletes the container after the
    transcribed commit, a media-only check silently drops that file_ts out of
    ``synced_file_ts_set`` -- and because a device READ does not always remove the device's own
    copy (FR-5 keeps the active file, observed live on 2026-07-25), the next drain re-pulls the
    same recording, finds an "incomplete" projection, rolls the segment back to 'captured' and
    publishes the same conversation a second time.

    Reading the segment's status answers the dedup question directly, and it does not regress:
    ``reclaim_transcribing`` only reverts 'transcribing', a status whose container is still on
    disk by the FR-25 gate, so a projection never goes from released back to un-released.
    """
    if session_id is None:
        return False
    row = conn.execute(
        "SELECT status FROM segments WHERE session_id=? ORDER BY seq, id LIMIT 1",
        (session_id,),
    ).fetchone()
    if row is None:
        return False
    if str(row["status"]) in _AUDIO_RELEASED_STATUSES:
        return True
    if str(row["status"]) == "failed":
        # User-approved Trash is also a durable release. The plan commits before
        # the move, so reconnect cannot re-pull an explicitly disposed recording
        # even if the app stopped between the move and the final metadata commit.
        from ... import review
        state = conn.execute("SELECT status FROM sessions WHERE id=?", (session_id,)).fetchone()
        data = review.metadata(conn, session_id)
        return bool(state and state[0] in ("published", "failed")
                    and (data.get("trash_plan") is not None or data.get("trashed_at")))
    return False


def _offline_media_durable(state: Optional[_OfflineProjectionState]) -> bool:
    """Whether this projection's container is present and complete on disk.

    Split out from ``_offline_projection_complete`` because this is the half that does file IO
    (parse + fsync), so a caller that will take the SQLite writer lock MUST run it BEFORE
    BEGIN IMMEDIATE. The status half is a cheap indexed read and runs inside the lock instead.
    """
    if state is None or len(state.segments) != 1:
        return False
    segment = state.segments[0]
    if not segment.media_path:
        return False
    return _validate_offline_media(Path(segment.media_path), segment.frame_count)


def _offline_projection_complete(
    state: Optional[_OfflineProjectionState],
    *,
    media_durable: bool,
    audio_released: bool,
) -> bool:
    """Whether this snapshot is a committed dedup result.

    Structure is necessary in every case: a UUID row alone, or a segment that is not the single
    terminal offline segment this projection owns, is never a dedup success. What varies is the
    evidence that the AUDIO was handled. Either the container is still on disk and complete
    (``media_durable`` -- the pre-FR-38 case, and the only evidence available before the segment
    is transcribed), or the segment's status proves the pipeline consumed it (``audio_released``).
    Requiring the container alone would re-publish every already-transcribed recording whose
    device copy survived the read; requiring neither would let a zero-byte or truncated legacy
    container suppress recovery and destroy the last good staged copy.

    Session/segment statuses stay out of the CAS snapshot itself: FR-56 makes drain and
    transcription concurrent, so a status advancing mid-validation must not invalidate the
    token and thrash the retry loop. ``audio_released`` is therefore passed in by a caller that
    read it under the writer lock, where it is authoritative.
    """
    if state is None:
        return False
    if len(state.segments) != 1:
        return False
    segment = state.segments[0]
    return bool(
        state.session_kind == "offline"
        and segment.seq == 0
        and segment.source == "omi_offline"
        and segment.media_format == "omiopus"
        and segment.start_reason == "offline_drain"
        and bool(segment.media_path)
        and (media_durable or audio_released)
    )


@contextmanager
def _locked_offline_projection(
    conn: sqlite3.Connection,
    file_uuid: str,
) -> Iterator[_LockedOfflineProjection]:
    """Yield a media-validated projection while its matching snapshot is writer-locked.

    Media validation runs before ``BEGIN IMMEDIATE``. If the locked snapshot no longer matches,
    the canonical transaction helper releases the lock and this helper retries with backoff. A
    caller can therefore trust ``complete`` for the entire yielded transaction without owning the
    compare/retry/rollback machinery itself.
    """
    for attempt in range(1, _OFFLINE_PROJECTION_MAX_ATTEMPTS + 1):
        observed_session_id, observed_state = _offline_projection_state(conn, file_uuid)
        # Media validation parses and fsyncs the container, so it stays OUTSIDE the writer lock.
        media_durable = _offline_media_durable(observed_state)

        with immediate_transaction(conn):
            session_id, locked_state = _offline_projection_state(conn, file_uuid)
            if (session_id, locked_state) == (observed_session_id, observed_state):
                # The status read is one indexed lookup, so it runs INSIDE the lock where it is
                # authoritative, rather than joining the CAS token: a concurrent transcribe
                # advancing the status would otherwise invalidate the snapshot every time and
                # thrash this retry loop into its RuntimeError (FR-56 runs drain and
                # transcription concurrently by design).
                complete = _offline_projection_complete(
                    locked_state,
                    media_durable=media_durable,
                    audio_released=_offline_audio_released(conn, session_id),
                )
                yield _LockedOfflineProjection(
                    session_id=session_id,
                    complete=complete,
                )
                return

        if attempt < _OFFLINE_PROJECTION_MAX_ATTEMPTS:
            delay_s = _OFFLINE_PROJECTION_RETRY_BASE_S * (2 ** (attempt - 1))
            log.warning(
                "offline projection %s changed during validation; retrying CAS "
                "(attempt %d/%d) in %.3fs",
                file_uuid,
                attempt + 1,
                _OFFLINE_PROJECTION_MAX_ATTEMPTS,
                delay_s,
            )
            time.sleep(delay_s)

    raise RuntimeError(
        f"offline projection {file_uuid} did not settle after "
        f"{_OFFLINE_PROJECTION_MAX_ATTEMPTS} attempts"
    )


def _build_offline_media(
    tmp_path: Path, codec_id: int, frame_ms: int, opus_frames: list[bytes],
) -> int:
    """Encode + fsync one offline container at a durable TEMP path; return its frame count.

    The frame-encoding IO happens HERE, OUTSIDE any sqlite writer lock (Finding 4: a large or
    stalled encode must never block other writers past the busy timeout). The caller later performs
    a short same-directory ``os.replace`` of this temp into the final media path INSIDE its BEGIN
    IMMEDIATE, so what runs under the lock is an atomic rename, not the encode. On any error the
    half-written temp is removed so it can never be mistaken for a finished container.
    """
    writer = OpusContainerWriter(tmp_path, codec_id=codec_id, frame_ms=frame_ms)
    try:
        for frame in opus_frames:
            writer.add_frame(frame)
        writer.close()
        with open(tmp_path, "rb") as fh:
            os.fsync(fh.fileno())
    except BaseException:
        writer.close()
        tmp_path.unlink(missing_ok=True)
        raise
    return writer.frame_count


def synced_file_ts_set(conn: sqlite3.Connection, device_id: str = "default") -> set[int]:
    """The file timestamps already published as offline sessions FOR ``device_id`` (dedup set).

    Derived from the store itself: every offline session's uuid is ``offline-<device_id>-<file_ts>``,
    but a timestamp enters this set only when its session + owning segment form a structurally
    complete projection whose audio is accounted for -- either the container is still durable on
    disk, or the segment's status proves the pipeline consumed it (see
    ``_offline_projection_complete``). This is not a separate ledger that could drift, and a
    pre-fix session-only crash orphan cannot falsely suppress recovery. The scan is DEVICE-SCOPED:
    one device's dedup set never suppresses another device's identical file_ts (the multi-device
    data-loss guard). A device READ usually removes the device's copy, but not always -- FR-5
    keeps the active file -- so this is what stops a survivor or reappearing file, or a re-run,
    from double-publishing without declaring incomplete work done.
    """
    prefix = f"{_OFFLINE_UUID_PREFIX}{device_id}-"
    # LIKE IS A PATTERN, AND device_id IS DATA. `%` and `_` in a device id are wildcards
    # here, and `_` is the dangerous one because it matches exactly ONE character: a device
    # `dev_` LIKE-matches `offline-devX-<file_ts>`, and since both prefixes are the same
    # length the slice below then parses the FOREIGN timestamp cleanly. The existing
    # non-integer-tail defence catches a proper-prefix collision ("dev" vs "dev-2") and
    # cannot catch this one. Escape the pattern metacharacters and declare the escape.
    escaped = device_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute(
        "SELECT uuid FROM sessions WHERE kind='offline' AND uuid LIKE ? ESCAPE '\\'",
        (f"{_OFFLINE_UUID_PREFIX}{escaped}-%",),
    ).fetchall()
    out: set[int] = set()
    for r in rows:
        u = r["uuid"] if isinstance(r, sqlite3.Row) else r[0]
        # Belt and braces on a set that now gates a DESTRUCTIVE action (reconcile removes a
        # stranded marker on the strength of it). Re-check the prefix literally in Python,
        # so a future change to the pattern above cannot silently widen this set again.
        if not str(u).startswith(prefix):
            continue
        # A UUID-only session is a pre-fix crash orphan, not a dedup commit. Keep it out of the
        # synced set so a surviving device file is still drainable; publish_file will roll the
        # incomplete projection forward when it receives the recovered frames.
        session_id, state = _offline_projection_state(conn, u)
        if not _offline_projection_complete(
            state,
            media_durable=_offline_media_durable(state),
            audio_released=_offline_audio_released(conn, session_id),
        ):
            continue
        try:
            # Strip THIS device's exact prefix and parse the trailing file_ts. A uuid from a
            # different device whose id shares this one as a proper prefix (e.g. "dev" vs
            # "dev-2") LIKE-matches but leaves a non-integer tail, so int() rejects it -- no
            # cross-device leakage into this device's dedup set.
            out.add(int(u[len(prefix):]))
        except (ValueError, TypeError):
            continue  # a malformed or foreign-device offline uuid is ignored, never crashes
    return out


def publish_file(
    conn: sqlite3.Connection,
    media_dir: MediaDir,
    device_info,
    opus_frames: list[bytes],
    file_ts: int,
    *,
    device_id: str = "default",
    now_fn: NowFn = _default_now,
    truncation_note: Optional[str] = None,
) -> Optional[int]:
    """Publish one recovered device file as a COMPLETE offline session (FR-56).

    ``truncation_note`` is the ONE exception to "complete", and exists solely for the FR-60
    operator recovery: it stamps ``segments.incomplete_reason``, which both renders in the
    transcript and sets ``sessions.partial``, so the recording's shortness is legible to a
    human AND to every machine reader of the completeness flag. It is written INSIDE the same transaction as the row rather
    than by a follow-up UPDATE, because a crash between the two would dedup on re-run and
    the session would publish forever claiming a completeness it does not have. The
    automatic drain never passes it, so the ordinary path is unchanged.

    Returns the new session id, or None if this (device_id, file_ts) was already published
    (dedup no-op). The recovered Opus frames are written losslessly to
    ``<media_dir>/offline-<device_id>-<file_ts>.omiopus`` (no re-encode: the frames already
    ARE Opus), and a (session, segment) pair is inserted in its terminal state:
      - sessions: kind='offline', status='ended', started_at = the device file time.
      - segments: source='omi_offline', status='captured', start_reason='offline_drain'.

    ``device_id`` namespaces the dedup key so two devices that stamp a file in the same
    epoch-second do not collide (multi-device data-loss guard); "default" is the single-device
    sentinel until task 22's claim flow supplies the persistent identifier.

    The rows are written directly to their final state and never occupy the 'open'/'recording'
    slots, so this is safe to run while a live session is capturing (the incident fix).
    """
    file_uuid = _offline_uuid(device_id, file_ts)

    # codec_id comes from the Connected DeviceInfo (the frames are that codec). Default to
    # opus-fs320 (21), the verified Omi CV1 codec, only if a caller passes a bare stub.
    codec_id = int(getattr(device_info, "codec_id", None) or 21)
    frame_ms = capture_protocol.FRAME_MS

    media_dir = Path(media_dir)
    makedirs_durable(media_dir)  # Finding 3: fsync new parents so the media dir entry is durable
    media_path = media_dir / f"{file_uuid}{SUFFIX}"

    started_at = datetime.fromtimestamp(file_ts).astimezone()  # device file time == session start
    now = now_fn()
    started_iso = started_at.isoformat()
    now_iso = now.isoformat()

    # INVARIANT (load-bearing): an offline segment is inserted in its TERMINAL state,
    # status='captured', and MUST NEVER be 'recording'. The 'recording' state is owned
    # exclusively by the live capture path, which holds it under the one_recording
    # partial-unique index. If a future refactor routed an omi_offline segment through
    # start_segment (which writes status='recording'), it would contend for that single
    # live slot and collide with a concurrent live capture -- reintroducing exactly the
    # contention this non-starvable, terminal-insert design exists to avoid. The assert
    # binds that here so the invariant fails loudly at the write, not silently downstream.
    offline_segment_status = "captured"
    assert offline_segment_status != "recording", (
        "omi_offline segments must be inserted TERMINAL (status='captured'); routing them "
        "through the live 'recording' slot collides on the one_recording index (FR-56)"
    )

    # ENCODE OUTSIDE THE WRITER LOCK (Finding 4). Build + fsync the media container to a durable,
    # UNIQUE temp path BEFORE taking BEGIN IMMEDIATE, so the frame-encoding IO never blocks other
    # writers past the busy timeout. Only the atomic same-directory os.replace of this temp into
    # media_path runs under the lock below. The temp name is unique (pid + uuid4) so a retry or a
    # concurrent publisher never collides on a shared .tmp. frame_count is known here and drives the
    # segment/duration columns written inside the transaction.
    tmp_media = media_path.with_name(f".{media_path.name}.{os.getpid()}.{_uuid.uuid4().hex}.tmp")
    frame_count = _build_offline_media(tmp_media, codec_id, frame_ms, opus_frames)
    duration_s = frame_count * frame_ms / 1000.0
    ended_iso = (started_at + timedelta(seconds=duration_s)).isoformat()

    # SHORT ATOMIC DEDUP-OR-REPAIR transaction. The store connection is autocommit
    # (isolation_level=None), so sequential INSERTs do NOT form a transaction by themselves. BEGIN
    # IMMEDIATE takes the write lock before the UUID recheck (CAS) and holds it only across the
    # session + segment pair and the cheap media rename -- NOT the encode or existing-media
    # validation. Before taking the lock, validate a cheap structural snapshot's media; after taking
    # it, re-read only that snapshot. The bounded helper releases the lock and retries validation
    # unlocked on a mismatch, so the final dedup decision has CAS semantics without holding SQLite
    # across container IO. A crash/error between the INSERTs still rolls BOTH back. A UUID row alone
    # is never a dedup success: only a structurally identical snapshot with VALIDATED durable media
    # is complete. Any legacy session-only, missing-media, or truncated-media projection is rolled
    # forward here.
    repaired = False
    published_session_id: Optional[int] = None
    try:
        with _locked_offline_projection(conn, file_uuid) as projection:
            if projection.complete:
                log.info("file_ts %d already published (uuid %s); verified dedup no-op",
                         file_ts, file_uuid)
                return None

            session_id = projection.session_id
            repaired = session_id is not None

            if session_id is None:
                try:
                    cur = conn.execute(
                        "INSERT INTO sessions "
                        "(uuid, kind, status, live_state, started_at, ended_at, created_at, "
                        " updated_at) VALUES (?,?,?,?,?,?,?,?)",
                        (file_uuid, "offline", "ended", None,
                         started_iso, ended_iso, now_iso, now_iso),
                    )
                except sqlite3.IntegrityError:
                    # Finding 5 (defense-in-depth the Codex arm removed): losing a race on the
                    # sessions.uuid UNIQUE index -- a concurrent publisher committed this
                    # deterministic uuid between our locked precheck and this INSERT -- is a benign
                    # dedup no-op, not a failure. Leave the empty transaction normally and report
                    # no-op. Single-writer today makes this unreachable under BEGIN IMMEDIATE; it
                    # is kept as a backstop so a future concurrent drain degrades to a clean dedup.
                    log.info("uuid %s lost an INSERT race on the unique index; clean dedup no-op",
                             file_uuid)
                    return None
                session_id = int(cur.lastrowid)
            else:
                # A pre-fix crash may have autocommitted the deterministic session before its
                # segment. Preserve user-owned fields while restoring the terminal offline columns.
                conn.execute(
                    "UPDATE sessions SET kind='offline', status='ended', live_state=NULL, "
                    "started_at=?, ended_at=?, updated_at=? WHERE id=?",
                    (started_iso, ended_iso, now_iso, session_id),
                )

            segments = conn.execute(
                "SELECT id FROM segments WHERE session_id=? ORDER BY seq", (session_id,)
            ).fetchall()
            segment_values = (
                0, "omi_offline", getattr(device_info, "name", None), offline_segment_status,
                started_iso, ended_iso, duration_s, frame_count, str(media_path), "omiopus",
                "offline_drain", "session_end", truncation_note,
            )
            if not segments:
                conn.execute(
                    "INSERT INTO segments "
                    "(session_id, seq, source, source_detail, status, started_at, ended_at, "
                    " duration_s, frame_count, media_path, media_format, start_reason, end_reason, "
                    " incomplete_reason) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (session_id, *segment_values),
                )
            elif len(segments) == 1:
                # Missing/truncated media or an incomplete legacy segment is safe to roll forward
                # because this deterministic offline session owns exactly one segment by invariant.
                conn.execute(
                    "UPDATE segments SET seq=?, source=?, source_detail=?, status=?, started_at=?, "
                    "ended_at=?, duration_s=?, frame_count=?, media_path=?, media_format=?, "
                    "start_reason=?, end_reason=?, incomplete_reason=? WHERE id=?",
                    (*segment_values, int(segments[0][0])),
                )
                repaired = True
            else:
                # Never guess through a structurally corrupt projection. Raising keeps the durable
                # pending marker/staging material for a later human-assisted repair.
                raise RuntimeError(
                    f"offline session {session_id} has {len(segments)} segments; refusing repair"
                )

            # Install the pre-encoded media with a SHORT same-directory atomic rename INSIDE the
            # transaction (Finding 4), then fsync the directory so the new entry is durable, then
            # COMMIT. The session + segment INSERTs stay atomic (the sacred invariant); only the
            # cheap rename joins them under the lock -- the encode already happened above, unlocked.
            os.replace(tmp_media, media_path)
            # RAISE: the committed row asserts a durable media container, and the drain
            # deletes the device copy on that assertion. Failing here rolls the whole
            # transaction back, which is correct -- better no projection than a projection
            # that claims durability the platform never provided.
            fsync_directory(media_path.parent, on_unsupported=Unsupported.RAISE)
            # Freeze THIS connect's RTC observation against THIS file, inside the same
            # transaction, so FR-57 later classifies from evidence bound to the drain
            # that produced the file rather than from whatever connect happened last.
            rtc_evidence.write_evidence(conn, file_uuid, device_id)
            published_session_id = session_id
    finally:
        # Cleaned on a dedup no-op, a lost-race no-op, an error, or a success (already renamed away).
        tmp_media.unlink(missing_ok=True)

    assert published_session_id is not None
    action = "repaired" if repaired else "published"
    log.info("%s offline file_ts=%d as session %d (%d frames, %.1fs)",
             action, file_ts, published_session_id, frame_count, duration_s)
    return published_session_id


@dataclass
class DrainSummary:
    files_pulled: int = 0
    files_published: int = 0
    files_deferred: int = 0
    files_skipped_dedup: int = 0
    frames_ok_total: int = 0
    frames_bad_total: int = 0
    bytes_total: int = 0
    kbps_avg: float = 0.0
    # "no-progress": no file is left to READ on this run: each listed file is already synced,
    #   stranded, the open file waiting to close (FR-5), listed at 0 bytes, or held after a stall.
    # "empty": device reports no stored files. "stalled": the MAX_STALLS_IN_A_ROW-th READ
    #   stall in a row on this connection, or a READ stall during an explicit cancel.
    # "incomplete": a pull ended short of the listed size (RD-6); nothing was published or
    #   dedup-marked, so the file is retried on the next drain.
    # "cancelled": should_continue() asked us to stop between files (an explicit sync_cancel).
    #   NOTE: there is NO capture-pause reason. V1 had a "paused" reason that stopped the drain
    #   for a live/intended capture; that was the STARVATION path and is DELETED. A live capture
    #   never stops this drain (FR-56); only an explicit cancel does.
    # "not-ready": a READ was answered STORAGE_NOT_READY (ReadNotReadyError); nothing was
    #   published or dedup-marked, and the caller waits before the next READ. A LIST answered
    #   STORAGE_NOT_READY still propagates as StorageNotReadyError instead.
    stopped_reason: str = ""


@dataclass
class StalledReads:
    """READ stalls on one connection; the owner replaces it on each new connection.

    ``held`` is every file_ts whose READ stalled without ending the run: the drain sends it no
    further READ on this connection. ``in_a_row`` counts stalls since the last READ that returned
    a whole file; a READ refused STORAGE_NOT_READY or cut short leaves it as it is, and a stall
    under a cancel is not counted. At ``MAX_STALLS_IN_A_ROW`` a stall ends the run and holds
    nothing.
    """

    held: set[int] = field(default_factory=set)
    in_a_row: int = 0


async def drain(
    storage_sync,
    conn: sqlite3.Connection,
    media_dir: MediaDir,
    device_info,
    *,
    stalled_reads: StalledReads,
    on_file_done=None,
    on_file_start=None,
    deferred_files: Optional[dict] = None,
    should_continue: Optional[Callable[[], bool]] = None,
    throttle: Optional[Callable[[], Awaitable[None]]] = None,
    device_id: str = "default",
    now_fn: NowFn = _default_now,
) -> DrainSummary:
    """Drain every pullable stored file into published offline sessions (FR-4, FR-5, FR-56).

    Each round: LIST, pick the NEWEST file whose file_ts is neither already synced nor
    already pulled this run, pull it, then CONFIRM the pull before publishing. Files already
    in the dedup set are skipped WITHOUT a pull, and so are files listed at 0 bytes, which the
    firmware can never send. The loop stops when no fresh file remains.
    (This said LARGEST until 2026-07-29, 109 lines above the ``min()`` that contradicted it;
    the selection rationale lives at that call site.)

    CLOSURE IS THE DEDUP COMMIT POINT (Fix 1, the incident-class data-loss guard). A completed
    READ of a CLOSED file auto-deletes it on the device; the ACTIVE, still-growing file is NOT
    auto-deleted (FR-5) and survives the READ. After each pull we re-LIST (reusing that listing
    as the next round's input, so it costs no extra round) to see which happened:
      - file CONFIRMED REMOVED -> it was closed; publish its FULL, final content and dedup-mark it.
      - file STILL PRESENT -> it was the active file; DISCARD the partial snapshot, do NOT publish
        and do NOT dedup-mark it. It is re-pulled with its complete content on a later drain once
        it has closed. The old code published + dedup-keyed the active file from a partial snapshot,
        so its later audio was lost and the file was never deleted (which re-filled the flash --
        the 2026-07-14 incident). Never publish a partial snapshot of the active file.

    The confirmation LIST is only trusted when it is AUTHORITATIVE (re-gate fix). ``list_files``
    now RAISES the typed retryable ``ListError`` (and ``PullStalledError`` on a LIST stall) on any
    non-OK / non-authoritative reply, instead of flattening an error into an empty list. So an
    absent file_ts in the confirmation listing means the device genuinely deleted the file (closed),
    never "the LIST errored". If the confirmation LIST raises, it propagates out of drain WITHOUT
    publishing, WITHOUT dedup-marking, and WITHOUT deleting the staged partial (the file_ts stays
    retryable and the orchestrator clears _draining), so a LIST error can never be read as deletion.

    ``device_id`` scopes the dedup set and the published uuids to one device so a multi-device
    fleet cannot collide on a shared epoch-second file_ts (defaults to the "default" sentinel).

    ``throttle``, when given, is AWAITED once at the top of every round. It is the
    live-priority pacing seam: when a live capture is active the orchestrator's throttle
    yields a BOUNDED slice of BLE airtime to the audio stream before the next pull; when
    idle it returns immediately so the drain runs at full speed. CRITICAL (the incident
    fix): the throttle is meant to apply a bounded delay and RETURN, never awaiting a
    capture-end signal. But that contract is CONVENTION, and a mis-wired throttle is the one
    surviving seam that could re-stall the drain. So the await is BOUNDED by ``THROTTLE_CAP_S``
    (asyncio.wait_for): if the throttle does not return in time, the drain LOGS and PROCEEDS.
    A live capture can slow the drain but can NEVER stall it -- non-starvability is structural
    here, not merely trusted.

    NOTE (deferred to task 26): throttle granularity is per-FILE (per round), not per-block.
    A single very large file still pulls in one uninterrupted burst without ceding airtime
    mid-file. Per-block pacing waits on task 26's live-GATT airtime findings; do not add it here.

    ``should_continue``, when given, is polled between files. A False return stops the run
    cleanly with stopped_reason="cancelled" -- used ONLY for an explicit sync_cancel. Unlike
    V1, it is NOT consulted for capture state (a live capture never stops the drain).

    ``deferred_files`` optionally remembers the authoritative listing after an open-file
    READ. Reusing it suppresses identical downloads, never publication safety checks.
    The owner MUST replace it on each connection: offline writing or a reboot can change
    a file without trustworthy timestamp/size evidence. Any listing change also retries.

    A READ stall (PullStalledError from pull_file) holds that file back for the rest of the
    connection and the run goes on after a fresh LIST, so one stuck file cannot starve the rest.
    ``stalled_reads`` carries the held files and the stall count across runs. It is required,
    with no default (DRNTN-2): a fresh one per run would READ a held file again on the same
    connection. The owner MUST replace it on each connection, like ``deferred_files``. The
    ``MAX_STALLS_IN_A_ROW``-th stall in a row, or a stall during an explicit cancel, ends the
    run (stopped_reason="stalled") without holding its file.
    A READ answered STORAGE_NOT_READY ends the run with stopped_reason="not-ready"; the caller
    owns the wait before the next READ.
    StorageNotReadyError PROPAGATES to the caller, which owns the boot-GC backoff decision.
    ListError / a LIST-stall PullStalledError raised by a LIST (initial or confirmation) PROPAGATES
    too: nothing is published or dedup-marked and any staged partial is kept, so the file is retried.
    """
    summary = DrainSummary()
    kbps_samples: list[float] = []
    skipped_ts: set[int] = set()
    attempted_ts: set[int] = set()
    deferred_ts: set[int] = set()
    # Connection-scoped optimization only. Never a publication/dedup authority:
    # the device retains these files, and any listing change permits another READ.
    if deferred_files is None:
        deferred_files = {}
    files = None               # carried listing; None forces a fresh LIST this round

    while True:
        # Live-priority pacing FIRST, so a large backlog cedes airtime to audio between files
        # without ever waiting for capture to end (non-starvable). The await is BOUNDED: a
        # mis-wired throttle that never returns is capped at THROTTLE_CAP_S, then we log and
        # PROCEED with the drain (never stop). This is the structural non-starvability guard --
        # the drain cannot be starved even by a broken throttle, only a well-behaved one.
        if throttle is not None:
            try:
                await asyncio.wait_for(throttle(), timeout=THROTTLE_CAP_S)
            except asyncio.TimeoutError:
                log.warning(
                    "throttle did not return within %.1fs; proceeding with drain "
                    "(non-starvable: a stuck throttle can never stall the drain)",
                    THROTTLE_CAP_S,
                )
        if should_continue is not None and not should_continue():
            summary.stopped_reason = "cancelled"  # explicit sync_cancel only, never capture
            break
        if files is None:
            files = await storage_sync.list_files()  # StorageNotReadyError propagates by design
        if not files:
            deferred_files.clear()
            summary.stopped_reason = "empty"
            break

        synced = synced_file_ts_set(conn, device_id)
        # Recomputed every round, like `synced`: a pull earlier in THIS run can strand, and
        # a stranded file_ts must not then be re-selected and truncated (FR-60 obligation 4).
        # A sync with no staging directory cannot have stranded anything, so an empty set
        # is the correct answer rather than a swallowed error. Production StorageSync always
        # has a real path; only a non-staging test double reaches the None branch.
        stranded_ts = (
            {item.file_ts
             for item in list_stranded(storage_sync.staging_dir, device_id=device_id)}
            if getattr(storage_sync, "staging_dir", None) is not None
            else set()
        )
        signature = tuple(sorted((f.file_ts, f.size) for f in files))
        present = {f.file_ts for f in files}
        for ts in list(deferred_files):
            if ts not in present:
                del deferred_files[ts]
        candidates = []
        for f in files:
            if f.file_ts in synced:
                skipped_ts.add(f.file_ts)          # already published; never re-pull
            elif f.file_ts in stranded_ts:
                # FR-60 obligation 4. A stranded pull is in NEITHER `synced` (it was never
                # published) nor `attempted_ts` (it stranded on an earlier run), so without
                # this it is an ordinary candidate -- and pulling it truncates the staging
                # file that holds its only surviving copy. Recomputed each round because a
                # pull earlier in THIS run can strand and must not then be re-selected.
                skipped_ts.add(f.file_ts)
            elif deferred_files.get(f.file_ts) == signature:
                # Authoritative LIST is unchanged since this file survived a full READ.
                # Keep waiting without downloading/discarding the same snapshot again.
                deferred_ts.add(f.file_ts)
                continue
            elif f.file_ts in attempted_ts:
                # Pulled this run and it reappeared: either the active/undeletable file (FR-5)
                # or a survivor we already deferred. Never re-pull within a run.
                continue
            elif f.size == 0:
                # NEVER READ A FILE LISTED AT 0 BYTES (2026-10-14 livelock). Firmware 3.0.19 sizes
                # a READ from the same cache the LIST reports (storage.c:360-364), so it sends no
                # data and no end byte for this file (storage.c:677) and the READ can only stall.
                # It is the file the pendant is recording into, or one its start-up clean-up
                # removes; either way it is left untouched, with no READ and no DELETE.
                log.debug("leaving file_ts %d on the device: listed at 0 bytes", f.file_ts)
                continue
            elif f.file_ts in stalled_reads.held:
                continue                           # its READ stalled on this connection
            else:
                candidates.append(f)

        if not candidates:
            summary.stopped_reason = "no-progress"  # nothing left to READ (see DrainSummary)
            break

        # NEWEST FIRST, and the order is load-bearing. Owner decision 2026-07-29, taken over
        # both of its predecessors; the history matters because each of the three was chosen
        # against a different question and only this one answers the question that binds.
        #
        # 1. `max(..., key=size)`, from the 2026-07-06 spike, was never a byte-throughput
        #    rule -- it was a VALUE rule, and the spike says so in words: "largest first =
        #    likely the meetings", "meetings are the big ones". L2 is the converse: small
        #    files are ambient junk that transcribes to Whisper hallucinations.
        # 2. `min(..., key=size)` (15a16ce, earlier today) fixed the wrong axis correctly and
        #    then lost the point. Count binds, not bytes -- 30-min wall-clock rotation puts
        #    ~48 files/day on the device regardless of audio, so every pull relieves exactly
        #    ONE count whatever the file weighs, and an 8 MB file costs ~140 s per unit of
        #    relief against a 49 KB file's ~2 s. All true. But it argued against a bytes
        #    rationale NO SOURCE EVER STATED, never addressed the value one, and so inverted
        #    which recordings an interrupted drain rescues: 43 junk files pulled, both
        #    meetings left on the device. Interruption is the everyday case here (walking out
        #    of BLE range raises PullStalledError), so that is the normal outcome, not an edge.
        # 3. Recency satisfies BOTH, which is why L15 named it FIRST ("order by recency or by
        #    count-relief-per-second") and why nobody weighing only (2) noticed. Count relief
        #    per pull is 1 under every ordering, so recency gives up nothing on the binding
        #    axis; and the newest file is the meeting that just happened, so a drain cut short
        #    after one pull has rescued the recording most likely to matter.
        #
        # What recency genuinely costs: count relief per SECOND is worse than smallest-first,
        # because a recent file may be large. That is the real trade and it is accepted, on
        # the grounds that losing a meeting is worse than a slower approach to a wall the
        # pressure guard already escalates against.
        #
        # WHY `-f.size` IS THE TIEBREAK, NOT A SECOND CLOCK READ: `file_ts` comes from the
        # device, which has no hardware RTC (stored epoch plus uptime, never advanced while
        # running), so a reboot rewinds it and L16 measured it 29.19 h behind while being
        # monotonic, self-consistent and confidently wrong. `ensure_rtc` now corrects drift
        # over 120 s on every connect, so stamps written from here on are trustworthy -- but
        # files already on flash from before that fix are not, and cannot be fixed
        # retroactively. Ordering by `file_ts` is therefore right on current files and
        # arbitrary on stale ones; size descending breaks ties toward the meeting-shaped file,
        # which is the pre-15a16ce instinct preserved exactly where recency cannot speak.
        entry = max(candidates, key=lambda f: (f.file_ts, f.size))
        attempted_ts.add(entry.file_ts)
        marker_path = None
        if on_file_start is not None:
            on_file_start(entry)

        def mark_pull_intent(staging_path: Path) -> None:
            nonlocal marker_path
            # This callback runs inside StorageSync AFTER opening/truncating staging but BEFORE
            # issuing CMD_READ. Marker write + file fsync + directory fsync must all succeed or
            # the destructive device command is never sent.
            marker_path = write_pull_intent(
                staging_path, device_id=device_id, file_ts=entry.file_ts,
                expected_size_bytes=entry.size,
                # Recorded HERE, while the device is connected and has told us. Recovery
                # can be months later with the device in a drawer, and SUPPORTED_CODEC_IDS
                # is {20, 21}, so a guess writes a durable false label into the container.
                codec_id=getattr(device_info, "codec_id", None),
                now_fn=now_fn,
            )

        try:
            result = await storage_sync.pull_file(
                entry, device_id=device_id, before_read=mark_pull_intent)
        except PullStalledError as e:
            if should_continue is not None and not should_continue():
                # An explicit cancel's STOP ended this READ (pull_file ends it when the pendant
                # answers the STOP, or it stalls): the stall is not the file's, so it is neither
                # held back nor counted. The run ends as a stall always did.
                log.warning("drain aborted: %s", e)
                summary.stopped_reason = "stalled"
                break
            # ONE STALLED FILE MUST NOT BLOCK THE OTHERS (2026-10-14 livelock). Ending the run
            # here made the next run pick the same newest file and stall again, forever. The
            # file stays on the device (STOP sent, no end byte, no auto-delete) with its staging
            # copy and intent marker, which reconcile resolves at the next drain start.
            stalled_reads.in_a_row += 1
            if stalled_reads.in_a_row >= MAX_STALLS_IN_A_ROW:
                # The stall that ends the run holds nothing, as a stall never did before: the
                # fault is the link's, so the next run READs this newest un-held file again and
                # the drain goes on as soon as the fault clears.
                log.warning("drain aborted after %d stalls in a row, the last on file_ts %d: %s",
                            stalled_reads.in_a_row, entry.file_ts, e)
                summary.stopped_reason = "stalled"
                break
            # Below the bound the file is held: it gets no further READ on this connection.
            stalled_reads.held.add(entry.file_ts)
            log.warning("skipping file_ts %d for this connection: %s", entry.file_ts, e)
            # A FRESH LIST BEFORE THE NEXT READ. The firmware answers it in the same storage-
            # thread pass that consumes the STOP (storage.c:624-637, then 665-669), so the next
            # READ cannot arrive while that STOP is pending and have its length zeroed by it; and
            # the next READ's index then comes from a listing taken after the stall.
            files = None
            continue
        except ReadNotReadyError as e:
            # The pendant's SD worker is busy (its start-up scan), not this file: stop sending
            # READs and let the caller wait. Nothing is published or dedup-marked; the staging
            # copy and intent marker stay for reconcile, as for any PullIncompleteError.
            log.warning("drain paused: READ of file %d answered STORAGE_NOT_READY", e.file_ts)
            summary.stopped_reason = "not-ready"
            break
        except PullIncompleteError as e:
            # Short read / firmware error: break BEFORE counting/publishing/dedup-marking. The
            # file_ts stays out of the synced set so the full file is retried on a later drain (RD-6).
            log.error("drain aborted: %s", e)
            summary.stopped_reason = "incomplete"
            break

        summary.files_pulled += 1
        stalled_reads.in_a_row = 0

        # FINALIZE the pre-READ intent only after pull_file returns a completed staging path.
        # write_pending_marker first fsyncs those bytes, then atomically replaces + directory-fsyncs
        # the marker with its size/hash state. A crash anywhere after CMD_READ but before this
        # replace still leaves the durable INTENT, which reconcile resolves by authoritative device
        # presence; the destructive post-EOF/return/hash window can no longer strand unmarked bytes.
        if marker_path is not None:
            marker_path = write_pending_marker(
                result.staging_path, device_id=device_id,
                file_ts=result.file_ts, expected_size_bytes=entry.size,
                codec_id=getattr(device_info, "codec_id", None), now_fn=now_fn,
            )
        elif result.staging_path.exists():
            # A StorageSync-compatible implementation that ignored before_read would reopen the
            # original loss window. Fail before confirmation/publish and preserve staging rather
            # than pretending that an unmarked destructive pull is crash-safe.
            raise RuntimeError(
                f"pull of file {entry.file_ts} returned staging without installing intent"
            )

        # CLOSURE IS THE DEDUP COMMIT POINT (Fix 1). Re-LIST to learn whether the READ auto-deleted
        # the file (it was CLOSED) or it survived (the ACTIVE, still-growing file, FR-5). This
        # listing doubles as the next round's input, so confirmation costs no extra round.
        # AUTHORITY (re-gate): list_files RAISES (ListError / PullStalledError) on a non-authoritative
        # reply, so reaching the membership test means `files` is an AUTHORITATIVE listing. Only then
        # is an ABSENT file_ts real proof the device deleted it. A raised error propagates out of
        # drain WITHOUT publish/dedup/staging-delete, leaving the file retryable -- so an errored LIST
        # can never be mistaken for "file closed and deleted".
        files = await storage_sync.list_files()
        if entry.file_ts in {f.file_ts for f in files}:
            # STILL PRESENT -> active/undeletable file. Do NOT publish a partial snapshot and do
            # NOT dedup-mark it; discard the staged partial AND its unresolved-pull marker (staged
            # first, so a crash between the two never leaks an orphan .blocks with no marker).
            # attempted_ts already keeps it from being re-pulled this run; a later drain re-pulls
            # its COMPLETE content once it closes.
            if result.staging_path.exists():
                result.staging_path.unlink()
                log.debug("discarded partial staging %s (file %d still active)",
                          result.staging_path, entry.file_ts)
            if marker_path is not None:
                remove_pending_marker(marker_path)
            deferred_ts.add(entry.file_ts)
            deferred_files[entry.file_ts] = tuple(sorted((f.file_ts, f.size) for f in files))
            log.info("file_ts %d still present after READ (active); deferring publish until it closes",
                     entry.file_ts)
            continue

        deferred_files.pop(entry.file_ts, None)
        # CONFIRMED REMOVED -> closed file with its complete content. Count stats and publish.
        summary.frames_ok_total += result.stats.frames_ok
        summary.frames_bad_total += result.stats.frames_bad
        summary.bytes_total += result.stats.bytes_received
        if result.stats.kbps > 0:
            kbps_samples.append(result.stats.kbps)

        session_id = publish_file(
            conn, media_dir, device_info, result.frames, result.file_ts,
            device_id=device_id, now_fn=now_fn,
        )
        if session_id is not None:
            summary.files_published += 1
        # RESOLVE the unresolved pull, in the crash-safe order (publish transaction -> delete staged
        # -> remove marker). publish_file commits the offline session + segment as ONE atomic pair,
        # so the complete projection is durable before we touch recovery disk. A crash between the
        # cleanup steps re-resolves idempotently: the verified pair dedups, never suppresses a
        # session-only orphan, and never double-publishes. Every failure above (PullIncompleteError,
        # stall, active-file deferral) skips this, leaving staging + marker recoverable (RD-6).
        if result.staging_path.exists():
            result.staging_path.unlink()
            log.debug("removed staging file %s after publish", result.staging_path)
        if marker_path is not None:
            remove_pending_marker(marker_path)
        if on_file_done is not None:
            on_file_done(entry, session_id)

    summary.files_deferred = len(deferred_ts)
    summary.files_skipped_dedup = len(skipped_ts)
    summary.kbps_avg = (sum(kbps_samples) / len(kbps_samples)) if kbps_samples else 0.0
    return summary


@dataclass
class ReconcileSummary:
    examined: int = 0            # markers for THIS device examined against the authoritative LIST
    recovered: int = 0          # stranded bytes published as an offline session (data SAVED)
    discarded: int = 0          # staged copy of a still-active file discarded (never published)
    empty_cleared: int = 0      # C22: intent listed at 0 B, now absent, 0 B staged: removed
    already_resolved: int = 0   # dedup no-op or orphan marker cleaned (nothing new committed)
    invalid: int = 0            # hash/size mismatch or unparseable; LEFT in place for a human
    stranded: int = 0           # FR-60: newly marked STRANDED this pass (event emitted)
    stranded_held: int = 0      # FR-60: already STRANDED, recognised and left untouched
    unparseable_held: int = 0   # C22: already UNPARSEABLE, recognised and left untouched
    skipped_other_device: int = 0  # marker belongs to a different device_id; left for that device
    list_unavailable: bool = False  # the authoritative LIST errored/stalled; ALL markers left
    # Files the device had removed (absent on the LIST) that this pass published from staging,
    # recovered or a dedup no-op, and their listed bytes: the storage guard's credit for them,
    # which the run whose READ removed them never gave (C22).
    removed_files: int = 0
    removed_bytes: int = 0


@dataclass
class StrandedPull:
    """One stranded pull as an operator sees it, built from its marker alone.

    Deliberately reconstructible WITHOUT the device: the marker retains the listed size
    from before the READ, so the deficit stays computable long after the device copy is
    gone and the device itself is in a drawer.
    """

    marker_path: Path
    staged_path: Path
    device_id: str
    file_ts: int
    staged_bytes: int
    expected_bytes: Optional[int]
    parseable_frames: Optional[int]
    codec_id: Optional[int]

    @property
    def deficit_bytes(self) -> Optional[int]:
        if self.expected_bytes is None:
            return None
        return self.expected_bytes - self.staged_bytes

    @property
    def recovered_fraction(self) -> Optional[float]:
        if not self.expected_bytes:
            return None
        return self.staged_bytes / self.expected_bytes


def list_stranded(staging_dir, *, device_id: Optional[str] = None) -> list[StrandedPull]:
    """Enumerate stranded pulls held in ``staging_dir`` (FR-60 obligation 1, pull side).

    The event is the push half of surfacing and can be missed (dismissed, or raised while
    no shell was running); this is the half a human can always ask for. Read-only.
    ``device_id=None`` lists every device's, because an operator asking "what is being
    held" wants the answer, not the answer for one identifier they have to know first.
    """
    out: list[StrandedPull] = []
    for mp in iter_pending_markers(Path(staging_dir)):
        try:
            marker = read_pending_marker(mp)
        except (OSError, ValueError, KeyError):
            continue  # unreadable markers are reconcile's problem, not this listing's
        if marker.state != STRANDED:
            continue
        if device_id is not None and marker.device_id != device_id:
            continue
        staged = marker.staged
        out.append(StrandedPull(
            marker_path=mp,
            staged_path=staged,
            device_id=marker.device_id,
            file_ts=marker.file_ts,
            staged_bytes=marker.size_bytes if marker.size_bytes is not None else 0,
            expected_bytes=marker.expected_size_bytes,
            parseable_frames=_parseable_frames(staged) if staged.exists() else None,
            codec_id=marker.codec_id,
        ))
    return sorted(out, key=lambda item: item.file_ts)


def recover_stranded(
    conn: sqlite3.Connection,
    media_dir: MediaDir,
    staging_dir,
    device_info,
    file_ts: int,
    *,
    device_id: str = "default",
    now_fn: NowFn = _default_now,
) -> Optional[int]:
    """Publish a stranded pull's recoverable frames as a TRUNCATED offline session (FR-60).

    THE OPERATOR CALLS THIS. Nothing in the automatic pipeline may, and that is the whole
    design: a truncated recording published by itself would be a transcript asserting a
    completeness it does not have, which is the failure the short-read guard exists to
    prevent. A human deciding "publish what survived of that meeting" is a different act.

    Order of operations is the same crash-safe order the drain uses, for the same reason:
    the session + segment transaction commits BEFORE any recovery disk is touched, so a
    crash mid-cleanup re-resolves idempotently (the dedup key makes a repeat publish a
    no-op) rather than losing the bytes it was in the middle of saving.

    Returns the new session id, or None if this (device_id, file_ts) was already published.
    Raises ``ValueError`` when there is no stranded marker for ``file_ts``, and
    ``RuntimeError`` when the staged bytes fail their own integrity evidence or parse to
    nothing -- in both cases the material is LEFT exactly where it was.
    """
    staging_dir = Path(staging_dir)
    match = None
    for mp in iter_pending_markers(staging_dir):
        try:
            marker = read_pending_marker(mp)
        except (OSError, ValueError, KeyError):
            continue
        if (marker.state == STRANDED and marker.file_ts == int(file_ts)
                and marker.device_id == device_id):
            match = (mp, marker)
            break
    if match is None:
        raise ValueError(
            f"no stranded pull for device {device_id!r} file_ts {file_ts}; "
            "list_stranded() shows what is actually held"
        )
    mp, marker = match
    staged = marker.staged

    # Integrity BEFORE anything else. These bytes are the only copy in existence, so a
    # mismatch here means disk corruption, and publishing corrupt audio over the top of the
    # evidence would destroy the last chance of a manual rescue.
    if not staged.exists() or not validate_staged(staged, marker):
        raise RuntimeError(
            f"stranded staging {staged.name} failed its size/sha256 evidence; "
            "leaving it untouched"
        )
    frames = parse_block_file(staged)
    if not frames:
        raise RuntimeError(
            f"stranded staging {staged.name} parsed to 0 frames; leaving it untouched"
        )

    deficit = marker.expected_size_bytes - (marker.size_bytes or 0) if marker.expected_size_bytes else None
    note = (
        f"truncated pull recovered by operator: {marker.size_bytes} of "
        f"{marker.expected_size_bytes} bytes"
        if deficit is not None
        else "truncated pull recovered by operator"
    )
    # CODEC PROVENANCE. publish_file writes codec_id into the container header, and
    # SUPPORTED_CODEC_IDS is {20, 21}, so substituting one for the other durably
    # mislabels the audio. Prefer what the device actually reported when the pull was
    # issued; for a marker written before that was recorded, fall back but say so IN THE
    # TRANSCRIPT rather than asserting a codec nobody observed.
    if marker.codec_id is not None:
        device_info = SimpleNamespace(
            name=getattr(device_info, "name", None), codec_id=marker.codec_id
        )
    else:
        note += "; codec not recorded at pull time, assumed opus-fs320"
    session_id = publish_file(
        conn, media_dir, device_info, frames, marker.file_ts,
        device_id=device_id, now_fn=now_fn, truncation_note=note,
    )
    staged.unlink(missing_ok=True)
    remove_pending_marker(mp)
    log.info("recovered stranded pull file_ts=%d as session %s (%d frames)",
             marker.file_ts, session_id, len(frames))
    return session_id


# FR-60 event kind. Notification-class: it sits on the same events table the FR-56 storage
# guard writes to, so a shell that already renders a storage warning renders this too.
STRANDED_PULL_EVENT = "stranded_pull"


def _parseable_frames(staged: Path) -> Optional[int]:
    """How many frames the stranded bytes yield, or None if the parse itself failed.

    This number is what makes the event actionable: on 2026-07-29 the 96.7% of bytes that
    landed yielded 17,283 of 17,300 frames, and "most of a meeting is here" is a very
    different message from "a pull failed".

    IT IS A STRUCTURAL COUNT, NOT A VERDICT ON THE AUDIO. ``parse_block_file`` reads a
    length-prefixed framing, so arbitrary bytes can yield a nonzero count (0xff is simply
    a 255-byte frame). A count therefore says the bytes are SHAPED like frames, never that
    they decode to sound. Treating it as a quality signal is how a caller ends up telling
    someone their meeting survived when it did not; the honest guard on that path is the
    marker's sha256, which proves the bytes are the ones that arrived.

    Parsing here is READ-ONLY and best-effort: it must never turn a reporting path into a
    failing one, so every exception becomes None rather than propagating into reconcile.
    """
    try:
        return len(parse_block_file(staged))
    except Exception:  # noqa: BLE001 - a diagnostic must not break the pass it reports on
        log.warning("could not parse stranded staging %s for a frame count", staged.name,
                    exc_info=True)
        return None


def _emit_stranded_event(
    conn: sqlite3.Connection,
    *,
    device_id: str,
    file_ts: int,
    staged_path: Path,
    staged_bytes: int,
    expected_bytes: int,
    now_fn: NowFn,
) -> None:
    """Raise the one FR-60 notification for a newly stranded pull.

    Emitted at the INTENT -> STRANDED transition, and normally exactly once, because the
    state is what makes later passes skip it. That is deliberate: a notification repeating
    on every reconcile is a notification that gets muted, and unlike the FR-56 pressure
    tiers this condition does not worsen while it waits.

    The guarantee is AT-LEAST-once, not exactly-once, and the caller's ordering is what
    makes it so: this insert runs BEFORE the durable marker, so a crash between them
    re-decides the intent next pass and emits a second time. A duplicate notification is a
    nuisance; a lost one defeats the requirement.
    """
    frames = _parseable_frames(staged_path)
    payload = {
        "device_id": device_id,
        "file_ts": file_ts,
        "staged_path": str(staged_path),
        "staged_bytes": staged_bytes,
        "expected_bytes": expected_bytes,
        "deficit_bytes": expected_bytes - staged_bytes,
        "recovered_fraction": round(staged_bytes / expected_bytes, 4) if expected_bytes else None,
        "parseable_frames": frames,
        # Structural only: whether there is anything for the recovery action to work on.
        # NOT a claim that the audio is intelligible; see `_parseable_frames`.
        "recoverable": bool(frames),
        "en": (
            "A device recording was interrupted and could not be completed. "
            f"{staged_bytes} of {expected_bytes} bytes were saved and the device copy is gone. "
            "The audio is kept and can be recovered as a truncated transcript."
        ),
        "es": (
            "Una grabación del dispositivo se interrumpió y no pudo completarse. "
            f"Se guardaron {staged_bytes} de {expected_bytes} bytes y la copia del dispositivo ya no existe. "
            "El audio se conserva y puede recuperarse como una transcripción truncada."
        ),
        "presentation": "os_notification",
        "notification": "must_notify",
    }
    conn.execute(
        "INSERT INTO events (kind, payload, created_at) VALUES (?, ?, ?)",
        (STRANDED_PULL_EVENT,
         json.dumps(payload, separators=(",", ":"), sort_keys=True),
         now_fn().isoformat()),
    )


async def reconcile(
    storage_sync,
    conn: sqlite3.Connection,
    media_dir: MediaDir,
    staging_dir: Path,
    device_info,
    *,
    device_id: str = "default",
    now_fn: NowFn = _default_now,
) -> ReconcileSummary:
    """Recover pulls stranded by a failed confirm/publish or a crash (the crash-recovery pass).

    An unresolved pull is a staging path with a live ``.pending.json`` marker. A finalized marker
    means the completed, fsync'd bytes were READ off the device but confirm + publish never
    committed. An intent marker was durably written BEFORE CMD_READ and means a crash may have
    landed anywhere through EOF, return, staging fsync, or size/hash finalization. Left alone, bytes
    consumed from the device are LOST -- no later drain can discover their unlisted file_ts.

    Call at DRAIN START (so every drain first heals a prior crashed one) and expose it for a
    STARTUP hook (once a client is connected). For each marker belonging to ``device_id`` it does
    ONE authoritative device LIST -- the device file set is global, so one LIST decides every
    marker this pass -- then:

      - file_ts STILL PRESENT: the device is authoritative that a pre-finalized intent was NOT
        destructively consumed (or that a finalized snapshot was of the active file). DISCARD
        staged + marker; the complete file is re-pulled once it closes.
      - file_ts ABSENT (authoritatively deleted): if needed, roll an intent forward by checking its
        staged size, fsyncing the bytes, and finalizing size + sha256. Then VALIDATE, parse, publish
        + dedup-mark, and remove staged + marker. The stranded bytes are recovered with no loss.
      - the LIST itself errors/stalls: LEAVE every marker for the next reconcile. NEVER read a
        file's absence from a non-authoritative LIST as deletion (the incident-class hole).

    Crash-safety / idempotency: publish commits the session + segment transaction before
    staged/marker are touched, so a crash mid-cleanup re-resolves on the next pass -- a verified
    complete projection dedups and never double-publishes. Removals tolerate an already-absent
    target. A marker whose device_id is not ``device_id`` is skipped (another device owns it). A
    finalized marker whose staged file is gone is a completed-then-crashed resolve and is cleaned;
    an intent with no staging is NOT assumed complete and is left invalid for a human. A staged copy
    that fails validation or parses to zero frames is likewise LEFT in place and surfaced at error.

    C22: a copy that parses to zero frames is surfaced ONCE: its marker becomes UNPARSEABLE, which
    later passes skip without a device LIST, until a human deletes the staged file (the next pass
    then clears the marker). An intent for a file the device listed at 0 bytes, now absent, whose
    staging is also 0 bytes has nothing to lose, and its staging and marker are removed.
    """
    summary = ReconcileSummary()
    staging_dir = Path(staging_dir)

    mine: list[tuple[Path, object]] = []
    for mp in iter_pending_markers(staging_dir):
        try:
            marker = read_pending_marker(mp)
        except (OSError, ValueError, KeyError) as e:  # JSONDecodeError subclasses ValueError
            log.error("reconcile: unreadable marker %s (%s); leaving for a human", mp.name, e)
            summary.invalid += 1
            continue
        if marker.device_id != device_id:
            summary.skipped_other_device += 1
            continue
        if marker.state == STRANDED:
            # FR-60. Already decided, and decided terminally: this pull cannot be promoted
            # by any later reconcile, and only the explicit operator recovery may act on it.
            # Handling it here rather than adding it to `mine` is what stops a permanent
            # ERROR log on every pass, and stops a pointless device LIST when the ONLY
            # markers left are stranded ones.
            #
            # BUT SKIPPING UNCONDITIONALLY WOULD STRAND THE MARKER ITSELF. `recover_stranded`
            # publishes, then unlinks staging, then removes the marker; a crash between the
            # last two leaves a STRANDED marker with no staging, after the publish already
            # committed. An unconditional skip reports that forever as "held" through
            # `list_stranded` while a retry fails on the missing file. So absent staging is
            # resolved here, against the deterministic offline projection rather than a
            # guess: the dedup set is authoritative that the recording WAS published, and
            # only then is the orphan marker cleared. If it was NOT published, the bytes are
            # genuinely gone and that is a human's problem, surfaced as invalid rather than
            # quietly erased.
            # NEVER DELETE STAGED BYTES ON THE STRENGTH OF A TIMESTAMP. This branch
            # resolves the two mirror crash windows `recover_stranded` can leave (it
            # commits, THEN unlinks staging, THEN removes the marker), and the ONLY one it
            # may resolve automatically is the one where there is nothing left to lose.
            #
            # [CORRECTED 2026-08-31, 4th Codex round. The version before this asked "was
            # this published?" FIRST and then unlinked staging, and that was a worse bug
            # than the window it closed. `synced_file_ts_set` identifies a recording by
            # (device_id, file_ts) alone, and this very file documents that the CV1 clock
            # rewinds on every reboot so file_ts REPEATS. Drain and transcription also run
            # concurrently, so an OLDER same-timestamp session becoming structurally
            # complete could authorise deleting a NEWER stranded pull's only copy, whose
            # bytes were never published at all. The marker's size and sha256 are never
            # compared against the published projection, so membership is not proof of
            # identity -- it is proof that SOMETHING with that timestamp published. I
            # reintroduced the exact class of defect this branch exists to fix.]
            #
            # STAGING PRESENT: hold it, whatever the dedup set says. The cost is a
            # spurious `list_stranded` entry until an operator acts, and `recover_stranded`
            # then resolves it safely because it re-validates the bytes against the
            # marker's own hash and dedups on publish. A spurious offer is cheap; deleting
            # the wrong recording is not, and only one of those is reversible.
            if marker.staged.exists():
                summary.stranded_held += 1
                continue

            # STAGING ABSENT: nothing can be lost here, so the dedup set is allowed to
            # decide the MARKER's fate -- and only the marker's. Published means the
            # cleanup crashed between the unlink and the marker removal; clear the orphan.
            if marker.file_ts in synced_file_ts_set(conn, marker.device_id):
                remove_pending_marker(mp)
                summary.already_resolved += 1
                log.info("reconcile: stranded %s has no staged file and its recording is "
                         "published; cleared the orphan marker", mp.name)
                continue
            log.error("reconcile: stranded %s has no staged file and was never published; "
                      "LEAVING marker for a human", mp.name)
            summary.invalid += 1
            continue
        if marker.state == UNPARSEABLE:
            # C22. Decided terminally, like STRANDED: the device copy was authoritatively gone
            # and the staged bytes parse to no frames, and neither can change. Skipping it here
            # is what keeps it out of the ERROR log and off the device LIST on every pass.
            if marker.staged.exists():
                summary.unparseable_held += 1
                continue
            # Staging gone is a human clearing it (nothing else removes a held copy). There is
            # nothing left to lose: the bytes held no frames and are gone, and the device copy
            # was gone when it was decided. So the marker goes too, without a device LIST.
            remove_pending_marker(mp)
            summary.already_resolved += 1
            log.info("reconcile: unparseable %s has no staged file; cleared the marker",
                     mp.name)
            continue
        mine.append((mp, marker))

    if not mine:
        return summary  # nothing to reconcile: do NOT touch the device (no spurious LIST)

    # ONE authoritative LIST decides every marker's fate this pass. A non-authoritative / stalled
    # LIST leaves ALL markers for the next reconcile -- never guess a file's absence from an error.
    try:
        files = await storage_sync.list_files()
    except (ListError, PullStalledError, StorageNotReadyError) as e:
        log.warning("reconcile: authoritative LIST unavailable (%s); leaving %d marker(s) for retry",
                    type(e).__name__, len(mine))
        summary.list_unavailable = True
        return summary
    present = {f.file_ts for f in files}

    for mp, marker in mine:
        summary.examined += 1
        staged = marker.staged

        if marker.file_ts in present:
            # STILL PRESENT -> the file was actually still active, not deleted. Never publish a
            # partial: discard staged THEN marker (staged first, so a crash leaks no orphan .blocks).
            staged.unlink(missing_ok=True)
            remove_pending_marker(mp)
            summary.discarded += 1
            log.info("reconcile: file_ts %d still present; discarded staged copy (re-pulled later)",
                     marker.file_ts)
            continue

        # ABSENT (authoritatively deleted) -> the stranded case. Recover from the staged bytes.
        if not staged.exists():
            if marker.state == INTENT:
                # An intent predates CMD_READ, so absence of BOTH device and staging can never prove
                # publication. Do not erase the only durable evidence that recovery is incomplete.
                log.error("reconcile: intent %s has no staged file and device file is absent; "
                          "LEAVING marker for a human", mp.name)
                summary.invalid += 1
            else:
                # Finalized staging is deleted only after publish commits. Its orphan marker means
                # cleanup crashed between staged unlink and marker removal; clear it idempotently.
                remove_pending_marker(mp)
                summary.already_resolved += 1
            continue
        if marker.state == INTENT:
            # DEVICE ABSENCE is the proof that this READ crossed its destructive completion point.
            # The intent has NO EOF confirmation (a normal pull_file completion does), so it may be
            # promoted only when its staged bytes are NOT SHORT of the device-listed size AT ALL --
            # any positive deficit is a truncation. A complete intent pull's staged bytes are never
            # short of the listed size, so ZERO slack is the correct gate: neither the whole-block
            # SIZE_SLACK_BYTES (4096) transport slack nor a single-frame FRAME_SIZE_SLACK_BYTES (256)
            # tolerance is safe here. A lost FINAL transport block can leave a LIST-size deficit BELOW
            # 256 bytes (the complete final block is padding-heavy, so its listed content is small),
            # which a one-frame tolerance would silently finalize + publish as complete (5th re-gate,
            # finding A). Anything short is a truncation, LEFT invalid for a human. Then fsync +
            # finalize its bytes.
            expected = marker.expected_size_bytes
            if expected == 0 and staged.stat().st_size == 0:
                # C22. The device listed this file at 0 bytes when the READ went out, and the
                # staging copy holds 0 bytes: there was never a byte to lose, on the device or
                # here. Before this, `expected` 0 read as "no expectation", so the marker was
                # finalized at 0 bytes, parsed to 0 frames and left for a human -- and decided
                # again on every pass, one extra device LIST and an ERROR each time, for days
                # (2026-10-05 to 10-14). Exactly 0, never a falsy None (a marker with no listed
                # size proves nothing), and only a 0-byte staging copy: any byte in staging takes
                # the path below. Staged first, so a crash leaks no orphan .blocks.
                staged.unlink(missing_ok=True)
                remove_pending_marker(mp)
                summary.empty_cleared += 1
                log.info("reconcile: %s was for a file the device listed at 0 bytes and no "
                         "longer lists, and its staging copy is empty; removed both, nothing "
                         "to recover", mp.name)
                continue
            if expected and staged.stat().st_size < expected:
                # FR-60. Detection here was always correct and is unchanged: a complete pull
                # is never short of the listed size, so any deficit is a truncation and these
                # bytes are NEVER promoted or published automatically. What was wrong is what
                # happened next. This branch logged at ERROR, counted `invalid`, and left the
                # file in staging, where nothing else looks. On 2026-07-29 that stranded
                # `pull-default-1784768010.blocks` at 96.7% of its expected bytes -- 17,283 of
                # 17,300 frames decoding cleanly, holding a real booking conversation -- and
                # the only record was a log line nobody read.
                #
                # The verdict is now a durable STATE and an EVENT: the marker moves to
                # STRANDED (with size + sha256 over the bytes that did land, so the deficit
                # stays computable without the device), and one notification-class event
                # carries the numbers to a human. Later passes recognise the state and stop
                # re-deciding it. Recovery is offered, never taken: see `recover_stranded`.
                #
                # ORDER: EVENT FIRST, THEN THE DURABLE MARKER. These two are not one
                # transaction (the marker is a file, the event is a row), so one of the
                # two crash windows is real and we choose which. Marker-first loses the
                # notification permanently: the marker is terminal, every later pass
                # skips it, and the recording goes back to being visible only to an
                # operator who thinks to list staging -- which is precisely the failure
                # this requirement exists to end. Event-first can only DUPLICATE: a crash
                # after the insert leaves the marker an INTENT, so the next reconcile
                # decides it again and emits again. For a surfacing obligation, at-least-
                # once is the correct guarantee and exactly-once is the wrong one.
                staged_size = staged.stat().st_size
                _emit_stranded_event(
                    conn, device_id=marker.device_id, file_ts=marker.file_ts,
                    staged_path=staged, staged_bytes=staged_size, expected_bytes=expected,
                    now_fn=now_fn,
                )
                write_stranded_marker(
                    staged, device_id=marker.device_id, file_ts=marker.file_ts,
                    expected_size_bytes=expected, codec_id=marker.codec_id,
                    now_fn=now_fn,
                )
                summary.stranded += 1
                continue
            write_pending_marker(
                staged, device_id=marker.device_id, file_ts=marker.file_ts,
                expected_size_bytes=expected, now_fn=now_fn,
            )
            marker = read_pending_marker(mp)
        if not validate_staged(staged, marker):
            log.error("reconcile: staged %s failed size/sha256 validation against its marker; "
                      "LEAVING it for a human (a corrupt/partial copy is never published)", staged.name)
            summary.invalid += 1
            continue
        frames = parse_block_file(staged)
        if not frames:
            # C22. Said once: the marker becomes UNPARSEABLE, which later passes skip. The copy
            # stays where it is; a human clears it by deleting the staged file, and the next
            # pass then removes the marker.
            write_unparseable_marker(mp, marker, now_fn=now_fn)
            log.error("reconcile: staged %s parsed to 0 frames; LEAVING it for a human "
                      "(an empty offline session is never published). Marked unparseable, so "
                      "later passes skip it; to clear it, delete %s", staged.name, staged)
            summary.invalid += 1
            continue

        removed_bytes = marker.expected_size_bytes or staged.stat().st_size
        session_id = publish_file(
            conn, media_dir, device_info, frames, marker.file_ts,
            device_id=device_id, now_fn=now_fn,
        )
        summary.removed_files += 1
        summary.removed_bytes += removed_bytes
        # The session + segment transaction is durably committed BEFORE we touch recovery disk, so
        # removing staged then marker is crash-safe: a repeat publish verifies and dedups the pair.
        staged.unlink(missing_ok=True)
        remove_pending_marker(mp)
        if session_id is not None:
            summary.recovered += 1
            log.info("reconcile: RECOVERED stranded file_ts %d as session %d (%d frames)",
                     marker.file_ts, session_id, len(frames))
        else:
            summary.already_resolved += 1  # dedup no-op: the file_ts was already published
    return summary

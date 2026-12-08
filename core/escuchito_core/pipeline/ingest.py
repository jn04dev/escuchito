"""Ingest plane (plan task 27).

Watches a folder for dropped audio, stages complete files for transcription, and
maps each ingested file to exactly one session, WITHOUT ever mutating the original
on disk. It is the third work producer for the worker (alongside live capture and
offline drain) and it is the LOWEST priority of the three: a queued ingest item
always yields to live capture and to drain work (strict priority live > drain >
ingest), because ingest is background catch-up while live/drain are time-sensitive.

Design at a glance
------------------
* WATCHER (poll, no third-party watcher). The watcher is a plain stdlib POLLER,
  not the `watchdog` package: on each cycle it lists the watched folder and stats
  every file. All the logic lives in ``WatchIngest.poll_once``; the production
  thread (``WatchIngest.run``) is a trivial "call poll_once, sleep, repeat" loop.
  Tests therefore drive ingest by calling ``poll_once`` directly with an injected
  clock and a controlled folder, so there are no real sleeps and no real
  filesystem races: every poll boundary is exact.

* STABILITY GATE. A file that is still being copied grows across polls. We never
  ingest a file until its size has been observed UNCHANGED for ``stable_polls``
  consecutive cycles (default 2: seen at one size, then the same size again). A
  size change resets the counter. This is what keeps a half-copied file out of the
  pipeline without a filesystem event API.

* HASH-CLAIM DEDUPE on (sha256, attempt). Content identity is the sha256 of the
  bytes; the ingest_files table's UNIQUE(sha256, attempt) is the claim. A normal
  discovery claims attempt=1; if that INSERT conflicts, the content is already
  tracked, so we do NOT re-ingest (we emit a ``duplicate_ingest`` event and move
  on). A deliberate re-transcribe is a NEW attempt (max(attempt)+1 for that
  sha256), which is a fresh claim, a fresh session, and a fresh transcription over
  the SAME staged audio.

* ONE FILE -> ONE SESSION. Each ingest_files row (each attempt) maps to exactly
  one session of kind='ingest', linked by ingest_files.session_id. An ingest
  session is created directly in status='ended' with a single source='file'
  segment in status='captured' (the audio is complete, not live). It deliberately
  does NOT pass through the live 'open'/'recording' states: the global
  ``one_open_session`` and ``one_recording`` partial-unique indexes are reserved
  for the single live capture, and an ingest that stole either would collide with
  a concurrent live recording. duration_s is left NULL for the decoder to set
  authoritatively downstream (same discipline as segments.finalize_crashed).

* ORIGINALS ARE NEVER MUTATED. Ingest READS the original (to hash) and COPIES it
  into the staging directory (shutil.copy2 writes a new file); the source file is
  never opened for writing, renamed, or removed. A re-transcribe reuses the
  already-staged copy and does not touch the original at all.

* STARTUP RECONCILE + RESCAN. On start, ``reconcile`` brings every in-flight
  ingest_files row (queued/copied -- claimed before a crash but never transcribed)
  to a completable state: rows that have a session AND a present staged file are
  re-enqueued with the full work-item payload; rows orphaned by a crash between the
  claim and the copy (NULL session, no staged file) are REPAIRED (re-staged, or
  marked error) rather than re-enqueued as uncompletable work. It also seeds the
  watcher with the names already in the DB, but WITHOUT resolving them, so a reused
  filename carrying new content dropped while the app was down is still re-hashed
  and ingested (never silently dropped); unchanged files dedupe harmlessly. A
  subsequent ``poll_once`` then rescans and ingests anything genuinely new.

Assumptions surfaced for review (not pinned by the plan)
--------------------------------------------------------
* stable_polls default = 2, floor = 2. The plan says "size has stopped changing
  across poll cycles" without a number; N means N sightings at the same size, and 2
  is the minimum that actually observes stability (a size seen, then seen again
  unchanged). 1 is rejected: a single sighting proves nothing, and the first-sight
  bootstrap would make it behave identically to 2 anyway, so the floor is 2 rather
  than a silently misleading 1. Injectable above the floor.
* An ingest session is status='ended' (audio complete, awaiting transcribe),
  mirroring a live session that has ended and awaits publish. There is no dedicated
  'transcribing' session status in the frozen v1 schema; segment.status='captured'
  is the ASR claim signal (idx_segments_claim).
* A re-transcribe reuses the STAGED audio (under app-support), not the original
  (which may be long gone from the watched folder). If the staged file is missing
  we emit ``reingest_needs_file`` rather than guessing.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid as _uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from ..db.tx import immediate_transaction
from ._timeutil import iso as _iso, now as _default_now
from .work_queue import (
    FileMeta,
    FolderSource,
    FsFolderSource,
    Priority,
    PriorityWorkQueue,
    WorkItem,
    verify_or_repair_duplicate_media,
)

NowFn = Callable[[], datetime]
TimestampExtractor = Callable[[Path], Optional[datetime]]

# How many times to re-copy a source whose metadata moves across the copy before
# giving up. A copy whose (inode, mtime, size) is identical before and after is an
# immutable snapshot; a change means the producer rewrote the file mid-copy and the
# staged bytes might be a torn read, so we retry rather than trust a stale hash.
_MAX_SNAPSHOT_RETRIES = 8


# --------------------------------------------------------------------------- #
# ingest_files + events data access                                           #
# --------------------------------------------------------------------------- #


def _emit_event(conn: sqlite3.Connection, kind: str, payload: dict, now: datetime) -> None:
    conn.execute(
        "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
        (kind, json.dumps(payload), _iso(now)),
    )


def _latest_attempt(conn: sqlite3.Connection, sha256: str) -> int:
    """The highest attempt recorded for this content, or 0 if none."""
    row = conn.execute(
        "SELECT COALESCE(MAX(attempt), 0) FROM ingest_files WHERE sha256=?",
        (sha256,),
    ).fetchone()
    return int(row[0])


def _claim(
    conn: sqlite3.Connection,
    *,
    sha256: str,
    attempt: int,
    size_bytes: int,
    original_path: str,
    original_name: str,
    source_kind: str,
    now: datetime,
) -> Optional[int]:
    """Claim (sha256, attempt) by inserting a 'queued' ingest_files row. Returns the
    row id, or None if the pair is already taken (the UNIQUE(sha256, attempt) index
    rejects the duplicate). The claim IS the dedupe: a losing INSERT means the exact
    content+attempt is already tracked."""
    try:
        cur = conn.execute(
            "INSERT INTO ingest_files "
            "(sha256, attempt, size_bytes, original_path, original_name, "
            " source_kind, first_seen_at, status) VALUES (?,?,?,?,?,?,?,'queued')",
            (sha256, attempt, size_bytes, original_path, original_name,
             source_kind, _iso(now)),
        )
    except sqlite3.IntegrityError:
        return None
    return int(cur.lastrowid)


def _create_ingest_session(
    conn: sqlite3.Connection,
    staged_path: str,
    now: datetime,
    *,
    source_detail: Optional[str] = None,
    recorded_at: Optional[datetime] = None,
    recorded_time_source: Optional[str] = None,
) -> int:
    """Map one ingested file to one session. Creates a kind='ingest' session
    directly in status='ended' (audio complete, awaiting transcription) with a
    single source='file' segment in status='captured'. It never enters the live
    'open'/'recording' states, so it cannot collide with a concurrent live capture
    on the global one_open_session / one_recording indexes. duration_s is NULL: the
    decoder sets the authoritative length downstream.

    ``media_format`` is derived from the staged file's real suffix (the staged name
    preserves the original suffix), not hardcoded, so an .m4a drop records 'm4a',
    a .wav records 'wav', etc. A suffixless staged file defaults to 'wav'."""
    now_iso = _iso(now)
    started_iso = _iso(recorded_at) if recorded_at is not None else now_iso
    media_format = Path(staged_path).suffix.lstrip(".").lower() or "wav"
    cur = conn.execute(
        "INSERT INTO sessions "
        "(uuid, kind, status, started_at, ended_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (_uuid.uuid4().hex, "ingest", "ended", started_iso, started_iso, now_iso, now_iso),
    )
    session_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO segments "
        "(session_id, seq, source, source_detail, status, started_at, ended_at, start_reason, "
        " end_reason, media_path, media_format) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (session_id, 0, "file", source_detail, "captured", started_iso, started_iso,
         "ingest", "session_end", staged_path, media_format),
    )
    if recorded_at is not None:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (f"session.{session_id}.recorded_time_source", recorded_time_source or "file_mtime"),
        )
    return session_id


# --------------------------------------------------------------------------- #
# Watcher / ingest plane                                                       #
# --------------------------------------------------------------------------- #


@dataclass
class _Track:
    """Per-file stability state across poll cycles. Identity is tracked by the full
    (size, inode, mtime) fingerprint, not size alone: a same-size in-place rewrite
    changes inode and/or mtime, and that is what lets a resolved name notice new
    content instead of silently suppressing it."""

    size: int
    stable_count: int  # consecutive polls observed at the same fingerprint
    resolved: bool = False  # ingested or duplicate: ignore until content changes
    failed: bool = False  # backing off after a poll error; NOT resolved/complete
    fail_count: int = 0
    retry_after: Optional[datetime] = None
    inode: Optional[int] = None
    mtime_ns: Optional[int] = None

    @classmethod
    def seen(cls, meta: FileMeta, stable_count: int, resolved: bool = False) -> "_Track":
        return cls(size=meta.size, stable_count=stable_count, resolved=resolved,
                   inode=meta.inode, mtime_ns=meta.mtime_ns)

    def matches(self, meta: FileMeta) -> bool:
        return (self.size == meta.size and self.inode == meta.inode
                and self.mtime_ns == meta.mtime_ns)


class WatchIngest:
    """Polling folder watcher + ingest plane. Owns the stability gate, the
    hash-claim dedupe, one-file-one-session mapping, and enqueuing ingest work at
    the lowest priority. All time reads go through ``self._now`` and all cycles are
    explicit ``poll_once`` calls, so behaviour is fully deterministic under test."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: PriorityWorkQueue,
        source: FolderSource,
        now: Optional[NowFn] = None,
        stable_polls: int = 2,
        *,
        source_detail: Optional[str] = None,
        timestamp_extractor: Optional[TimestampExtractor] = None,
        recorded_time_source: str = "file_mtime",
    ) -> None:
        if stable_polls < 2:
            raise ValueError(
                "stable_polls must be >= 2: N means N sightings, and the gate needs "
                "at least two to actually observe a size holding steady. A single "
                "sighting proves nothing about stability; bypass the gate via "
                "ingest_path for files the user asserts are complete."
            )
        self.conn = conn
        self.queue = queue
        self.source = source
        self._now: NowFn = now if now is not None else _default_now
        self.stable_polls = stable_polls
        self.source_detail = source_detail
        self.timestamp_extractor = timestamp_extractor
        self.recorded_time_source = recorded_time_source
        self._tracks: Dict[str, _Track] = {}
        self.last_duplicates: int = 0
        self._last_resolved: bool = False
        self._last_failed: bool = False

    # -- startup recovery ------------------------------------------------------

    def reconcile(self) -> List[int]:
        """Startup reconcile. Bring every in-flight ingest_files row (status
        queued/copied -- claimed before a crash but never transcribed) to a
        completable state and re-enqueue it, and seed the watcher for files already
        recorded in the DB. Returns the row ids that were (re-)enqueued.

        Seeding (data-loss fix). Known files present on disk are seeded into the
        stability tracks but are deliberately NOT marked ``resolved``. A reused
        filename can carry NEW content that was dropped while the app was down; if
        we marked the seed resolved at the current on-disk size, ``poll_once`` would
        never re-hash it (its size no longer changes) and the new content would be
        silently lost. Instead we let ``poll_once`` re-hash on the next
        stabilization: genuinely-unchanged files dedupe via UNIQUE(sha256, attempt)
        and emit one harmless ``duplicate_ingest``; a reused name with new content
        hashes to a new sha and is ingested as a real new attempt=1 claim.

        Re-enqueue vs complete vs repair (orphan fix). Each in-flight row is passed
        to ``_reconcile_row``, which prefers DURABLE STAGED AUDIO over the possibly
        vanished original. A row with a session whose staged file is present and
        still hash-valid is re-enqueued as-is. A crash between the copy and the
        session INSERT leaves a ``queued`` row with a NULL session but a durable,
        deterministically-named staged file; that file is found by DERIVING its path
        from sha256/attempt/suffix, its hash is validated, and the row is COMPLETED
        from it (session + segment + link created in one transaction) even if the
        original is gone. Only when no valid staged copy exists do we re-stage from
        the still-present, still-matching original (``_repair_from_original``), or
        mark the row ``error`` when that too is impossible. An orphan is never
        re-enqueued.

        A genuinely new file (no ingest_files row) is NOT seeded, so a later
        ``poll_once`` still discovers and ingests it through the stability gate."""
        known = self.conn.execute(
            "SELECT original_name FROM ingest_files"
        ).fetchall()
        present = {n: self.source.stat_of(n) for n in self.source.list_files()}
        for r in known:
            name = r["original_name"]
            meta = present.get(name)
            if meta is not None:
                # NOT resolved: force a re-hash on the next stabilization so new
                # content under a reused name is never dropped (see docstring).
                self._tracks[name] = _Track.seen(meta, stable_count=self.stable_polls)

        rows = self.conn.execute(
            "SELECT id, session_id, original_name, sha256, attempt, "
            "size_bytes, original_path, source_kind, status FROM ingest_files "
            "WHERE status IN ('queued','copied') ORDER BY id"
        ).fetchall()
        reenqueued: List[int] = []
        for row in rows:
            if self._reconcile_row(row) is not None:
                reenqueued.append(int(row["id"]))
        return reenqueued

    def _reconcile_row(self, row) -> Optional[int]:
        """Bring one in-flight row to a completable state, preferring DURABLE STAGED
        AUDIO over the (possibly vanished) original.

        Order of trust:
        1. A row that already has a session whose staged file is present and still
           hashes to the claimed sha256 is re-enqueued as-is.
        2. Otherwise derive the deterministic staged path from sha256/attempt/suffix
           and validate ITS hash. A crash right after the copy but before session
           creation leaves a ``queued`` row with session=NULL and exactly this
           durable, hash-valid staged file; complete the row FROM it (create the
           session + segment + ingest link in one transaction) rather than erroring
           just because the original is gone.
        3. Only when no valid staged copy exists do we fall back to re-staging from
           the original; if that too is gone or no longer matches, the row is marked
           ``error`` (never re-enqueued as an uncompletable orphan)."""
        row_id = int(row["id"])
        session_id = row["session_id"]

        if session_id is not None:
            staged = self._staged_path_for_session(session_id)
            if (staged is not None and Path(staged).exists()
                    and self.source.hash_path(Path(staged)) == row["sha256"]):
                self._enqueue_row(row_id, int(session_id), staged, row["original_name"])
                return row_id

        derived = self.source.staged_path(self._staged_name_for(row))
        if derived.exists() and self.source.hash_path(derived) == row["sha256"]:
            return self._complete_from_staged(row, derived)

        return self._repair_from_original(row)

    def _complete_from_staged(self, row, staged: Path) -> int:
        """Complete a row from a present, hash-validated staged copy. If the row has
        no session (the copy-then-crash-before-session window), create the session +
        segment + ingest link in ONE transaction so the row cannot orphan mid-way;
        if it already has one, the deterministic staged name means the existing
        segment already points here, so just re-enqueue."""
        row_id = int(row["id"])
        session_id = row["session_id"]
        session_id = self._map_session_txn(
            row_id, str(staged), self._now(),
            existing_session=None if session_id is None else int(session_id),
        )
        self._enqueue_row(row_id, session_id, str(staged), row["original_name"])
        return row_id

    def _repair_from_original(self, row) -> Optional[int]:
        """No valid staged copy exists. Re-stage from the ORIGINAL via the same
        copy-then-hash snapshot the happy path uses, and only accept it if the
        immutable copy's hash matches the claimed sha256. On success install it and
        complete the row (creating a session if it has none) in one transaction.
        Otherwise mark the row ``error`` and emit ``ingest_repair_errored``. Never
        re-enqueues an uncompletable orphan."""
        now = self._now()
        name = row["original_name"]
        row_id = int(row["id"])
        snap = self._snapshot_stable(name)
        if snap is not None:
            sha, temp, _size = snap
            if sha == row["sha256"]:
                staged = self.source.install_temp(temp, self._staged_name_for(row))
                existing = row["session_id"]
                session_id = self._map_session_txn(
                    row_id, str(staged), now,
                    existing_session=None if existing is None else int(existing),
                )
                self._enqueue_row(row_id, session_id, str(staged), name)
                return row_id
            # Original present but its bytes no longer match the claim: cannot
            # reconstruct the claimed audio from it.
            self.source.discard_temp(temp)
        with immediate_transaction(self.conn):
            self.conn.execute(
                "UPDATE ingest_files SET status='error' WHERE id=?", (row_id,)
            )
        _emit_event(self.conn, "ingest_repair_errored",
                    {"ingest_file_id": row_id, "original_name": name,
                     "sha256": row["sha256"]}, now)
        return None

    @staticmethod
    def _staged_name_for(row) -> str:
        """Deterministic staged filename for a row: sha256, attempt, original suffix.
        This is what makes a staged copy discoverable WITHOUT going through the
        session, so a session=NULL crash orphan can still be reconstructed."""
        suffix = Path(row["original_name"]).suffix or ".wav"
        return f"{row['sha256']}-{row['attempt']}{suffix}"

    # -- the poll cycle --------------------------------------------------------

    def poll_once(self) -> List[int]:
        """One watch cycle. Stat every file, advance the stability gate, and ingest
        any file that has just become stable and is not already resolved. Returns
        the ingest_files ids newly enqueued this cycle. Pure over the injected
        source + clock; the production thread just calls this on an interval."""
        listed = set(self.source.list_files())
        self.last_duplicates = 0
        # Forget files that vanished so a re-created name starts fresh.
        for gone in [n for n in self._tracks if n not in listed]:
            del self._tracks[gone]

        ingested: List[int] = []
        for name in sorted(listed):
            meta = self.source.stat_of(name)
            if meta is None:
                self._tracks.pop(name, None)
                continue
            track = self._tracks.get(name)
            if track is None:
                self._tracks[name] = _Track.seen(meta, stable_count=1)
                continue
            if track.resolved:
                if not track.matches(meta):
                    self._tracks[name] = _Track.seen(meta, stable_count=1)
                continue
            if track.failed:
                # Re-open immediately on content change, or retry transient errors after backoff.
                if not track.matches(meta):
                    self._tracks[name] = _Track.seen(meta, stable_count=1)
                    continue
                if track.retry_after is None or self._now() < track.retry_after:
                    continue
                track.failed = False
            if track.matches(meta):
                track.stable_count += 1
            else:
                track.size = meta.size
                track.inode = meta.inode
                track.mtime_ns = meta.mtime_ns
                track.stable_count = 1
            if track.stable_count >= self.stable_polls:
                self._last_resolved = False
                self._last_failed = False
                try:
                    row_id = self._ingest(name, "watch")
                except Exception:  # noqa: BLE001 - isolate failing file and retry with backoff
                    track.fail_count += 1
                    track.failed = True
                    track.retry_after = self._now() + timedelta(
                        seconds=min(300.0, 2.0 ** min(track.fail_count, 9))
                    )
                    continue
                if row_id is not None or self._last_resolved:
                    track.resolved = True
                    track.fail_count = 0
                    track.retry_after = None
                elif self._last_failed:
                    track.fail_count += 1
                    track.failed = True
                    track.retry_after = self._now() + timedelta(
                        seconds=min(300.0, 2.0 ** min(track.fail_count, 9))
                    )
                if row_id is not None:
                    ingested.append(row_id)
        return ingested

    # -- ingest primitives -----------------------------------------------------

    def _snapshot_stable(
        self, name: str
    ) -> Optional[Tuple[str, Path, int]]:
        """Copy the source into a private temp file and hash THAT immutable copy,
        so the returned sha256 is guaranteed to name the exact bytes now staged in
        the temp. Retries if the source's (inode, mtime, size) changes across the
        copy - a mid-copy rewrite would make the hash a stale/torn read. Returns
        (sha256, temp_path, staged_size) with the temp still on disk (caller installs
        or discards it), or None if the source vanished or never settled."""
        for _ in range(_MAX_SNAPSHOT_RETRIES):
            before = self.source.stat_of(name)
            if before is None:
                return None
            temp = self.source.copy_to_temp(name)
            if temp is None:
                return None
            after = self.source.stat_of(name)
            if after is None or after != before:
                # The source moved under us: the temp may be a torn read. Discard
                # and retry rather than trust a hash that names no durable content.
                self.source.discard_temp(temp)
                continue
            sha = self.source.hash_path(temp)
            try:
                staged_size = temp.stat().st_size
            except (FileNotFoundError, OSError):
                self.source.discard_temp(temp)
                return None
            return sha, temp, staged_size
        return None

    def _ingest(
        self,
        name: str,
        source_kind: str,
        *,
        on_committed: Optional[Callable[[sqlite3.Connection], None]] = None,
    ) -> Optional[int]:
        """Snapshot-hash-claim-install-map-enqueue for one stable file. Returns the
        new ingest_files id, or None if the content was a duplicate (already claimed
        at attempt=1) or the source could not be snapshotted.

        The copy is taken and hashed FIRST (into a private temp), so the claimed
        sha256 always matches the bytes that get installed; there is no window in
        which the source can change between the hash and a separate copy and leave a
        row whose sha256 names bytes that were never staged."""
        now = self._now()
        snap = self._snapshot_stable(name)
        if snap is None:
            return None
        sha, temp, staged_size = snap
        original_path = self._original_path(name)
        attempt = 1
        try:
            row_id = _claim(
                self.conn,
                sha256=sha,
                attempt=attempt,
                size_bytes=staged_size,
                original_path=original_path,
                original_name=name,
                source_kind=source_kind,
                now=now,
            )
            if row_id is None:
                # Inspect all attempts for this sha256 to separate completed imports, active
                # in-flight claims, and terminal 'error' attempts.
                prior = self.conn.execute(
                    "SELECT attempt, status, session_id FROM ingest_files "
                    "WHERE sha256=? ORDER BY attempt DESC",
                    (sha,),
                ).fetchall()
                completed = [r for r in prior if r[1] != "error" and r[2] is not None]
                if completed:
                    if not verify_or_repair_duplicate_media(self.conn, self.source, completed, temp, sha):
                        self.source.discard_temp(temp)
                        self._last_resolved = False
                        return None
                    self.source.discard_temp(temp)
                    self.last_duplicates += 1
                    self._last_resolved = True
                    _emit_event(self.conn, "duplicate_ingest",
                                {"sha256": sha, "original_name": name}, now)
                    return None
                if any(r[1] != "error" and r[2] is None for r in prior):
                    self.source.discard_temp(temp)
                    self._last_resolved = False
                    return None
                max_attempt = max((int(r[0]) for r in prior), default=1)
                attempt = max_attempt + 1
                row_id = _claim(
                    self.conn,
                    sha256=sha,
                    attempt=attempt,
                    size_bytes=staged_size,
                    original_path=original_path,
                    original_name=name,
                    source_kind=source_kind,
                    now=now,
                )
                if row_id is None:
                    self.source.discard_temp(temp)
                    self._last_resolved = False
                    return None
        except BaseException:
            self.source.discard_temp(temp)
            raise
        staged_name = f"{sha}-{attempt}{Path(name).suffix or '.wav'}"
        staged: Optional[Path] = None
        try:
            staged = self.source.install_temp(temp, staged_name)
            recorded_at = self._extract_recorded_at(original_path, temp)
            session_id = self._map_session_txn(
                row_id, str(staged), now,
                source_detail=self.source_detail,
                recorded_at=recorded_at,
                on_committed=on_committed,
            )
        except BaseException:
            self.source.discard_temp(temp)
            self._last_failed = True
            try:
                with immediate_transaction(self.conn):
                    cur = self.conn.execute(
                        "UPDATE ingest_files SET status='error' WHERE id=? AND session_id IS NULL",
                        (row_id,),
                    )
                if cur.rowcount == 1 and staged is not None:
                    self.source.discard_temp(staged)
            except Exception:  # noqa: BLE001
                pass
            raise
        self._enqueue_row(row_id, session_id, str(staged), name)
        self._last_resolved = True
        return row_id

    def _extract_recorded_at(
        self, original_path: str, temp: Optional[Path] = None
    ) -> Optional[datetime]:
        if self.timestamp_extractor is None:
            return None
        try:
            # Prefer verified fstat metadata captured during copy_to_temp so USB/watch
            # timestamp extraction never re-stats a pathname or follows symlinks.
            if (
                self.recorded_time_source == "file_mtime"
                and temp is not None
                and hasattr(self.source, "recorded_at_for_temp")
            ):
                return self.source.recorded_at_for_temp(temp)
            return self.timestamp_extractor(Path(original_path))
        except Exception:  # noqa: BLE001 - bad timestamp must never orphan a claimed ingest
            return None

    def _map_session_txn(
        self,
        row_id: int,
        staged_path: str,
        now: datetime,
        existing_session: Optional[int] = None,
        *,
        source_detail: Optional[str] = None,
        recorded_at: Optional[datetime] = None,
        on_committed: Optional[Callable[[sqlite3.Connection], None]] = None,
    ) -> int:
        """Create the session + segment and link the ingest row to it in ONE
        transaction (or, when the row already has a session, just relink status), so
        the row can never be left half-mapped. Returns the session id."""
        with immediate_transaction(self.conn):
            if existing_session is None:
                session_id = _create_ingest_session(
                    self.conn, staged_path, now,
                    source_detail=source_detail if source_detail is not None else self.source_detail,
                    recorded_at=recorded_at,
                    recorded_time_source=self.recorded_time_source,
                )
            else:
                session_id = int(existing_session)
            self.conn.execute(
                "UPDATE ingest_files SET status='copied', session_id=? WHERE id=?",
                (int(session_id), row_id),
            )
            if on_committed is not None:
                on_committed(self.conn)
        return int(session_id)

    def _enqueue_row(
        self, row_id: int, session_id: int, staged_path: str, original_name: str
    ) -> None:
        self.queue.put(
            "ingest",
            Priority.INGEST,
            {"ingest_file_id": int(row_id), "session_id": int(session_id),
             "staged_path": str(staged_path), "original_name": original_name},
        )

    def _original_path(self, name: str) -> str:
        base = getattr(self.source, "watch_dir", None)
        return str(Path(base) / name) if base is not None else name

    # -- explicit entry points (drag-drop, re-transcribe) ----------------------

    def ingest_path(
        self,
        name: str,
        source_kind: str = "dragdrop",
        *,
        on_committed: Optional[Callable[[sqlite3.Connection], None]] = None,
    ) -> Optional[int]:
        """Ingest a single file NOW, bypassing the stability gate. For an explicit
        user action (drag-drop, or the ``ingest_paths`` command) on a file the user
        asserts is complete. Same hash-claim dedupe as the watch path. Returns the
        ingest_files id, or None on duplicate content."""
        meta = self.source.stat_of(name)
        if meta is None:
            return None
        self._last_resolved = False
        self._last_failed = False
        row_id = self._ingest(name, source_kind, on_committed=on_committed)
        resolved = row_id is not None or self._last_resolved
        self._tracks[name] = _Track.seen(meta, stable_count=self.stable_polls, resolved=resolved)
        if not resolved and self._last_failed:
            self._tracks[name].failed = True
        return row_id

    def recover_path(self, name: str, source_kind: str = "dragdrop") -> Optional[int]:
        """Copy one retained artifact into a fresh attempt/session.

        Unlike ``ingest_path``, recovery deliberately allocates the next attempt
        for an already-known hash. This is used when the failed source was native
        capture audio and therefore has no prior ``source='file'`` ingest row.
        """
        snap = self._snapshot_stable(name)
        if snap is None:
            return None
        sha, temp, staged_size = snap
        now = self._now()
        attempt = _latest_attempt(self.conn, sha) + 1
        row_id = _claim(
            self.conn, sha256=sha, attempt=attempt, size_bytes=staged_size,
            original_path=self._original_path(name), original_name=name,
            source_kind=source_kind, now=now,
        )
        if row_id is None:
            self.source.discard_temp(temp)
            return None
        staged = self.source.install_temp(temp, f"{sha}-{attempt}{Path(name).suffix or '.wav'}")
        session_id = self._map_session_txn(row_id, str(staged), now)
        self._enqueue_row(row_id, session_id, str(staged), name)
        return session_id

    def reingest(self, ingest_file_id: int) -> Optional[int]:
        """Deliberate re-transcribe: a NEW attempt over the SAME staged audio.

        Allocates attempt = max(attempt for this sha256) + 1, claims it (a fresh
        (sha256, attempt) so never a dedupe conflict), and maps a fresh session to
        the ALREADY-STAGED audio from the prior attempt (the original may be gone
        from the watched folder; re-transcribe re-runs ASR over the same bytes). If
        the staged audio is missing, emits ``reingest_needs_file`` and returns None.
        Returns the NEW session id."""
        now = self._now()
        prev = self.conn.execute(
            "SELECT * FROM ingest_files WHERE id=?", (ingest_file_id,)
        ).fetchone()
        if prev is None:
            raise ValueError(f"reingest: no ingest_files id={ingest_file_id!r}")
        sha = prev["sha256"]
        staged = self._staged_path_for_session(prev["session_id"])
        if staged is None or not Path(staged).exists():
            _emit_event(self.conn, "reingest_needs_file",
                        {"sha256": sha, "original_name": prev["original_name"]}, now)
            return None
        attempt = _latest_attempt(self.conn, sha) + 1
        row_id = _claim(
            self.conn,
            sha256=sha,
            attempt=attempt,
            size_bytes=int(prev["size_bytes"]),
            original_path=prev["original_path"],
            original_name=prev["original_name"],
            source_kind=prev["source_kind"],
            now=now,
        )
        if row_id is None:  # pragma: no cover - unique attempt just computed
            return None
        # Reuse the staged audio: no re-copy, so the original is not even read. The
        # fresh session + segment + ingest link land in one transaction.
        session_id = self._map_session_txn(row_id, staged, now)
        self._enqueue_row(row_id, session_id, staged, prev["original_name"])
        return session_id

    def _staged_path_for_session(self, session_id: Optional[int]) -> Optional[str]:
        if session_id is None:
            return None
        row = self.conn.execute(
            "SELECT media_path FROM segments WHERE session_id=? AND source='file' "
            "ORDER BY seq LIMIT 1",
            (session_id,),
        ).fetchone()
        return row["media_path"] if row is not None else None

    # -- production thread wrapper (trivial; logic is in poll_once) ------------

    def run(
        self,
        stop: threading.Event,
        interval_s: float = 2.0,
        sleep: Optional[Callable[[float], object]] = None,
    ) -> None:
        """Production watcher loop: reconcile once, then poll on an interval until
        ``stop`` is set. ``sleep`` defaults to ``stop.wait`` (an interruptible sleep,
        so shutdown is prompt and there is no busy loop). Injectable so a test can
        drive N cycles with no real time passing."""
        _sleep = sleep if sleep is not None else stop.wait
        self.reconcile()
        while not stop.is_set():
            self.poll_once()
            _sleep(interval_s)

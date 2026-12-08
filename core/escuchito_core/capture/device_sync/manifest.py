"""Durable unresolved-pull manifest (crash-recovery for the non-starvable drain).

The drain does a DESTRUCTIVE read: a completed READ of a CLOSED device file makes the
firmware DELETE it. The drain then does a confirmation LIST and, only if the file is
AUTHORITATIVELY absent, publishes the staged bytes and dedup-marks the file_ts. The round-2
fix correctly refuses to publish when that confirmation LIST errors -- but that leaves the
already-pulled bytes STRANDED: the device no longer lists the file, so no later drain re-pulls
it, and nothing scans the staging dir. That is user-visible loss of audio that was already
pulled off the device.

This module closes that hole with a small, crash-safe SIDECAR (NOT a DB table -- the schema is
frozen). BEFORE the destructive READ command is issued, the drain writes an ``intent`` marker
beside the staging path. After READ returns, it fsyncs the completed staging file and replaces
the intent with a ``finalized`` marker carrying size + sha256. Presence of either state == an
unresolved pull. A later ``pipeline.reconcile`` pass enumerates the markers, does an authoritative
device LIST, and either recovers the stranded bytes (file confirmed gone) or discards them (file
still present, so the destructive read did not consume it) -- so no pulled audio is ever lost to
a failed confirm or a crash, including the post-EOF/pre-marker window.

Crash-safety primitives:
  - every marker state is written temp-then-``os.replace`` (atomic), fsync'd, and followed by an
    fsync of its containing directory, so a crash observes a durable COMPLETE state, never a
    half-written file or a rename that existed only in the directory cache.
  - a finalized marker records size + sha256 of the fsync'd staged bytes, so reconcile can
    VALIDATE the copy before ever publishing it (never publish a corrupt/partial file).
  - all removals tolerate an already-absent target, so cleanup is idempotent under a crash that
    re-runs it.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from ...fs_durability import Unsupported, fsync_directory
from ...pipeline._timeutil import now as _default_now
from .._log import get

log = get("device_sync.manifest")

# Written alongside the staging file, whose name is device-scoped (cross-device collision fix):
# `pull-<device_id>-<file_ts>.blocks` -> `pull-<device_id>-<file_ts>.blocks.pending.json`.
MARKER_SUFFIX = ".pending.json"
_TMP_SUFFIX = ".tmp"
INTENT = "intent"
FINALIZED = "finalized"
# FR-60. A pull whose staged bytes are SHORT of the device-listed size while the device
# copy is authoritatively gone. It is terminal for the automatic pipeline: no reconcile
# may ever promote or publish it, because a short intent has no EOF proof and the deficit
# is a truncation. It exists as a distinct state rather than as a repeated ERROR log so
# that (a) the transition is emitted ONCE, as an event a human can be shown, and (b) later
# reconciles recognise it and stop re-deciding a question already decided.
STRANDED = "stranded"
# C22. A finalized pull whose device copy is authoritatively gone and whose staged bytes,
# though they match the marker's size and sha256, parse to no frames. Terminal for the same
# reason as STRANDED: the verdict cannot change, so it is decided once and later reconciles
# skip it, rather than re-deciding it with a device LIST and an ERROR on every pass (the
# 2026-10-05 to 10-14 loop). The bytes are kept for a human; the state authorises nothing.
UNPARSEABLE = "unparseable"

NowFn = Callable[[], datetime]


@dataclass(frozen=True)
class PendingMarker:
    """One unresolved pull whose destructive READ may be intended or completed."""

    device_id: str
    file_ts: int
    staged_path: str
    created_at: str
    state: str
    expected_size_bytes: int | None
    size_bytes: int | None
    sha256: str | None
    # The codec the CONNECTED device reported when this pull was issued. Recovery can
    # happen months later with the device in a drawer, so the value has to travel with
    # the bytes; SUPPORTED_CODEC_IDS is {20, 21} and the frames already ARE one of them,
    # so guessing writes a durable false label into the container header. None means a
    # marker written before this field existed, and the caller must say so rather than
    # assume.
    codec_id: int | None = None

    @property
    def staged(self) -> Path:
        return Path(self.staged_path)


def marker_path_for(staged_path) -> Path:
    """The marker path for a staging file (``<staged>.pending.json``)."""
    staged_path = Path(staged_path)
    return staged_path.with_name(staged_path.name + MARKER_SUFFIX)


def makedirs_durable(path) -> None:
    """Create ``path`` (and any missing ancestors) with every NEW directory entry made durable.

    INVARIANT (load-bearing): fsyncing a directory persists its OWN entries, NOT the entry that
    names it inside its parent. So creating a dir and fsyncing only that dir still lets a power
    loss roll the dir's entry back out of its parent -- losing the marker/media written into it
    despite their inner fsync (the first-use durability hole). This creates each missing level
    shallowest-last and fsyncs each new directory's PARENT up the chain, so the directory entry is
    on stable storage before anything is written inside. Existing directories are left untouched
    (idempotent); a level created concurrently is another writer's durability concern, not ours.
    """
    path = Path(path)
    missing: list[Path] = []
    probe = path
    while not probe.exists():
        missing.append(probe)
        if probe.parent == probe:  # reached the filesystem root
            break
        probe = probe.parent
    for new_dir in reversed(missing):  # shallowest ancestor first
        try:
            new_dir.mkdir()
        except FileExistsError:
            continue  # a concurrent creator won the race; its parent-fsync is that writer's job
        # RAISE: the marker tree's durability gates destroying the on-device copy. A
        # platform that cannot prove the directory entry must not run the drain at all.
        #
        # REMOVE-ON-FAILURE is what makes that RAISE actually fail-closed. Without it the
        # directory survives the raise, the next call's `probe.exists()` walk treats it as
        # pre-existing, and the sync is never retried -- so a caller that retries silently
        # obtains an unproven directory tree. Only the level THIS iteration created is
        # removed, and only if still empty, so a concurrent writer's tree is never touched.
        try:
            fsync_directory(new_dir.parent, on_unsupported=Unsupported.RAISE)
        except BaseException:
            try:
                new_dir.rmdir()
            except OSError:
                pass  # non-empty or already gone: another writer owns it now
            raise


def sha256_file(path) -> str:
    """Stream a file through sha256 (staged pulls are small; chunked anyway)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_marker_payload(marker: Path, payload: dict) -> Path:
    """Atomically install one marker state and durably persist its directory entry."""
    tmp = marker.with_name(marker.name + _TMP_SUFFIX)
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, marker)  # atomic on the same filesystem
        # INVARIANT (load-bearing): fsyncing the marker file does NOT make its rename durable.
        # The directory must also reach stable storage before CMD_READ may destroy the device
        # copy; otherwise a power loss can roll the directory entry back to "no marker".
        # RAISE, therefore: this sync is a safety PRECONDITION for deleting the only other
        # copy of the audio, not a durability improvement. A platform that cannot provide it
        # must fail here rather than delete device audio against an unprovable marker.
        fsync_directory(marker.parent, on_unsupported=Unsupported.RAISE)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return marker


def write_pull_intent(
    staged_path,
    *,
    device_id: str,
    file_ts: int,
    expected_size_bytes: int | None = None,
    codec_id: int | None = None,
    now_fn: NowFn = _default_now,
) -> Path:
    """Durably record a destructive READ intent before the command is issued.

    An intent deliberately has no size/hash: the staging file is still empty and may be written
    by the upcoming READ. Reconcile decides an intent by authoritative device presence first.
    If the file remains on-device, it was not destructively consumed and the local snapshot is
    discarded; if absent, the staging copy is the only remaining recovery source.
    """
    staged_path = Path(staged_path)
    marker = marker_path_for(staged_path)
    payload = {
        "schema": 2,
        "state": INTENT,
        "device_id": device_id,
        "file_ts": int(file_ts),
        "staged_path": str(staged_path),
        "expected_size_bytes": (
            None if expected_size_bytes is None else int(expected_size_bytes)
        ),
        "size_bytes": None,
        "sha256": None,
        "codec_id": None if codec_id is None else int(codec_id),
        "created_at": now_fn().isoformat(),
    }
    _write_marker_payload(marker, payload)
    log.debug("wrote pull intent %s (file_ts=%d)", marker.name, file_ts)
    return marker


def write_pending_marker(
    staged_path,
    *,
    device_id: str,
    file_ts: int,
    expected_size_bytes: int | None = None,
    codec_id: int | None = None,
    now_fn: NowFn = _default_now,
) -> Path:
    """Fsync staged bytes, then atomically finalize their unresolved-pull marker.

    This replaces a pre-READ intent only AFTER the completed staging file itself is durable.
    Direct callers may also use it to seed a finalized recovery marker. Records size + sha256 so
    reconcile can validate the copy. The temp file, atomic replace, and containing-directory fsync
    mean a crash sees either the prior intent or the complete finalized state.
    """
    staged_path = Path(staged_path)
    marker = marker_path_for(staged_path)
    # INVARIANT (load-bearing): the marker may claim a hash only after every staged byte is on
    # stable storage. A flush()/close() alone reaches the kernel, not necessarily the device.
    with open(staged_path, "rb") as staged_fh:
        os.fsync(staged_fh.fileno())
    payload = {
        "schema": 2,
        "state": FINALIZED,
        "device_id": device_id,
        "file_ts": int(file_ts),
        "staged_path": str(staged_path),
        "expected_size_bytes": (
            None if expected_size_bytes is None else int(expected_size_bytes)
        ),
        "size_bytes": staged_path.stat().st_size,
        "sha256": sha256_file(staged_path),
        "codec_id": None if codec_id is None else int(codec_id),
        "created_at": now_fn().isoformat(),
    }
    _write_marker_payload(marker, payload)
    log.debug("wrote pending marker %s (file_ts=%d, %d bytes)",
              marker.name, file_ts, payload["size_bytes"])
    return marker


def write_stranded_marker(
    staged_path,
    *,
    device_id: str,
    file_ts: int,
    expected_size_bytes: int | None,
    codec_id: int | None = None,
    now_fn: NowFn = _default_now,
) -> Path:
    """Atomically mark an unresolvable short pull as STRANDED (FR-60).

    Records size + sha256 over the bytes that DID land, exactly as the finalized writer
    does, because a human recovering these later needs the same integrity evidence.
    ``expected_size_bytes`` is retained unchanged so the deficit stays computable from the
    marker alone, without a device that no longer holds the file.

    The bytes are fsync'd before the marker claims a hash, the same invariant the finalized
    writer keeps. What this state does NOT do is authorise anything: it is a label on a
    dead end, and only the explicit operator recovery may act on it.
    """
    staged_path = Path(staged_path)
    marker = marker_path_for(staged_path)
    with open(staged_path, "rb") as staged_fh:
        os.fsync(staged_fh.fileno())
    payload = {
        "schema": 2,
        "state": STRANDED,
        "device_id": device_id,
        "file_ts": int(file_ts),
        "staged_path": str(staged_path),
        "expected_size_bytes": (
            None if expected_size_bytes is None else int(expected_size_bytes)
        ),
        "size_bytes": staged_path.stat().st_size,
        "sha256": sha256_file(staged_path),
        "codec_id": None if codec_id is None else int(codec_id),
        "created_at": now_fn().isoformat(),
    }
    _write_marker_payload(marker, payload)
    log.warning("marked pull %s STRANDED (file_ts=%d, %d of %s bytes)", marker.name,
                file_ts, payload["size_bytes"], expected_size_bytes)
    return marker


def write_unparseable_marker(
    marker_path,
    marker: PendingMarker,
    *,
    now_fn: NowFn = _default_now,
) -> Path:
    """Atomically relabel a FINALIZED marker UNPARSEABLE (C22), keeping its evidence.

    The size and sha256 are carried over unchanged: the caller has just validated the staged
    bytes against them, so they still describe the copy a human will find. Nothing is fsync'd
    beyond the marker itself, because finalizing already made those bytes durable.
    """
    if marker.state != FINALIZED:
        raise ValueError(f"only a finalized marker can be marked unparseable, not {marker.state!r}")
    payload = {
        "schema": 2,
        "state": UNPARSEABLE,
        "device_id": marker.device_id,
        "file_ts": marker.file_ts,
        "staged_path": marker.staged_path,
        "expected_size_bytes": marker.expected_size_bytes,
        "size_bytes": marker.size_bytes,
        "sha256": marker.sha256,
        "codec_id": marker.codec_id,
        "created_at": now_fn().isoformat(),
    }
    marker_path = _write_marker_payload(Path(marker_path), payload)
    log.debug("marked pull %s unparseable (file_ts=%d)", marker_path.name, marker.file_ts)
    return marker_path


def read_pending_marker(marker_path) -> PendingMarker:
    """Parse a marker file. Raises OSError / ValueError (incl. JSONDecodeError) / KeyError on a
    malformed or unreadable marker so the caller can leave it for a human rather than guess."""
    data = json.loads(Path(marker_path).read_text(encoding="utf-8"))
    state = str(data.get("state", FINALIZED))  # schema-1 markers were always finalized
    if state not in (INTENT, FINALIZED, STRANDED, UNPARSEABLE):
        raise ValueError(f"unknown pending-marker state {state!r}")
    size_bytes = data.get("size_bytes")
    digest = data.get("sha256")
    return PendingMarker(
        device_id=str(data["device_id"]),
        file_ts=int(data["file_ts"]),
        staged_path=str(data["staged_path"]),
        created_at=str(data["created_at"]),
        state=state,
        expected_size_bytes=(
            None if data.get("expected_size_bytes") is None
            else int(data["expected_size_bytes"])
        ),
        size_bytes=None if size_bytes is None else int(size_bytes),
        sha256=None if digest is None else str(digest),
        codec_id=(None if data.get("codec_id") is None else int(data["codec_id"])),
    )


def remove_pending_marker(marker_path) -> None:
    """Remove a marker (and any stray temp) idempotently -- a missing target is not an error."""
    marker_path = Path(marker_path)
    marker_path.unlink(missing_ok=True)
    marker_path.with_name(marker_path.name + _TMP_SUFFIX).unlink(missing_ok=True)


def iter_pending_markers(staging_dir) -> list[Path]:
    """Every unresolved-pull marker currently in the staging dir (name-based, so it never
    depends on a marker's content being hydrated)."""
    staging_dir = Path(staging_dir)
    if not staging_dir.exists():
        return []
    return sorted(staging_dir.glob("*" + MARKER_SUFFIX))


# States whose marker carries integrity evidence, and so can be checked against its bytes.
# An INTENT never can: it is written before the READ, when the staging file is still empty.
_EVIDENCE_STATES = (FINALIZED, STRANDED)


def validate_staged(staged_path, marker: PendingMarker) -> bool:
    """True iff the staged file still matches the marker's recorded size AND sha256.

    A staging file is write-once, so a mismatch means disk corruption or a bug: reconcile must
    NEVER publish such a copy. Returns False (leave for a human) rather than raising.

    Answers INTEGRITY only, never authority. A STRANDED marker validates here when its bytes
    are intact, and that is deliberate (the FR-60 recovery has to check the same evidence
    everything else does); it does NOT make those bytes publishable. Authority to publish is
    the caller's question, and ``reconcile`` still answers it with the state, never with this
    return value."""
    staged_path = Path(staged_path)
    if marker.state not in _EVIDENCE_STATES or marker.size_bytes is None or marker.sha256 is None:
        return False
    if not staged_path.exists():
        return False
    if staged_path.stat().st_size != marker.size_bytes:
        return False
    return sha256_file(staged_path) == marker.sha256

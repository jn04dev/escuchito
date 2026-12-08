"""Local audio quarantines for junk-gated and failed segments.

The two quarantines deliberately have different lifetimes:

* ``gated/`` contains ``omi_offline`` audio the pipeline decided not to transcribe.
  That is TWO different decisions, not one: the FR-9 RMS gate rejecting low-energy
  audio (which records a score and a threshold on the row), and the FR-57 ambient
  classifier rejecting audio provably recorded inside a closed standby window
  (which measures nothing and records a ``standby_ambient`` reason instead). Both
  are recoverable for seven days and then eligible for automatic purge, which is
  why they share a directory. Anything reading these files to TUNE the gate must
  filter to the scored kind: an ambient reject carries no score to tune against.
* ``failed/`` contains audio whose transcription failed. Nothing in this module
  automatically purges that directory. Audio leaves it only through the explicit
  retry and delete actions below.

Callers supply the app-support audio root. This module never derives or hardcodes
a vault path, and it never writes outside that supplied local root.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import BinaryIO, Iterator, Optional, Union

from ..db.tx import require_autocommit
from ..fs_durability import Unsupported, fsync_directory
from ._rowutil import value as _value
from ._timeutil import now as _default_now


log = logging.getLogger(__name__)

GATED_RETENTION = timedelta(days=7)
PARTIAL_PREFIX = ".partial-"
RESERVATION_PREFIX = ".reserved-"


class QuarantineKind(str, Enum):
    """The two intentionally distinct audio quarantines."""

    GATED = "gated"
    FAILED = "failed"


@dataclass(frozen=True)
class QuarantineMove:
    """A completed move, including enough information to compensate it."""

    source: Path
    path: Path
    kind: QuarantineKind
    quarantined_at: datetime


@dataclass(frozen=True)
class QuarantineCopy:
    """A durable quarantined copy or reservation with its source retained."""

    source: Path
    path: Path
    kind: QuarantineKind
    quarantined_at: datetime
    size_bytes: int
    published: bool = True

    @property
    def evidence_path(self) -> Path:
        """Return the durable name that currently proves this copy exists."""
        if self.published:
            return self.path
        return self.path.with_name(f"{RESERVATION_PREFIX}{self.path.name}")


def _aware(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("quarantine timestamps must be timezone-aware")
    return now


def _kind(value: Union[QuarantineKind, str]) -> QuarantineKind:
    try:
        return value if isinstance(value, QuarantineKind) else QuarantineKind(value)
    except ValueError as exc:
        raise ValueError(f"unknown quarantine kind: {value!r}") from exc


def quarantine_dir(
    app_support_root: Union[str, Path],
    kind: Union[QuarantineKind, str],
    *,
    vault_root: Union[str, Path],
) -> Path:
    """Return the display path for a quarantine outside the configured vault.

    This path validation is only an early configuration check. Filesystem
    operations use ``_open_quarantine_dir`` and its retained descriptors, because
    validating a name and later operating on that name is vulnerable to swaps.
    """
    if vault_root is None:
        raise ValueError("vault_root is required for quarantine safety validation")
    configured_root = Path(app_support_root).expanduser().absolute()
    root = configured_root.resolve()
    vault = Path(vault_root).expanduser().resolve()
    if _contains(root, vault) or _contains(vault, root):
        raise ValueError(
            f"quarantine root and vault root must be disjoint: "
            f"quarantine={root} vault={vault}"
        )

    directory = configured_root / _kind(kind).value
    if directory.is_symlink():
        raise ValueError(f"quarantine directory must not be a symlink: {directory}")
    if directory.exists() and not directory.is_dir():
        raise ValueError(f"quarantine path is not a directory: {directory}")
    return directory


def _contains(parent: Path, child: Path) -> bool:
    """Return whether an existing ``child`` ancestor is exactly ``parent``.

    ``Path.resolve`` preserves caller-supplied case on case-insensitive APFS.
    Walking the child's existing ancestors and comparing device/inode identity
    catches those aliases and a symlink that resolves to ``parent`` itself. It
    does not prove containment when a symlink resolves to a directory below the
    middle of ``parent``; destructive callers use retained-fd identity checks.
    The lexical fallback only matters when the proposed parent does not exist.
    """
    parent = Path(parent).expanduser().absolute()
    child = Path(child).expanduser().absolute()
    try:
        parent_info = os.stat(parent)
    except (FileNotFoundError, NotADirectoryError):
        resolved_parent = Path(os.path.realpath(parent))
        resolved_child = Path(os.path.realpath(child))
        try:
            resolved_child.relative_to(resolved_parent)
            return True
        except ValueError:
            return False

    expected = parent_info.st_dev, parent_info.st_ino
    for candidate in (child, *child.parents):
        try:
            info = os.stat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if (info.st_dev, info.st_ino) == expected:
            return True
    return False


def _same_file(left: Path, right: Path) -> bool:
    """Compare existing paths by identity, including case and symlink aliases."""
    try:
        return os.path.samefile(left, right)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _directory_flags() -> int:
    required = ("O_DIRECTORY", "O_NOFOLLOW")
    if any(not hasattr(os, name) for name in required):
        raise RuntimeError("safe quarantine directories require O_DIRECTORY and O_NOFOLLOW")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    return flags


def _identity(descriptor: int) -> tuple[int, int]:
    info = os.fstat(descriptor)
    return info.st_dev, info.st_ino


def _fd_contains(parent_fd: int, child_fd: int) -> bool:
    """Compare stable directory objects by walking parents from an open fd."""
    expected = _identity(parent_fd)
    current = os.dup(child_fd)
    try:
        while True:
            current_identity = _identity(current)
            if current_identity == expected:
                return True
            parent = os.open("..", _directory_flags(), dir_fd=current)
            if _identity(parent) == current_identity:
                os.close(parent)
                return False
            os.close(current)
            current = parent
    finally:
        os.close(current)


def _require_named_directory(path: Path, descriptor: int) -> None:
    """Refuse a renamed or symlink-swapped path while retaining the safe fd."""
    try:
        named = os.stat(path, follow_symlinks=False)
    except FileNotFoundError as exc:
        raise ValueError(f"quarantine directory changed during operation: {path}") from exc
    if not stat.S_ISDIR(named.st_mode) or (named.st_dev, named.st_ino) != _identity(
        descriptor
    ):
        raise ValueError(f"quarantine directory changed or became a symlink: {path}")


@dataclass(frozen=True)
class _QuarantineDirectory:
    path: Path
    root_path: Path
    descriptor: int
    root_descriptor: int

    def require_stable(self) -> None:
        _require_named_directory(self.root_path, self.root_descriptor)
        _require_named_directory(self.path, self.descriptor)
        if not _fd_contains(self.root_descriptor, self.descriptor):
            raise ValueError(f"quarantine directory moved outside its root: {self.path}")

    def accepts(self, path: Union[str, Path]) -> bool:
        candidate = Path(path).expanduser().absolute()
        if candidate.name in ("", ".", ".."):
            return False
        try:
            parent = os.stat(candidate.parent)
        except (FileNotFoundError, NotADirectoryError):
            return False
        return (parent.st_dev, parent.st_ino) == _identity(self.descriptor)


def _open_directory(path: Path) -> int:
    try:
        return os.open(path, _directory_flags())
    except OSError as exc:
        raise ValueError(f"quarantine path must be a real directory: {path}") from exc


@contextmanager
def _open_quarantine_dir(
    app_support_root: Union[str, Path],
    kind: Union[QuarantineKind, str],
    *,
    vault_root: Union[str, Path],
    create: bool,
) -> Iterator[Optional[_QuarantineDirectory]]:
    """Open and retain the root and kind directory used by every operation."""
    resolved_kind = _kind(kind)
    root_path = Path(app_support_root).expanduser().absolute()
    path = quarantine_dir(root_path, resolved_kind, vault_root=vault_root)
    vault_path = Path(vault_root).expanduser().resolve()

    if not root_path.exists():
        if root_path.is_symlink():
            raise ValueError(f"quarantine root must not be a symlink: {root_path}")
        if not create:
            yield None
            return
        root_path.mkdir(parents=True, exist_ok=True)

    root_fd = _open_directory(root_path)
    vault_fd: Optional[int] = None
    directory_fd: Optional[int] = None
    try:
        if vault_path.exists():
            vault_fd = _open_directory(vault_path)
            if _fd_contains(vault_fd, root_fd) or _fd_contains(root_fd, vault_fd):
                raise ValueError(
                    "quarantine root and vault root must be stable disjoint directories"
                )
        _require_named_directory(root_path, root_fd)

        created = False
        if create:
            try:
                os.mkdir(resolved_kind.value, 0o700, dir_fd=root_fd)
                created = True
            except FileExistsError:
                pass
        try:
            directory_fd = os.open(
                resolved_kind.value, _directory_flags(), dir_fd=root_fd
            )
        except FileNotFoundError:
            if not create:
                yield None
                return
            raise

        if created:
            # This fsync owns durability of the newly-created directory entry.
            os.fsync(root_fd)
        directory = _QuarantineDirectory(path, root_path, directory_fd, root_fd)
        directory.require_stable()
        if vault_fd is not None and (
            _fd_contains(vault_fd, directory_fd)
            or _fd_contains(directory_fd, vault_fd)
        ):
            raise ValueError("quarantine directory and vault must be disjoint")
        yield directory
    finally:
        if directory_fd is not None:
            os.close(directory_fd)
        if vault_fd is not None:
            os.close(vault_fd)
        os.close(root_fd)


def _write_flags() -> int:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    return flags


@contextmanager
def _unique_destination(
    directory: _QuarantineDirectory, name: str, *, publish: bool = True
) -> Iterator[tuple[Path, BinaryIO]]:
    """Yield an open reservation and optionally publish its final name.

    This context owns the file and directory fsyncs. A withheld copy uses the
    live ``.reserved-`` namespace, which startup partial-copy scavenging never
    inspects. On any Python-level failure it removes whichever name it installed.
    """
    directory.require_stable()
    original = Path(name).name
    stem = Path(original).stem
    suffix = Path(original).suffix
    while True:
        final_name = f"{stem}-{uuid.uuid4().hex}{suffix}"
        prefix = PARTIAL_PREFIX if publish else RESERVATION_PREFIX
        reservation_name = f"{prefix}{final_name}"
        try:
            descriptor = os.open(
                reservation_name, _write_flags(), 0o600, dir_fd=directory.descriptor
            )
        except FileExistsError:
            continue
        try:
            os.stat(final_name, dir_fd=directory.descriptor, follow_symlinks=False)
        except FileNotFoundError:
            break
        else:
            os.close(descriptor)
            os.unlink(reservation_name, dir_fd=directory.descriptor)

    installed = False
    try:
        with os.fdopen(descriptor, "wb") as copied:
            yield directory.path / final_name, copied
            copied.flush()
            os.fsync(copied.fileno())
        if publish:
            directory.require_stable()
            os.rename(
                reservation_name,
                final_name,
                src_dir_fd=directory.descriptor,
                dst_dir_fd=directory.descriptor,
            )
            installed = True
        os.fsync(directory.descriptor)
        directory.require_stable()
    except BaseException:
        cleanup_name = final_name if installed else reservation_name
        try:
            os.unlink(cleanup_name, dir_fd=directory.descriptor)
        except FileNotFoundError:
            pass
        else:
            os.fsync(directory.descriptor)
        raise


def _fsync_directory(directory: Path) -> None:
    """Make a directory-entry change durable or fail the operation loudly.

    RAISE policy: every caller moves or copies audio that may be the only remaining copy,
    so an unprovable directory entry must STOP the operation rather than let it proceed
    unrecorded. Kept as a named module-level wrapper on purpose -- the crash-injection
    tests patch this exact symbol to fail at the post-fsync boundary.
    """
    fsync_directory(directory, on_unsupported=Unsupported.RAISE)


def _copy_to_reservation(source: Path, copied: BinaryIO) -> int:
    """Copy from one stable source descriptor and verify it did not change."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    source_fd = os.open(source, flags)
    with os.fdopen(source_fd, "rb") as original:
        before = os.fstat(original.fileno())
        shutil.copyfileobj(original, copied)
        after = os.fstat(original.fileno())
    copied.flush()
    size_bytes = copied.tell()
    if (
        (before.st_dev, before.st_ino, before.st_size)
        != (after.st_dev, after.st_ino, after.st_size)
        or size_bytes != before.st_size
        or os.fstat(copied.fileno()).st_size != size_bytes
    ):
        raise OSError(f"quarantine copy size mismatch or source changed: {source}")
    return size_bytes


def _copy_audio(
    audio_path: Union[str, Path],
    app_support_root: Union[str, Path],
    kind: Union[QuarantineKind, str],
    *,
    vault_root: Union[str, Path],
    now: Optional[datetime] = None,
    publish: bool,
) -> QuarantineCopy:
    source = Path(audio_path).expanduser().absolute()
    if not source.is_file():
        raise FileNotFoundError(f"audio to quarantine is not a file: {source}")

    quarantined_at = _aware(now) if now is not None else None
    resolved_kind = _kind(kind)
    with _open_quarantine_dir(
        app_support_root,
        resolved_kind,
        vault_root=vault_root,
        create=True,
    ) as directory:
        assert directory is not None
        if directory.accepts(source):
            raise ValueError(f"audio is already in {resolved_kind.value}/: {source}")
        allocation = _unique_destination(directory, source.name, publish=publish)
        with allocation as (destination, copied):
            size_bytes = _copy_to_reservation(source, copied)
            wall_clock = _aware(_default_now())
            if quarantined_at is None:
                quarantined_at = wall_clock
            timestamp = wall_clock.timestamp()
            os.utime(copied.fileno(), (timestamp, timestamp))

    assert quarantined_at is not None
    log.info(
        "quarantine copy kind=%s source=%s destination=%s published=%s at=%s",
        resolved_kind.value,
        source,
        destination,
        publish,
        quarantined_at.isoformat(),
    )
    return QuarantineCopy(
        source,
        destination,
        resolved_kind,
        quarantined_at,
        size_bytes,
        published=publish,
    )


def copy_audio(
    audio_path: Union[str, Path],
    app_support_root: Union[str, Path],
    kind: Union[QuarantineKind, str],
    *,
    vault_root: Union[str, Path],
    now: Optional[datetime] = None,
) -> QuarantineCopy:
    """Durably copy audio into a no-clobber quarantine destination.

    ``now`` is the logical audit timestamp retained in the returned evidence.
    The destination mtime is sampled independently from the real wall clock so
    an old segment timestamp cannot shorten the gated recovery window.
    """
    return _copy_audio(
        audio_path,
        app_support_root,
        kind,
        vault_root=vault_root,
        now=now,
        publish=True,
    )


def _reserve_failed_audio(
    audio_path: Union[str, Path],
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
    now: Optional[datetime] = None,
) -> QuarantineCopy:
    """Durably copy failed audio under a live, non-scavenged reservation."""
    return _copy_audio(
        audio_path,
        app_support_root,
        QuarantineKind.FAILED,
        vault_root=vault_root,
        now=now,
        publish=False,
    )


def _publish_reserved_copy(
    copied: QuarantineCopy,
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
) -> None:
    """Publish a reserved copy without ever replacing an existing final file."""
    if copied.published:
        raise ValueError("quarantine copy has no reservation to publish")
    reservation = copied.evidence_path
    with _open_quarantine_dir(
        app_support_root,
        copied.kind,
        vault_root=vault_root,
        create=False,
    ) as directory:
        if (
            directory is None
            or not directory.accepts(copied.path)
            or not directory.accepts(reservation)
        ):
            raise ValueError(
                f"quarantine reservation is outside its directory: {reservation}"
            )
        directory.require_stable()
        os.link(
            reservation.name,
            copied.path.name,
            src_dir_fd=directory.descriptor,
            dst_dir_fd=directory.descriptor,
            follow_symlinks=False,
        )
        os.fsync(directory.descriptor)
        directory.require_stable()
        os.unlink(reservation.name, dir_fd=directory.descriptor)
        os.fsync(directory.descriptor)
        directory.require_stable()


def move_audio(
    audio_path: Union[str, Path],
    app_support_root: Union[str, Path],
    kind: Union[QuarantineKind, str],
    *,
    vault_root: Union[str, Path],
    now: Optional[datetime] = None,
) -> QuarantineMove:
    """Move one audio file into ``gated/`` or ``failed/`` under app support.

    The destination modification time is the real copy time. ``gated/`` purge
    uses that time rather than ``now`` or the source's older capture timestamp.
    """
    copied = copy_audio(
        audio_path,
        app_support_root,
        kind,
        vault_root=vault_root,
        now=now,
    )
    copied.source.unlink()
    _fsync_directory(copied.source.parent)
    log.info(
        "quarantine move kind=%s source=%s destination=%s at=%s",
        copied.kind.value,
        copied.source,
        copied.path,
        copied.quarantined_at.isoformat(),
    )
    return QuarantineMove(
        copied.source, copied.path, copied.kind, copied.quarantined_at
    )


def restore_audio(move: QuarantineMove) -> None:
    """Compensate a completed quarantine move after a later state-write error."""
    if not move.path.exists():
        return
    if move.source.exists():
        log.error(
            "quarantine restore found occupied source; retained quarantine=%s source=%s",
            move.path,
            move.source,
        )
        return
    move.source.parent.mkdir(parents=True, exist_ok=True)
    os.replace(move.path, move.source)
    _fsync_directory(move.source.parent)
    _fsync_directory(move.path.parent)
    log.warning(
        "quarantine move restored after state error source=%s quarantine=%s",
        move.source,
        move.path,
    )


def is_gated_purgeable(
    path: Union[str, Path],
    *,
    now: Optional[datetime] = None,
    retention: timedelta = GATED_RETENTION,
) -> bool:
    """True when a gated file has reached its retention age."""
    if retention.total_seconds() < 0:
        raise ValueError("retention must not be negative")
    instant = _aware(now if now is not None else _default_now())
    candidate = Path(path)
    try:
        quarantined_at = datetime.fromtimestamp(
            candidate.stat().st_mtime, tz=timezone.utc
        )
    except FileNotFoundError:
        return False
    return instant.astimezone(timezone.utc) - quarantined_at >= retention


def purge_gated(
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
    now: Optional[datetime] = None,
    retention: timedelta = GATED_RETENTION,
) -> list[Path]:
    """Delete eligible ``gated/`` files and never inspect ``failed/``."""
    if retention.total_seconds() < 0:
        raise ValueError("retention must not be negative")
    instant = _aware(now if now is not None else _default_now())
    purged: list[Path] = []
    with _open_quarantine_dir(
        app_support_root,
        QuarantineKind.GATED,
        vault_root=vault_root,
        create=False,
    ) as directory:
        if directory is None:
            return []
        directory.require_stable()
        with os.scandir(directory.descriptor) as entries:
            candidates = sorted(
                (
                    entry.name,
                    entry.stat(follow_symlinks=False),
                )
                for entry in entries
            )
        for name, info in candidates:
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                continue
            quarantined_at = datetime.fromtimestamp(
                info.st_mtime, tz=timezone.utc
            )
            if instant.astimezone(timezone.utc) - quarantined_at < retention:
                continue
            directory.require_stable()
            try:
                os.unlink(name, dir_fd=directory.descriptor)
            except FileNotFoundError:
                continue
            directory.require_stable()
            candidate = directory.path / name
            purged.append(candidate)
            log.info(
                "quarantine purge kind=gated path=%s at=%s retention_days=%s",
                candidate,
                instant.isoformat(),
                retention.total_seconds() / 86400.0,
            )
        if purged:
            os.fsync(directory.descriptor)
    return purged


def _failed_row(conn: sqlite3.Connection, segment_id: int):
    row = conn.execute(
        "SELECT id, status, media_path, error FROM segments WHERE id=?",
        (segment_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"no segment id={segment_id!r}")
    return row


def quarantine_failed(
    conn: sqlite3.Connection,
    segment_id: int,
    audio_path: Union[str, Path],
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
    error: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Path:
    """Retain failed-transcription audio indefinitely and mark its segment.

    Repeated failure after a retry is idempotent when the audio already lives in
    ``failed/``. A new quarantine uses the shared durable transition intent, so
    the copy and row remain reconcilable across a process death after unlink.
    """
    from .gated_transition import (
        _clear_gate_intent,
        _commit_failed_transition,
        _delete_original_after_commit,
        _new_failed_intent,
        _require_intent_store,
    )

    row = _failed_row(conn, segment_id)
    status = str(_value(row, "status", 1))
    row_media = _value(row, "media_path", 2)
    source_error = _value(row, "error", 3)
    if not row_media:
        raise ValueError(f"segment {segment_id} has no audio path to quarantine")
    requested = Path(audio_path).expanduser().absolute()
    source = Path(row_media).expanduser().absolute()
    if not _same_file(requested, source):
        raise ValueError(
            f"failed audio does not match segment {segment_id} media_path: {requested}"
        )
    _require_intent_store(conn)
    require_autocommit(conn, "failed quarantine")
    directory = quarantine_dir(
        app_support_root, QuarantineKind.FAILED, vault_root=vault_root
    )
    if _same_file(directory, source.parent):
        if not source.is_file():
            raise FileNotFoundError(f"failed audio is missing: {source}")
        retained = source
        cur = conn.execute(
            "UPDATE segments SET status='failed', media_path=?, "
            "error=COALESCE(?, error) WHERE id=? AND status=? AND media_path=?",
            (str(retained), error, segment_id, status, str(row_media)),
        )
        if cur.rowcount != 1:
            raise RuntimeError(
                f"segment {segment_id} changed while failed quarantine was applied"
            )
    else:
        copied = _reserve_failed_audio(
            source,
            app_support_root,
            vault_root=vault_root,
            now=now,
        )
        intent = _new_failed_intent(
            segment_id,
            copied,
            source_status=status,
            source_error=source_error,
            error=error,
        )
        _commit_failed_transition(conn, intent)
        _publish_reserved_copy(
            copied, app_support_root, vault_root=vault_root
        )
        _delete_original_after_commit(
            intent, app_support_root, vault_root=vault_root
        )
        _clear_gate_intent(conn, intent)
        retained = copied.path

    log.info(
        "transcription quarantine segment_id=%d action=failed path=%s error=%r",
        segment_id,
        retained,
        error,
    )
    return retained


def reveal_failed(conn: sqlite3.Connection, segment_id: int) -> Path:
    """Return the retained failed-audio path for the UI reveal action."""
    row = _failed_row(conn, segment_id)
    status = _value(row, "status", 1)
    media_path = _value(row, "media_path", 2)
    if status != "failed":
        raise ValueError(f"segment {segment_id} is not failed")
    if not media_path:
        raise FileNotFoundError(f"segment {segment_id} has no retained audio")
    path = Path(media_path)
    if not path.is_file():
        raise FileNotFoundError(f"retained audio is missing: {path}")
    log.info(
        "transcription quarantine segment_id=%d action=reveal path=%s",
        segment_id,
        path,
    )
    return path


def retry_failed(conn: sqlite3.Connection, segment_id: int) -> Path:
    """Requeue a failed segment while keeping its retained audio in ``failed/``."""
    path = reveal_failed(conn, segment_id)
    cur = conn.execute(
        "UPDATE segments SET status='captured', error=NULL "
        "WHERE id=? AND status='failed'",
        (segment_id,),
    )
    if cur.rowcount != 1:
        raise RuntimeError(f"segment {segment_id} changed while retry was requested")
    log.info(
        "transcription quarantine segment_id=%d action=retry path=%s",
        segment_id,
        path,
    )
    return path


def delete_failed(
    conn: sqlite3.Connection,
    segment_id: int,
    app_support_root: Union[str, Path],
    *,
    vault_root: Union[str, Path],
) -> Path:
    """Explicitly delete one failed audio file and clear its row path.

    Only a path below this root's ``failed/`` directory is accepted. The file is
    first renamed to a private tombstone, so a state-write failure can restore it.

    AUTOCOMMIT IS REQUIRED, like every sibling transition. This was the one quarantine
    entry point without the guard. Called inside a caller's transaction it renames the
    file, updates the row, and DURABLY UNLINKS the only copy of retained failed audio,
    then returns -- and the caller's transaction can still roll back, restoring a row
    that points at a file which no longer exists, with the tombstone already gone so
    nothing is left to reconcile. The filesystem half of this function cannot
    participate in the caller's rollback, so it must not run inside one.
    """
    from .quarantine_recovery import delete_tombstone_name

    require_autocommit(conn, "failed delete")
    path = reveal_failed(conn, segment_id)
    with _open_quarantine_dir(
        app_support_root,
        QuarantineKind.FAILED,
        vault_root=vault_root,
        create=False,
    ) as directory:
        if directory is None or not directory.accepts(path):
            expected = quarantine_dir(
                app_support_root, QuarantineKind.FAILED, vault_root=vault_root
            )
            raise ValueError(
                f"refusing to delete failed audio outside {expected}: {path}"
            )
        directory.require_stable()
        tombstone_name = delete_tombstone_name(path.name)
        os.rename(
            path.name,
            tombstone_name,
            src_dir_fd=directory.descriptor,
            dst_dir_fd=directory.descriptor,
        )
        # INVARIANT: the tombstone NAME must be durable before the row stops pointing at
        # the original. The rename is atomic but its directory entry is not durable
        # until synced, so without this a crash could preserve the committed row update
        # while rolling the rename back -- leaving the file under its ORIGINAL name,
        # which reconcile_delete_tombstones never inspects, and a row saying NULL. The
        # file would then be orphaned with nothing able to reclaim it. Syncing here
        # makes the tombstone the durable record of an in-progress delete, so recovery
        # can always finish it.
        #
        # The fd is synced directly rather than through fs_durability.fsync_directory,
        # matching the sync at the end of this block: the whole function already works
        # through dir_fd-relative syscalls (which is what makes it TOCTOU-safe), and a
        # path-based helper would re-resolve the directory it deliberately never names.
        #
        # INSIDE the compensation try, not before it. Placed outside, a raising fsync
        # would leave the function having already renamed the audio to its tombstone
        # while the row still pointed at the original name, so the retained audio was
        # unreachable until startup reconciliation ran. Every step that can fail after
        # the rename must be able to put the name back.
        try:
            os.fsync(directory.descriptor)
            cur = conn.execute(
                "UPDATE segments SET media_path=NULL WHERE id=? AND status='failed' "
                "AND media_path=?",
                (segment_id, str(path)),
            )
            if cur.rowcount != 1:
                raise RuntimeError(
                    f"segment {segment_id} changed while delete was requested"
                )
        except BaseException:
            os.rename(
                tombstone_name,
                path.name,
                src_dir_fd=directory.descriptor,
                dst_dir_fd=directory.descriptor,
            )
            raise

        try:
            directory.require_stable()
            os.unlink(tombstone_name, dir_fd=directory.descriptor)
        except BaseException:
            os.rename(
                tombstone_name,
                path.name,
                src_dir_fd=directory.descriptor,
                dst_dir_fd=directory.descriptor,
            )
            conn.execute(
                "UPDATE segments SET media_path=? WHERE id=? AND status='failed'",
                (str(path), segment_id),
            )
            raise

        os.fsync(directory.descriptor)
    log.info(
        "transcription quarantine segment_id=%d action=delete path=%s",
        segment_id,
        path,
    )
    return path

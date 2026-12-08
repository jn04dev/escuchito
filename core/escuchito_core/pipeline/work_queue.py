"""Priority work queue and folder-source primitives for the ingest plane.

Extracted from ``pipeline/ingest.py`` by responsibility so the queue and filesystem
snapshot primitives live in their own focused module while ``ingest.py`` re-exports
every public name for backward compatibility.
"""
from __future__ import annotations

import hashlib
import heapq
import os
import shutil
import stat as _stat
import tempfile
import threading
import uuid
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Any, List, NamedTuple, Optional, Protocol


class FileMeta(NamedTuple):
    """Identity-and-freshness fingerprint of a source file. size alone is not enough:
    an atomic same-size replacement leaves size unchanged, so inode + mtime are what
    let us notice new content dropped under a reused name."""

    size: int
    inode: int
    mtime_ns: int


class Priority(IntEnum):
    """Strict work priority. LOWER value = HIGHER priority, so the queue's
    smallest-first pop yields live before drain before ingest."""

    LIVE = 0
    DRAIN = 1
    INGEST = 2


@dataclass(frozen=True)
class WorkItem:
    """One unit of transcription work."""

    kind: str
    priority: Priority
    payload: dict
    seq: int = 0


class PriorityWorkQueue:
    """Thread-safe strict-priority FIFO queue for the worker's transcription work."""

    def __init__(self) -> None:
        self._heap: List[tuple] = []
        self._seq = 0
        self._lock = threading.Lock()

    def put(self, kind: str, priority: Priority, payload: dict) -> WorkItem:
        with self._lock:
            item = WorkItem(kind=kind, priority=priority, payload=payload, seq=self._seq)
            self._seq += 1
            heapq.heappush(self._heap, (int(priority), item.seq, item))
            return item

    def get_nowait(self) -> Optional[WorkItem]:
        with self._lock:
            if not self._heap:
                return None
            return heapq.heappop(self._heap)[2]

    def __len__(self) -> int:
        with self._lock:
            return len(self._heap)

    def snapshot_kinds(self) -> List[str]:
        """The kinds currently queued, in priority-then-FIFO dequeue order."""
        with self._lock:
            return [item.kind for _, _, item in sorted(self._heap)]


class FolderSource(Protocol):
    """The watched folder plus its staging destination, behind a seam so the
    watcher logic is testable without real audio and so the staging COPY (originals
    stay read-only) has one home."""

    def list_files(self) -> List[str]: ...
    def size_of(self, name: str) -> Optional[int]: ...
    def stat_of(self, name: str) -> Optional[FileMeta]: ...
    def copy_to_temp(self, name: str) -> Optional[Path]: ...
    def hash_path(self, path: Path) -> str: ...
    def install_temp(self, temp: Path, staged_name: str) -> Path: ...
    def discard_temp(self, temp: Path) -> None: ...
    def staged_path(self, staged_name: str) -> Path: ...


class FsFolderSource:
    """Real filesystem implementation. Reads originals (list/stat/copy) and installs
    content-addressed copies into ``staging_dir``; it NEVER opens an original for
    writing, renames one, or deletes one."""

    def __init__(self, watch_dir, staging_dir, chunk_size: int = 1 << 20) -> None:
        self.watch_dir = Path(watch_dir)
        self.staging_dir = Path(staging_dir)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self._chunk = chunk_size

    def list_files(self) -> List[str]:
        if not self.watch_dir.exists():
            return []
        out = []
        for p in sorted(self.watch_dir.iterdir()):
            if p.is_file() and not p.name.startswith("."):
                out.append(p.name)
        return out

    def size_of(self, name: str) -> Optional[int]:
        try:
            return (self.watch_dir / name).stat().st_size
        except (FileNotFoundError, OSError):
            return None

    def stat_of(self, name: str) -> Optional[FileMeta]:
        try:
            st = (self.watch_dir / name).stat()
        except (FileNotFoundError, OSError):
            return None
        return FileMeta(size=st.st_size, inode=st.st_ino, mtime_ns=st.st_mtime_ns)

    def copy_to_temp(self, name: str) -> Optional[Path]:
        """Copy the original into a PRIVATE temp file in staging and return it."""
        src = self.watch_dir / name
        fd, tmp_name = tempfile.mkstemp(prefix=".ingest-tmp-", dir=self.staging_dir)
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            shutil.copyfile(src, tmp)
        except (FileNotFoundError, OSError):
            self.discard_temp(tmp)
            return None
        return tmp

    def hash_path(self, path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(self._chunk), b""):
                h.update(block)
        return h.hexdigest()

    def install_temp(self, temp: Path, staged_name: str) -> Path:
        dest = self.staging_dir / staged_name
        with open(temp, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(temp, dest)
        try:
            _fsync_dir(self.staging_dir)
        except OSError:
            self.discard_temp(dest)
            raise
        return dest

    def discard_temp(self, temp: Path) -> None:
        try:
            Path(temp).unlink()
        except (FileNotFoundError, OSError):
            pass

    def staged_path(self, staged_name: str) -> Path:
        return self.staging_dir / staged_name


def _fsync_dir(path: Path) -> None:
    """Fsync ``path`` directory metadata; propagate real I/O errors (e.g. EIO)."""
    import errno as _errno

    dfd = os.open(path, os.O_RDONLY)
    try:
        try:
            os.fsync(dfd)
        except OSError as exc:
            if exc.errno not in (_errno.EINVAL, _errno.ENOTSUP, _errno.EPERM, _errno.EBADF):
                raise
    finally:
        os.close(dfd)


def _hash_regular_nofollow(path: Path) -> Optional[tuple[str, tuple[int, int, int]]]:
    """Hash ``path`` via an ``O_NOFOLLOW`` regular-file descriptor; return ``None`` for symlinks or errors."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            return None
        h = hashlib.sha256()
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            for block in iter(lambda: fh.read(65536), b""):
                h.update(block)
        return h.hexdigest(), (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def verify_or_repair_duplicate_media(
    conn: Any, source: Any, completed_rows: Any, temp: Path, expected_sha: str
) -> bool:
    """Coordinate duplicate media verification/repair without breaking queued work paths.

    Inspects EVERY completed attempt so an older ``processed`` row can never hide a
    newer ``captured`` segment whose staged media is missing or corrupt. Hashes existing
    staged media and prepares any verified replacement BEFORE taking ``BEGIN IMMEDIATE``
    so SQLite writers are never blocked on file I/O. Terminal or deleted segments settle
    immediately; in-flight ``transcribing`` segments or unrepairable ``captured`` segments
    stay unresolved (return ``False``). Corrupt/missing ``captured`` files inside
    ``staging_dir`` are atomically replaced in place via ``os.replace`` + directory fsync
    while ``BEGIN IMMEDIATE`` serializes against ASR claims.
    """
    from ..db.tx import immediate_transaction

    staging_dir = getattr(source, "staging_dir", None)
    staging_resolved = Path(staging_dir).resolve() if staging_dir is not None else None
    saw_transcribing = False
    verified_captured: List[tuple[int, Path, tuple[int, int, int]]] = []
    repair_targets: List[tuple[int, Path]] = []

    for r in completed_rows:
        seg = conn.execute(
            "SELECT id, media_path, status FROM segments WHERE session_id=? ORDER BY id DESC LIMIT 1",
            (r[2],),
        ).fetchone()
        if seg is None:
            continue
        seg_id, media_path, seg_status = seg[0], seg[1], seg[2]
        if seg_status == "transcribing":
            saw_transcribing = True
            continue
        if seg_status != "captured":
            continue
        if not media_path:
            return False
        mp = Path(media_path)
        verified_info = _hash_regular_nofollow(mp)
        if verified_info is not None and verified_info[0] == expected_sha:
            verified_captured.append((seg_id, mp, verified_info[1]))
            continue
        if staging_resolved is not None and mp.parent.resolve() == staging_resolved:
            repair_targets.append((seg_id, mp))
        else:
            # Captured segment has missing/corrupt/symlinked media outside staging_dir: cannot repair safely.
            return False

    if saw_transcribing:
        return False
    if not verified_captured and not repair_targets:
        # All segments are in terminal non-captured states (or deleted): nothing to repair.
        return True

    # Prepare one verified candidate per repair target BEFORE taking the DB write lock.
    prepared_map: dict[int, Path] = {}
    if repair_targets:
        if staging_dir is None:
            return False
        first_cand: Optional[Path] = None
        for idx, (seg_id, mp) in enumerate(repair_targets):
            target_suffix = mp.suffix or temp.suffix or ".wav"
            cand_name = f".{expected_sha}-r{uuid.uuid4().hex}{target_suffix}"
            cand: Optional[Path] = None
            dup_tmp: Optional[Path] = None
            try:
                if idx == 0:
                    cand = source.install_temp(temp, cand_name)
                else:
                    assert first_cand is not None
                    fd, dup_name = tempfile.mkstemp(dir=staging_dir, prefix=".dup-")
                    dup_tmp = Path(dup_name)
                    with os.fdopen(fd, "wb") as dst_fh, open(first_cand, "rb") as src_fh:
                        shutil.copyfileobj(src_fh, dst_fh)
                        dst_fh.flush()
                        os.fsync(dst_fh.fileno())
                    cand = source.install_temp(dup_tmp, cand_name)
                    dup_tmp = None
                if cand.is_file() and source.hash_path(cand) == expected_sha:
                    if first_cand is None:
                        first_cand = cand
                    prepared_map[seg_id] = cand
                else:
                    source.discard_temp(cand)
                    for prev in prepared_map.values():
                        source.discard_temp(prev)
                    return False
            except OSError:
                if dup_tmp is not None:
                    source.discard_temp(dup_tmp)
                if cand is not None:
                    source.discard_temp(cand)
                for prev in prepared_map.values():
                    source.discard_temp(prev)
                return False

    replaced_ids: set[int] = set()
    try:
        with immediate_transaction(conn):
            for v_id, v_mp, v_sig in verified_captured:
                seg = conn.execute(
                    "SELECT media_path, status FROM segments WHERE id=?", (v_id,)
                ).fetchone()
                if seg is None or seg[1] not in ("captured", "transcribing"):
                    continue
                if seg[1] == "transcribing":
                    return False
                if seg[0] != str(v_mp):
                    return False
                try:
                    st2 = os.lstat(v_mp)
                    if not _stat.S_ISREG(st2.st_mode):
                        return False
                    if (st2.st_ino, st2.st_size, st2.st_mtime_ns) != v_sig:
                        return False
                    _fsync_dir(v_mp.parent)
                except OSError:
                    return False

            for seg_id, mp in repair_targets:
                seg = conn.execute(
                    "SELECT media_path, status FROM segments WHERE id=?", (seg_id,)
                ).fetchone()
                if seg is None or seg[1] not in ("captured", "transcribing"):
                    continue
                if seg[1] == "transcribing":
                    return False
                if seg[0] != str(mp) or seg_id not in prepared_map:
                    return False
                try:
                    os.replace(prepared_map[seg_id], mp)
                    replaced_ids.add(seg_id)
                    _fsync_dir(mp.parent)
                except OSError:
                    return False
        return True
    finally:
        for seg_id, cand_path in prepared_map.items():
            if seg_id not in replaced_ids:
                source.discard_temp(cand_path)

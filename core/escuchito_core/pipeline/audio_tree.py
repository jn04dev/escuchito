"""Recursive audio-filtered folder source for hardware recorders and iCloud Inbox.

Reads audio files strictly read-only from nested recorder trees (Sony ICD-TX660/UX570,
DJI Mic 2, Zoom H1essential, Rode Wireless Pro, OM System, Philips VoiceTracer) and
iCloud Drive watch folders. Filters to the exact audio extension allowlist supported by
bundled FFmpeg and skips macOS metadata, AppleDouble ``._*`` files, hidden folders,
evicted ``.icloud`` stubs, and symlinks that escape the watched root.
"""
from __future__ import annotations

import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, FrozenSet, Iterator, List, Optional

from .work_queue import FileMeta, FsFolderSource

# Matches bundled FFmpeg in build/ffmpeg.md and shell/src-tauri/src/main.rs.
AUDIO_EXTENSIONS: FrozenSet[str] = frozenset({
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".opus", ".ogg", ".aiff", ".aif",
})

# macOS / recorder metadata directories never worth descending into.
SKIP_DIR_NAMES: FrozenSet[str] = frozenset({
    ".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
    ".DocumentRevisions-V100", "__MACOSX", "System Volume Information",
})

# Plausible recording year floor (filters unset 1970/1980 FAT/RTC epochs).
_MIN_PLAUSIBLE_EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp()


def _is_hidden_or_stub(name: str) -> bool:
    """True for dotfiles, AppleDouble ``._*`` sidecars, and evicted ``.icloud`` stubs."""
    return not name or name.startswith(".") or name.lower().endswith(".icloud")


class AudioTreeFolderSource(FsFolderSource):
    """Recursive, audio-extension-filtered ``FsFolderSource``.

    Returns sorted relative POSIX paths (for example ``REC_FILE/FOLDER01/261202_001.MP3``)
    so ``WatchIngest``'s stability gate, copy-then-SHA256 snapshot, and dedupe work
    identically on flat and nested recorder layouts without ever mutating originals.
    """

    def __init__(
        self,
        watch_dir,
        staging_dir,
        *,
        recursive: bool = True,
        extensions: FrozenSet[str] = AUDIO_EXTENSIONS,
        chunk_size: int = 1 << 20,
        anchor_dir=None,
        subpath: str = "",
        expected_dev: Optional[int] = None,
    ) -> None:
        super().__init__(watch_dir, staging_dir, chunk_size=chunk_size)
        self.recursive = bool(recursive)
        self.extensions = frozenset(ext.lower() for ext in extensions)
        self._anchor_dir: Optional[Path] = Path(anchor_dir) if anchor_dir is not None else None
        raw_sub = str(subpath or "")
        self._subpath: str = "/".join(p for p in raw_sub.rstrip("/").split("/") if p) if raw_sub else ""
        self._expected_dev: Optional[int] = expected_dev
        self._pinned_anchor_fd: Optional[int] = None
        self._copied_stats: dict[Path, os.stat_result] = {}
        self.last_scan_incomplete: bool = False

    @contextmanager
    def pinned_anchor(
        self,
        *,
        verify: Optional[Callable[[int], bool]] = None,
    ) -> Iterator[bool]:
        """Open ``anchor_dir`` ONCE, verify its volume identity, and reuse that fd for the scan.

        Closes the mount-swap window between UUID approval, ``list_files()``, ``stat_of()``,
        and ``copy_to_temp()``, and releases the descriptor on exit so USB eject stays clean.
        """
        if self._anchor_dir is None:
            yield True
            return
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self._anchor_dir, dir_flags)
        except OSError:
            self.last_scan_incomplete = True
            yield False
            return
        try:
            st = os.fstat(fd)
            if self._expected_dev is not None and st.st_dev != self._expected_dev:
                self.last_scan_incomplete = True
                yield False
                return
            if verify is not None and not verify(st.st_dev):
                self.last_scan_incomplete = True
                yield False
                return
            # Confirm the pathname still points to the same filesystem device we verified.
            try:
                path_st = os.lstat(self._anchor_dir)
                if path_st.st_dev != st.st_dev or path_st.st_ino != st.st_ino:
                    self.last_scan_incomplete = True
                    yield False
                    return
            except OSError:
                self.last_scan_incomplete = True
                yield False
                return
            self._pinned_anchor_fd = fd
            try:
                yield True
            finally:
                self._pinned_anchor_fd = None
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def _open_root_fd(self) -> Optional[int]:
        """Open the scan root with ``O_DIRECTORY | O_NOFOLLOW``.

        When ``anchor_dir`` is set (such as a verified USB volume mount), reuses the
        verified ``_pinned_anchor_fd`` (if active) or opens ``anchor_dir`` checking
        ``expected_dev``, then walks each component of ``subpath`` with
        ``O_DIRECTORY | O_NOFOLLOW`` so neither a mount swap nor a symlinked subfolder
        can redirect enumeration, stat, or copying outside the approved volume.
        """
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        if self._anchor_dir is None:
            try:
                return os.open(self.watch_dir, dir_flags)
            except OSError:
                return None

        sub_parts: tuple[str, ...] = ()
        if self._subpath:
            sub = Path(self._subpath)
            if sub.is_absolute() or any(p in ("", ".", "..") for p in sub.parts):
                return None
            sub_parts = sub.parts
        try:
            if self._pinned_anchor_fd is not None:
                cur_fd = os.dup(self._pinned_anchor_fd)
                anchor_dev = os.fstat(cur_fd).st_dev
            else:
                cur_fd = os.open(self._anchor_dir, dir_flags)
                anchor_dev = os.fstat(cur_fd).st_dev
                if self._expected_dev is not None and anchor_dev != self._expected_dev:
                    os.close(cur_fd)
                    return None
        except OSError:
            return None
        try:
            for part in sub_parts:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                if os.fstat(next_fd).st_dev != anchor_dev:
                    os.close(next_fd)
                    os.close(cur_fd)
                    return None
                os.close(cur_fd)
                cur_fd = next_fd
            return cur_fd
        except OSError:
            try:
                os.close(cur_fd)
            except OSError:
                pass
            return None

    def list_files(self) -> List[str]:
        """Enumerate regular audio files strictly via ``dir_fd`` with ``O_NOFOLLOW``.

        Skips all symlinks (matching ``_open_rel_nofollow``) and sets
        ``self.last_scan_incomplete = True`` if any directory cannot be read so
        callers such as USB safe-to-eject never declare completion on a partial scan.
        """
        self.last_scan_incomplete = False
        root_fd = self._open_root_fd()
        if root_fd is None:
            if self._anchor_dir is not None or os.path.lexists(self.watch_dir):
                self.last_scan_incomplete = True
            return []

        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        found: List[str] = []
        visited_inodes: set[tuple[int, int]] = set()
        # Depth-first traversal opening ONE child directory at a time so open fds scale
        # strictly with tree depth O(depth), never exhausting fds on wide sibling folders.
        stack: List[tuple[int, str, Iterator[str]]] = []
        try:
            root_st = os.fstat(root_fd)
            anchor_dev = root_st.st_dev if self._anchor_dir is not None else None
            visited_inodes.add((root_st.st_dev, root_st.st_ino))
            try:
                root_names = os.listdir(root_fd)
            except OSError:
                self.last_scan_incomplete = True
                os.close(root_fd)
                return []
            stack.append((root_fd, "", iter(root_names)))
            while stack:
                cur_fd, rel_prefix, names_iter = stack[-1]
                try:
                    name = next(names_iter)
                except StopIteration:
                    stack.pop()
                    try:
                        os.close(cur_fd)
                    except OSError:
                        pass
                    continue
                if _is_hidden_or_stub(name) or name in SKIP_DIR_NAMES:
                    continue
                try:
                    st = os.lstat(name, dir_fd=cur_fd)
                except OSError:
                    self.last_scan_incomplete = True
                    continue
                mode = st.st_mode
                if stat.S_ISLNK(mode):
                    continue
                if anchor_dev is not None and st.st_dev != anchor_dev:
                    continue
                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                if stat.S_ISDIR(mode):
                    if not self.recursive:
                        continue
                    key = (st.st_dev, st.st_ino)
                    if key in visited_inodes:
                        continue
                    try:
                        child_fd = os.open(name, dir_flags, dir_fd=cur_fd)
                    except OSError:
                        self.last_scan_incomplete = True
                        continue
                    try:
                        child_st = os.fstat(child_fd)
                        if anchor_dev is not None and child_st.st_dev != anchor_dev:
                            os.close(child_fd)
                            continue
                        child_names = os.listdir(child_fd)
                    except OSError:
                        os.close(child_fd)
                        self.last_scan_incomplete = True
                        continue
                    visited_inodes.add((child_st.st_dev, child_st.st_ino))
                    stack.append((child_fd, rel, iter(child_names)))
                elif stat.S_ISREG(mode):
                    if Path(name).suffix.lower() not in self.extensions:
                        continue
                    found.append(rel)
        finally:
            for remaining_fd, _, _ in stack:
                try:
                    os.close(remaining_fd)
                except OSError:
                    pass
        found.sort()
        return found

    def _open_rel_nofollow(self, name: str) -> Optional[int]:
        """Open a relative file under the anchored root component-by-component with O_NOFOLLOW.

        Closes the TOCTOU symlink-swap window between ``list_files()`` and ``stat``/``copy``:
        no component along ``subpath`` or ``name`` may be a symlink, ``..``, or escape root.
        """
        rel = Path(name)
        if rel.is_absolute() or not rel.parts or any(p in ("", ".", "..") for p in rel.parts):
            return None
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        cur_fd = self._open_root_fd()
        if cur_fd is None:
            return None
        try:
            anchor_dev = os.fstat(cur_fd).st_dev if self._anchor_dir is not None else None
            for part in rel.parts[:-1]:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                if anchor_dev is not None and os.fstat(next_fd).st_dev != anchor_dev:
                    os.close(next_fd)
                    os.close(cur_fd)
                    return None
                os.close(cur_fd)
                cur_fd = next_fd
            leaf_fd = os.open(rel.parts[-1], file_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = -1
            st = os.fstat(leaf_fd)
            if not stat.S_ISREG(st.st_mode) or (anchor_dev is not None and st.st_dev != anchor_dev):
                os.close(leaf_fd)
                return None
            return leaf_fd
        except OSError:
            if cur_fd >= 0:
                try:
                    os.close(cur_fd)
                except OSError:
                    pass
            return None

    def stat_of(self, name: str) -> Optional[FileMeta]:
        fd = self._open_rel_nofollow(name)
        if fd is None:
            return None
        try:
            st = os.fstat(fd)
            return FileMeta(size=st.st_size, inode=st.st_ino, mtime_ns=st.st_mtime_ns)
        except OSError:
            return None
        finally:
            os.close(fd)

    def size_of(self, name: str) -> Optional[int]:
        meta = self.stat_of(name)
        return meta.size if meta is not None else None

    def copy_to_temp(self, name: str) -> Optional[Path]:
        """Copy the original from a single O_NOFOLLOW-verified file descriptor."""
        src_fd = self._open_rel_nofollow(name)
        if src_fd is None:
            return None
        try:
            src_stat = os.fstat(src_fd)
            tmp_fd, tmp_name = tempfile.mkstemp(prefix=".ingest-tmp-", dir=self.staging_dir)
        except OSError:
            try:
                os.close(src_fd)
            except OSError:
                pass
            return None
        tmp = Path(tmp_name)
        try:
            with os.fdopen(src_fd, "rb") as src_f, os.fdopen(tmp_fd, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f, length=self._chunk)
            if len(self._copied_stats) >= 1024:
                self._copied_stats.clear()
            self._copied_stats[tmp] = src_stat
            return tmp
        except OSError:
            self.discard_temp(tmp)
            return None

    def discard_temp(self, temp: Path) -> None:
        self._copied_stats.pop(temp, None)
        super().discard_temp(temp)

    def recorded_at_for_temp(
        self, temp: Path, *, now: Optional[datetime] = None
    ) -> Optional[datetime]:
        """Compute recorded_at strictly from the verified ``os.fstat(src_fd)`` captured during copy."""
        st = self._copied_stats.pop(temp, None)
        if st is None:
            return None
        return extract_stat_recorded_at(st, now=now)


def extract_stat_recorded_at(
    st: os.stat_result, *, now: Optional[datetime] = None
) -> Optional[datetime]:
    """Return the earlier plausible local timestamp from an already-verified ``stat_result``."""
    ref = now if now is not None else datetime.now(timezone.utc)
    max_epoch = (ref.astimezone(timezone.utc) + timedelta(days=1)).timestamp()
    candidates = []
    birth = getattr(st, "st_birthtime", None)
    if isinstance(birth, (int, float)):
        candidates.append(float(birth))
    candidates.append(float(st.st_mtime))
    plausible = [ts for ts in candidates if _MIN_PLAUSIBLE_EPOCH <= ts <= max_epoch]
    if not plausible:
        return None
    return datetime.fromtimestamp(min(plausible)).astimezone()


def extract_file_recorded_at(
    path: Path, *, now: Optional[datetime] = None
) -> Optional[datetime]:
    """Return a plausible local recording timestamp from file birthtime or mtime.

    Uses the earlier of ``st_birthtime`` and ``st_mtime`` when plausible (year >= 2000
    and not more than 24 hours in the future) so copied or iCloud-downloaded files
    preserve their original recording ``mtime`` instead of download arrival time.
    Returns ``None`` if neither timestamp is plausible (for example 1970/1980 FAT/RTC).
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return extract_stat_recorded_at(st, now=now)


def infer_watch_source_detail(folder: Path) -> str:
    """Derive a clean ``source_detail`` tag for a user-configured watch folder.

    Detects iCloud Drive paths (including ``Mobile Documents/com~apple~CloudDocs``)
    so recordings arriving via Apple Watch / iPhone Shortcuts are tagged as
    ``icloud:<folder>`` rather than generic ``folder:<folder>``.
    """
    expanded = Path(folder).expanduser()
    parts_lower = [part.lower() for part in expanded.parts]
    label = expanded.name or "Inbox"
    if "com~apple~clouddocs" in parts_lower or any("icloud" in p for p in parts_lower):
        return f"icloud:{label}"
    return f"folder:{label}"

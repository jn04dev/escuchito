"""Range-compressed empty-page tracking and contiguous prefix selection for Limitless drain."""
from __future__ import annotations

import bisect
import hashlib
import json
import os
import shutil
import struct
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from .limitless_wire import LimitlessDeviceStatus

RECORDING_GAP_MS = 60_000  # Split separate recordings when timestamps jump > 60 s.
MAX_EMPTY_RANGES = 1024  # Disjoint [start, end] empty-page intervals (1M contiguous pages = 1 slot).


class EmptyPageRanges:
    """Compact sorted disjoint inclusive ``[start, end]`` intervals of zero-frame flash pages.

    A contiguous run of thousands of empty leading pages occupies a single interval so it
    can never exhaust ``MAX_SPOOLED_PAGES`` before the first audio page arrives, while
    preserving exact gap detection for missing page numbers.
    """

    def __init__(self, *, max_ranges: int = MAX_EMPTY_RANGES) -> None:
        self._starts: List[int] = []
        self._ends: List[int] = []
        self._max_ranges = int(max_ranges)

    def __bool__(self) -> bool:
        return bool(self._starts)

    def __len__(self) -> int:
        return len(self._starts)

    def add(self, page_index: int) -> bool:
        """Record ``page_index`` as empty; return False only if disjoint interval cap is exceeded."""
        idx = int(page_index)
        pos = bisect.bisect_right(self._starts, idx)
        merge_left = pos > 0 and self._ends[pos - 1] >= idx - 1
        merge_right = pos < len(self._starts) and self._starts[pos] <= idx + 1
        if merge_left and merge_right:
            if self._ends[pos - 1] >= idx:
                return True
            self._ends[pos - 1] = max(self._ends[pos - 1], self._ends[pos])
            del self._starts[pos]
            del self._ends[pos]
            return True
        if merge_left:
            if idx > self._ends[pos - 1]:
                self._ends[pos - 1] = idx
            return True
        if merge_right:
            if idx < self._starts[pos]:
                self._starts[pos] = idx
            return True
        if len(self._starts) >= self._max_ranges:
            if idx < self._starts[-1]:
                # Retain lowest-index empty ranges so out-of-order page 0 always advances the cursor.
                self._starts.pop()
                self._ends.pop()
                pos = bisect.bisect_right(self._starts, idx)
                self._starts.insert(pos, idx)
                self._ends.insert(pos, idx)
            return False
        self._starts.insert(pos, idx)
        self._ends.insert(pos, idx)
        return True

    def range_end(self, page_index: int) -> Optional[int]:
        """Return the inclusive end of the interval containing ``page_index``, else None."""
        pos = bisect.bisect_right(self._starts, page_index) - 1
        if pos >= 0 and self._starts[pos] <= page_index <= self._ends[pos]:
            return self._ends[pos]
        return None

    def contains(self, page_index: int) -> bool:
        return self.range_end(page_index) is not None

    def min_page(self) -> Optional[int]:
        return self._starts[0] if self._starts else None

    def max_page(self) -> Optional[int]:
        return self._ends[-1] if self._ends else None

    def has_above(self, page_index: int) -> bool:
        return bool(self._ends) and self._ends[-1] > page_index


def select_contiguous_prefix(
    spooled: Dict[int, Any],
    *,
    last_ingested: int,
    device_status: Optional[LimitlessDeviceStatus],
    empty_ranges: Optional[EmptyPageRanges] = None,
    initial_oldest: Optional[int] = None,
    allow_cached: bool = True,
    stop_before_page: Optional[int] = None,
) -> Tuple[List[Any], int, bool, List[Tuple[int, int]]]:
    """Return ``(contiguous_audio_pages, highest_contiguous_page, has_gap, missing_ranges)``.

    * Starts from ``last_ingested + 1`` (or earliest recovered/initial-oldest page on first
      sync) so audio already copied to the spool is NEVER discarded and mid-transfer flash
      wraps on a first sync are reported in ``missing_ranges``.
    * Uses ``oldest_flash_page`` only to skip and report pages genuinely missing from both
      ``spooled`` and ``empty_ranges``, returning exact disjoint ``missing_ranges``.
    * Jumps over compressed ``empty_ranges`` in O(1) while stopping at any missing page >= oldest.
    * Excludes ``from_cache=True`` pages whenever ``allow_cached`` is False or any cached
      index exceeds ``device_status.newest_flash_page``.
    """
    oldest = device_status.oldest_flash_page if device_status is not None else None
    newest = device_status.newest_flash_page if device_status is not None else None
    has_empty = bool(empty_ranges)

    if not allow_cached or (
        newest is not None
        and any(getattr(p, "from_cache", False) and idx > newest for idx, p in spooled.items())
    ):
        active_spooled = {
            idx: p for idx, p in spooled.items() if not getattr(p, "from_cache", False)
        }
    else:
        active_spooled = spooled

    if not active_spooled and not has_empty:
        has_gap = newest is not None and newest > last_ingested
        wrapped: List[Tuple[int, int]] = []
        if last_ingested >= 0 and oldest is not None and oldest > last_ingested + 1:
            wrapped = [(last_ingested + 1, oldest - 1)]
        elif last_ingested < 0 and initial_oldest is not None and oldest is not None and oldest > initial_oldest:
            wrapped = [(initial_oldest, oldest - 1)]
        return [], last_ingested, has_gap, wrapped

    recovered_keys = sorted(active_spooled)
    if last_ingested >= 0:
        expected = last_ingested + 1
    elif oldest is not None or initial_oldest is not None:
        bound = oldest if oldest is not None else initial_oldest
        early = [k for k in recovered_keys if bound is not None and k < bound]
        if empty_ranges is not None and empty_ranges.min_page() is not None and bound is not None and empty_ranges.min_page() < bound:
            early.append(empty_ranges.min_page())
        if initial_oldest is not None:
            early.append(initial_oldest)
        expected = min(early) if early else int(bound)
    else:
        candidates = []
        if recovered_keys:
            candidates.append(recovered_keys[0])
        if empty_ranges is not None and empty_ranges.min_page() is not None:
            candidates.append(empty_ranges.min_page())
        if not candidates or min(candidates) != 0:
            return [], last_ingested, True, []
        expected = 0

    contiguous: List[Any] = []
    highest = last_ingested
    missing_ranges: List[Tuple[int, int]] = []

    while True:
        if stop_before_page is not None and expected >= stop_before_page:
            break
        if expected in active_spooled:
            contiguous.append(active_spooled[expected])
            highest = expected
            expected += 1
            continue
        if empty_ranges is not None:
            end = empty_ranges.range_end(expected)
            if end is not None:
                capped = min(end, stop_before_page - 1) if stop_before_page is not None else end
                if capped >= expected:
                    highest = max(highest, capped)
                    expected = capped + 1
                    continue
                break
        if oldest is not None and expected < oldest:
            next_jump = min(oldest, stop_before_page) if stop_before_page is not None else oldest
            idx_pos = bisect.bisect_right(recovered_keys, expected)
            if idx_pos < len(recovered_keys) and recovered_keys[idx_pos] < next_jump:
                next_jump = recovered_keys[idx_pos]
            if empty_ranges is not None:
                e_pos = bisect.bisect_right(empty_ranges._starts, expected)
                if e_pos < len(empty_ranges._starts) and empty_ranges._starts[e_pos] < next_jump:
                    next_jump = empty_ranges._starts[e_pos]
            if next_jump <= expected:
                break
            gap_start, gap_end = expected, next_jump - 1
            if missing_ranges and missing_ranges[-1][1] + 1 == gap_start:
                missing_ranges[-1] = (missing_ranges[-1][0], gap_end)
            else:
                missing_ranges.append((gap_start, gap_end))
            expected = next_jump
            continue
        break

    has_gap = False
    if stop_before_page is not None:
        has_gap = True
    if any(idx > highest for idx in active_spooled):
        has_gap = True
    if empty_ranges is not None and empty_ranges.has_above(highest):
        has_gap = True
    if newest is not None and highest < newest:
        has_gap = True
    return contiguous, highest, has_gap, missing_ranges


def group_contiguous_pages(pages: Sequence[Any]) -> List[List[Any]]:
    """Split contiguous audio pages into separate recordings on timestamp gaps > 60 s."""
    groups: List[List[Any]] = []
    current: List[Any] = []
    for page in pages:
        if page.frame_count <= 0:
            continue
        if not current:
            current = [page]
            continue
        prev = current[-1]
        time_gap = (
            prev.timestamp_ms is not None
            and page.timestamp_ms is not None
            and abs(page.timestamp_ms - prev.timestamp_ms) > RECORDING_GAP_MS
        )
        if time_gap:
            groups.append(current)
            current = [page]
        else:
            current.append(page)
    if current:
        groups.append(current)
    return groups


def record_flash_wrapped(
    conn: Any,
    address: Optional[str],
    *,
    missing_ranges: Sequence[Tuple[int, int]],
    now_iso: str,
) -> None:
    """Persist a visible ``limitless_flash_wrapped`` event with exact disjoint missing counts."""
    ranges = [(int(a), int(b)) for a, b in missing_ranges if b >= a]
    if not ranges:
        return
    payload = json.dumps({
        "address": address,
        "missing_from": ranges[0][0],
        "missing_to": ranges[-1][1],
        "missing_ranges": [[a, b] for a, b in ranges],
        "missing_count": sum(b - a + 1 for a, b in ranges),
    })
    if getattr(conn, "in_transaction", False):
        conn.execute(
            "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
            ("limitless_flash_wrapped", payload, now_iso),
        )
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
            ("limitless_flash_wrapped", payload, now_iso),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def make_spool_room(
    spooled: Dict[int, Any],
    *,
    incoming_index: int,
    incoming_bytes: int,
    spooled_bytes: int,
    max_pages: int,
    max_bytes: int,
    evicted_cached: Optional[Dict[int, Any]] = None,
    evicted_dir: Optional[Path] = None,
    evicted_indices: Optional[set[int]] = None,
) -> Tuple[bool, int, bool]:
    """Ensure room for ``incoming_index`` by evicting strictly higher-index pages if full.

    Retaining the lowest unseen page indices guarantees out-of-order BLE delivery can
    never discard page 0 (or the next expected contiguous page) and stall cursor progress.
    Evicted ``from_cache=True`` pages are moved into ``evicted_cached`` (never unlinked)
    so persisted cached audio cannot be deleted before its page index commits.
    Returns ``(admitted, new_spooled_bytes, overflow_occurred)``.
    """
    if incoming_bytes > max_bytes:
        return False, spooled_bytes, True
    overflow = False
    while len(spooled) >= max_pages or spooled_bytes + incoming_bytes > max_bytes:
        overflow = True
        if not spooled:
            return False, spooled_bytes, True
        hi = max(spooled)
        if hi <= incoming_index:
            return False, spooled_bytes, True
        victim = spooled.pop(hi)
        if evicted_indices is not None:
            evicted_indices.add(hi)
        if getattr(victim, "from_cache", False) and evicted_cached is not None:
            if victim.spool_path is not None and evicted_dir is not None and victim.spool_path.is_file():
                evicted_dir.mkdir(exist_ok=True)
                moved = evicted_dir / f"p{hi}.bin"
                try:
                    os.replace(victim.spool_path, moved)
                    from dataclasses import replace as _dc_replace
                    victim = _dc_replace(victim, spool_path=moved)
                except OSError:
                    pass
            evicted_cached[hi] = victim
        elif victim.spool_path is not None:
            try:
                victim.spool_path.unlink(missing_ok=True)
            except OSError:
                pass
        spooled_bytes = max(0, spooled_bytes - int(getattr(victim, "spool_bytes", 0)))
    return True, spooled_bytes, overflow


def cleanup_abandoned_drain_dirs(staging_dir: Path) -> int:
    """Remove leftover ``.limitless-drain-*`` temp dirs from a prior killed supervisor run."""
    root = Path(staging_dir)
    if not root.is_dir():
        return 0
    removed = 0
    for entry in root.glob(".limitless-drain-*"):
        if entry.is_symlink() or not entry.is_dir():
            continue
        shutil.rmtree(entry, ignore_errors=True)
        if not entry.exists():
            removed += 1
    return removed


def batch_ready_to_finish(
    spooled: Dict[int, Any],
    *,
    last_ingested: int,
    device_status: Optional[LimitlessDeviceStatus],
    empty_ranges: EmptyPageRanges,
    complete_page_index: Optional[int],
    spool_io_error: bool,
    cursor_diverged: bool,
    anchor_page: Optional[int] = None,
    anchor_fp: Optional[str] = None,
    anchor_seen: bool = False,
    initial_oldest: Optional[int] = None,
    allow_cached: bool = True,
    stop_before_page: Optional[int] = None,
) -> bool:
    """True once an observed ``is_complete`` batch has verified anchor continuity and no gaps."""
    if spool_io_error or cursor_diverged:
        return True
    if complete_page_index is None:
        return False
    if anchor_page is not None and anchor_fp is not None and last_ingested >= 0:
        oldest = device_status.oldest_flash_page if device_status is not None else None
        if (oldest is None or oldest <= anchor_page) and not anchor_seen:
            return False
    if complete_page_index <= last_ingested:
        return True
    _c, highest_now, gap_now, missing_now = select_contiguous_prefix(
        spooled,
        last_ingested=last_ingested,
        device_status=device_status,
        empty_ranges=empty_ranges,
        initial_oldest=initial_oldest,
        allow_cached=allow_cached,
        stop_before_page=stop_before_page,
    )
    return not gap_now and not missing_now and highest_now >= complete_page_index


@dataclass(frozen=True)
class SpooledPage:
    """Metadata for one flash page spooled to disk (frames are NOT kept in RAM)."""

    page_index: int
    timestamp_ms: Optional[int]
    frame_count: int
    spool_path: Optional[Path]
    fingerprint: str = ""
    spool_bytes: int = 0
    from_cache: bool = False


def write_spool_frames(path: Path, frames: Sequence[bytes]) -> int:
    """Write length-prefixed Opus frames to a temporary spool file; return bytes written."""
    total = 0
    with path.open("wb") as fh:
        for frame in frames:
            fh.write(struct.pack("<I", len(frame)))
            fh.write(frame)
            total += 4 + len(frame)
    return total


def iter_spooled_frames(group: Sequence[SpooledPage]) -> Iterator[bytes]:
    """Stream Opus frames from disk spool files with O(1) memory."""
    for page in group:
        if page.spool_path is None:
            continue
        with page.spool_path.open("rb") as fh:
            while True:
                hdr = fh.read(4)
                if not hdr:
                    break
                (length,) = struct.unpack("<I", hdr)
                frame = fh.read(length)
                if len(frame) != length:
                    raise OSError(f"truncated spool file {page.spool_path}")
                yield frame


def safe_device_recorded_at(
    ts_ms: Optional[int], *, now: Optional[Callable[[], datetime]] = None
) -> Optional[datetime]:
    """Convert a device millisecond timestamp safely, returning None when out of range."""
    if ts_ms is None or ts_ms < 946_684_800_000:
        return None
    ref = now() if now is not None else datetime.now(timezone.utc)
    max_ms = int((ref.astimezone(timezone.utc) + timedelta(days=1)).timestamp() * 1000)
    if ts_ms > max_ms:
        return None
    try:
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def hash_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def duplicate_ingest_is_recoverable(
    conn: Any, opus_sha: str, *, repair_from: Optional[Path] = None
) -> bool:
    """True only when a duplicate SHA-256 is processed/transcribed OR staged with matching SHA-256.

    If a ``copied`` staged file is missing or truncated (SHA-256 mismatch) and ``repair_from``
    is provided, atomically restores the staged file from ``repair_from`` and re-verifies SHA-256
    before allowing the flash cursor to advance.
    """
    dup_row = conn.execute(
        "SELECT f.status, s.media_path, s.status "
        "FROM ingest_files f "
        "JOIN segments s ON s.session_id = f.session_id "
        "WHERE f.sha256=? AND f.session_id IS NOT NULL "
        "ORDER BY f.id DESC LIMIT 1",
        (opus_sha,),
    ).fetchone()
    if dup_row is None:
        return False
    dup_status, dup_media, seg_status = dup_row[0], dup_row[1], dup_row[2]
    if dup_status == "processed" or seg_status in ("transcribed", "published"):
        return True
    if dup_status != "copied" or not isinstance(dup_media, str) or not dup_media:
        return False
    media_path = Path(dup_media)
    if media_path.is_file() and not media_path.is_symlink():
        try:
            if hash_file_sha256(media_path) == opus_sha:
                return True
        except OSError:
            pass
    if repair_from is not None and repair_from.is_file() and not media_path.is_symlink():
        try:
            media_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = media_path.parent / f".repair-{os.getpid()}-{media_path.name}"
            shutil.copyfile(repair_from, tmp_path)
            os.replace(tmp_path, media_path)
            return hash_file_sha256(media_path) == opus_sha
        except OSError:
            return False
    return False


def merge_int_ranges(ranges: Sequence[Tuple[int, int]], extra: Optional[int] = None) -> List[List[int]]:
    items = sorted((int(a), int(b)) for a, b in ranges if b >= a >= 0)
    if extra is not None and extra >= 0:
        items.append((int(extra), int(extra)))
        items.sort()
    merged: List[List[int]] = []
    for a, b in items:
        if merged and a <= merged[-1][1] + 1:
            if b > merged[-1][1]:
                merged[-1][1] = b
        else:
            merged.append([a, b])
    return merged


def prune_ranges_above(ranges: Sequence[Tuple[int, int]], page_index: int) -> List[List[int]]:
    return merge_int_ranges([(max(a, page_index + 1), b) for a, b in ranges if b > page_index])

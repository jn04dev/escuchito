"""Ogg Opus encoding and WatchIngest commit pipeline for Limitless flash-drain groups."""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

from .limitless_cache_journal import record_cache_journal_in_txn
from .limitless_ranges import (
    EmptyPageRanges,
    SpooledPage,
    duplicate_ingest_is_recoverable,
    group_contiguous_pages,
    hash_file_sha256,
    iter_spooled_frames,
    safe_device_recorded_at,
)
from .limitless_spool import write_last_page
from .limitless_wire import LimitlessDeviceStatus, write_ogg_opus


def ingest_spooled_group(
    conn: Any,
    address: Optional[str],
    group: Sequence[SpooledPage],
    *,
    inbox_dir: Path,
    staging_path: Path,
    source_detail: str,
    advanced_page: int,
    now: Optional[Callable[[], datetime]] = None,
    opus_path: Path,
    opus_sha_fn: Callable[[Path], str] = hash_file_sha256,
    journal_generations: Optional[set[str]] = None,
    advance_cursor: bool = True,
) -> Tuple[Optional[int], int, bool, bool]:
    """Ingest one encoded Ogg Opus recording group and atomically update cursor/cache journal.

    When ``advance_cursor`` is ``False`` (used for standalone orphaned-cache recovery),
    the live BLE cursor and continuity anchors are untouched while the committed cache
    keys are still recorded atomically in ``cache_journal``.
    """
    from ..pipeline.audio_tree import AudioTreeFolderSource
    from ..pipeline.ingest import PriorityWorkQueue, WatchIngest

    first_ts_ms = next((p.timestamp_ms for p in group if p.timestamp_ms), None)
    first_idx = group[0].page_index
    first_fp = group[0].fingerprint
    last_idx = group[-1].page_index
    last_fp = group[-1].fingerprint
    extra = [(first_idx, first_fp)] if first_idx != last_idx and first_fp else None
    recorded_at = safe_device_recorded_at(first_ts_ms, now=now)
    source = AudioTreeFolderSource(inbox_dir, staging_path, recursive=False)
    watcher = WatchIngest(
        conn,
        PriorityWorkQueue(),
        source,
        now=now,
        source_detail=source_detail,
        timestamp_extractor=(lambda _p, dt=recorded_at: dt) if recorded_at else None,
        recorded_time_source="device",
    )
    cursor_written_atomically = False

    group_keys = {(p.page_index, p.fingerprint) for p in group if p.fingerprint}
    gen_anchor_map = {g: last_fp for g in (journal_generations or ()) if g and last_fp}

    def _advance_in_txn(tx_conn: Any) -> None:
        nonlocal cursor_written_atomically
        if advance_cursor and last_idx > advanced_page:
            write_last_page(tx_conn, address, last_idx, fingerprint=last_fp, anchor_page=last_idx, extra_anchors=extra)
            record_cache_journal_in_txn(tx_conn, address, committed_keys=group_keys, gen_anchors=gen_anchor_map)
            cursor_written_atomically = True
        elif not advance_cursor and group_keys:
            record_cache_journal_in_txn(tx_conn, address, committed_keys=group_keys)

    row_id = watcher.ingest_path(opus_path.name, source_kind="watch", on_committed=_advance_in_txn)
    if row_id is None:
        if watcher.last_duplicates == 0:
            return None, advanced_page, False, True
        if not duplicate_ingest_is_recoverable(conn, opus_sha_fn(opus_path), repair_from=opus_path):
            return None, advanced_page, False, True
        from ..db.tx import immediate_transaction
        if advance_cursor and last_idx > advanced_page:
            with immediate_transaction(conn):
                write_last_page(conn, address, last_idx, fingerprint=last_fp, anchor_page=last_idx, extra_anchors=extra)
                record_cache_journal_in_txn(conn, address, committed_keys=group_keys, gen_anchors=gen_anchor_map)
            return None, last_idx, True, False
        if not advance_cursor and group_keys:
            with immediate_transaction(conn):
                record_cache_journal_in_txn(conn, address, committed_keys=group_keys)
        return None, advanced_page, False, False
    if cursor_written_atomically and last_idx > advanced_page:
        return row_id, last_idx, True, False
    return row_id, advanced_page, False, False


async def ingest_drain_groups(
    conn: Any,
    address: Optional[str],
    groups: Sequence[Sequence[SpooledPage]],
    *,
    work_dir: Path,
    staging_path: Path,
    source_detail: str,
    advanced_page: int,
    has_anchor: bool,
    ingest_group_fn: Callable[..., Tuple[Optional[int], int, bool, bool]] = ingest_spooled_group,
    now: Optional[Callable[[], datetime]] = None,
    cancel_event: Optional[asyncio.Event] = None,
    on_progress: Optional[Callable[[int], None]] = None,
    on_committed: Optional[Callable[[int, bool], None]] = None,
    journal_generations: Optional[set[str]] = None,
) -> Tuple[List[int], int, int, bool, bool, bool]:
    """Encode and ingest each recording group in order, yielding for cancel between groups."""
    ingest_ids: List[int] = []
    total_frames = 0
    cancelled = False
    ingest_failed = False
    inbox_dir = work_dir / "inbox"
    inbox_dir.mkdir(exist_ok=True)
    for group in groups:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        first_ts_ms = next((p.timestamp_ms for p in group if p.timestamp_ms), None)
        first_idx = group[0].page_index
        last_idx = group[-1].page_index
        frame_count = sum(p.frame_count for p in group)
        filename = f"limitless-p{first_idx}-{last_idx}.opus"
        tags = (
            f"LIMITLESS_DEVICE={address or ''}",
            f"LIMITLESS_PAGES={first_idx}-{last_idx}",
            f"LIMITLESS_START_MS={first_ts_ms if first_ts_ms is not None else ''}",
        )
        opus_path = await asyncio.to_thread(
            write_ogg_opus, inbox_dir / filename, iter_spooled_frames(group), comments=tags
        )
        try:
            await asyncio.sleep(0)
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            row_id, advanced_page, anchored, failed = ingest_group_fn(
                conn,
                address,
                group,
                inbox_dir=inbox_dir,
                staging_path=staging_path,
                source_detail=source_detail,
                advanced_page=advanced_page,
                now=now,
                opus_path=opus_path,
                journal_generations=journal_generations,
            )
            if failed:
                ingest_failed = True
                break
            if anchored:
                has_anchor = True
            if on_committed is not None:
                on_committed(advanced_page, has_anchor)
            if row_id is not None:
                ingest_ids.append(row_id)
            total_frames += frame_count
            if on_progress is not None:
                on_progress(len(ingest_ids))
            await asyncio.sleep(0)
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
        finally:
            opus_path.unlink(missing_ok=True)
    return ingest_ids, total_frames, advanced_page, has_anchor, cancelled, ingest_failed


async def recover_orphaned_cached_generations(
    conn: Any,
    address: Optional[str],
    cached_entries: Sequence[Any],
    *,
    verified_gens: set[str],
    session_gen: str,
    live_spooled: dict[int, SpooledPage],
    committed_keys: set[Tuple[int, str]],
    device_status: Optional[LimitlessDeviceStatus],
    live_empty_ranges: Optional[EmptyPageRanges],
    work_dir: Path,
    staging_path: Path,
    source_detail: str,
    committed_cursor: int = -1,
    fallback_newest: Optional[int] = None,
    recent_committed_fps: Optional[set[Tuple[int, str]]] = None,
    now: Optional[Callable[[], datetime]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> Tuple[List[int], set[Tuple[int, str]], bool]:
    """Recover uncommitted cached audio proven unreachable from live BLE flash.

    Recovers both:
    1. Unverified cached generations whose pages have strictly rolled off flash
       (``max_idx < oldest_flash_page``) or are contradicted by live BLE evidence.
    2. Individual uncommitted pages inside a verified generation that sit strictly
       below BOTH ``oldest_flash_page`` AND ``committed_cursor`` (so the live prefix
       can never include them and flash can never re-send them).
    All recoveries use ``advance_cursor=False`` so the active BLE cursor never moves.
    """
    if not address or not cached_entries:
        return [], set(), False
    oldest = device_status.oldest_flash_page if device_status is not None else None
    newest = device_status.newest_flash_page if device_status is not None else None
    eff_newest = newest if newest is not None else fallback_newest
    known_committed_fps = recent_committed_fps or set()
    by_gen: dict[str, list[Any]] = {}
    forced_rolled_off_gens: set[str] = set()
    for entry in cached_entries:
        if entry.generation == session_gen:
            continue
        key = (entry.page.page_index, entry.page.fingerprint)
        if key in committed_keys:
            continue
        if (entry.page.page_index, entry.page.fingerprint[:16]) in known_committed_fps:
            continue
        if entry.generation in verified_gens:
            if (
                oldest is not None
                and committed_cursor >= 0
                and entry.page.page_index < oldest
                and entry.page.page_index <= committed_cursor
            ):
                bucket = f"{entry.generation}:rolled_off"
                by_gen.setdefault(bucket, []).append(entry)
                forced_rolled_off_gens.add(bucket)
            continue
        by_gen.setdefault(entry.generation, []).append(entry)

    recovered_ids: List[int] = []
    recovered_keys: set[Tuple[int, str]] = set()
    failed = False
    inbox_dir = work_dir / "orphan_inbox"
    inbox_dir.mkdir(exist_ok=True)

    for gen_id in sorted(by_gen):
        if cancel_event is not None and cancel_event.is_set():
            break
        items = by_gen[gen_id]
        max_idx = max(e.page.page_index for e in items)
        rolled_off = gen_id in forced_rolled_off_gens or (oldest is not None and max_idx < oldest)
        contradicted = any(
            (eff_newest is not None and e.page.page_index > eff_newest)
            or (live_empty_ranges is not None and live_empty_ranges.contains(e.page.page_index))
            or (
                e.page.page_index in live_spooled
                and live_spooled[e.page.page_index].fingerprint != e.page.fingerprint
            )
            for e in items
        )
        if not rolled_off and not contradicted:
            continue
        by_idx: dict[int, SpooledPage] = {}
        for e in sorted(items, key=lambda x: x.page.page_index):
            if e.page.spool_path is not None and e.page.spool_path.is_file() and e.page.frame_count > 0:
                by_idx.setdefault(e.page.page_index, e.page)
        if not by_idx:
            continue
        # Split strictly contiguous index runs first, then timestamp gaps inside each run.
        runs: List[List[SpooledPage]] = []
        for idx in sorted(by_idx):
            page = by_idx[idx]
            if runs and runs[-1][-1].page_index + 1 == idx:
                runs[-1].append(page)
            else:
                runs.append([page])
        groups: List[List[SpooledPage]] = []
        for run in runs:
            groups.extend(group_contiguous_pages(run))
        for g_idx, group in enumerate(groups):
            if cancel_event is not None and cancel_event.is_set():
                break
            first_ts_ms = next((p.timestamp_ms for p in group if p.timestamp_ms), None)
            first_idx = group[0].page_index
            last_idx = group[-1].page_index
            filename = f"limitless-rec-{gen_id[:8]}-{g_idx}-p{first_idx}-{last_idx}.opus"
            tags = (
                f"LIMITLESS_DEVICE={address}",
                f"LIMITLESS_PAGES={first_idx}-{last_idx}",
                f"LIMITLESS_START_MS={first_ts_ms if first_ts_ms is not None else ''}",
            )
            opus_path = await asyncio.to_thread(
                write_ogg_opus, inbox_dir / filename, iter_spooled_frames(group), comments=tags
            )
            try:
                row_id, _adv, _anc, grp_failed = ingest_spooled_group(
                    conn,
                    address,
                    group,
                    inbox_dir=inbox_dir,
                    staging_path=staging_path,
                    source_detail=source_detail,
                    advanced_page=-1,
                    now=now,
                    opus_path=opus_path,
                    advance_cursor=False,
                )
                if grp_failed:
                    failed = True
                    break
                if row_id is not None:
                    recovered_ids.append(row_id)
                for p in group:
                    if p.fingerprint:
                        recovered_keys.add((p.page_index, p.fingerprint))
            finally:
                opus_path.unlink(missing_ok=True)
    return recovered_ids, recovered_keys, failed

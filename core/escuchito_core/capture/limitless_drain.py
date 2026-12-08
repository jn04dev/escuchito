"""Non-destructive Limitless Pendant BLE flash-drain engine (v1.1 Phase 2B).

Spools unseen WAL flash pages to a temporary directory on disk (O(1) memory),
enforces a strictly contiguous per-address page cursor (``device.limitless.<addr>.last_page``),
detects page-number resets (for example after another factory reset), splits
recordings on timestamp gaps (> 60 s), streams RFC 7845 ``.opus`` files directly
from the disk spool into ``WatchIngest`` (``source='file'``, ``source_detail='ble:limitless'``),
and retains uncommitted pages in a self-verifying content-addressed cache until
SQLite durably commits them.
"""
from __future__ import annotations

import asyncio
import logging
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from ..pipeline._timeutil import iso as _iso, now as _default_now
from .limitless_cache_journal import read_recent_committed_fps, replay_cache_journal
from .limitless_gap_spool import (
    retire_committed_cached_pages,
    scan_cached_pages,
    write_cached_pages,
)
from .limitless_ingest import (
    ingest_drain_groups,
    ingest_spooled_group,
    recover_orphaned_cached_generations,
)
from .limitless_spool import (
    MAX_SPOOLED_BYTES,
    MAX_SPOOLED_PAGES,
    apply_corrupt_page_quarantine,
    group_contiguous_pages,
    read_cursor_anchors,
    read_last_page,
    record_flash_wrapped,
    resolve_cursor_continuity,
    select_contiguous_prefix,
    write_last_page,
    write_spool_frames,
)
from .limitless_stream import LimitlessStreamAccumulator, run_ble_download_session
from .limitless_wire import LimitlessDeviceInfo, LimitlessDeviceStatus

log = logging.getLogger(__name__)

LIMITLESS_SOURCE_DETAIL = "ble:limitless"
DEFAULT_DRAIN_IDLE_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class LimitlessDrainResult:
    """Summary of one non-destructive Limitless flash-drain pass."""

    pages_received: int
    pages_skipped: int
    frames_written: int
    recordings_ingested: int
    ingest_ids: tuple[int, ...]
    completed: bool = True
    last_page_index: int = -1
    device_info: Optional[LimitlessDeviceInfo] = None
    device_status: Optional[LimitlessDeviceStatus] = None


async def drain_flash_pages(
    client: Any,
    conn: Any,
    staging_dir: Path,
    *,
    address: Optional[str] = None,
    now: Optional[Callable[[], datetime]] = None,
    idle_timeout_s: float = DEFAULT_DRAIN_IDLE_TIMEOUT_S,
    sync_clock: bool = True,
    cancel_event: Optional[asyncio.Event] = None,
    on_progress: Optional[Callable[[int], None]] = None,
) -> LimitlessDrainResult:
    """Drain unseen flash WAL pages from a connected Limitless Pendant into ``WatchIngest``."""
    ble = getattr(client, "client", None) or client
    original_last_ingested = read_last_page(conn, address)
    anchor_page, anchor_fp, anchors_map = read_cursor_anchors(conn, address)
    activity = asyncio.Event()
    complete = asyncio.Event()

    staging_path = Path(staging_dir)
    staging_path.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=".limitless-drain-", dir=staging_path) as tmp_dir:
        work_dir = Path(tmp_dir)
        spool_dir = work_dir / "spool"
        spool_dir.mkdir(exist_ok=True)
        try:
            gen_anchors = replay_cache_journal(conn, staging_path, address)
            recent_committed_fps = read_recent_committed_fps(conn, address)
            cached_entries = scan_cached_pages(staging_path, address, spool_dir)
        except OSError as exc:
            log.warning("limitless page cache scan failed; aborting drain to preserve cache: %s", exc)
            return LimitlessDrainResult(
                pages_received=0,
                pages_skipped=0,
                frames_written=0,
                recordings_ingested=0,
                ingest_ids=(),
                completed=False,
                last_page_index=original_last_ingested,
            )

        session_gen = uuid.uuid4().hex
        known_valid: dict[str, int] = {}
        for entry in cached_entries:
            try:
                known_valid[entry.cache_path.name] = entry.cache_path.stat().st_size
            except OSError:
                pass
        persist_failed = False

        def _now_iso() -> str:
            return _iso(now() if now is not None else _default_now())

        def _persist_on_receipt(page: Any) -> bool:
            if not address:
                return True
            saved = write_cached_pages(
                staging_path,
                address,
                [page],
                generation=session_gen,
                anchor_fp=acc.observed_anchor_fp(),
                max_pages=MAX_SPOOLED_PAGES,
                max_bytes=MAX_SPOOLED_BYTES,
                conn=conn,
                now_iso=_now_iso(),
                known_valid=known_valid,
            )
            return (page.page_index, page.fingerprint) in saved

        acc = LimitlessStreamAccumulator(
            spool_dir=spool_dir,
            last_ingested=original_last_ingested,
            anchor_page=anchor_page,
            anchor_fp=anchor_fp,
            anchors_map=anchors_map,
            cached_entries=cached_entries,
            activity=activity,
            complete=complete,
            max_pages=MAX_SPOOLED_PAGES,
            max_bytes=MAX_SPOOLED_BYTES,
            write_frames=write_spool_frames,
            on_page_spooled=_persist_on_receipt,
            gen_anchors=gen_anchors,
            recent_committed_fps=recent_committed_fps,
        )

        def _persist_live_uncommitted(
            after_page: int,
            *,
            verified_gens: Optional[set[str]] = None,
            include_pre_anchor: bool = False,
            rescan_cache: bool = False,
        ) -> None:
            """Ensure uncommitted pages > ``after_page`` are durable in the content-addressed cache."""
            nonlocal persist_failed
            by_idx: dict[int, Any] = {idx: p for idx, p in acc.spooled.items() if idx > after_page}
            if include_pre_anchor:
                for idx, p in acc.pre_anchor_spooled.items():
                    if idx not in by_idx:
                        by_idx[idx] = p
            uncommitted = list(by_idx.values())
            if not uncommitted or not address:
                return
            gens = verified_gens
            if gens is None:
                _m, gens = acc.merged_with_verified_cache()
            gen_id = next(iter(sorted(gens)), session_gen)
            saved = write_cached_pages(
                staging_path,
                address,
                uncommitted,
                generation=gen_id,
                anchor_fp=acc.observed_anchor_fp(),
                max_pages=MAX_SPOOLED_PAGES,
                max_bytes=MAX_SPOOLED_BYTES,
                conn=conn,
                now_iso=_now_iso(),
                known_valid=None if rescan_cache else known_valid,
            )
            expected = {(p.page_index, p.fingerprint) for p in uncommitted}
            if not expected.issubset(saved):
                persist_failed = True

        try:
            await run_ble_download_session(
                ble,
                acc.on_notify,
                activity=activity,
                complete=complete,
                idle_timeout_s=idle_timeout_s,
                sync_clock=sync_clock,
                now=now,
                cancel_event=cancel_event,
                on_progress=on_progress,
            )
        except BaseException:
            try:
                _persist_live_uncommitted(acc.last_ingested, include_pre_anchor=(acc.cursor_diverged or acc.cursor_reset))
            except OSError:
                log.warning("limitless page cache write failed during BLE abort", exc_info=True)
            raise

        def _aborted(cursor_val: int) -> LimitlessDrainResult:
            return LimitlessDrainResult(
                pages_received=acc.pages_received,
                pages_skipped=acc.pages_skipped,
                frames_written=0,
                recordings_ingested=0,
                ingest_ids=(),
                completed=False,
                last_page_index=cursor_val,
                device_info=acc.device_info,
                device_status=acc.device_status,
            )

        committed_cursor = acc.last_ingested
        committed_keys: set[Tuple[int, str]] = set()
        verified_gens: set[str] = set()

        def _on_group_committed(new_cursor: int, _new_anchor: bool) -> None:
            nonlocal committed_cursor
            committed_cursor = new_cursor

        try:
            await asyncio.sleep(0)
            cancelled = cancel_event is not None and cancel_event.is_set()
            if cancelled:
                _persist_live_uncommitted(acc.last_ingested, include_pre_anchor=(acc.cursor_diverged or acc.cursor_reset))
                return _aborted(original_last_ingested)

            now_iso = _now_iso()
            merged_spooled, verified_gens = acc.merged_with_verified_cache()
            abort_cursor = resolve_cursor_continuity(
                conn,
                address,
                last_ingested=acc.last_ingested,
                original_last_ingested=original_last_ingested,
                anchor_page=anchor_page,
                anchor_fp=anchor_fp,
                anchor_seen=acc.anchor_seen,
                cursor_reset=acc.cursor_reset,
                cursor_diverged=acc.cursor_diverged,
                spooled_empty=(not merged_spooled and not acc.empty_ranges),
                complete=acc.complete_seen,
                parse_errors=acc.parse_errors,
                pages_received=acc.pages_received,
                max_received_page=acc.max_received_page,
                device_status=acc.device_status,
                bad_page_indices=acc.bad_page_indices,
                now_iso=now_iso,
                verified_backup_anchor=acc.verified_backup_anchor,
            )
            if abort_cursor is not None:
                # Preserve all live uncommitted pages (including pre-anchor pages when
                # continuity proves a reset/divergence) in content-addressed cache files.
                cutoff = -1 if abort_cursor < 0 else abort_cursor
                _persist_live_uncommitted(
                    cutoff,
                    verified_gens=set() if abort_cursor < 0 else verified_gens,
                    include_pre_anchor=(abort_cursor < 0 or acc.cursor_diverged or acc.cursor_reset),
                )
                return _aborted(abort_cursor)

            committed_cursor = acc.last_ingested
            quarantined_pages = apply_corrupt_page_quarantine(
                conn,
                address,
                merged_spooled,
                acc.bad_page_indices,
                last_ingested=acc.last_ingested,
                device_status=acc.device_status,
                now_iso=now_iso,
                empty_ranges=acc.empty_ranges,
                initial_oldest=acc.initial_oldest_page,
            )
            stop_before = min(acc.evicted_indices) if acc.evicted_indices else None
            contiguous, highest_contiguous, has_gap, missing_ranges = select_contiguous_prefix(
                merged_spooled,
                last_ingested=acc.last_ingested,
                device_status=acc.device_status,
                empty_ranges=acc.empty_ranges,
                initial_oldest=acc.initial_oldest_page,
                stop_before_page=stop_before,
            )
            if missing_ranges:
                log.warning(
                    "limitless flash ring overwrote unseen pages %s before drain",
                    missing_ranges,
                )
                record_flash_wrapped(
                    conn,
                    address,
                    missing_ranges=missing_ranges,
                    now_iso=now_iso,
                )
            groups = group_contiguous_pages(contiguous)
            journal_gens = set(verified_gens) | {session_gen}
            ingest_ids, total_frames, advanced_page, has_anchor, grp_cancelled, ingest_failed = (
                await ingest_drain_groups(
                    conn,
                    address,
                    groups,
                    work_dir=work_dir,
                    staging_path=staging_path,
                    source_detail=LIMITLESS_SOURCE_DETAIL,
                    advanced_page=acc.last_ingested,
                    has_anchor=(anchor_page is not None and anchor_fp is not None and not acc.cursor_reset),
                    ingest_group_fn=ingest_spooled_group,
                    now=now,
                    cancel_event=cancel_event,
                    on_progress=on_progress,
                    on_committed=_on_group_committed,
                    journal_generations=journal_gens,
                )
            )
            cancelled = cancelled or grp_cancelled
            committed_cursor = advanced_page
            for page in contiguous:
                if page.page_index <= advanced_page:
                    committed_keys.add((page.page_index, page.fingerprint))

            await asyncio.sleep(0)
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
            if (
                has_anchor
                and not cancelled
                and not ingest_failed
                and highest_contiguous > advanced_page
            ):
                advanced_page = highest_contiguous
                write_last_page(conn, address, advanced_page)
                committed_cursor = advanced_page

            # Recover any uncommitted cached generations proven unreachable from live flash
            # (rolled off flash or contradicted by live BLE evidence) without moving the active cursor.
            if not cancelled and not ingest_failed:
                fallback_newest = (
                    acc.complete_page_index
                    if (acc.complete_seen and not has_gap and acc.complete_page_index is not None)
                    else None
                )
                orphan_ids, orphan_keys, orphan_failed = await recover_orphaned_cached_generations(
                    conn,
                    address,
                    cached_entries,
                    verified_gens=verified_gens,
                    session_gen=session_gen,
                    live_spooled=acc.spooled,
                    committed_keys=committed_keys,
                    device_status=acc.device_status,
                    live_empty_ranges=acc.empty_ranges,
                    work_dir=work_dir,
                    staging_path=staging_path,
                    source_detail=LIMITLESS_SOURCE_DETAIL,
                    committed_cursor=advanced_page,
                    fallback_newest=fallback_newest,
                    recent_committed_fps=recent_committed_fps,
                    now=now,
                    cancel_event=cancel_event,
                )
                if orphan_keys:
                    committed_keys.update(orphan_keys)
                if orphan_failed:
                    ingest_failed = True

            # Retire committed files FIRST (replaying the SQLite cache journal) so any
            # freed cache quota is available before persisting remaining uncommitted pages.
            replay_cache_journal(conn, staging_path, address)
            if committed_keys:
                retire_committed_cached_pages(
                    staging_path,
                    address,
                    committed_keys=committed_keys,
                )
            _persist_live_uncommitted(
                advanced_page,
                verified_gens=verified_gens,
                rescan_cache=bool(committed_keys),
            )
        except BaseException:
            try:
                _persist_live_uncommitted(committed_cursor, verified_gens=verified_gens)
                replay_cache_journal(conn, staging_path, address)
            except OSError:
                log.warning("limitless page cache write failed during drain error", exc_info=True)
            raise

    if cancel_event is not None and cancel_event.is_set():
        cancelled = True
    unrecovered_errors = acc.reassembly_errors + acc.unknown_decode_errors + sum(
        1
        for idx in acc.bad_page_indices
        if idx > acc.last_ingested
        and idx not in quarantined_pages
        and idx not in merged_spooled
        and not acc.empty_ranges.contains(idx)
    )
    completed_ok = (
        acc.complete_seen
        and not cancelled
        and not has_gap
        and not missing_ranges
        and not acc.spool_overflow
        and not acc.spool_io_error
        and not persist_failed
        and not ingest_failed
        and unrecovered_errors == 0
    )
    return LimitlessDrainResult(
        pages_received=acc.pages_received,
        pages_skipped=acc.pages_skipped,
        frames_written=total_frames,
        recordings_ingested=len(ingest_ids),
        ingest_ids=tuple(ingest_ids),
        completed=completed_ok,
        last_page_index=advanced_page,
        device_info=acc.device_info,
        device_status=acc.device_status,
    )

"""BLE download session and notification stream accumulator for Limitless flash drains.

Sends the Limitless info/status/clock/download commands over GATT, reassembles
fragmented notifications, decodes protobuf messages, verifies saved-anchor continuity,
spools live unseen audio pages to disk, and signals batch completion when all
contiguous pages and anchor checks pass.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

from .limitless_gap_spool import CachedPageEntry, select_verified_cached_pages
from .limitless_spool import (
    MAX_SPOOLED_BYTES,
    MAX_SPOOLED_PAGES,
    EmptyPageRanges,
    SpooledPage,
    batch_ready_to_finish,
    make_spool_room,
    page_fingerprint,
    write_spool_frames,
)
from .limitless_wire import (
    LIMITLESS_RX_CHAR,
    LIMITLESS_TX_CHAR,
    BleFragmentReassembler,
    LimitlessDeviceInfo,
    LimitlessDeviceStatus,
    LimitlessFlashPage,
    build_download_flash_pages_cmd,
    build_get_device_info_cmd,
    build_get_device_status_cmd,
    build_set_current_time_cmd,
    extract_flash_page_index,
    fragment_message,
    parse_pendant_message,
)

log = logging.getLogger(__name__)
_STATUS_REFRESH_INTERVAL_S = 15.0


class LimitlessStreamAccumulator:
    """Stateful GATT RX handler that accumulates live Limitless flash pages to disk."""

    def __init__(
        self,
        *,
        spool_dir: Path,
        last_ingested: int,
        anchor_page: Optional[int],
        anchor_fp: Optional[str],
        anchors_map: Dict[int, str],
        cached_entries: Sequence[CachedPageEntry],
        activity: asyncio.Event,
        complete: asyncio.Event,
        max_pages: int = MAX_SPOOLED_PAGES,
        max_bytes: int = MAX_SPOOLED_BYTES,
        write_frames: Any = write_spool_frames,
        on_page_spooled: Optional[Callable[[SpooledPage], bool]] = None,
        gen_anchors: Optional[Dict[str, str]] = None,
        recent_committed_fps: Optional[set[tuple[int, str]]] = None,
    ) -> None:
        self.spool_dir = spool_dir
        self.original_last_ingested = last_ingested
        self.last_ingested = last_ingested
        self.anchor_page = anchor_page
        self.anchor_fp = anchor_fp
        self.anchors_map = anchors_map
        self.cached_entries = list(cached_entries)
        self.activity = activity
        self.complete = complete
        self.max_pages = max_pages
        self.max_bytes = max_bytes
        self.write_frames = write_frames
        self._on_page_spooled = on_page_spooled
        self.gen_anchors: Dict[str, str] = dict(gen_anchors or {})
        self.recent_committed_fps: set[tuple[int, str]] = set(recent_committed_fps or ())

        self.reassembler = BleFragmentReassembler()
        self.device_info: Optional[LimitlessDeviceInfo] = None
        self.device_status: Optional[LimitlessDeviceStatus] = None
        self.initial_oldest_page: Optional[int] = None
        self.spooled: Dict[int, SpooledPage] = {}
        self.pre_anchor_spooled: Dict[int, SpooledPage] = {}
        self._pre_anchor_bytes = 0
        self._pre_anchor_overflow = False
        self.evicted_indices: set[int] = set()
        self.empty_ranges = EmptyPageRanges()
        self.bad_page_indices: set[int] = set()
        self.unknown_decode_errors = 0
        self.pages_received = 0
        self.pages_skipped = 0
        self.reassembly_errors = 0
        self.parse_errors = 0
        self.spooled_bytes = 0
        self.spool_overflow = False
        self.spool_io_error = False
        self.cursor_reset = False
        self.cursor_diverged = False
        self.anchor_seen = False
        self.verified_backup_anchor: Optional[tuple[int, str]] = None
        self.complete_seen = False
        self.complete_page_index: Optional[int] = None
        self.max_received_page = -1

    def observed_anchor_fp(self) -> Optional[str]:
        if self.anchor_seen and self.anchor_fp:
            return self.anchor_fp
        if self.verified_backup_anchor is not None:
            return self.verified_backup_anchor[1]
        return None

    def merged_with_verified_cache(self) -> tuple[Dict[int, SpooledPage], set[str]]:
        verified, gens = select_verified_cached_pages(
            self.cached_entries,
            live_spooled=self.spooled,
            observed_anchor_fp=self.observed_anchor_fp(),
            device_status=self.device_status,
            complete_page_index=self.complete_page_index if self.complete_seen else None,
            last_ingested=self.last_ingested,
            cursor_reset=self.cursor_reset,
            live_empty_ranges=self.empty_ranges,
            gen_anchors=self.gen_anchors,
        )
        if not verified:
            return dict(self.spooled), gens
        merged = dict(verified)
        merged.update(self.spooled)
        return merged, gens

    def on_notify(self, _sender: Any, data: bytearray | bytes) -> None:
        """Process one incoming BLE notification fragment on ``LIMITLESS_RX_CHAR``."""
        try:
            assembled = self.reassembler.feed(bytes(data))
        except Exception as exc:  # noqa: BLE001
            self.reassembly_errors += 1
            self.parse_errors += 1
            log.warning("limitless fragment reassembly failed: %s", exc)
            return
        if assembled is None:
            self.activity.set()
            return
        try:
            msg = parse_pendant_message(assembled)
        except Exception as exc:  # noqa: BLE001
            self.parse_errors += 1
            bad_idx = extract_flash_page_index(assembled)
            if bad_idx is None:
                self.unknown_decode_errors += 1
            elif bad_idx in self.bad_page_indices or len(self.bad_page_indices) < self.max_pages:
                self.bad_page_indices.add(bad_idx)
            else:
                self.unknown_decode_errors += 1
            log.warning("limitless protobuf decode failed (page=%s): %s", bad_idx, exc)
            return
        if "device_info" in msg:
            self.device_info = msg["device_info"]
            if self.pages_received == 0:
                self.activity.set()
        if "device_status" in msg:
            self._handle_device_status(msg["device_status"])
        if "flash_page" in msg:
            self._handle_flash_page(msg["flash_page"])

    def _clear_pre_anchor(self) -> None:
        for p in self.pre_anchor_spooled.values():
            if p.spool_path is not None:
                try:
                    p.spool_path.unlink(missing_ok=True)
                except OSError:
                    pass
        self.pre_anchor_spooled.clear()
        self._pre_anchor_bytes = 0
        self._pre_anchor_overflow = False

    def _buffer_pre_anchor(self, page: LimitlessFlashPage, fp: str) -> Optional[SpooledPage]:
        if not page.opus_frames or page.page_index in self.pre_anchor_spooled:
            return self.pre_anchor_spooled.get(page.page_index)
        spool_file = self.spool_dir / f"pre_{page.page_index}.bin"
        try:
            written = self.write_frames(spool_file, page.opus_frames)
        except OSError as exc:
            self.spool_io_error = True
            try:
                spool_file.unlink(missing_ok=True)
            except OSError:
                pass
            log.warning("limitless pre-anchor spool write failed (page=%d): %s", page.page_index, exc)
            return None
        admitted, self._pre_anchor_bytes, evicted = make_spool_room(
            self.pre_anchor_spooled,
            incoming_index=page.page_index,
            incoming_bytes=written,
            spooled_bytes=self._pre_anchor_bytes,
            max_pages=self.max_pages,
            max_bytes=self.max_bytes,
        )
        if evicted:
            self._pre_anchor_overflow = True
        if not admitted:
            spool_file.unlink(missing_ok=True)
            return None
        self._pre_anchor_bytes += written
        sp = SpooledPage(
            page_index=page.page_index,
            timestamp_ms=page.timestamp_ms,
            frame_count=len(page.opus_frames),
            spool_path=spool_file,
            fingerprint=fp,
            spool_bytes=written,
        )
        self.pre_anchor_spooled[page.page_index] = sp
        return sp

    def _promote_pre_anchor_to_spooled(self) -> None:
        if self._pre_anchor_overflow:
            self.spool_overflow = True
        for idx in sorted(self.pre_anchor_spooled):
            sp = self.pre_anchor_spooled[idx]
            if idx in self.spooled:
                continue
            admitted, self.spooled_bytes, evicted = make_spool_room(
                self.spooled,
                incoming_index=idx,
                incoming_bytes=sp.spool_bytes,
                spooled_bytes=self.spooled_bytes,
                max_pages=self.max_pages,
                max_bytes=self.max_bytes,
                evicted_indices=self.evicted_indices,
            )
            if evicted:
                self.spool_overflow = True
            if not admitted:
                continue
            self.spooled_bytes += sp.spool_bytes
            self.spooled[idx] = sp
            self.evicted_indices.discard(idx)
            if self._on_page_spooled is not None and not self._on_page_spooled(sp):
                self.spool_io_error = True
        self.pre_anchor_spooled.clear()
        self._pre_anchor_bytes = 0

    def _handle_device_status(self, status: LimitlessDeviceStatus) -> None:
        self.device_status = status
        if status.oldest_flash_page is not None:
            if self.initial_oldest_page is None or status.oldest_flash_page < self.initial_oldest_page:
                self.initial_oldest_page = status.oldest_flash_page
        if self.pages_received == 0:
            self.activity.set()
        if (
            self.last_ingested >= 0
            and status.newest_flash_page is not None
            and status.newest_flash_page < self.last_ingested
        ):
            log.warning(
                "limitless page numbering reset detected (newest=%d < cursor=%d); resetting cursor",
                status.newest_flash_page,
                self.last_ingested,
            )
            self.last_ingested = -1
            self.cursor_reset = True
            self._promote_pre_anchor_to_spooled()

    def _handle_flash_page(self, page: LimitlessFlashPage) -> None:
        self.pages_received += 1
        if page.page_index > self.max_received_page:
            self.max_received_page = page.page_index
        try:
            fp = page_fingerprint(page)
            if page.page_index <= self.last_ingested:
                self.activity.set()
                expected_fp = self.anchors_map.get(page.page_index)
                if expected_fp is not None:
                    if fp != expected_fp:
                        log.warning(
                            "limitless anchor page %d fingerprint changed (factory reset detected); resetting cursor",
                            page.page_index,
                        )
                        self.cursor_diverged = True
                        self.cursor_reset = True
                        self._buffer_pre_anchor(page, fp)
                        if self._on_page_spooled is not None:
                            for buffered in self.pre_anchor_spooled.values():
                                if not self._on_page_spooled(buffered):
                                    self.spool_io_error = True
                        return
                    if page.page_index == self.anchor_page:
                        self.anchor_seen = True
                    elif self.verified_backup_anchor is None or page.page_index > self.verified_backup_anchor[0]:
                        self.verified_backup_anchor = (page.page_index, fp)
                    if self.anchor_seen and not self.cursor_diverged:
                        self._clear_pre_anchor()
                elif not self.anchor_seen and self.anchors_map:
                    # Skip pages proven already committed in recent_committed_fps so cancelling
                    # a historical replay can never cache or re-import already-committed audio.
                    if (page.page_index, fp[:16]) not in self.recent_committed_fps:
                        sp = self._buffer_pre_anchor(page, fp)
                        if sp is not None and self.cursor_diverged and self._on_page_spooled is not None:
                            if not self._on_page_spooled(sp):
                                self.spool_io_error = True
                self.pages_skipped += 1
                return
            if page.page_index in self.spooled or self.empty_ranges.contains(page.page_index):
                self.activity.set()
                return
            self.activity.set()
            if not page.opus_frames:
                if not self.empty_ranges.add(page.page_index):
                    self.spool_overflow = True
                    return
                self.bad_page_indices.discard(page.page_index)
                return
            spool_file = self.spool_dir / f"p{page.page_index}.bin"
            try:
                written = self.write_frames(spool_file, page.opus_frames)
            except OSError as exc:
                self.spool_io_error = True
                try:
                    spool_file.unlink(missing_ok=True)
                except OSError:
                    pass
                log.warning("limitless spool write failed (page=%d): %s", page.page_index, exc)
                self.complete.set()
                return
            admitted, self.spooled_bytes, evicted = make_spool_room(
                self.spooled,
                incoming_index=page.page_index,
                incoming_bytes=written,
                spooled_bytes=self.spooled_bytes,
                max_pages=self.max_pages,
                max_bytes=self.max_bytes,
                evicted_indices=self.evicted_indices,
            )
            if evicted:
                self.spool_overflow = True
            if not admitted:
                spool_file.unlink(missing_ok=True)
                return
            self.spooled_bytes += written
            spooled_page = SpooledPage(
                page_index=page.page_index,
                timestamp_ms=page.timestamp_ms,
                frame_count=len(page.opus_frames),
                spool_path=spool_file,
                fingerprint=fp,
                spool_bytes=written,
            )
            self.spooled[page.page_index] = spooled_page
            self.evicted_indices.discard(page.page_index)
            if self._on_page_spooled is not None:
                # Persist durably into the content-addressed page cache immediately on receipt
                # so even a hard process crash + restart cleanup can never erase received audio.
                if not self._on_page_spooled(spooled_page):
                    self.spool_io_error = True
            self.bad_page_indices.discard(page.page_index)
        finally:
            if page.is_complete:
                self.complete_seen = True
                if self.complete_page_index is None or page.page_index > self.complete_page_index:
                    self.complete_page_index = page.page_index
            if self.complete_seen and not self.complete.is_set():
                merged, _gens = self.merged_with_verified_cache()
                if batch_ready_to_finish(
                    merged,
                    last_ingested=self.last_ingested,
                    device_status=self.device_status,
                    empty_ranges=self.empty_ranges,
                    complete_page_index=self.complete_page_index,
                    spool_io_error=self.spool_io_error,
                    cursor_diverged=self.cursor_diverged,
                    anchor_page=self.anchor_page,
                    anchor_fp=self.anchor_fp,
                    anchor_seen=self.anchor_seen,
                    initial_oldest=self.initial_oldest_page,
                    stop_before_page=(min(self.evicted_indices) if self.evicted_indices else None),
                ):
                    self.complete.set()


async def _send_command(client: Any, cmd_bytes: bytes, *, index: int) -> None:
    """Fragment and write one command protobuf to ``LIMITLESS_TX_CHAR``."""
    for pkt in fragment_message(cmd_bytes, index=index):
        await client.write_gatt_char(LIMITLESS_TX_CHAR, pkt, response=False)


async def run_ble_download_session(
    ble: Any,
    on_notify: Callable[[Any, Any], None],
    *,
    activity: asyncio.Event,
    complete: asyncio.Event,
    idle_timeout_s: float,
    sync_clock: bool,
    now: Optional[Callable[[], datetime]] = None,
    cancel_event: Optional[asyncio.Event] = None,
    on_progress: Optional[Callable[[int], None]] = None,
) -> None:
    """Subscribe to RX, send the Limitless info/status/clock/download commands, and await completion."""
    await ble.start_notify(LIMITLESS_RX_CHAR, on_notify)
    last_progress_t = time.monotonic()
    try:
        seq = 1
        await _send_command(ble, build_get_device_info_cmd(seq), index=seq)
        seq += 1
        await _send_command(ble, build_get_device_status_cmd(seq), index=seq)
        seq += 1
        if sync_clock:
            ref_dt = now() if now is not None else datetime.now(timezone.utc)
            ts_ms = int(ref_dt.astimezone(timezone.utc).timestamp() * 1000)
            await _send_command(ble, build_set_current_time_cmd(ts_ms, seq), index=seq)
            seq += 1
        await _send_command(
            ble,
            build_download_flash_pages_cmd(batch_mode=True, real_time=False, request_id=seq),
            index=seq,
        )
        while not complete.is_set():
            if cancel_event is not None and cancel_event.is_set():
                break
            activity.clear()
            waiters = [
                asyncio.create_task(complete.wait()),
                asyncio.create_task(activity.wait()),
            ]
            if cancel_event is not None:
                waiters.append(asyncio.create_task(cancel_event.wait()))
            done, pending = await asyncio.wait(
                waiters,
                timeout=idle_timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if not done:
                break
            now_mono = time.monotonic()
            if on_progress is not None and now_mono - last_progress_t >= _STATUS_REFRESH_INTERVAL_S:
                last_progress_t = now_mono
                on_progress(0)
    finally:
        try:
            await ble.stop_notify(LIMITLESS_RX_CHAR)
        except Exception:  # noqa: BLE001
            pass

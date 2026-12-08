"""Immutable, self-verifying, content-addressed page cache for Limitless flash drains.

Each cached page is stored as one atomic, fsynced, self-describing file:
``<staging>/.limitless-gap-spool/dev-<safe>-<sha12>/p<idx>-<fp16>.bin``

Format: ``b"LSP1"`` + big-endian uint32 header length + UTF-8 JSON header
(``page_index``, ``timestamp_ms``, ``frame_count``, ``fingerprint``, ``generation``,
``anchor_fp``) + raw ``<I``-length-prefixed Opus frames.

Because every ``(page_index, fingerprint)`` has its own immutable filename and there
is no mutable shared manifest, generations can never overwrite each other, partial
saves can never prune unrelated pages, and individual files are deleted ONLY after
SQLite durably commits them.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .limitless_ranges import SpooledPage
from .limitless_wire import LimitlessDeviceStatus

GAP_SPOOL_DIRNAME = ".limitless-gap-spool"
GAP_SPOOL_TTL_S = 7 * 86400
_MAGIC = b"LSP1"
_MAX_HEADER_BYTES = 8192


@dataclass(frozen=True)
class CachedPageEntry:
    """One verified content-addressed cached flash page loaded from disk."""

    page: SpooledPage
    generation: str
    anchor_fp: Optional[str]
    cache_path: Path


def gap_spool_device_dir(staging_dir: Path, address: str) -> Path:
    """Return a safe, collision-resistant direct child directory under ``GAP_SPOOL_DIRNAME``."""
    norm = address.strip().upper()
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", norm)[:24].strip("_-") or "device"
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    return Path(staging_dir) / GAP_SPOOL_DIRNAME / f"dev-{safe}-{digest}"


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _page_filename(page_index: int, fingerprint: str) -> str:
    tag = re.sub(r"[^A-Za-z0-9]", "", fingerprint)[:16] or "nofp"
    return f"p{page_index}-{tag}.bin"


def _read_and_verify_file(
    path: Path, *, copy_frames_to: Optional[Path] = None
) -> Optional[CachedPageEntry]:
    """Verify magic, JSON header, frame framing, frame count, and SHA-256 fingerprint.

    Raises ``OSError`` on I/O errors reading ``path`` or writing ``copy_frames_to`` so
    callers abort without deleting existing cache state. Returns ``None`` only on
    data corruption/truncation.
    """
    out_fh = None
    try:
        with path.open("rb") as fh:
            magic = fh.read(4)
            if magic != _MAGIC:
                return None
            hdr_len_raw = fh.read(4)
            if len(hdr_len_raw) != 4:
                return None
            (hdr_len,) = struct.unpack(">I", hdr_len_raw)
            if hdr_len <= 0 or hdr_len > _MAX_HEADER_BYTES:
                return None
            hdr_raw = fh.read(hdr_len)
            if len(hdr_raw) != hdr_len:
                return None
            try:
                hdr = json.loads(hdr_raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None
            if not isinstance(hdr, dict):
                return None
            idx = hdr.get("page_index")
            ts_ms = hdr.get("timestamp_ms")
            frame_count = hdr.get("frame_count")
            fp = hdr.get("fingerprint")
            gen = hdr.get("generation")
            anchor_fp = hdr.get("anchor_fp")
            if (
                type(idx) is not int
                or idx < 0
                or type(frame_count) is not int
                or frame_count <= 0
                or not isinstance(fp, str)
                or not fp
                or not isinstance(gen, str)
                or not gen
            ):
                return None
            h = hashlib.sha256()
            h.update(f"{idx}:{ts_ms}:".encode("utf-8"))
            if copy_frames_to is not None:
                out_fh = copy_frames_to.open("wb")
            count = 0
            raw_bytes = 0
            while True:
                len_raw = fh.read(4)
                if not len_raw:
                    break
                if len(len_raw) != 4:
                    return None
                (flen,) = struct.unpack("<I", len_raw)
                frame = fh.read(flen)
                if len(frame) != flen:
                    return None
                h.update(len_raw)
                h.update(frame)
                if out_fh is not None:
                    out_fh.write(len_raw)
                    out_fh.write(frame)
                count += 1
                raw_bytes += 4 + flen
            if count != frame_count or h.hexdigest() != fp:
                return None
            if out_fh is not None:
                out_fh.close()
                out_fh = None
            page = SpooledPage(
                page_index=idx,
                timestamp_ms=ts_ms if isinstance(ts_ms, int) else None,
                frame_count=frame_count,
                spool_path=copy_frames_to if copy_frames_to is not None else path,
                fingerprint=fp,
                spool_bytes=raw_bytes,
                from_cache=True,
            )
            return CachedPageEntry(
                page=page,
                generation=gen,
                anchor_fp=str(anchor_fp) if isinstance(anchor_fp, str) and anchor_fp else None,
                cache_path=path,
            )
    except OSError:
        if out_fh is not None:
            out_fh.close()
        if copy_frames_to is not None:
            copy_frames_to.unlink(missing_ok=True)
        raise
    finally:
        if out_fh is not None:
            out_fh.close()
            if copy_frames_to is not None:
                copy_frames_to.unlink(missing_ok=True)


def scan_cached_pages(
    staging_dir: Path, address: Optional[str], spool_dir: Path
) -> List[CachedPageEntry]:
    """Load and SHA-verify all cached pages for ``address`` into isolated ``spool_dir`` files."""
    if not address:
        return []
    dev_dir = gap_spool_device_dir(staging_dir, address)
    if not dev_dir.exists() or dev_dir.is_symlink():
        return []
    entries: List[CachedPageEntry] = []
    for item in sorted(dev_dir.iterdir(), key=lambda p: p.name):
        if item.is_symlink() or not item.is_file() or not item.name.startswith("p") or not item.name.endswith(".bin"):
            continue
        dst = spool_dir / f"c-{item.name}"
        entry = _read_and_verify_file(item, copy_frames_to=dst)
        if entry is None:
            dst.unlink(missing_ok=True)
            continue
        entries.append(entry)
    return entries


def _record_event(conn: Any, kind: str, payload: Dict[str, Any], now_iso: str) -> None:
    raw = json.dumps(payload)
    if getattr(conn, "in_transaction", False):
        conn.execute("INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)", (kind, raw, now_iso))
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)", (kind, raw, now_iso))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def write_cached_pages(
    staging_dir: Path,
    address: Optional[str],
    pages: Iterable[SpooledPage],
    *,
    generation: str,
    anchor_fp: Optional[str],
    max_pages: int,
    max_bytes: int,
    conn: Any = None,
    now_iso: Optional[str] = None,
    known_valid: Optional[Dict[str, int]] = None,
) -> set[Tuple[int, str]]:
    """Atomically write each validated page once to its content-addressed file (never pruning others)."""
    if not address:
        return set()
    page_list = [
        p for p in sorted(pages, key=lambda x: x.page_index)
        if p.spool_path is not None and p.spool_path.is_file() and p.frame_count > 0 and p.fingerprint
    ]
    if not page_list:
        return set()
    dev_dir = gap_spool_device_dir(staging_dir, address)
    dev_dir.mkdir(parents=True, exist_ok=True)

    if known_valid is not None:
        existing_valid = known_valid
    else:
        existing_valid = {}
        for item in dev_dir.iterdir():
            if item.is_symlink() or not item.is_file() or not item.name.startswith("p") or not item.name.endswith(".bin"):
                continue
            try:
                verified = _read_and_verify_file(item)
                if verified is not None:
                    existing_valid[item.name] = item.stat().st_size
            except OSError:
                return set()
    valid_files = len(existing_valid)
    valid_bytes = sum(existing_valid.values())

    saved: set[Tuple[int, str]] = set()
    skipped_cap: List[int] = []
    wrote_any = False
    for page in page_list:
        fname = _page_filename(page.page_index, page.fingerprint)
        dst = dev_dir / fname
        if fname in existing_valid:
            saved.add((page.page_index, page.fingerprint))
            continue
        hdr_bytes = json.dumps({
            "page_index": page.page_index,
            "timestamp_ms": page.timestamp_ms,
            "frame_count": page.frame_count,
            "fingerprint": page.fingerprint,
            "generation": generation,
            "anchor_fp": anchor_fp,
        }).encode("utf-8")
        try:
            frame_size = page.spool_path.stat().st_size
        except OSError:
            continue
        needed = 8 + len(hdr_bytes) + frame_size
        if frame_size <= 0 or valid_files >= max_pages or valid_bytes + needed > max_bytes:
            skipped_cap.append(page.page_index)
            continue
        tmp = dev_dir / f".{fname}.{os.getpid()}.tmp"
        try:
            with tmp.open("wb") as out_fh, page.spool_path.open("rb") as in_fh:
                out_fh.write(_MAGIC)
                out_fh.write(struct.pack(">I", len(hdr_bytes)))
                out_fh.write(hdr_bytes)
                shutil.copyfileobj(in_fh, out_fh)
                out_fh.flush()
                os.fsync(out_fh.fileno())
            os.replace(tmp, dst)
            wrote_any = True
            valid_files += 1
            valid_bytes += needed
            existing_valid[fname] = needed
            saved.add((page.page_index, page.fingerprint))
        except OSError:
            tmp.unlink(missing_ok=True)
            return saved
    if wrote_any:
        _fsync_dir(dev_dir)
    if skipped_cap and conn is not None:
        stamp = now_iso or datetime.now(timezone.utc).isoformat()
        try:
            _record_event(
                conn,
                "limitless_recovery_full",
                {"address": address, "path": str(dev_dir), "skipped_indices": skipped_cap},
                stamp,
            )
        except Exception:  # noqa: BLE001
            pass
    return saved


def select_verified_cached_pages(
    cached_entries: Sequence[CachedPageEntry],
    *,
    live_spooled: Dict[int, SpooledPage],
    observed_anchor_fp: Optional[str],
    device_status: Optional[LimitlessDeviceStatus],
    complete_page_index: Optional[int],
    last_ingested: int,
    cursor_reset: bool,
    live_empty_ranges: Optional[Any] = None,
    gen_anchors: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[int, SpooledPage], set[str]]:
    """Return cached pages strictly proven to belong to this BLE session's flash generation.

    If two verified generations disagree on the fingerprint for the same page index,
    that index is omitted so a gap remains until live BLE evidence resolves it.
    """
    if not cached_entries:
        return {}, set()
    by_gen: Dict[str, List[CachedPageEntry]] = {}
    for entry in cached_entries:
        by_gen.setdefault(entry.generation, []).append(entry)

    upper_bound: Optional[int] = None
    if device_status is not None and device_status.newest_flash_page is not None:
        upper_bound = device_status.newest_flash_page
    elif complete_page_index is not None:
        upper_bound = complete_page_index

    verified_gens: set[str] = set()
    for gen, items in by_gen.items():
        contradicted = False
        matched = False
        if observed_anchor_fp and not cursor_reset and gen_anchors and gen_anchors.get(gen) == observed_anchor_fp:
            matched = True
        for entry in items:
            idx = entry.page.page_index
            if upper_bound is not None and idx > upper_bound:
                contradicted = True
                break
            if live_empty_ranges is not None and live_empty_ranges.contains(idx):
                contradicted = True
                break
            live = live_spooled.get(idx)
            if live is not None:
                if live.fingerprint != entry.page.fingerprint:
                    contradicted = True
                    break
                matched = True
            if observed_anchor_fp and not cursor_reset and entry.anchor_fp == observed_anchor_fp:
                matched = True
        if matched and not contradicted:
            verified_gens.add(gen)

    by_idx: Dict[int, Dict[str, SpooledPage]] = {}
    for gen in verified_gens:
        for entry in by_gen[gen]:
            idx = entry.page.page_index
            if idx > last_ingested and idx not in live_spooled:
                by_idx.setdefault(idx, {})[entry.page.fingerprint] = entry.page

    selected: Dict[int, SpooledPage] = {}
    for idx, fp_map in by_idx.items():
        if len(fp_map) == 1:
            selected[idx] = next(iter(fp_map.values()))
    return selected, verified_gens


def retire_committed_cached_pages(
    staging_dir: Path,
    address: Optional[str],
    *,
    committed_keys: set[Tuple[int, str]],
) -> int:
    """Delete ONLY individual cached files matching exact ``(page_index, fingerprint)`` committed to SQLite."""
    if not address or not committed_keys:
        return 0
    parent = Path(staging_dir) / GAP_SPOOL_DIRNAME
    dev_dir = gap_spool_device_dir(staging_dir, address)
    if (
        dev_dir.name in ("", ".", "..")
        or not dev_dir.is_dir()
        or dev_dir.is_symlink()
        or not parent.is_dir()
        or parent.is_symlink()
        or dev_dir.parent.resolve() != parent.resolve()
    ):
        return 0
    removed = 0
    for item in list(dev_dir.iterdir()):
        if item.is_symlink() or not item.is_file() or not item.name.startswith("p") or not item.name.endswith(".bin"):
            continue
        try:
            entry = _read_and_verify_file(item)
        except OSError:
            continue
        if entry is None:
            continue
        if (entry.page.page_index, entry.page.fingerprint) in committed_keys:
            item.unlink(missing_ok=True)
            removed += 1
    try:
        next(dev_dir.iterdir())
    except StopIteration:
        dev_dir.rmdir()
        try:
            next(parent.iterdir())
        except StopIteration:
            parent.rmdir()
    return removed


def prune_expired_gap_spools(staging_dir: Path, *, max_age_s: float = GAP_SPOOL_TTL_S) -> int:
    """Remove only empty directories or stale ``.tmp`` files older than ``max_age_s``."""
    parent = Path(staging_dir) / GAP_SPOOL_DIRNAME
    if not parent.is_dir() or parent.is_symlink():
        return 0
    cutoff = time.time() - max_age_s
    removed = 0
    for entry in list(parent.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            continue
        for tmp in entry.glob("*.tmp"):
            try:
                if not tmp.is_symlink() and tmp.stat().st_mtime < cutoff:
                    tmp.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            next(entry.iterdir())
        except StopIteration:
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.rmdir()
                    removed += 1
            except OSError:
                pass
    return removed

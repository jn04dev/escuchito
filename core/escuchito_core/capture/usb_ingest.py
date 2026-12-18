"""Opt-in mount-aware USB Mass-Storage ingest poller (v1.1 Phase 1A).

Separated from ``usb_volumes.py`` (volume identity, resolution, and UUID-verified
eject) so mount observation and read-only ``WatchIngest`` polling live in their
own focused module under the file-size ceiling.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..objc_memory import autorelease_pool
from ..pipeline._timeutil import iso as _iso, now as _default_now
from ..pipeline.audio_tree import AudioTreeFolderSource, extract_file_recorded_at
from ..pipeline.ingest import PriorityWorkQueue, WatchIngest
from .usb_volumes import (
    DEFAULT_POLL_INTERVAL_S,
    MountedListFn,
    UsbRecorderConfig,
    list_mounted_volumes,
)

log = logging.getLogger(__name__)

_MOUNT_OBSERVER_CLS: Any = None


def _get_mount_observer_class() -> Any:
    """Define the Cocoa NSWorkspace observer class once per process (never redefined)."""
    global _MOUNT_OBSERVER_CLS
    if _MOUNT_OBSERVER_CLS is not None:
        return _MOUNT_OBSERVER_CLS
    try:
        from Foundation import NSObject  # type: ignore[import-not-found]

        class _EscuchitoMountObserver(NSObject):
            wakeup: Any = None

            def volumeChanged_(self, _notification):
                if self.wakeup is not None:
                    self.wakeup.set()

        _MOUNT_OBSERVER_CLS = _EscuchitoMountObserver
    except Exception:
        _MOUNT_OBSERVER_CLS = False
    return _MOUNT_OBSERVER_CLS


def _start_workspace_mount_observer(wakeup: threading.Event) -> Optional[Callable[[], None]]:
    """Register NSWorkspaceDidMountNotification / DidUnmountNotification when Cocoa is present."""
    cls = _get_mount_observer_class()
    if not cls:
        return None
    try:
        from AppKit import (  # type: ignore[import-not-found]
            NSWorkspace,
            NSWorkspaceDidMountNotification,
            NSWorkspaceDidUnmountNotification,
        )

        observer = cls.alloc().init()
        observer.wakeup = wakeup
        nc = NSWorkspace.sharedWorkspace().notificationCenter()
        nc.addObserver_selector_name_object_(observer, "volumeChanged:", NSWorkspaceDidMountNotification, None)
        nc.addObserver_selector_name_object_(observer, "volumeChanged:", NSWorkspaceDidUnmountNotification, None)
    except Exception:
        return None

    def _cleanup() -> None:
        try:
            nc.removeObserver_(observer)
        except Exception:
            pass

    return _cleanup


class _MountedRecorderSession:
    """Tracks one currently mounted registered USB recorder."""

    def __init__(self, config: UsbRecorderConfig, mount_path: Path, watcher: WatchIngest, mount_dev: int) -> None:
        self.config = config
        self.mount_path = mount_path
        self.watcher = watcher
        self.mount_dev = mount_dev
        self.imported_count: int = 0
        self.skipped_duplicates: int = 0
        self.notified: bool = False


class UsbVolumeIngest:
    """Opt-in mount-aware USB Mass-Storage importer.

    Watches only volumes whose ``volume_uuid`` matches an enabled entry in
    ``recorders``. Pins an ``O_NOFOLLOW`` mount descriptor per poll pass, verifies
    volume UUID and ``st_dev``, runs ``WatchIngest`` strictly read-only, and emits
    ``usb_import_done`` only after a full error-free scan settles all files.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: PriorityWorkQueue,
        staging_dir: Path,
        recorders: Sequence[UsbRecorderConfig | dict[str, Any]],
        *,
        list_mounted: Optional[MountedListFn] = None,
        now: Optional[Callable[[], datetime]] = None,
        stable_polls: int = 2,
    ) -> None:
        self.conn = conn
        self.queue = queue
        self.staging_dir = Path(staging_dir)
        self.recorders: Dict[str, UsbRecorderConfig] = {}
        for item in recorders:
            cfg = item if isinstance(item, UsbRecorderConfig) else UsbRecorderConfig.from_dict(item)
            if cfg.enabled and cfg.volume_uuid:
                self.recorders[cfg.volume_uuid] = cfg
        self._list_mounted: MountedListFn = list_mounted or list_mounted_volumes
        self._now = now or _default_now
        self.stable_polls = stable_polls
        self._active: Dict[str, _MountedRecorderSession] = {}

    def _scan_root(self, mount_path: Path, subpath: str) -> Optional[Path]:
        if not subpath:
            return mount_path
        candidate = mount_path / subpath
        try:
            resolved_root = mount_path.resolve(strict=True)
            resolved_sub = candidate.resolve(strict=True)
            if not resolved_sub.is_relative_to(resolved_root) or not resolved_sub.is_dir():
                return None
            return resolved_sub
        except (OSError, RuntimeError, ValueError):
            return None

    def _emit_import_done(self, session: _MountedRecorderSession) -> None:
        payload = {
            "volume_uuid": session.config.volume_uuid,
            "label": session.config.label,
            "mount_path": str(session.mount_path),
            "imported_count": session.imported_count,
            "skipped_duplicates": session.skipped_duplicates,
        }
        self.conn.execute(
            "INSERT INTO events (kind, payload, created_at) VALUES (?,?,?)",
            ("usb_import_done", json.dumps(payload), _iso(self._now())),
        )
        session.notified = True

    def poll_once(self) -> List[int]:
        """Run one mount-check and ingest pass. Returns newly enqueued ingest_files ids."""
        if not self.recorders:
            self._active.clear()
            return []
        mounted_by_uuid = {
            info.volume_uuid: info
            for info in self._list_mounted()
            if info.volume_uuid in self.recorders
        }
        # Clear unmounted recorders so replugging triggers a clean fresh scan.
        for gone_uuid in [u for u in self._active if u not in mounted_by_uuid]:
            del self._active[gone_uuid]

        enqueued: List[int] = []
        for vol_uuid, info in sorted(mounted_by_uuid.items()):
            cfg = self.recorders[vol_uuid]
            session = self._active.get(vol_uuid)
            try:
                mount_dev = os.stat(info.mount_path).st_dev
            except OSError:
                continue
            if session is None or session.mount_path != info.mount_path or session.mount_dev != mount_dev:
                scan_root = self._scan_root(info.mount_path, cfg.subpath)
                if scan_root is None:
                    continue
                source = AudioTreeFolderSource(
                    scan_root,
                    self.staging_dir,
                    recursive=True,
                    anchor_dir=info.mount_path,
                    subpath=cfg.subpath,
                    expected_dev=mount_dev,
                )
                watcher = WatchIngest(
                    self.conn,
                    self.queue,
                    source,
                    now=self._now,
                    stable_polls=self.stable_polls,
                    source_detail=f"usb:{cfg.label}",
                    timestamp_extractor=extract_file_recorded_at,
                    recorded_time_source="file_mtime",
                )
                session = _MountedRecorderSession(cfg, info.mount_path, watcher, mount_dev)
                self._active[vol_uuid] = session

            def _verify_still_approved(_dev: int, expected_uuid: str = vol_uuid, mp: Path = info.mount_path) -> bool:
                return any(
                    v.volume_uuid == expected_uuid and v.mount_path == mp
                    for v in self._list_mounted()
                )

            with session.watcher.source.pinned_anchor(verify=_verify_still_approved) as pinned_ok:
                if not pinned_ok:
                    session.notified = False
                    continue
                added = session.watcher.poll_once()
                session.imported_count += len(added)
                session.skipped_duplicates += session.watcher.last_duplicates
                enqueued.extend(added)

            # Reset notified whenever a directory scan was incomplete OR any newly
            # discovered file is still settling so a safe-to-eject toast is NEVER
            # emitted while unread folders or pending files remain.
            scan_incomplete = bool(getattr(session.watcher.source, "last_scan_incomplete", False))
            tracks = session.watcher._tracks
            if scan_incomplete or any(not t.resolved for t in tracks.values()):
                session.notified = False
            elif tracks and not session.notified:
                self._emit_import_done(session)
        return enqueued

    def run(
        self,
        stop: threading.Event,
        interval_s: float = DEFAULT_POLL_INTERVAL_S,
        sleep: Optional[Callable[[float], object]] = None,
    ) -> None:
        """Production watcher loop: NSWorkspace mount wakeup + 3s /Volumes fallback."""
        wakeup = threading.Event()
        cleanup = _start_workspace_mount_observer(wakeup)
        try:
            while not stop.is_set():
                # One drained pool per poll: the volume probe asks Foundation for each
                # mounted volume's resource values, every few seconds, on a thread that has
                # no pool of its own, so without this every answer is kept until the
                # worker exits (objc_memory).
                try:
                    with autorelease_pool():
                        self.poll_once()
                except Exception:
                    log.exception("USB volume watcher poll failed")
                if sleep is not None:
                    sleep(interval_s)
                else:
                    if wakeup.wait(timeout=interval_s):
                        wakeup.clear()
        finally:
            if cleanup is not None:
                cleanup()

"""Opt-in USB Mass-Storage recorder watcher and safe read-only importer.

Supports any standard USB Mass-Storage voice recorder (DJI Mic 2 transmitter,
Sony ICD-TX660 / ICD-UX570, Zoom H1essential, Rode Wireless Pro, OM System
WS-882/883, Philips VoiceTracer) with zero new dependencies:

* Watches for volume arrivals via ``NSWorkspaceDidMountNotification`` (bundled
  ``pyobjc-framework-Cocoa``) with a 3-second stdlib ``/Volumes`` fallback poll.
* Strictly opt-in by volume UUID: unregistered volumes are never opened or listed.
* Strictly read-only on USB volumes: copies audio to staging, verifies SHA-256 via
  ``WatchIngest``, and records rows in ``ingest_files``. Never modifies or deletes
  files on a recorder.
* Emits ``usb_import_done`` events for non-intrusive post-import toast notifications
  and exposes explicit user-triggered ``eject_volume`` (never auto-ejects).
"""
from __future__ import annotations

import logging
import os
import plistlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence

log = logging.getLogger(__name__)

VOLUMES_ROOT = Path("/Volumes")
DEFAULT_POLL_INTERVAL_S = 3.0


@dataclass(frozen=True)
class VolumeInfo:
    """Identity of one mounted removable volume."""

    volume_uuid: str
    label: str
    mount_path: Path
    is_removable: bool = True


@dataclass(frozen=True)
class UsbRecorderConfig:
    """One user-approved USB recorder from ``settings.usb_recorders``."""

    volume_uuid: str
    label: str
    subpath: str = ""
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UsbRecorderConfig":
        return cls(
            volume_uuid=str(data["volume_uuid"]).strip(),
            label=str(data["label"]).strip(),
            subpath=str(data.get("subpath") or "").strip().strip("/"),
            enabled=bool(data.get("enabled", True)),
        )


VolumeProbeFn = Callable[[Path], Optional[VolumeInfo]]
MountedListFn = Callable[[], Sequence[VolumeInfo]]
EjectFn = Callable[[Path], None]


def _probe_volume_cocoa(path: Path) -> Optional[VolumeInfo]:
    """Read volume UUID and name via macOS Foundation NSURL resource values."""
    try:
        from Foundation import (  # type: ignore[import-not-found]
            NSURL,
            NSURLVolumeIsInternalKey,
            NSURLVolumeIsRemovableKey,
            NSURLVolumeNameKey,
            NSURLVolumeUUIDStringKey,
        )
    except Exception:
        return None
    try:
        url = NSURL.fileURLWithPath_(str(path))
        keys = [
            NSURLVolumeUUIDStringKey,
            NSURLVolumeNameKey,
            NSURLVolumeIsRemovableKey,
            NSURLVolumeIsInternalKey,
        ]
        values, err = url.resourceValuesForKeys_error_(keys, None)
        if err is not None or not values:
            return None
        vol_uuid = values.get(NSURLVolumeUUIDStringKey)
        if not vol_uuid:
            return None
        label = str(values.get(NSURLVolumeNameKey) or path.name or "USB Recorder")
        is_removable = bool(values.get(NSURLVolumeIsRemovableKey, False))
        is_internal = bool(values.get(NSURLVolumeIsInternalKey, True))
        return VolumeInfo(
            volume_uuid=str(vol_uuid).strip(),
            label=label.strip() or path.name,
            mount_path=path,
            is_removable=is_removable or not is_internal,
        )
    except Exception:
        return None


def _probe_volume_diskutil(path: Path) -> Optional[VolumeInfo]:
    """Fallback volume metadata lookup via macOS ``/usr/sbin/diskutil info -plist``."""
    diskutil = "/usr/sbin/diskutil"
    if not os.path.isfile(diskutil):
        return None
    try:
        proc = subprocess.run(
            [diskutil, "info", "-plist", str(path)],
            check=True,
            capture_output=True,
            timeout=5,
        )
        info = plistlib.loads(proc.stdout)
    except Exception:
        return None
    vol_uuid = str(info.get("VolumeUUID") or info.get("DiskUUID") or "").strip()
    mount_point = str(info.get("MountPoint") or "").strip()
    if not vol_uuid or not mount_point:
        return None
    label = str(info.get("VolumeName") or Path(mount_point).name or "USB Recorder").strip()
    is_internal = bool(info.get("Internal", True))
    is_removable = bool(info.get("Removable", False) or info.get("RemovableMedia", False) or not is_internal)
    return VolumeInfo(
        volume_uuid=vol_uuid,
        label=label,
        mount_path=Path(mount_point),
        is_removable=is_removable,
    )


def _find_mount_root(path: Path) -> Optional[Path]:
    """Walk up ``path`` to find its mount point (returns None for root ``/``)."""
    try:
        current = path.expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    while True:
        if os.path.ismount(current):
            return None if current == Path("/") else current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def probe_volume(mount_path: Path) -> Optional[VolumeInfo]:
    """Inspect one mounted volume path and return its ``VolumeInfo``, or None."""
    info = _probe_volume_cocoa(mount_path)
    if info is not None:
        return info
    return _probe_volume_diskutil(mount_path)


def list_mounted_volumes(
    volumes_root: Path = VOLUMES_ROOT,
    *,
    volume_probe: VolumeProbeFn = probe_volume,
) -> List[VolumeInfo]:
    """Enumerate mounted non-root volumes under ``volumes_root`` without reading files."""
    if not volumes_root.exists():
        return []
    found: List[VolumeInfo] = []
    try:
        entries = sorted(volumes_root.iterdir())
    except OSError:
        return []
    for entry in entries:
        # Skip symlinks (macOS puts a symlink to "/" in /Volumes/Macintosh HD).
        if entry.is_symlink() or not entry.is_dir():
            continue
        info = volume_probe(entry)
        if info is not None and info.volume_uuid:
            found.append(info)
    return found


def resolve_volume_info(
    path: str | Path,
    *,
    volumes_root: Path = VOLUMES_ROOT,
    volume_probe: VolumeProbeFn = probe_volume,
) -> dict[str, Any]:
    """Resolve a user-chosen folder on a USB recorder into volume UUID + subpath.

    Refuses folders that are not on a mounted removable volume (for example the
    internal startup disk) so accidental registration of a Mac system folder is
    blocked before it reaches ``settings.usb_recorders``.
    """
    raw = Path(path).expanduser()
    try:
        resolved = raw.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Chosen USB folder does not exist: {path}") from exc
    if not resolved.is_dir():
        raise ValueError("Choose a folder on a connected USB recorder")

    mount_root = _find_mount_root(resolved)
    # In tests where volumes_root is a temp directory (not a real kernel mountpoint),
    # allow a child folder directly inside volumes_root when volume_probe recognizes it.
    if mount_root is None and volumes_root != VOLUMES_ROOT:
        try:
            vroot = volumes_root.resolve(strict=True)
            if resolved.is_relative_to(vroot) and resolved != vroot:
                rel_parts = resolved.relative_to(vroot).parts
                if rel_parts:
                    mount_root = vroot / rel_parts[0]
        except (OSError, ValueError):
            mount_root = None

    if mount_root is None:
        raise ValueError("Choose a folder on a connected USB recorder under /Volumes")
    info = volume_probe(mount_root)
    if info is None or not info.volume_uuid:
        raise ValueError("Could not read a stable volume UUID for this USB recorder")
    if not info.is_removable:
        raise ValueError("Choose an external or removable USB recorder, not the Mac startup disk")
    try:
        rel = resolved.relative_to(info.mount_path.resolve())
        subpath = "" if str(rel) == "." else rel.as_posix()
    except ValueError as exc:
        raise ValueError("Selected folder is not inside the detected USB recorder volume") from exc
    return {
        "volume_uuid": info.volume_uuid,
        "label": info.label,
        "subpath": subpath,
        "mount_path": str(info.mount_path),
    }


def _default_eject(mount_path: Path) -> None:
    """Eject ``mount_path`` via native DiskArbitration (verifying removability on the live handle)."""
    from .usb_eject import eject_volume_by_disk_arbitration

    eject_volume_by_disk_arbitration(mount_path, expected_uuid=None, label=mount_path.name)


def _eject_by_uuid(mount_path: Path, volume_uuid: str, label: str) -> None:
    """Verify ``volume_uuid`` and removability on a live ``DADiskRef`` and eject that exact whole disk."""
    from .usb_eject import eject_volume_by_disk_arbitration

    eject_volume_by_disk_arbitration(mount_path, expected_uuid=volume_uuid, label=label)


def eject_volume(
    mount_path: str | Path,
    *,
    volumes_root: Path = VOLUMES_ROOT,
    ejector: EjectFn = _default_eject,
    expected_uuid: Optional[str] = None,
    volume_probe: VolumeProbeFn = probe_volume,
) -> dict[str, Any]:
    """Explicit user-triggered eject of a mounted removable volume.

    Always verifies the target is a removable volume before ejecting. When
    ``expected_uuid`` is supplied, also verifies the volume UUID on the live
    DiskArbitration handle through whole-disk eject so a disconnected recorder can
    never redirect eject onto a different disk.
    """
    target = Path(mount_path).expanduser()
    try:
        resolved = target.resolve(strict=True)
        root = volumes_root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("USB recorder is no longer mounted") from exc
    if resolved == Path("/") or not resolved.is_relative_to(root) or resolved == root:
        raise ValueError("Refusing to eject a path outside /Volumes")
    info = volume_probe(resolved)
    if info is None or not info.is_removable:
        raise ValueError("Refusing to eject a non-removable or disconnected volume")
    if expected_uuid is not None and info.volume_uuid != expected_uuid:
        raise ValueError("USB recorder changed or disconnected before eject; nothing was ejected")
    target_uuid = expected_uuid if expected_uuid is not None else info.volume_uuid
    if ejector is _default_eject:
        if not target_uuid:
            raise ValueError("USB recorder has no verifiable volume UUID; nothing was ejected")
        _eject_by_uuid(resolved, target_uuid, resolved.name)
        return {"ejected": True, "mount_path": str(resolved), "label": resolved.name, "volume_uuid": target_uuid}
    ejector(resolved)
    return {"ejected": True, "mount_path": str(resolved), "label": resolved.name}


def __getattr__(name: str) -> Any:
    """Lazy re-export of ``UsbVolumeIngest`` so importing ``usb_ingest`` first never cycles."""
    if name == "UsbVolumeIngest":
        from .usb_ingest import UsbVolumeIngest

        return UsbVolumeIngest
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

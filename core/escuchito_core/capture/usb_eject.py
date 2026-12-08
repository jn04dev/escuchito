"""Native macOS DiskArbitration UUID-verified whole-disk eject (zero PyPI deps).

Holds a kernel-backed ``DADiskRef`` from UUID and removability verification through
``DADiskCopyWholeDisk`` and ``DADiskEject`` so disconnecting a recorder can never
redirect eject onto a different disk that reuses a BSD ``diskN`` identifier.
"""
from __future__ import annotations

import ctypes
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

_CF_STRING_ENCODING_UTF8 = 0x08000100
_DA_EJECT_OPTION_DEFAULT = 0x00000000
_DA_UNMOUNT_OPTION_WHOLE = 0x00000001
_EJECT_TIMEOUT_S = 15.0

_DA_EJECT_CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)


def _load_frameworks() -> tuple[Any, Any]:
    if sys.platform != "darwin":
        raise RuntimeError("DiskArbitration eject is only available on macOS")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    da = ctypes.CDLL("/System/Library/Frameworks/DiskArbitration.framework/DiskArbitration")

    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    cf.CFRetain.argtypes = [ctypes.c_void_p]
    cf.CFRetain.restype = ctypes.c_void_p
    cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFURLCreateFromFileSystemRepresentation.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool,
    ]
    cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
    cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    cf.CFDictionaryGetValue.restype = ctypes.c_void_p
    cf.CFUUIDGetTypeID.argtypes = []
    cf.CFUUIDGetTypeID.restype = ctypes.c_ulong
    cf.CFStringGetTypeID.argtypes = []
    cf.CFStringGetTypeID.restype = ctypes.c_ulong
    cf.CFBooleanGetTypeID.argtypes = []
    cf.CFBooleanGetTypeID.restype = ctypes.c_ulong
    cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
    cf.CFGetTypeID.restype = ctypes.c_ulong
    cf.CFUUIDCreateString.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    cf.CFUUIDCreateString.restype = ctypes.c_void_p
    cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
    cf.CFBooleanGetValue.restype = ctypes.c_bool
    cf.CFRunLoopGetCurrent.argtypes = []
    cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
    cf.CFRunLoopRunInMode.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_bool]
    cf.CFRunLoopRunInMode.restype = ctypes.c_int32
    cf.CFRunLoopStop.argtypes = [ctypes.c_void_p]
    cf.CFRunLoopStop.restype = None

    da.DASessionCreate.argtypes = [ctypes.c_void_p]
    da.DASessionCreate.restype = ctypes.c_void_p
    da.DASessionScheduleWithRunLoop.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    da.DASessionScheduleWithRunLoop.restype = None
    da.DASessionUnscheduleFromRunLoop.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    da.DASessionUnscheduleFromRunLoop.restype = None
    da.DADiskCreateFromVolumePath.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    da.DADiskCreateFromVolumePath.restype = ctypes.c_void_p
    da.DADiskCopyDescription.argtypes = [ctypes.c_void_p]
    da.DADiskCopyDescription.restype = ctypes.c_void_p
    da.DADiskCopyWholeDisk.argtypes = [ctypes.c_void_p]
    da.DADiskCopyWholeDisk.restype = ctypes.c_void_p
    da.DADiskUnmount.argtypes = [ctypes.c_void_p, ctypes.c_uint32, _DA_EJECT_CB, ctypes.c_void_p]
    da.DADiskUnmount.restype = None
    da.DADiskEject.argtypes = [ctypes.c_void_p, ctypes.c_uint32, _DA_EJECT_CB, ctypes.c_void_p]
    da.DADiskEject.restype = None
    da.DADissenterGetStatus.argtypes = [ctypes.c_void_p]
    da.DADissenterGetStatus.restype = ctypes.c_int32
    return cf, da


def _cf_str(cf: Any, text: str) -> Any:
    return cf.CFStringCreateWithCString(None, text.encode("utf-8"), _CF_STRING_ENCODING_UTF8)


def _cf_to_py_str(cf: Any, ref: Any) -> Optional[str]:
    if not ref:
        return None
    buf = ctypes.create_string_buffer(256)
    if cf.CFStringGetCString(ref, buf, len(buf), _CF_STRING_ENCODING_UTF8):
        return buf.value.decode("utf-8", errors="replace")
    return None


def _dict_uuid(cf: Any, desc: Any, key_name: str) -> Optional[str]:
    key = _cf_str(cf, key_name)
    try:
        val = cf.CFDictionaryGetValue(desc, key)
        if not val:
            return None
        tid = cf.CFGetTypeID(val)
        if tid == cf.CFUUIDGetTypeID():
            sref = cf.CFUUIDCreateString(None, val)
            try:
                return _cf_to_py_str(cf, sref)
            finally:
                if sref:
                    cf.CFRelease(sref)
        if tid == cf.CFStringGetTypeID():
            return _cf_to_py_str(cf, val)
        return None
    finally:
        if key:
            cf.CFRelease(key)


def _dict_bool(cf: Any, desc: Any, key_name: str) -> Optional[bool]:
    key = _cf_str(cf, key_name)
    try:
        val = cf.CFDictionaryGetValue(desc, key)
        if val and cf.CFGetTypeID(val) == cf.CFBooleanGetTypeID():
            return bool(cf.CFBooleanGetValue(val))
        return None
    finally:
        if key:
            cf.CFRelease(key)


def describe_volume_disk(mount_path: Path) -> dict[str, Any]:
    """Read live DiskArbitration metadata for ``mount_path`` (read-only helper)."""
    cf, da = _load_frameworks()
    session = da.DASessionCreate(None)
    if not session:
        raise RuntimeError("Could not create DiskArbitration session")
    raw_path = os.fsencode(str(mount_path))
    url = cf.CFURLCreateFromFileSystemRepresentation(None, raw_path, len(raw_path), True)
    disk = None
    desc = None
    try:
        if not url:
            raise ValueError("USB recorder is no longer mounted")
        disk = da.DADiskCreateFromVolumePath(None, session, url)
        if not disk:
            raise ValueError("USB recorder is no longer mounted")
        desc = da.DADiskCopyDescription(disk)
        if not desc:
            raise RuntimeError("Could not read DiskArbitration metadata")
        vol_uuid = (_dict_uuid(cf, desc, "DAVolumeUUID") or _dict_uuid(cf, desc, "DAMediaUUID") or "").strip()
        return {
            "volume_uuid": vol_uuid,
            "internal": _dict_bool(cf, desc, "DADeviceInternal"),
            "removable": _dict_bool(cf, desc, "DAMediaRemovable"),
            "ejectable": _dict_bool(cf, desc, "DAMediaEjectable"),
            "whole": _dict_bool(cf, desc, "DAMediaWhole"),
        }
    finally:
        if desc:
            cf.CFRelease(desc)
        if disk:
            cf.CFRelease(disk)
        if url:
            cf.CFRelease(url)
        cf.CFRelease(session)


def eject_volume_by_disk_arbitration(
    mount_path: Path, *, expected_uuid: Optional[str], label: str
) -> None:
    """Verify UUID + removability on a live ``DADiskRef`` and eject that exact whole disk."""
    cf, da = _load_frameworks()
    session = da.DASessionCreate(None)
    if not session:
        raise RuntimeError(f"Cannot eject {label}: DiskArbitration session failed")
    raw_path = os.fsencode(str(mount_path))
    url = cf.CFURLCreateFromFileSystemRepresentation(None, raw_path, len(raw_path), True)
    mode = _cf_str(cf, "kCFRunLoopDefaultMode")
    disk = None
    desc = None
    whole = None
    scheduled = False
    run_loop = cf.CFRunLoopGetCurrent()
    try:
        if not url:
            raise ValueError(f"USB recorder {label} is no longer mounted")
        disk = da.DADiskCreateFromVolumePath(None, session, url)
        if not disk:
            raise ValueError(f"USB recorder {label} is no longer mounted")
        desc = da.DADiskCopyDescription(disk)
        if not desc:
            raise RuntimeError(f"Could not read disk metadata for {label}")
        actual_uuid = (_dict_uuid(cf, desc, "DAVolumeUUID") or _dict_uuid(cf, desc, "DAMediaUUID") or "").strip()
        if expected_uuid is not None and actual_uuid != expected_uuid:
            raise ValueError("USB recorder changed before eject; nothing was ejected")
        is_internal = _dict_bool(cf, desc, "DADeviceInternal")
        is_removable = _dict_bool(cf, desc, "DAMediaRemovable") is True
        is_ejectable = _dict_bool(cf, desc, "DAMediaEjectable") is True
        explicitly_external = is_internal is False
        if is_internal is True and not (is_removable or is_ejectable):
            raise ValueError("Refusing to eject an internal non-removable disk")
        if not (explicitly_external or is_removable or is_ejectable):
            raise ValueError("Refusing to eject disk with unverifiable removability metadata")
        whole = da.DADiskCopyWholeDisk(disk)
        if not whole:
            if _dict_bool(cf, desc, "DAMediaWhole") is True:
                whole = cf.CFRetain(disk)
            else:
                raise RuntimeError(f"Could not resolve whole-disk reference for {label}")

        def _run_da_op(invoke_fn: Any, action_name: str) -> None:
            result: dict[str, Any] = {"done": False, "status": 0}

            @_DA_EJECT_CB
            def _on_done(_disk_ref: Any, dissenter: Any, _ctx: Any) -> None:
                result["done"] = True
                if dissenter:
                    result["status"] = int(da.DADissenterGetStatus(dissenter))
                cf.CFRunLoopStop(run_loop)

            invoke_fn(_on_done)
            deadline = time.monotonic() + _EJECT_TIMEOUT_S
            while not result["done"]:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(f"Timed out waiting to {action_name} {label}")
                cf.CFRunLoopRunInMode(mode, min(0.25, remaining), True)
            if result["status"] != 0:
                raise RuntimeError(
                    f"Could not {action_name} {label}: DiskArbitration status 0x{result['status'] & 0xffffffff:x}"
                )

        da.DASessionScheduleWithRunLoop(session, run_loop, mode)
        scheduled = True
        _run_da_op(lambda cb: da.DADiskUnmount(whole, _DA_UNMOUNT_OPTION_WHOLE, cb, None), "unmount")
        _run_da_op(lambda cb: da.DADiskEject(whole, _DA_EJECT_OPTION_DEFAULT, cb, None), "eject")
    finally:
        if scheduled:
            da.DASessionUnscheduleFromRunLoop(session, run_loop, mode)
        if whole:
            cf.CFRelease(whole)
        if desc:
            cf.CFRelease(desc)
        if disk:
            cf.CFRelease(disk)
        if mode:
            cf.CFRelease(mode)
        if url:
            cf.CFRelease(url)
        cf.CFRelease(session)

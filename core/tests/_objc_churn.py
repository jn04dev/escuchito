"""Memory readings and Objective-C churn for the 1.3.1 memory tests (macOS only).

``native_heap`` is what the supervisor leak lived in: every malloc zone's live blocks and
bytes, which excludes Python's own object arenas (``tracemalloc`` reads those).
``phys_footprint`` is the figure Activity Monitor and ``footprint`` report.
``churn_like_bleak`` makes the kinds of autoreleased objects bleak's advertisement handling
makes, using Foundation alone, so a test needs no Bluetooth.
"""
from __future__ import annotations

import ctypes
import os
import sys
from typing import Tuple


def objc_available() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import objc  # noqa: F401
        import Foundation  # noqa: F401
    except ImportError:
        return False
    return True


class _MallocStatistics(ctypes.Structure):
    _fields_ = [
        ("blocks_in_use", ctypes.c_uint),
        ("size_in_use", ctypes.c_size_t),
        ("max_size_in_use", ctypes.c_size_t),
        ("size_allocated", ctypes.c_size_t),
    ]


class _RusageInfoV0(ctypes.Structure):
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64)
        for name in (
            "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups",
            "ri_pageins", "ri_wired_size", "ri_resident_size", "ri_phys_footprint",
            "ri_proc_start_abstime", "ri_proc_exit_abstime",
        )
    ]


_libsystem = None


def _lib():
    global _libsystem
    if _libsystem is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        # void malloc_zone_statistics(malloc_zone_t *zone, malloc_statistics_t *stats)
        lib.malloc_zone_statistics.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MallocStatistics)]
        lib.malloc_zone_statistics.restype = None
        # int proc_pid_rusage(int pid, int flavor, rusage_info_t *buffer)
        lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(_RusageInfoV0)]
        lib.proc_pid_rusage.restype = ctypes.c_int
        _libsystem = lib
    return _libsystem


def native_heap() -> Tuple[int, int]:
    """(live blocks, live bytes) across every malloc zone of this process."""
    stats = _MallocStatistics()
    _lib().malloc_zone_statistics(None, ctypes.byref(stats))
    return int(stats.blocks_in_use), int(stats.size_in_use)


def phys_footprint() -> int:
    """This process's physical footprint in bytes, as ``footprint`` reports it."""
    info = _RusageInfoV0()
    if _lib().proc_pid_rusage(os.getpid(), 0, ctypes.byref(info)) != 0:
        return -1
    return int(info.ri_phys_footprint)


def churn_like_bleak() -> None:
    """One advertisement's worth of what bleak reads through PyObjC: a UUID string, a
    dictionary walked by key and by enumeration, and a data value looked up."""
    from Foundation import NSData, NSDictionary, NSUUID

    str(NSUUID.UUID().UUIDString())
    adv = NSDictionary.dictionaryWithDictionary_({
        "kCBAdvDataLocalName": "Phone",
        "kCBAdvDataManufacturerData": NSData.dataWithBytes_length_(b"\x4c\x00\x10\x05", 4),
    })
    list(adv.keys())
    [key for key in adv]
    adv.objectForKey_("kCBAdvDataManufacturerData")

"""Objective-C memory on the core's own threads: drain what Cocoa hands back (macOS).

THE CONTRACT. Cocoa returns most objects *autoreleased*: the caller does not own them, and
they are freed when the thread's current autorelease pool drains. A Cocoa run loop drains a
pool on every pass. A thread Cocoa did not start (any Python ``threading.Thread``) has no
run loop and no pool, so the Objective-C runtime gives it a hidden one that drains only
when the thread exits. PyObjC does not drain on our behalf: on such a thread, every PyObjC
call that returns an autoreleased object adds to that hidden pool for the rest of the
thread's life.

WHY THIS MODULE EXISTS (1.3.1). The supervisor's device runtime thread hosts bleak. bleak's
CoreBluetooth delegate forwards every advertisement the Mac hears to that thread's asyncio
loop, where bleak reads the identifier, the name and the advertisement dictionary through
PyObjC. The thread lives as long as the supervisor, and with the pendant out of range the
standby manager scans 15 s of every minute, hearing every phone and headset nearby. None of
it was ever freed: a supervisor idle for 7 days held 2.2 GB. ``heap`` on it counted 76,762
autorelease pool pages pinning 13.5 million strings, 4.5 million NSData, 0.76 million
enumerators and 8,188 CBPeripheral objects (1.9 GB), and 227 MB of Python objects kept alive
by the pending Objective-C objects.

THE FIX IS STRUCTURAL, not a periodic trim. ``new_event_loop`` returns an asyncio loop that
runs every pass inside its own pool, which is what a Cocoa run loop does, so nothing that
runs on the loop (bleak's callbacks, our tasks) can accumulate. ``autorelease_pool`` is the
same drain for a plain polling thread: wrap one unit of work in it.

A SECOND DEFECT that draining does not reach. In PyObjC 12.2.1, ``NSData.bytes()`` seen
from Python leaks one reference to the NSData's Python proxy, so neither the proxy nor the
NSData is ever freed. ``bytes(data)`` and ``data[a:b]`` both go through it, and bleak's
scanner uses both on each advertisement's manufacturer and service data (about 210 bytes
lost per advertisement). ``install_nsdata_buffer_fix`` routes those two through the buffer
protocol, which does not leak, and returns the same types. PyObjC 13.1 fixes the leak
upstream; remove the shim when the pin moves there.

Off macOS, or without PyObjC, everything here is a no-op or the plain stdlib form, so
importing this module never imports PyObjC by itself.
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
from typing import Any, Callable, ContextManager, Optional


def _objc() -> Optional[Any]:
    """PyObjC's ``objc`` module, or None where it does not exist (Windows, Linux, a test
    environment without it). Imported on use, so the core's import cost is unchanged."""
    try:
        import objc  # type: ignore[import-not-found]
    except ImportError:
        return None
    return objc


def autorelease_pool() -> ContextManager[Any]:
    """A pool drained when the ``with`` block ends; a no-op without PyObjC.

    For a long-lived thread that is not an event loop: wrap each unit of work (one poll,
    one tick), so what the work autoreleased is freed when it ends."""
    objc = _objc()
    return objc.autorelease_pool() if objc is not None else contextlib.nullcontext()


class _DrainingEventLoop(asyncio.SelectorEventLoop):
    """An asyncio loop that drains an autorelease pool around every pass.

    ``_run_once`` is one pass: wait for I/O or the next timer, then run every ready
    callback. It is asyncio-internal, but it is the only per-pass hook asyncio has, and it
    has been the body of ``run_forever`` since Python 3.4. ``ObjcMemoryTests`` measures the
    drain rather than trusting the name, so a Python that renamed it fails a test instead of
    silently leaking again.

    One push and one pop per pass costs well under a microsecond; a pass that waits in
    ``select`` holds an empty pool while it waits.
    """

    def __init__(self, pool: Callable[[], ContextManager[Any]]) -> None:
        super().__init__()
        self._pool = pool

    def _run_once(self) -> None:  # type: ignore[override]
        with self._pool():
            super()._run_once()


def new_event_loop() -> asyncio.AbstractEventLoop:
    """The event loop for any long-lived thread that reaches Cocoa (the BLE runtime).

    A draining loop where PyObjC exists, otherwise exactly ``asyncio.new_event_loop()``.
    Same selector loop class as the default on macOS, so nothing else changes."""
    objc = _objc()
    if objc is None:
        return asyncio.new_event_loop()
    return _DrainingEventLoop(objc.autorelease_pool)


def _nsdata_bytes(self: Any) -> bytes:
    # The buffer protocol releases what it takes; NSData.bytes() does not (see the module
    # docstring). An empty NSData can have no backing pointer, so it is answered directly.
    if self.length() == 0:
        return b""
    return memoryview(self).tobytes()


def _nsdata_getitem(self: Any, item: Any) -> Any:
    # Same result types as PyObjC's own: an int for an index, a memoryview for a slice.
    if self.length() == 0:
        return memoryview(b"")[item]
    return memoryview(self)[item]


_NSDATA_FIX_LOCK = threading.Lock()
_nsdata_fix_installed = False


def install_nsdata_buffer_fix() -> bool:
    """Make ``bytes(nsdata)`` and ``nsdata[i]`` / ``nsdata[a:b]`` stop leaking. Idempotent
    and thread-safe; returns whether it is installed (False without PyObjC).

    Process-wide, because PyObjC's conveniences are: it changes those two operations on
    every NSData in the process, and only in how the bytes are reached."""
    global _nsdata_fix_installed
    objc = _objc()
    if objc is None:
        return False
    with _NSDATA_FIX_LOCK:
        if not _nsdata_fix_installed:
            objc.addConvenienceForClass(
                "NSData",
                (("__bytes__", _nsdata_bytes), ("__getitem__", _nsdata_getitem)),
            )
            _nsdata_fix_installed = True
    return True

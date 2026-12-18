"""objc_memory: the drained pools and the NSData fix behind 1.3.1's idle-memory repair.

The draining tests MEASURE the native heap rather than check that a pool was entered, and
each runs the 1.3.0 shape beside the fix: a plain asyncio loop must leak under the same
churn, or the measurement has stopped seeing what it is there to see.
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import sys
import threading
import tracemalloc
import unittest
from unittest import mock

from escuchito_core import cli, objc_memory
from tests._objc_churn import churn_like_bleak, native_heap, objc_available

CALLBACKS = 4000


def _native_growth_on_a_thread(loop_factory, callbacks: int = CALLBACKS) -> int:
    """Live malloc blocks added by ``callbacks`` bleak-shaped callbacks run on a loop from
    ``loop_factory`` on a new thread, read before that thread exits (its exit frees its
    hidden pool, which would hide a leak)."""
    result = {}

    def body():
        loop = loop_factory()
        try:
            async def main():
                for _ in range(200):  # first-use caches, outside the measurement
                    churn_like_bleak()
                await asyncio.sleep(0)
                before = native_heap()[0]
                for i in range(callbacks):
                    loop.call_soon(churn_like_bleak)
                    if i % 100 == 99:
                        await asyncio.sleep(0)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                result["blocks"] = native_heap()[0] - before

            loop.run_until_complete(main())
        finally:
            loop.close()

    return _run_on_a_thread(body, result)


def _run_on_a_thread(body, result: dict) -> int:
    """Run ``body`` on a new thread; surface its exception or a hang rather than a
    KeyError for the reading it never stored."""
    def guarded():
        try:
            body()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the test thread
            result["error"] = exc

    # A daemon, so a hung measurement fails its test without holding the process open.
    thread = threading.Thread(target=guarded, daemon=True)
    thread.start()
    thread.join(60)
    if thread.is_alive():
        raise AssertionError("the measuring thread did not finish within 60 s")
    if "error" in result:
        raise result["error"]
    return result["blocks"]


class DrainingLoopShapeTests(unittest.TestCase):
    """Runs everywhere: the per-pass hook itself, with a counting stand-in for the pool."""

    def test_every_pass_runs_inside_a_fresh_pool(self):
        entered = []

        @contextlib.contextmanager
        def counting_pool():
            entered.append(True)
            yield

        loop = objc_memory._DrainingEventLoop(counting_pool)
        try:
            async def three_passes():
                await asyncio.sleep(0)
                await asyncio.sleep(0)

            loop.run_until_complete(three_passes())
        finally:
            loop.close()
        self.assertGreaterEqual(len(entered), 3)

    def test_run_once_is_still_the_per_pass_hook(self):
        # If asyncio renames this, the override above silently stops running; the measured
        # tests below catch it on macOS, this catches it on any platform.
        self.assertTrue(callable(getattr(asyncio.base_events.BaseEventLoop, "_run_once", None)))

    def test_without_pyobjc_everything_is_the_plain_stdlib_form(self):
        with mock.patch.object(objc_memory, "_objc", return_value=None):
            loop = objc_memory.new_event_loop()
            try:
                self.assertNotIsInstance(loop, objc_memory._DrainingEventLoop)
                self.assertIsInstance(loop, asyncio.AbstractEventLoop)
            finally:
                loop.close()
            self.assertIsInstance(objc_memory.autorelease_pool(), contextlib.nullcontext)
            self.assertFalse(objc_memory.install_nsdata_buffer_fix())


@unittest.skipUnless(objc_available(), "needs macOS with PyObjC")
class DrainingLoopMemoryTests(unittest.TestCase):
    def test_the_runtime_loop_frees_what_each_pass_autoreleased(self):
        fixed = _native_growth_on_a_thread(objc_memory.new_event_loop)
        broken = _native_growth_on_a_thread(asyncio.new_event_loop)
        # Measured on an M-series test Mac: about 10 blocks per callback leak on a plain loop,
        # and none on the draining loop. Thresholds leave room for unrelated allocation.
        self.assertGreater(broken, 5 * CALLBACKS,
                           "the plain loop no longer leaks, so this test no longer measures")
        self.assertLess(fixed, CALLBACKS // 4,
                        f"draining loop kept {fixed} blocks after {CALLBACKS} callbacks")

    def test_autorelease_pool_frees_a_polling_threads_work(self):
        result = {}

        def body():
            for _ in range(200):
                with objc_memory.autorelease_pool():
                    churn_like_bleak()
            before = native_heap()[0]
            for _ in range(CALLBACKS):
                with objc_memory.autorelease_pool():
                    churn_like_bleak()
            result["blocks"] = native_heap()[0] - before

        self.assertLess(_run_on_a_thread(body, result), CALLBACKS // 4)


@unittest.skipUnless(objc_available(), "needs macOS with PyObjC")
class NSDataBufferFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert objc_memory.install_nsdata_buffer_fix()

    def _data(self, raw=b"\x4c\x00\x10\x05\x01"):
        from Foundation import NSData
        return NSData.dataWithBytes_length_(raw, len(raw))

    def test_install_is_idempotent(self):
        self.assertTrue(objc_memory.install_nsdata_buffer_fix())
        self.assertTrue(objc_memory.install_nsdata_buffer_fix())
        self.assertEqual(bytes(self._data(b"ab")), b"ab")

    def test_results_keep_pyobjcs_types(self):
        data = self._data()
        self.assertEqual(bytes(data), b"\x4c\x00\x10\x05\x01")
        self.assertEqual(data[0], 0x4C)
        self.assertEqual(data[-1], 0x01)
        head = data[0:2]
        self.assertIsInstance(head, memoryview)
        self.assertEqual(int.from_bytes(head, byteorder="little"), 0x004C)
        self.assertEqual(bytes(data[2:]), b"\x10\x05\x01")

    def test_empty_and_mutable_data(self):
        from Foundation import NSData, NSMutableData

        empty = NSData.data()
        self.assertEqual(bytes(empty), b"")
        self.assertEqual(bytes(empty[0:2]), b"")
        with self.assertRaises(IndexError):
            empty[0]
        mutable = NSMutableData.dataWithBytes_length_(b"xyz", 3)
        self.assertEqual(bytes(mutable), b"xyz")
        self.assertEqual(bytes(mutable[1:]), b"yz")

    def test_bleaks_two_operations_no_longer_leak(self):
        def bleak_reads(data):
            int.from_bytes(data[0:2], byteorder="little")
            bytes(data[2:])
            bytes(data)

        for _ in range(100):
            with objc_memory.autorelease_pool():
                bleak_reads(self._data())
        gc.collect()
        tracemalloc.start(1)
        try:
            before = tracemalloc.take_snapshot()
            for _ in range(3000):
                with objc_memory.autorelease_pool():
                    bleak_reads(self._data())
            gc.collect()
            after = tracemalloc.take_snapshot()
        finally:
            tracemalloc.stop()
        grown = sum(stat.size_diff for stat in after.compare_to(before, "filename"))
        # PyObjC 12.2.1 unpatched: about 48 bytes per operation, 430 KB here.
        self.assertLess(grown, 16 * 1024, f"{grown} bytes kept after 3000 advertisements")


class WiringTests(unittest.TestCase):
    def test_bluetooth_roles_install_the_nsdata_fix_before_dispatch(self):
        for role, expected in (("supervisor", True), ("app", True), ("claim", True),
                               ("worker", False), ("cli", False)):
            with self.subTest(role=role), \
                    mock.patch.object(cli, "_install_logging"), \
                    mock.patch.object(cli, "_dispatch", return_value=0) as dispatch, \
                    mock.patch.object(objc_memory, "install_nsdata_buffer_fix") as install:
                order = []
                install.side_effect = lambda: order.append("install")
                dispatch.side_effect = lambda *a: order.append("dispatch") or 0
                self.assertEqual(cli.main([role]), 0)
                self.assertEqual(order, ["install", "dispatch"] if expected else ["dispatch"])

    def test_device_runtime_hosts_bleak_on_a_draining_loop(self):
        from tests.test_device_runtime import RuntimeTestBase

        made = []

        def spy():
            loop = asyncio.new_event_loop()
            made.append(loop)
            return loop

        case = RuntimeTestBase("run")
        case.setUp()
        try:
            with mock.patch.object(objc_memory, "new_event_loop", spy):
                runtime = case._start()
            self.assertEqual(len(made), 1)
            self.assertIs(runtime._loop, made[0])
        finally:
            try:
                case.tearDown()
            finally:
                case.doCleanups()

    def test_usb_watcher_drains_a_pool_around_every_poll(self):
        from escuchito_core.capture import usb_ingest

        stop = threading.Event()
        state = {"depth": 0, "polls_inside": 0, "polls": 0}

        @contextlib.contextmanager
        def pool():
            state["depth"] += 1
            try:
                yield
            finally:
                state["depth"] -= 1

        watcher = usb_ingest.UsbVolumeIngest.__new__(usb_ingest.UsbVolumeIngest)

        def poll_once():
            state["polls"] += 1
            state["polls_inside"] += state["depth"] == 1
            if state["polls"] >= 3:
                stop.set()

        watcher.poll_once = poll_once
        with mock.patch.object(usb_ingest, "autorelease_pool", pool), \
                mock.patch.object(usb_ingest, "_start_workspace_mount_observer", return_value=None):
            watcher.run(stop, interval_s=0, sleep=lambda _s: None)
        self.assertEqual((state["polls"], state["polls_inside"]), (3, 3))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

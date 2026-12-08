"""One empty or stalling file on the pendant must never block the others (2026-10-14 livelock).

The drain picked the newest listed file every run. When that file was listed at 0 bytes the
firmware sent nothing and no end byte, the READ stalled after 10 s, the run ended, and the next
run picked the same file again: about 300 aborts on 2026-10-14 and 1,398 on 2026-10-09 while
every older recording waited (diagnosis: reviews/2026-10-14/omi-storage-diag in the vault).

Seams: ``drain()`` with the shared ``FakeSync``, whose READ of a 0-byte file stalls as on
firmware 3.0.19; and ``drain()`` over the real ``StorageSync`` talking to ``_Pendant``, which
answers storage commands as that firmware does.
"""

import asyncio
import struct
import time
import types
import unittest
from unittest import mock

from escuchito_core.capture.device_sync import pipeline as pipeline_mod
from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture.device_sync import storage_sync as storage_sync_module
from escuchito_core.capture.device_sync.manifest import marker_path_for
from escuchito_core.capture.device_sync.pipeline import StalledReads, drain, synced_file_ts_set
from escuchito_core.capture.device_sync.storage_sync import (
    PullStalledError,
    StorageRefusedError,
    StorageSync,
)

from tests.test_device_sync import CLIENT, FakeSync, _Base, _device, _encode_blocks, _frames

# Stamps and sizes from the 2026-10-14 listing: the 0-byte file the drain kept picking, and the
# two finished recordings below it.
EMPTY_TS = 1_791_993_746
NEWER_TS, NEWER_SIZE = 1_791_827_645, 7_772_160
OLDER_TS, OLDER_SIZE = 1_791_825_845, 7_800_320

CLIENT_B = object()   # the link that replaces CLIENT's


class _Pendant:
    """Firmware 3.0.19's storage service as one connected client sees it.

    LIST answers [count] + count * ([ts:u32 BE][size:u32 BE]) (storage.c:283-343). READ answers
    the 1-byte ack (storage.c:437-438), then the file's blocks, each behind its 4-byte stamp, then
    the end byte 100, and deletes the file (storage.c:677-733). A file listed at 0 bytes gets the
    ack and nothing more (storage.c:360-364, 677). While ``not_ready_reads`` is above zero a READ
    gets the ack and then STORAGE_NOT_READY, as while the start-up scan holds the SD worker
    (storage.c:550-555, 696-704). ``events`` records LISTs and READs as ``FakeSync.events``
    does: the file_ts each LIST returned, and each READ with whether its recovery marker was on
    disk when it arrived.

    While ``busy_reads`` is above zero a READ gets the ack, then nothing for ``busy_wait_s``,
    then STORAGE_NOT_READY: ``read_audio_data`` waiting up to 15 s for a busy SD worker
    (sd_card.c:1892). A READ that arrives during that wait gets the ack and STORAGE_NOT_READY
    at once (the ``read_in_flight`` latch, sd_card.c:1865-1871). A READ of a file in
    ``silent_ts`` gets the ack and nothing more, whatever its listed size. A READ of a file in
    ``cut_ts`` gets the ack and the file's first block, then nothing. A READ of a file in
    ``open_ts`` gets the whole file and the end byte, and the file stays listed: the file being
    recorded into survives its READ (FR-5).

    While ``list_delay_s`` is above zero a LIST is answered that long after it is written, as
    the storage thread answers it (storage.c:407-409, 624-637); a STOP is still answered at
    once, from the write handler (storage.c:459-461, 490-496).
    """

    def __init__(self, files, staging_dir, *, not_ready_reads=0, busy_reads=0, busy_wait_s=0.0,
                 silent_ts=(), cut_ts=(), open_ts=(), list_delay_s=0.0):
        self.files = [(ts, _encode_blocks(frames) if frames else b"") for ts, frames in files]
        self.not_ready_reads = not_ready_reads
        self.busy_reads = busy_reads
        self.busy_wait_s = busy_wait_s
        self._busy_until = 0.0
        self.silent_ts = set(silent_ts)
        self.cut_ts = set(cut_ts)
        self.open_ts = set(open_ts)
        self.list_delay_s = list_delay_s
        self.events: list[tuple] = []
        self.read_at: list[float] = []          # time.monotonic() of each READ
        self.stop_at: list[float] = []          # time.monotonic() of each STOP
        self._staging_dir = staging_dir
        self._cb = None

    def listed_ts(self) -> set[int]:
        return {ts for ts, _payload in self.files}

    @property
    def reads(self) -> list[tuple[int, bool]]:
        return [(e[1], e[2]) for e in self.events if e[0] == "read"]

    async def start_notify(self, char, cb):
        self._cb = cb

    async def stop_notify(self, char):
        self._cb = None

    async def read_gatt_char(self, char):
        if char == p.STATUS_CHAR:
            # [used:u32 LE][count:u32 LE], padded to 16 bytes (storage.c:159-170). ``used`` is
            # the sum of the listed sizes (sd_card.c:1015-1023, 1094-1103).
            used = sum(len(payload) for _ts, payload in self.files)
            return struct.pack("<II", used, len(self.files)).ljust(16, b"\0")
        return bytes(16)

    def _notify(self, data: bytes) -> None:
        if self._cb is not None:
            self._cb(p.CMD_CHAR, bytearray(data))

    async def write_gatt_char(self, char, data, response=True):
        if data[0] == p.CMD_LIST:
            reply = bytes([len(self.files)])
            for ts, payload in self.files:
                reply += struct.pack(">II", ts, len(payload))
            self.events.append(("list", frozenset(self.listed_ts())))
            if self.list_delay_s:
                asyncio.get_running_loop().call_later(self.list_delay_s, self._notify, reply)
            else:
                self._notify(reply)
        elif data[0] == p.CMD_READ:
            ts, payload = self.files[data[1]]
            marker = marker_path_for(self._staging_dir / f"pull-default-{ts}.blocks")
            self.events.append(("read", ts, marker.exists()))
            self.read_at.append(time.monotonic())
            self._notify(bytes([p.STATUS_OK]))
            if ts in self.silent_ts:
                pass
            elif ts in self.cut_ts:
                self._notify(struct.pack(">I", ts) + payload[:p.STORAGE_BLOCK])
            elif time.monotonic() < self._busy_until:
                self._notify(bytes([p.STATUS_STORAGE_NOT_READY]))
            elif self.busy_reads > 0:
                self.busy_reads -= 1
                self._busy_until = time.monotonic() + self.busy_wait_s
                asyncio.get_running_loop().call_later(
                    self.busy_wait_s, self._notify, bytes([p.STATUS_STORAGE_NOT_READY]))
            elif self.not_ready_reads > 0:
                self.not_ready_reads -= 1
                self._notify(bytes([p.STATUS_STORAGE_NOT_READY]))
            elif payload:
                for at in range(0, len(payload), p.STORAGE_BLOCK):
                    self._notify(struct.pack(">I", ts) + payload[at:at + p.STORAGE_BLOCK])
                self._notify(bytes([p.EOF_MARKER]))
                if ts not in self.open_ts:
                    self.files = [f for f in self.files if f[0] != ts]
        else:
            if data[0] == p.CMD_STOP:
                self.events.append(("stop",))
                self.stop_at.append(time.monotonic())
            self._notify(bytes([p.STATUS_OK]))   # STOP: acknowledged


class _EndAfterStopPendant(_Pendant):
    """``_Pendant`` whose READ sends every block but holds the end byte until a STOP comes:
    the STOP reached a pendant already past its last check for one. It answers the STOP,
    then deletes the file and sends the end byte (storage.c:691-733)."""

    async def write_gatt_char(self, char, data, response=True):
        if data[0] == p.CMD_READ:
            ts, payload = self.files[data[1]]
            marker = marker_path_for(self._staging_dir / f"pull-default-{ts}.blocks")
            self.events.append(("read", ts, marker.exists()))
            self._notify(bytes([p.STATUS_OK]))
            for at in range(0, len(payload), p.STORAGE_BLOCK):
                self._notify(struct.pack(">I", ts) + payload[at:at + p.STORAGE_BLOCK])
            self._finishing = ts
        elif data[0] == p.CMD_STOP and getattr(self, "_finishing", None) is not None:
            self.events.append(("stop",))
            self._notify(bytes([p.STATUS_OK]))
            self.files = [f for f in self.files if f[0] != self._finishing]
            self._finishing = None
            self._notify(bytes([p.EOF_MARKER]))
        else:
            await super().write_gatt_char(char, data, response)


class _StuckListSync(FakeSync):
    """``FakeSync`` whose ``stuck_list``-th LIST is written and gets no reply: it waits for
    ``release``, then stalls, as a LIST out when the link drops."""

    def __init__(self, files, *, stuck_list, **kw):
        super().__init__(files, **kw)
        self.stuck_list = stuck_list
        self.release = asyncio.Event()

    async def list_files(self):
        if self.list_calls + 1 != self.stuck_list:
            return await super().list_files()
        self.list_calls += 1
        await self.release.wait()
        raise PullStalledError("no LIST reply within 15.0s; STOP sent")


def _sync(pendant, staging_dir) -> StorageSync:
    return StorageSync(pendant, staging_dir, identity=_device,
                       poll_interval_s=0.02, list_quiet_s=0.01)


class _DrainOrder(_Base):
    """Checks a pulled file's durability order from ``source.events`` (FakeSync or _Pendant)."""

    async def _wait_until(self, condition, timeout=15.0, what="condition never held"):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            await asyncio.sleep(0.01)

    def _link_up(self, orch, client):
        """A new link comes up on ``client``; returns its connect sequence's task."""
        earlier = set(orch._bg_tasks)
        orch.set_client(client)
        orch.set_device(_device())
        return next(t for t in orch._bg_tasks if t not in earlier)

    def _record_done(self, source):
        return lambda entry, _session_id: source.events.append(("done", entry.file_ts))

    def _watch_done(self, orch, source):
        """Record each file the orchestrator's drains count done, then let it count it."""
        counted = orch._on_file_done

        def record(entry, session_id):
            source.events.append(("done", entry.file_ts))
            counted(entry, session_id)

        orch._on_file_done = record

    def assert_durable_order(self, source, file_ts):
        """The order that keeps a pulled file's audio safe, unchanged for ``file_ts``.

        Its recovery marker was on disk when the READ that lets the pendant delete it went out;
        it was counted done only after a LIST no longer showed it; and its staging copy and
        marker were then removed.
        """
        events = source.events
        done = events.index(("done", file_ts))
        read = max(i for i, e in enumerate(events[:done]) if e[:2] == ("read", file_ts))
        self.assertTrue(events[read][2], f"{file_ts}: READ went out before its recovery marker")
        self.assertTrue(
            any(e[0] == "list" and file_ts not in e[1] for e in events[read + 1:done]),
            f"{file_ts}: counted done before a LIST confirmed it gone")
        staging = self.staging_dir / f"pull-default-{file_ts}.blocks"
        self.assertFalse(staging.exists())
        self.assertFalse(marker_path_for(staging).exists())


class EmptyFileTest(_DrainOrder):
    async def test_a_newest_file_listed_at_zero_bytes_does_not_block_the_older_files(self):
        fake = FakeSync([(OLDER_TS, OLDER_SIZE, True), (NEWER_TS, NEWER_SIZE, True),
                         (EMPTY_TS, 0, False)], staging_dir=self.staging_dir)

        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads(),
                              on_file_done=self._record_done(fake))

        self.assertEqual(fake.pulled_ts, [NEWER_TS, OLDER_TS])   # newest first, empty never READ
        self.assertEqual(summary.files_published, 2)
        self.assertEqual(fake.present_ts(), {EMPTY_TS})          # left on the pendant untouched
        self.assertNotIn(EMPTY_TS, synced_file_ts_set(self.conn))
        self.assertEqual(summary.stopped_reason, "no-progress")
        for file_ts in (NEWER_TS, OLDER_TS):
            self.assert_durable_order(fake, file_ts)

    async def test_the_pendant_never_receives_a_read_for_its_empty_file(self):
        pendant = _Pendant([(OLDER_TS, _frames(30)), (NEWER_TS, _frames(30)), (EMPTY_TS, None)],
                           self.staging_dir)

        summary = await drain(_sync(pendant, self.staging_dir), self.conn, self.media_dir,
                              _device(), stalled_reads=StalledReads(),
                              on_file_done=self._record_done(pendant))

        self.assertEqual(pendant.reads, [(NEWER_TS, True), (OLDER_TS, True)])
        self.assertEqual(pendant.listed_ts(), {EMPTY_TS})
        self.assertEqual(self._counts_by_status(), {"ended": 2})
        self.assertEqual(summary.stopped_reason, "no-progress")
        for file_ts in (NEWER_TS, OLDER_TS):
            self.assert_durable_order(pendant, file_ts)


class EmptyFileGrowsTest(_DrainOrder):
    async def test_a_file_listed_at_zero_bytes_is_pulled_once_a_later_list_shows_audio(self):
        # The 0-byte skip holds nothing back: the same file listed with audio on a later run
        # of the same connection is READ (DRNCR-06).
        stalled = StalledReads()
        fake = FakeSync([(EMPTY_TS, 0, True)], staging_dir=self.staging_dir)

        first = await drain(fake, self.conn, self.media_dir, _device(), stalled_reads=stalled,
                            on_file_done=self._record_done(fake))
        self.assertEqual((first.stopped_reason, fake.pulled_ts), ("no-progress", []))

        fake.close_file(EMPTY_TS, size=9_000)
        second = await drain(fake, self.conn, self.media_dir, _device(), stalled_reads=stalled,
                             on_file_done=self._record_done(fake))
        self.assertEqual(fake.pulled_ts, [EMPTY_TS])
        self.assertEqual(second.files_published, 1)
        self.assert_durable_order(fake, EMPTY_TS)


class EmptyFileVitalsTest(_DrainOrder):
    """Seam: the orchestrator's vitals cycle over the real StorageSync talking to ``_Pendant``."""

    async def test_the_vitals_cycle_sends_no_list_while_every_file_is_empty(self):
        # A 0-byte file is never READ, so a drain for it is two LISTs and nothing else. While
        # every file on the pendant is empty the vitals cycle starts none (DRN-FU4).
        pendant = _Pendant([(EMPTY_TS, None)], self.staging_dir)
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)

        await self._connect(orch)                  # the connect drain LISTs; nothing to READ
        seen = len(pendant.events)
        orch._last_vitals_t = 0.0
        await orch.on_vitals_cycle()
        self.assertEqual(orch.vitals["storage_files"], 1)      # the cycle read the status
        self.assertEqual(pendant.events[seen:], [])            # and sent no LIST

        # Once the file has audio in it, the next cycle drains it.
        pendant.files = [(EMPTY_TS, _encode_blocks(_frames(30)))]
        orch._last_vitals_t = 0.0
        await orch.on_vitals_cycle()
        self.assertEqual(pendant.reads, [(EMPTY_TS, True)])
        self.assertEqual(pendant.listed_ts(), set())
        self.assert_durable_order(pendant, EMPTY_TS)


class StalledFileTest(_DrainOrder):
    async def test_a_stalled_file_is_skipped_and_the_run_goes_on_to_the_older_files(self):
        stuck = NEWER_TS + 1_800
        fake = FakeSync([(OLDER_TS, OLDER_SIZE, True), (NEWER_TS, NEWER_SIZE, True),
                         (stuck, 9_000, True)], staging_dir=self.staging_dir, stall_ts={stuck})

        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads(),
                              on_file_done=self._record_done(fake))

        self.assertEqual(fake.pulled_ts, [stuck, NEWER_TS, OLDER_TS])
        self.assertEqual(summary.files_published, 2)
        self.assertEqual(fake.present_ts(), {stuck})              # kept on the pendant
        self.assertNotIn(stuck, synced_file_ts_set(self.conn))
        # The stalled pull keeps its recovery copy and intent marker for reconcile.
        staging = self.staging_dir / f"pull-default-{stuck}.blocks"
        self.assertTrue(staging.exists())
        self.assertTrue(marker_path_for(staging).exists())
        # A fresh LIST separates the stall from the next READ: the pendant consumes the STOP in
        # the pass that answers it, and the next READ's index comes from it.
        stall = fake.events.index(("read", stuck, True))
        self.assertEqual(fake.events[stall + 1][0], "list")
        for file_ts in (NEWER_TS, OLDER_TS):
            self.assert_durable_order(fake, file_ts)

    async def test_three_stalls_in_a_row_end_the_run(self):
        # Three different files going silent one after another is the link or the pendant's
        # storage worker, not the files: stop as before rather than walk the whole list.
        good, s1, s2, s3, s4 = (OLDER_TS + i * 1_800 for i in range(5))
        fake = FakeSync([(good, OLDER_SIZE, True)] + [(s, 9_000, True) for s in (s1, s2, s3, s4)],
                        staging_dir=self.staging_dir, stall_ts={s1, s2, s3, s4})

        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads())

        self.assertEqual(fake.pulled_ts, [s4, s3, s2])
        self.assertEqual(summary.stopped_reason, "stalled")
        self.assertEqual(fake.present_ts(), {good, s1, s2, s3, s4})

    async def test_the_line_for_the_run_ending_stall_names_its_file(self):
        # Past the bound, later runs on the connection stall on one file again and again; the
        # log can show that only if it names the file, not the index (DQ-4, DRNRG1O-01).
        good, s1, s2, s3, s4 = (OLDER_TS + i * 1_800 for i in range(5))
        fake = FakeSync([(good, OLDER_SIZE, True)] + [(s, 9_000, True) for s in (s1, s2, s3, s4)],
                        staging_dir=self.staging_dir, stall_ts={s1, s2, s3, s4})

        with self.assertLogs("escuchito_core.capture.device_sync", "WARNING") as caught:
            await drain(fake, self.conn, self.media_dir, _device(),
                        stalled_reads=StalledReads())

        ended = [r.getMessage() for r in caught.records if "stalls in a row" in r.getMessage()]
        self.assertEqual(len(ended), 1)
        self.assertIn(f"file_ts {s2}", ended[0])

    async def test_stalls_with_a_good_pull_between_them_do_not_end_the_run(self):
        g0, s1, s2, g3, s4, s5 = (OLDER_TS + i * 1_800 for i in range(6))
        fake = FakeSync([(ts, 9_000, True) for ts in (g0, s1, s2, g3, s4, s5)],
                        staging_dir=self.staging_dir, stall_ts={s1, s2, s4, s5})

        summary = await drain(fake, self.conn, self.media_dir, _device(),
                              stalled_reads=StalledReads(),
                              on_file_done=self._record_done(fake))

        self.assertEqual(fake.pulled_ts, [s5, s4, g3, s2, s1, g0])
        self.assertEqual(summary.files_published, 2)
        self.assertEqual(fake.present_ts(), {s1, s2, s4, s5})
        for file_ts in (g3, g0):
            self.assert_durable_order(fake, file_ts)


class StalledReadsRequiredTest(_DrainOrder):
    async def test_a_drain_cannot_start_without_its_connections_stalled_reads(self):
        # A drain given a fresh set by default would READ again a file held on this
        # connection; the caller must pass the connection's own (DRNTN-2).
        fake = FakeSync([(NEWER_TS, NEWER_SIZE, True)], staging_dir=self.staging_dir)
        with self.assertRaises(TypeError):
            await drain(fake, self.conn, self.media_dir, _device())
        self.assertEqual(fake.events, [])          # refused before any command


class StalledFileConnectionTest(_DrainOrder):
    """Seam: the orchestrator's triggers (connect, Check device, the vitals cycle)."""

    async def test_a_stalled_file_is_not_read_again_on_the_same_connection(self):
        stuck = NEWER_TS
        fake = FakeSync([(OLDER_TS, OLDER_SIZE, True), (stuck, NEWER_SIZE, True)],
                        staging_dir=self.staging_dir, stall_ts={stuck})
        orch = self._make_orch(fake)
        self._watch_done(orch, fake)

        await self._connect(orch)
        self.assertEqual(fake.pulled_ts, [stuck, OLDER_TS])

        await orch.manual_drain()
        orch._last_vitals_t = 0.0                  # bypass the inter-read throttle
        await orch.on_vitals_cycle()
        self.assertEqual(fake.pulled_ts, [stuck, OLDER_TS])
        self.assertEqual(fake.present_ts(), {stuck})

        # A new connection may try it again.
        fake.stall_ts.clear()
        orch.set_client(None)
        await self._connect(orch)
        self.assertEqual(fake.pulled_ts, [stuck, OLDER_TS, stuck])
        self.assertEqual(self._counts_by_status(), {"ended": 2})
        for file_ts in (OLDER_TS, stuck):
            self.assert_durable_order(fake, file_ts)

    async def test_the_stall_count_carries_across_runs_on_one_connection(self):
        # Three stalls in a row end a run, and the stall that ends it holds nothing. While no
        # READ has succeeded since, the next stall on the same connection ends its run too, on
        # the newest file not held: a bad link holds back two files, not one more per run.
        good, s1, s2, s3, s4 = (OLDER_TS + i * 1_800 for i in range(5))
        fake = FakeSync([(good, OLDER_SIZE, True)] + [(s, 9_000, True) for s in (s1, s2, s3, s4)],
                        staging_dir=self.staging_dir, stall_ts={s1, s2, s3, s4})
        orch = self._make_orch(fake)
        self._watch_done(orch, fake)

        await self._connect(orch)
        self.assertEqual(fake.pulled_ts, [s4, s3, s2])
        self.assertEqual((orch.sync_state, orch.sync_error), ("error", "stalled"))

        await orch.manual_drain()
        self.assertEqual(fake.pulled_ts, [s4, s3, s2, s2])
        self.assertEqual((orch.sync_state, orch.sync_error), ("error", "stalled"))

        await orch.manual_drain()
        self.assertEqual(fake.pulled_ts, [s4, s3, s2, s2, s2])
        self.assertEqual((orch.sync_state, orch.sync_error), ("error", "stalled"))
        self.assertEqual(fake.present_ts(), {good, s1, s2, s3, s4})

    async def test_the_drain_goes_on_when_the_fault_clears_without_a_disconnect(self):
        # The link goes silent without dropping: three stalls end the run. When the fault
        # clears, the next run on the same connection pulls the newest file not held, then the
        # rest; only the two files held before the bound wait for the next connection.
        good, s1, s2, s3, s4 = (OLDER_TS + i * 1_800 for i in range(5))
        fake = FakeSync([(good, OLDER_SIZE, True)] + [(s, 9_000, True) for s in (s1, s2, s3, s4)],
                        staging_dir=self.staging_dir, stall_ts={s1, s2, s3, s4})
        orch = self._make_orch(fake)
        self._watch_done(orch, fake)

        await self._connect(orch)
        self.assertEqual(fake.pulled_ts, [s4, s3, s2])
        self.assertEqual((orch.sync_state, orch.sync_error), ("error", "stalled"))

        fake.stall_ts.clear()
        await orch.manual_drain()
        self.assertEqual(fake.pulled_ts, [s4, s3, s2, s2, s1, good])
        self.assertEqual(fake.present_ts(), {s3, s4})
        self.assertEqual(self._counts_by_status(), {"ended": 3})
        for file_ts in (s2, s1, good):
            self.assert_durable_order(fake, file_ts)

    async def test_a_stall_caused_by_a_cancel_does_not_hold_the_file(self):
        # Cancel sends STOP while the READ is in flight, so that READ then stalls. The stall is
        # the person's, not the file's: the run ends as before and the file is not held back.
        def cancel(_entry):
            self.orch.request_cancel()

        fake = FakeSync([(NEWER_TS, NEWER_SIZE, True)], staging_dir=self.staging_dir,
                        stall_ts={NEWER_TS}, on_pull=cancel)
        orch = self._make_orch(fake)
        self._watch_done(orch, fake)

        await self._connect(orch)
        self.assertEqual(fake.pulled_ts, [NEWER_TS])
        self.assertEqual((orch.sync_state, orch.sync_error), ("error", "stalled"))

        fake.stall_ts.clear()
        fake._on_pull = None
        await orch.manual_drain()
        self.assertEqual(fake.pulled_ts, [NEWER_TS, NEWER_TS])
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assert_durable_order(fake, NEWER_TS)

    async def test_a_stall_caused_by_a_cancel_is_not_counted_toward_the_bound(self):
        # After a cancelled run, two stalls in a row still let the next run go on to the good
        # file. Had the cancel's stall been counted, the second would be the third (DRNCR-05).
        good, s1, newest = (OLDER_TS + i * 1_800 for i in range(3))

        def cancel(_entry):
            self.orch.request_cancel()

        fake = FakeSync([(good, OLDER_SIZE, True), (s1, 9_000, True), (newest, 9_000, True)],
                        staging_dir=self.staging_dir, stall_ts={s1, newest}, on_pull=cancel)
        orch = self._make_orch(fake)
        self._watch_done(orch, fake)

        await self._connect(orch)                  # newest stalls under the cancel's STOP
        self.assertEqual(fake.pulled_ts, [newest])

        fake._on_pull = None
        await orch.manual_drain()
        self.assertEqual(fake.pulled_ts, [newest, newest, s1, good])
        self.assertEqual(fake.present_ts(), {s1, newest})
        self.assert_durable_order(fake, good)


class ReadNotReadyTest(_DrainOrder):
    """Seam: the orchestrator's triggers over the real StorageSync talking to ``_Pendant``.

    The pendant answers READ with STORAGE_NOT_READY for about a minute after each power-on, while
    its start-up scan holds the SD worker (10 to 50+ s with 100 to 200 MB, sd_card.c:1241-1260).
    """

    async def test_after_a_read_answered_not_ready_no_read_goes_out_until_the_wait_is_over(self):
        pendant = _Pendant([(NEWER_TS, _frames(30))], self.staging_dir, not_ready_reads=1)
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        # Stands in for the 90 s; long enough that the triggers below land inside it on a
        # loaded machine.
        orch._read_not_ready_wait_s = 2.0
        self._watch_done(orch, pendant)

        await self._connect(orch)
        await orch.manual_drain()                 # Check device, during the wait
        orch._last_vitals_t = 0.0
        with self.assertLogs("escuchito_core.capture.device_sync", "INFO") as caught:
            await orch.on_vitals_cycle()          # the periodic trigger, during the wait
        # The pendant's status counts the file, so the cycle did ask for a drain; the wait
        # held it (DRNFCR-01).
        self.assertTrue(any(r.getMessage().startswith("drain held (vitals-cycle)")
                            for r in caught.records))

        self.assertEqual(pendant.reads, [(NEWER_TS, True)])
        self.assertEqual(orch.sync_state, "preparing")
        self.assertEqual(self._counts_by_status(), {})          # nothing published or marked
        self.assertNotIn(NEWER_TS, synced_file_ts_set(self.conn))

        # Once the wait is over the drain READs again by itself and the file comes off.
        await self._wait_until(lambda: orch.sync_state == "idle" and not pendant.listed_ts())
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (NEWER_TS, True)])
        self.assertGreaterEqual(pendant.read_at[1] - pendant.read_at[0], 2.0)
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assert_durable_order(pendant, NEWER_TS)

    async def test_the_wait_after_not_ready_is_about_ninety_seconds(self):
        orch = self._make_orch(FakeSync([]))
        self.assertEqual(orch._read_not_ready_wait_s, 90.0)

    async def test_a_new_connection_does_not_inherit_the_wait(self):
        pendant = _Pendant([(NEWER_TS, _frames(30))], self.staging_dir, not_ready_reads=1)
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)

        await self._connect(orch)
        self.assertEqual(len(pendant.reads), 1)
        orch.set_client(None)
        await self._connect(orch)

        self.assertEqual(len(pendant.reads), 2)
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assert_durable_order(pendant, NEWER_TS)


class LinkBoundTest(_DrainOrder):
    """Seam: the orchestrator's triggers, across a link that drops and comes back.

    What one link sets up for later (the retry after a refusal, the wait on READs, a drain
    still ending) belongs to that link; the link that replaces it starts clean (DRNTN-1,
    DRNADV-1, DRNADV-2, DRNCR-03).
    """

    async def test_a_retry_set_on_one_link_never_drains_the_next(self):
        pendant = _Pendant([(NEWER_TS, _frames(30))], self.staging_dir, not_ready_reads=1)
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        orch._read_not_ready_wait_s = 1.0
        self._watch_done(orch, pendant)

        await self._connect(orch)                  # link A: the READ is refused; retry in 1 s
        orch.set_client(None)
        await self._connect(orch)                  # link B drains the file on its own
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (NEWER_TS, True)])
        seen = len(pendant.events)

        # Every task runs out, link A's retry included: it sends nothing on link B.
        await asyncio.wait_for(asyncio.gather(*list(orch._bg_tasks)), timeout=5.0)
        self.assertEqual(pendant.events[seen:], [])
        self.assert_durable_order(pendant, NEWER_TS)

    async def test_cancel_drops_the_retry_after_a_refused_read(self):
        pendant = _Pendant([(NEWER_TS, _frames(30))], self.staging_dir, not_ready_reads=1)
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        orch._read_not_ready_wait_s = 0.2
        self._watch_done(orch, pendant)

        await self._connect(orch)                  # the READ is refused; a retry is due in 0.2 s
        orch.request_cancel()                      # the person cancels during the wait
        await asyncio.wait_for(asyncio.gather(*list(orch._bg_tasks)), timeout=5.0)
        self.assertEqual(pendant.reads, [(NEWER_TS, True)])       # the retry never READ
        self.assertEqual(pendant.listed_ts(), {NEWER_TS})

        # Check device, once the wait is over, still takes the file off.
        orch._reads_held_until = 0.0
        await orch.manual_drain()
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (NEWER_TS, True)])
        self.assert_durable_order(pendant, NEWER_TS)

    async def test_a_refusal_on_a_link_that_is_gone_does_not_hold_the_new_link(self):
        pendant = _Pendant([(NEWER_TS, _frames(30))], self.staging_dir, not_ready_reads=1)
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)
        link_b = []
        unsubscribe = pendant.stop_notify

        async def link_drops_after_the_refused_read(char):
            # Link A drops while the refused READ's unsubscribe is out, and B comes up.
            await unsubscribe(char)
            if pendant.events[-1][0] == "read" and not link_b:
                orch.set_client(None)
                link_b.append(self._link_up(orch, CLIENT_B))

        pendant.stop_notify = link_drops_after_the_refused_read
        await self._connect(orch)
        await asyncio.wait_for(link_b[0], timeout=5.0)
        await self._wait_until(lambda: not orch._draining, timeout=5.0)

        # Link B was never refused: its own drain READs at once and the file comes off.
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (NEWER_TS, True)])
        self.assertEqual(orch.sync_state, "idle")
        self.assert_durable_order(pendant, NEWER_TS)

    def _two_links(self, link_a, link_b):
        """An orchestrator whose link on CLIENT talks through ``link_a`` and on CLIENT_B
        through ``link_b``: one pendant seen over two connections, one events list."""
        link_b.events = link_a.events
        orch = self._make_orch(link_a)
        orch._storage_sync_factory = {CLIENT: link_a, CLIENT_B: link_b}.__getitem__
        return orch

    async def test_a_drain_refused_while_the_last_links_drain_ends_runs_when_it_ends(self):
        # Link A drops during a READ. Link B comes up while A's drain is still waiting on that
        # READ, so B's reconnect drain finds a drain in flight. A's drain then ends on its dead
        # link. B is drained there and then, without waiting for a vitals cycle.
        release = asyncio.Event()

        async def link_drops_during_the_read(_entry):
            await release.wait()

        files = [(OLDER_TS, OLDER_SIZE, True), (NEWER_TS, NEWER_SIZE, True)]
        link_a = FakeSync(files, staging_dir=self.staging_dir, stall_ts={NEWER_TS},
                          on_pull=link_drops_during_the_read)
        link_b = FakeSync(files, staging_dir=self.staging_dir)
        orch = self._two_links(link_a, link_b)
        self._watch_done(orch, link_b)

        self._link_up(orch, CLIENT)
        await self._wait_until(lambda: link_a.pulled_ts == [NEWER_TS])
        orch.set_client(None)
        await asyncio.wait_for(self._link_up(orch, CLIENT_B), timeout=5.0)
        self.assertEqual(link_b.pulled_ts, [])         # refused: A's drain is still in flight

        # A's READ stalls on the dead link; the gate refuses its next command.
        link_a._list_error = StorageRefusedError("no validated device identity for this link")
        release.set()
        await self._wait_until(lambda: link_b.pulled_ts == [NEWER_TS, OLDER_TS], timeout=3.0,
                               what="link B was not drained when link A's drain ended")
        await self._wait_until(lambda: not orch._draining)
        self.assertEqual(orch.sync_state, "idle")
        for file_ts in (NEWER_TS, OLDER_TS):
            self.assert_durable_order(link_b, file_ts)

    async def test_cancel_while_the_last_links_drain_ends_drops_the_refused_drain(self):
        release = asyncio.Event()

        async def link_drops_during_the_read(_entry):
            await release.wait()

        files = [(NEWER_TS, NEWER_SIZE, True)]
        link_a = FakeSync(files, staging_dir=self.staging_dir, stall_ts={NEWER_TS},
                          on_pull=link_drops_during_the_read)
        link_b = FakeSync(files, staging_dir=self.staging_dir)
        orch = self._two_links(link_a, link_b)
        self._watch_done(orch, link_b)

        self._link_up(orch, CLIENT)
        await self._wait_until(lambda: link_a.pulled_ts == [NEWER_TS])
        orch.set_client(None)
        await asyncio.wait_for(self._link_up(orch, CLIENT_B), timeout=5.0)
        orch.request_cancel()                      # the person cancels the drain in flight
        link_a._list_error = StorageRefusedError("no validated device identity for this link")
        release.set()
        await self._wait_until(lambda: not orch._draining)
        await asyncio.wait_for(asyncio.gather(*list(orch._bg_tasks)), timeout=5.0)
        self.assertEqual(link_b.pulled_ts, [])     # nothing started after the cancel

        await orch.manual_drain()                  # Check device still drains link B
        self.assertEqual(link_b.pulled_ts, [NEWER_TS])
        self.assert_durable_order(link_b, NEWER_TS)

    async def test_a_pull_the_last_link_left_staged_is_published_though_nothing_is_listed(self):
        # Why the vitals cycle cannot stand in for the refused drain: it drains only while the
        # pendant counts a file. Link A READs the last file to the end (the pendant deletes it)
        # and drops while the confirming LIST is out, leaving the pull staged. The refused
        # reconnect drain is the one that reconciles that pull on link B.
        link_a = _StuckListSync([(NEWER_TS, NEWER_SIZE, True)], staging_dir=self.staging_dir,
                                real_staging=True, stuck_list=3)
        link_b = FakeSync([], staging_dir=self.staging_dir)
        orch = self._two_links(link_a, link_b)
        published = pipeline_mod.publish_file

        def record_done(conn, media_dir, device_info, frames, file_ts, **kw):
            link_a.events.append(("done", file_ts))
            return published(conn, media_dir, device_info, frames, file_ts, **kw)

        patcher = mock.patch.object(pipeline_mod, "publish_file", record_done)
        patcher.start()
        self.addCleanup(patcher.stop)

        self._link_up(orch, CLIENT)
        await self._wait_until(lambda: link_a.list_calls == 3)   # the confirming LIST is out
        orch.set_client(None)
        await asyncio.wait_for(self._link_up(orch, CLIENT_B), timeout=5.0)
        link_a.release.set()                       # that LIST never gets its reply
        await self._wait_until(lambda: link_a.list_calls == 3 and not orch._draining)
        orch._last_vitals_t = 0.0
        await orch.on_vitals_cycle()               # the pendant counts no file

        await self._wait_until(lambda: self._counts_by_status() == {"ended": 1}, timeout=3.0,
                               what="the staged pull was not published on link B")
        self.assert_durable_order(link_a, NEWER_TS)


class CancelTest(_DrainOrder):
    """Seam: the orchestrator's cancel over the real StorageSync talking to ``_Pendant``.

    The pendant answers STOP with status 0 from its write handler, after every block it sent
    before the STOP reached it (storage.c:459-461, 490-496); once STOP is in, it sends at most
    the one block it was already sending and deletes nothing (storage.c:540-573, 665-669,
    691-695). It answers a LIST later, from its storage thread (storage.c:407-409, 624-637), so
    a STOP's bare 0 that comes while a LIST waits would be read as that LIST's reply: a cancel
    sends STOP only while a READ is out (ruling C20).
    """

    async def test_a_cancel_while_the_confirming_list_waits_does_not_publish_the_open_file(self):
        # The READ of the file being recorded into ends, and the file stays listed (FR-5). The
        # person cancels while the LIST that shows this waits for its reply. Read as an empty
        # listing, the STOP's answer would publish the part read so far and mark the file done,
        # so the rest of that recording would never come off.
        pendant = _Pendant([(NEWER_TS, _frames(30))], self.staging_dir, open_ts={NEWER_TS},
                           list_delay_s=0.3)
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)

        self._link_up(orch, CLIENT)
        await self._wait_until(lambda: pendant.reads and pendant.events[-1][0] == "list")
        orch.request_cancel()                                     # the confirming LIST is out
        await self._wait_until(lambda: not orch._draining)

        self.assertEqual(self._counts_by_status(), {}, "the part read so far was published")
        self.assertNotIn(NEWER_TS, synced_file_ts_set(self.conn))
        self.assertNotIn(("stop",), pendant.events)               # no READ was out to stop
        self.assertEqual(orch.sync_state, "idle")

        # The recording closes with more audio in it; the next drain takes all of it off.
        pendant.files = [(NEWER_TS, _encode_blocks(_frames(60)))]
        pendant.open_ts.clear()
        await orch.manual_drain()
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (NEWER_TS, True)])
        self.assertEqual(pendant.listed_ts(), set())
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assert_durable_order(pendant, NEWER_TS)

    async def test_a_cancel_while_a_list_waits_leaves_the_pendant_usable(self):
        # The LIST's reply comes inside the quiet wait that a STOP's answer would open, so the
        # two would make one reply of unknown shape, and the pendant would be refused for the
        # rest of the connection.
        pendant = _Pendant([(NEWER_TS, _frames(30))], self.staging_dir, list_delay_s=0.05)
        sync = StorageSync(pendant, self.staging_dir, identity=_device,
                           poll_interval_s=0.02, list_quiet_s=0.3)
        orch = self._make_orch(sync)
        self._watch_done(orch, pendant)

        self._link_up(orch, CLIENT)
        await self._wait_until(lambda: pendant.events)            # the run's first LIST is out
        orch.request_cancel()
        await self._wait_until(lambda: not orch._draining)

        self.assertEqual((orch.sync_state, orch.sync_error), ("idle", None))
        self.assertEqual(pendant.reads, [])                       # stopped before any READ
        self.assertNotIn(("stop",), pendant.events)

        await orch.manual_drain()                                 # Check device still drains
        self.assertEqual(pendant.reads, [(NEWER_TS, True)])
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assert_durable_order(pendant, NEWER_TS)

    async def test_cancel_ends_the_wait_for_the_first_data_at_once(self):
        pendant = _Pendant([(NEWER_TS, _frames(30))], self.staging_dir, silent_ts={NEWER_TS})
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)

        self._link_up(orch, CLIENT)
        await self._wait_until(lambda: pendant.reads)       # acked; no data is coming
        orch.request_cancel()
        await self._wait_until(lambda: not orch._draining, timeout=1.0,
                               what="the READ was still waiting 1 s after the cancel")
        self.assertEqual(pendant.events.count(("stop",)), 1)   # the cancel's STOP, no other

        # The file was not held back: the next drain READs it and it comes off.
        pendant.silent_ts.clear()
        await orch.manual_drain()
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (NEWER_TS, True)])
        self.assert_durable_order(pendant, NEWER_TS)

    async def test_cancel_during_a_transfer_still_stops_the_read_at_once(self):
        # Data has begun and the pendant has gone quiet, inside the 10 s wait between notifies.
        # A READ is out, so the cancel sends STOP, and its answer ends the READ (DRNCR-04).
        pendant = _Pendant([(NEWER_TS, _frames(60))], self.staging_dir, cut_ts={NEWER_TS})
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)

        self._link_up(orch, CLIENT)
        await self._wait_until(lambda: pendant.reads)       # the first block is in
        orch.request_cancel()
        await self._wait_until(lambda: not orch._draining, timeout=1.0,
                               what="the READ was still waiting 1 s after the cancel")
        self.assertEqual(pendant.events.count(("stop",)), 1)   # the cancel's STOP, no other
        self.assertEqual(pendant.listed_ts(), {NEWER_TS})
        self.assertEqual(self._counts_by_status(), {})

        pendant.cut_ts.clear()
        await orch.manual_drain()
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (NEWER_TS, True)])
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assert_durable_order(pendant, NEWER_TS)

    async def test_a_cancel_that_crosses_the_end_of_the_file_keeps_the_whole_pull(self):
        # The pendant had sent the last block and was past its check for a STOP when the
        # cancel's STOP came: it answers the STOP, then deletes the file and sends the end
        # byte (storage.c:691-733). That pull is complete and is published, not dropped.
        pendant = _EndAfterStopPendant([(NEWER_TS, _frames(30))], self.staging_dir)
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)

        self._link_up(orch, CLIENT)
        await self._wait_until(lambda: pendant.reads)       # every block is in
        orch.request_cancel()
        await self._wait_until(lambda: not orch._draining)

        self.assertEqual(pendant.listed_ts(), set())
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assert_durable_order(pendant, NEWER_TS)


# StorageSync's clock runs this many times faster than the wall in FirstDataWaitTest, so the
# real 10, 15 and 20 s waits are under test and none of them is really slept.
CLOCK_SPEED = 10.0


class FirstDataWaitTest(_DrainOrder):
    """Seam: the orchestrator's triggers over the real StorageSync talking to ``_Pendant``.

    Ruling C18 (coordinator, 2026-10-14). Right after a power-on the first READ is acked, then
    the pendant waits up to 15 s on its busy SD worker before it answers STORAGE_NOT_READY
    (sd_card.c:1892). The app used to give up 10 s after the ack, so the newest file was held
    for the whole connection; it now waits 20 s for the first data.
    """

    def setUp(self):
        super().setUp()
        fast = types.SimpleNamespace(monotonic=lambda: time.monotonic() * CLOCK_SPEED)
        patcher = mock.patch.object(storage_sync_module, "time", fast)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_a_read_answered_not_ready_after_fifteen_seconds_is_not_a_stall(self):
        pendant = _Pendant([(OLDER_TS, _frames(30)), (NEWER_TS, _frames(30))], self.staging_dir,
                           busy_reads=1, busy_wait_s=15.0 / CLOCK_SPEED)
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)

        await self._connect(orch)

        self.assertEqual(pendant.reads, [(NEWER_TS, True)])
        self.assertNotIn(("stop",), pendant.events)               # no stall
        self.assertEqual(orch.sync_state, "preparing")            # item 3's wait, the full 90 s
        self.assertGreater(orch._reads_held_until - time.monotonic(), 85.0)
        self.assertEqual(self._counts_by_status(), {})

        # The newest file is not held: once the wait is over it comes off first.
        orch._reads_held_until = 0.0
        await orch.manual_drain()
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (NEWER_TS, True), (OLDER_TS, True)])
        self.assertEqual(self._counts_by_status(), {"ended": 2})
        for file_ts in (NEWER_TS, OLDER_TS):
            self.assert_durable_order(pendant, file_ts)


    async def test_a_file_that_sends_nothing_still_stalls_after_twenty_seconds_and_is_held(self):
        pendant = _Pendant([(OLDER_TS, _frames(30)), (NEWER_TS, _frames(30))], self.staging_dir,
                           silent_ts={NEWER_TS})
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)

        await self._connect(orch)

        # The READ was acked, then nothing: STOP after the 20 s wait, not before, and not
        # much after (DRNCR-06: the bound was 30 s).
        self.assertEqual(len(pendant.stop_at), 1)
        waited = (pendant.stop_at[0] - pendant.read_at[0]) * CLOCK_SPEED
        self.assertGreaterEqual(waited, 20.0)
        self.assertLess(waited, 22.0)
        # Held for the connection, as in round 1: the run went on to the older file, and a
        # later trigger does not READ the silent one again.
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (OLDER_TS, True)])
        await orch.manual_drain()
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (OLDER_TS, True)])
        self.assertEqual(pendant.listed_ts(), {NEWER_TS})
        self.assertNotIn(NEWER_TS, synced_file_ts_set(self.conn))
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assert_durable_order(pendant, OLDER_TS)

    async def test_the_wait_for_the_first_data_is_twenty_seconds(self):
        self.assertEqual(storage_sync_module.READ_FIRST_DATA_TIMEOUT_S, 20.0)

    async def test_a_file_that_goes_silent_after_its_first_block_stalls_after_ten_seconds(self):
        # Once data has begun, the wait between notifies is the 10 s C18 kept, not the 20 s
        # wait for the first data (DRNCR-06).
        pendant = _Pendant([(OLDER_TS, _frames(30)), (NEWER_TS, _frames(60))], self.staging_dir,
                           cut_ts={NEWER_TS})
        orch = self._make_orch(_sync(pendant, self.staging_dir))
        self._watch_done(orch, pendant)

        await self._connect(orch)

        self.assertEqual(len(pendant.stop_at), 1)
        waited = (pendant.stop_at[0] - pendant.read_at[0]) * CLOCK_SPEED
        self.assertGreaterEqual(waited, 10.0)
        self.assertLess(waited, 15.0)
        # Held for the connection like any stall; the run went on to the older file.
        self.assertEqual(pendant.reads, [(NEWER_TS, True), (OLDER_TS, True)])
        self.assertEqual(pendant.listed_ts(), {NEWER_TS})
        self.assertNotIn(NEWER_TS, synced_file_ts_set(self.conn))
        self.assert_durable_order(pendant, OLDER_TS)


if __name__ == "__main__":
    unittest.main()

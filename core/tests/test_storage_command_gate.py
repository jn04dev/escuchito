"""The firmware gate at the storage command boundary (fix round 1, M2DADV-3 and M2DTN-1).

``test_firmware_gate`` drives the orchestrator with a FakeSync, so it proves the
orchestrator declines to start a drain. These tests use the REAL ``StorageSync`` over a
scripted pendant that records every byte written to the command characteristic, so they
prove the stronger rule: no route writes a storage command to a pendant whose identity
the gate refuses, the cancel route included, and Paired-Omi (3.0.19, ``Omi CV 1``) still
drains through the same boundary.

No Bluetooth.
"""
import asyncio
import struct
import unittest
from dataclasses import replace

from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture.device_sync.manifest import write_pending_marker
from escuchito_core.capture.device_sync.orchestrator import SyncOrchestrator
from escuchito_core.capture.device_sync import storage_sync
from escuchito_core.capture.device_sync.storage_sync import FileEntry, StorageSync
from escuchito_core.capture.source import DeviceInfo

from tests.test_device_sync import _Base


def _paired_omi() -> DeviceInfo:
    return DeviceInfo(
        name="Omi", address="paired-omi-local-uuid", codec_id=21, codec_name="opus-fs320",
        firmware_revision="3.0.19", hardware_revision="5.0", model_number="Omi CV 1",
    )


def _newer() -> DeviceInfo:
    return replace(_paired_omi(), address="second-local-uuid", firmware_revision="3.0.21")


def _block() -> bytes:
    block = bytearray(p.STORAGE_BLOCK)
    block[0] = 3
    block[1:4] = b"abc"
    return bytes(block)


class _Pendant:
    """A scripted pendant. Every write to the command characteristic is recorded.

    LIST answers the files held; READ streams one block then EOF and deletes the file,
    as the firmware does, unless ``silent_read`` leaves the READ unanswered (a drain
    that stays in flight).
    """

    def __init__(self, file_ts=(), *, silent_read=False):
        self.file_ts = list(file_ts)
        self.silent_read = silent_read
        self.writes: list[bytes] = []
        self._cb = None

    def _emit(self, data: bytes) -> None:
        if self._cb is not None:
            self._cb(p.CMD_CHAR, bytearray(data))

    async def start_notify(self, char, cb):
        self._cb = cb

    async def stop_notify(self, char):
        self._cb = None

    async def write_gatt_char(self, char, data, response=True):
        self.writes.append(bytes(data))
        if data[0] == p.CMD_LIST:
            self._emit(bytes([len(self.file_ts)]) + b"".join(
                struct.pack(">II", ts, p.STORAGE_BLOCK) for ts in self.file_ts))
        elif data[0] == p.CMD_READ and not self.silent_read:
            ts = self.file_ts.pop(data[1])
            self._emit(struct.pack(">I", ts) + _block())
            self._emit(bytes([p.EOF_MARKER]))

    async def read_gatt_char(self, char):
        return struct.pack("<II", p.STORAGE_BLOCK * len(self.file_ts), len(self.file_ts)).ljust(16, b"\x00")

    def commands(self) -> list[int]:
        return [w[0] for w in self.writes]


class _RealSyncBase(_Base):
    def _orch(self, **kw) -> SyncOrchestrator:
        async def no_clock(_client):
            return False

        # No storage_sync_factory: the orchestrator builds the real StorageSync itself.
        self.orch = SyncOrchestrator(
            self.conn, self.media_dir, self.staging_dir, rtc_fn=no_clock, **kw)
        return self.orch

    async def _announce(self, orch, pendant, device) -> None:
        if device is not None:
            orch.set_device(device)
        orch.set_client(pendant)
        await self._settle(orch)

    async def _settle(self, orch) -> None:
        """Let every background task that can finish, finish."""
        for _ in range(400):
            await asyncio.sleep(0.01)
            if all(t.done() for t in orch._bg_tasks):
                return

    async def _until(self, condition) -> None:
        for _ in range(500):
            if condition():
                return
            await asyncio.sleep(0.01)
        self.fail("condition not reached")


class JnOmiStillDrainsTest(_RealSyncBase):
    async def test_paired_omi_drains_through_the_gated_command_boundary(self):
        pendant = _Pendant([1_780_000_000])
        orch = self._orch()
        await self._announce(orch, pendant, _paired_omi())
        self.assertEqual(self._counts_by_status(), {"ended": 1})
        self.assertIn(p.CMD_READ, pendant.commands())
        self.assertEqual(pendant.file_ts, [])
        self.assertEqual(orch.sync_state, "idle")
        self.assertIsNone(orch.sync_error)


class RefusedPendantGetsNoStorageByteTest(_RealSyncBase):
    async def test_no_route_writes_to_a_refused_pendant(self):
        # A pending marker makes reconcile want a LIST as well.
        staged = self.staging_dir / "pull-default-2100000100.blocks"
        staged.write_bytes(b"\x00" * 440)
        write_pending_marker(staged, device_id="default", file_ts=2_100_000_100)
        pendant = _Pendant([1_780_000_000])
        orch = self._orch()
        with self.assertLogs("escuchito_core", level="WARNING") as logs:
            await self._announce(orch, pendant, _newer())      # reconnect drain
            await orch.manual_drain()                           # Check device
            orch._last_vitals_t = 0.0
            await orch.on_vitals_cycle()                        # vitals cycle
            await orch.reconcile_pending()                      # startup recovery
            orch.request_cancel()                               # sync_cancel
            await self._settle(orch)
        self.assertEqual(pendant.writes, [])
        self.assertEqual(orch.sync_state, "unsupported")
        self.assertEqual(orch.sync_error, "firmware_refused")
        self.assertTrue(any("refusing sync" in line and "3.0.21" in line for line in logs.output),
                        logs.output)

    async def test_cancel_after_a_pendant_swap_sends_no_stop_to_the_new_pendant(self):
        # M2DADV-3: a drain is still in flight on Paired-Omi's old link when a refused pendant
        # takes the connection; sync_cancel must not write STOP to the newcomer.
        jn = _Pendant([1_780_000_000], silent_read=True)
        orch = self._orch()
        orch.set_device(_paired_omi())
        orch.set_client(jn)
        await self._until(lambda: p.CMD_READ in jn.commands())
        orch.set_client(None)

        newcomer = _Pendant([1_780_000_500])
        orch.set_device(_newer())
        orch.set_client(newcomer)
        await self._until(lambda: orch.sync_error == "firmware_refused")
        orch.request_cancel()
        for _ in range(20):
            await asyncio.sleep(0.01)
        self.assertEqual(newcomer.writes, [])

    async def test_cancel_acts_only_on_the_client_its_drain_began_on(self):
        # The same swap, but the newcomer passes the gate. The drain being cancelled is
        # not running on it, so it still gets no STOP.
        jn = _Pendant([1_780_000_000], silent_read=True)
        orch = self._orch()
        orch.set_device(_paired_omi())
        orch.set_client(jn)
        await self._until(lambda: p.CMD_READ in jn.commands())
        orch.set_client(None)

        newcomer = _Pendant([])
        orch.set_device(replace(_paired_omi(), address="other-local-uuid"))
        orch.set_client(newcomer)
        for _ in range(20):
            await asyncio.sleep(0.01)
        orch.request_cancel()
        for _ in range(20):
            await asyncio.sleep(0.01)
        self.assertNotIn(p.CMD_STOP, newcomer.commands())

    async def test_a_pendant_announced_without_an_identity_gets_no_storage_byte(self):
        # The identity belongs to one connection. Paired-Omi's must not vouch for the next
        # client when that one arrives with no identity of its own.
        jn = _Pendant([])
        orch = self._orch(device_wait_s=0.05)
        await self._announce(orch, jn, _paired_omi())
        orch.set_client(None)

        stranger = _Pendant([1_780_000_500])
        await self._announce(orch, stranger, None)
        await orch.manual_drain()
        self.assertEqual(stranger.writes, [])


class StorageSyncNeedsAValidatedIdentityTest(_RealSyncBase):
    """M2DTN-1: the gate is in the object that writes the commands, not in its callers."""

    ENTRY = FileEntry(index=0, file_ts=1_780_000_000, size=440)

    async def _assert_every_command_refused(self, sync, pendant) -> Exception:
        with self.assertRaises(storage_sync.StorageRefusedError) as listed:
            await sync.list_files()
        with self.assertRaises(storage_sync.StorageRefusedError):
            await sync.pull_file(self.ENTRY)
        await sync.stop()
        self.assertEqual(pendant.writes, [])
        return listed.exception

    async def test_a_sync_built_without_an_identity_writes_no_command(self):
        pendant = _Pendant([1_780_000_000])
        sync = StorageSync(pendant, self.staging_dir)
        await self._assert_every_command_refused(sync, pendant)
        self.assertEqual(await sync.read_status(), (440, 1))    # reads are not storage commands

    async def test_a_sync_bound_to_a_refused_identity_writes_no_command(self):
        pendant = _Pendant([1_780_000_000])
        sync = StorageSync(pendant, self.staging_dir, identity=_newer)
        refused = await self._assert_every_command_refused(sync, pendant)
        self.assertIn("3.0.21", str(refused))

    async def test_a_refused_pull_leaves_staging_and_the_intent_marker_alone(self):
        staged = self.staging_dir / "pull-default-1780000000.blocks"
        staged.write_bytes(b"only copy")
        marked = []
        sync = StorageSync(_Pendant([1_780_000_000]), self.staging_dir, identity=_newer)
        with self.assertRaises(storage_sync.StorageRefusedError):
            await sync.pull_file(self.ENTRY, before_read=marked.append)
        self.assertEqual(staged.read_bytes(), b"only copy")
        self.assertEqual(marked, [])

    async def test_commands_stop_when_the_identity_is_withdrawn(self):
        pendant = _Pendant([1_780_000_000], silent_read=True)
        current = [_paired_omi()]
        sync = StorageSync(pendant, self.staging_dir, identity=lambda: current[0],
                           poll_interval_s=0.01)
        self.assertEqual([f.file_ts for f in await sync.list_files()], [1_780_000_000])
        # The identity goes while a READ is out, so the cancel's STOP is one the gate must
        # refuse: with no READ out, no STOP is sent at all (ruling C20).
        pull = asyncio.create_task(sync.pull_file(self.ENTRY, first_notify_deadline_s=0.2))
        await self._until(lambda: p.CMD_READ in pendant.commands())
        current[0] = None
        with self.assertRaises(storage_sync.StorageRefusedError):
            await sync.list_files()
        await sync.stop()
        with self.assertRaises(storage_sync.PullStalledError):
            await pull                     # its own STOP after the stall is refused too
        self.assertEqual(pendant.commands(), [p.CMD_LIST, p.CMD_READ])

if __name__ == "__main__":
    unittest.main()

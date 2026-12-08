"""A scripted pendant and helpers shared by the Empty pendant tests. No Bluetooth.

``EmptyPendant`` stands in for a ``BleakClient`` on one Omi: it answers LIST, DELETE and
the status read as stock 3.0.19 does (a delete answered 0 removes the first file; the
status read fetches the count again at most every 2 s, ``storage.c:140-156``, and returns
the count it last fetched in between), records every call, and counts how many status
reads are out at once.
"""
from __future__ import annotations

import asyncio
import struct
import time
from types import SimpleNamespace
from unittest import mock

from escuchito_core.capture import protocol as capture_protocol
from escuchito_core.capture.device_sync import empty_run as er
from escuchito_core.capture.device_sync import protocol as p
from escuchito_core.capture.source import DeviceInfo

# CoreBluetooth identifiers as macOS reports them: UUIDs, in upper case.
PAIRED_OMI = "ABCDEF01-2345-4ABC-8DEF-0123456789A0"
SECOND = "FEDCBA98-7654-4321-8FED-CBA987654321"
THIRD = "C2E85B17-6D40-4A9F-B3C8-1E7F0A2D5B22"

FIRST_TS = 1_780_000_000

# How many times faster than real time ``speed_up`` runs the pendant's clock and the run's
# settle wait, together: the wait keeps its margin over the 2 s refresh, in milliseconds.
SPEEDUP = 20.0


def device(address=PAIRED_OMI, *, firmware="3.0.19", model="Omi CV 1", name="Omi") -> DeviceInfo:
    return DeviceInfo(name=name, address=address, codec_id=21, codec_name="opus-fs320",
                      firmware_revision=firmware, hardware_revision="5.0", model_number=model)


class PendantClock:
    """The pendant's own uptime, as the test controls it.

    It follows the test's monotonic clock ``speedup`` times as fast (0: it stands still), and
    ``advance`` moves it on by hand.
    """

    def __init__(self, speedup: float = 1.0):
        self.speedup = speedup
        self.offset = 0.0

    def __call__(self) -> float:
        return time.monotonic() * self.speedup + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += seconds


def speed_up(test, factor: float = SPEEDUP) -> None:
    """For ``test``: each ``EmptyPendant`` made with no clock of its own runs its clock
    ``factor`` times as fast, and ``empty_run.COUNT_SETTLE_S`` is cut by the same factor."""
    for target, name, value in ((er, "COUNT_SETTLE_S", er.COUNT_SETTLE_S / factor),
                                (EmptyPendant, "speedup", factor)):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        test.addCleanup(patcher.stop)


class EmptyPendant:
    """One pendant. ``replies``: scripted reply codes for the next deletes (None: silent).

    With no script, a delete is answered 0 and removes the first file. ``status_delay`` holds
    every status read open that long, so overlapping reads would be seen. ``read``: how a
    drain's READ is answered: "ok" streams one block and EOF and removes the file, as the
    firmware does; "not_found" answers FILE_NOT_FOUND and keeps it; "silent" never answers.
    ``status_refresh_s``: how often the status read fetches the count again, on ``clock``
    (a ``PendantClock``); 0 gives the instant count, which 3.0.19 never does.
    ``delete_removes=False``: a delete answered 0 keeps the file (the diagnosis's H2).
    """

    speedup = 1.0       # the default clock's speed; ``speed_up`` sets it for one test

    def __init__(self, files=0, *, replies=(), status_delay=0.0, firmware=b"3.0.19",
                 model=b"Omi CV 1", list_reply=None, connect_error=None, status_error=None,
                 reply_delay=0.0, read="not_found", status_refresh_s=2.0, clock=None,
                 delete_removes=True):
        self.status_refresh_s = status_refresh_s
        self.delete_removes = delete_removes
        self.clock = clock if clock is not None else PendantClock(self.speedup)
        self.status_refreshes = 0
        self._next_refresh = float("-inf")
        self._cached_files = 0
        self.file_ts = [FIRST_TS + i for i in range(int(files))]
        self.reply_delay = reply_delay
        self.read = read
        self.replies = list(replies)
        self.status_delay = status_delay
        self.list_reply = list_reply
        self.connect_error = connect_error
        self.status_error = status_error
        self.reads = {
            capture_protocol.FIRMWARE_REV_CHAR: firmware,
            capture_protocol.HARDWARE_REV_CHAR: b"5.0",
            capture_protocol.MODEL_NUMBER_CHAR: model,
            capture_protocol.MANUFACTURER_CHAR: b"Based Hardware",
            capture_protocol.CODEC_CHAR: bytes([21]),
            p.BATTERY_CHAR: bytes([87]),
        }
        self.services = [SimpleNamespace(uuid=u) for u in (
            capture_protocol.SERVICE_UUID, p.SERVICE_UUID, "0000180a-0000-1000-8000-00805f9b34fb")]
        self.writes: list[tuple[str, bytes]] = []
        self.calls: list[tuple] = []
        self.notify: dict = {}
        self.status_reads = 0
        self.status_reads_out = 0
        self.max_status_reads_out = 0
        self.connects = 0
        self.disconnects = 0
        self.disconnected_callback = None
        self.hold_status = None     # an asyncio.Event a status read waits on, when set
        self.hold_list = None       # an asyncio.Event the LIST reply waits for, when set

    # -- connection -------------------------------------------------------------

    async def connect(self):
        self.connects += 1
        self.calls.append(("connect",))
        if self.connect_error is not None:
            raise self.connect_error

    async def disconnect(self):
        self.disconnects += 1
        self.calls.append(("disconnect",))

    def drop(self):
        """The pendant goes away: bleak calls the client's disconnected callback."""
        if self.disconnected_callback is not None:
            self.disconnected_callback(self)

    # -- GATT -------------------------------------------------------------------

    async def start_notify(self, char, cb):
        self.calls.append(("start_notify", char))
        self.notify[char] = cb

    async def stop_notify(self, char):
        self.calls.append(("stop_notify", char))
        self.notify.pop(char, None)

    def emit(self, data: bytes) -> None:
        cb = self.notify.get(p.CMD_CHAR)
        if cb is not None:
            cb(p.CMD_CHAR, bytearray(data))

    async def write_gatt_char(self, char, data, response=True):
        data = bytes(data)
        self.writes.append((char, data))
        self.calls.append(("write", char, data))
        if char != p.CMD_CHAR:
            return
        loop = asyncio.get_running_loop()
        if data[0] == p.CMD_LIST:
            reply = self.list_reply if self.list_reply is not None else self._list()
            if self.hold_list is not None:
                async def later(event=self.hold_list):
                    await event.wait()
                    self.emit(reply)
                asyncio.ensure_future(later())
            else:
                loop.call_soon(self.emit, reply)
        elif data[0] == p.CMD_DELETE:
            code = self.replies.pop(0) if self.replies else p.STATUS_OK
            if code == p.STATUS_OK and self.file_ts and self.delete_removes:
                self.file_ts.pop(0)
            if code is not None:
                loop.call_later(self.reply_delay, self.emit, bytes([code]))
        elif data[0] == p.CMD_READ:
            if self.read == "ok":
                ts = self.file_ts.pop(data[1])
                block = bytearray(p.STORAGE_BLOCK)
                block[0], block[1:4] = 3, b"abc"
                loop.call_soon(self.emit, struct.pack(">I", ts) + bytes(block))
                loop.call_soon(self.emit, bytes([p.EOF_MARKER]))
            elif self.read == "not_found":
                loop.call_soon(self.emit, bytes([7]))

    @property
    def files(self) -> int:
        return len(self.file_ts)

    def add_files(self, n: int, start=None) -> None:
        """The pendant records ``n`` files. That takes far longer than the status refresh, so
        the clock moves past it: the next status read counts them."""
        if start is None:
            start = (self.file_ts[-1] + 1) if self.file_ts else FIRST_TS + 1000
        self.file_ts.extend(start + i for i in range(n))
        self.clock.advance(self.status_refresh_s)

    def _list(self) -> bytes:
        shown = self.file_ts[:50]
        return bytes([len(shown)]) + b"".join(struct.pack(">II", ts, p.STORAGE_BLOCK) for ts in shown)

    async def read_gatt_char(self, char):
        self.calls.append(("read", char))
        if char != p.STATUS_CHAR:
            value = self.reads.get(char, b"")
            if isinstance(value, Exception):
                raise value
            return bytearray(value)
        self.status_reads += 1
        self.status_reads_out += 1
        self.max_status_reads_out = max(self.max_status_reads_out, self.status_reads_out)
        try:
            if self.hold_status is not None:
                await self.hold_status.wait()
            await asyncio.sleep(self.status_delay)
            if self.status_error is not None:
                raise self.status_error
            now = self.clock()
            if now >= self._next_refresh:                          # storage.c:147
                self.status_refreshes += 1
                self._cached_files = self.files
                self._next_refresh = now + self.status_refresh_s   # storage.c:153
            files = self._cached_files
            return bytearray(struct.pack("<II", p.STORAGE_BLOCK * files, files).ljust(16, b"\x00"))
        finally:
            self.status_reads_out -= 1

    # -- what was sent ----------------------------------------------------------

    def storage_writes(self) -> list[bytes]:
        return [data for char, data in self.writes if char == p.CMD_CHAR]

    def deletes(self) -> int:
        return sum(1 for data in self.storage_writes() if data[:1] == bytes([p.CMD_DELETE]))

    def commands(self) -> list[int]:
        return [data[0] for data in self.storage_writes()]

    def touched_storage(self) -> bool:
        """Any write to, or subscribe of, the storage command characteristic."""
        return any(c[0] in ("write", "start_notify") and c[1] == p.CMD_CHAR for c in self.calls)


class Wall:
    """A wall clock the test moves by hand, shared by the supervisor's side and the app's."""

    def __init__(self, now=None):
        self.now = time.time() if now is None else now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def settle(condition=None, *, rounds=500, step=0.01):
    """Let background tasks run until ``condition()`` holds, for at most ``rounds`` steps.

    With no condition, give them a few steps only: waiting out every round there is what
    made the refusal tests take 72 s.
    """
    if condition is None:
        for _ in range(5):
            await asyncio.sleep(step)
        return True
    for _ in range(rounds):
        if condition():
            return True
        await asyncio.sleep(step)
    return condition()


class PendantLink:
    """A standby ``BleLink`` over an ``EmptyPendant``: Paired-Omi's link, as the supervisor holds it.

    GATT goes to the pendant; the status chip goes through a real ``StorageSync`` on the same
    client, as ``BleakOmiLink.read_status`` does, so it shares the one status-read lock.
    Audio, once subscribed, delivers one frame shortly after, so a capture can start.
    """

    def __init__(self, pendant: EmptyPendant, info: DeviceInfo, *, epoch: int = 1_800_000_000):
        self.client = pendant
        self.device_info = info
        self.identity_retry = None
        self.on_disconnect = None
        self.epoch = epoch
        self.connects = 0

    async def connect(self):
        self.connects += 1
        return True

    async def disconnect(self):
        return None

    async def start_notify(self, char, callback):
        await self.client.start_notify(char, lambda c, d: callback(char, bytes(d)))
        if char == capture_protocol.AUDIO_CHAR:
            asyncio.get_running_loop().call_later(0.05, callback, char, b"\x00\x00\x00FRAME")

    async def stop_notify(self, char):
        await self.client.stop_notify(char)

    async def read_gatt_char(self, char):
        if char == p.RTC_READ_CHAR:
            return struct.pack("<I", self.epoch)
        return bytes(await self.client.read_gatt_char(char))

    async def read_rssi(self):
        return -50

    async def read_status(self):
        import json
        import tempfile
        from escuchito_core.capture.device_sync.storage_sync import StorageSync
        used, count = await StorageSync(self.client, tempfile.gettempdir()).read_status()
        return json.dumps({"storage_used": used, "storage_files": count})

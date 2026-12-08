"""Carry one Empty pendant run's actions out over a ``StorageSync`` (ruling 11).

The rules live in ``empty_run``; this only executes what the run asks for, on the running
loop, and feeds what happened back in: a status read, a delete through
``StorageSync.delete_index_zero`` (the one caller of it), a timer, a log line. Both routes
use it: the orchestrator on the paired link, the app-side service on a recognised device's
own link. It never connects, reconnects or disconnects.

``on_status`` gets the run's status after every event while the run is active, changed or
not, and every ``heartbeat_s`` besides when one is given, so a reader can tell a live run
from a lost one by the age of what it last got (MEPCR-01, coordinator ruling C13).

Once the run has ended nothing more happens: the timers and the heartbeat are cancelled, a
status read still out is cancelled, the confirmation is revoked so ``StorageSync`` refuses
any further delete, and the run's subscription is ended. A reply that arrives after that is
only logged.
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable, Optional

from .._log import get
from . import empty_run as er
from .storage_sync import StorageRefusedError

log = get("device_sync.empty")


class EmptyRunDriver:
    def __init__(self, sync, confirmation: er.EmptyConfirmation, *, route: str, address: str,
                 on_status: Optional[Callable[[er.EmptyStatus], None]] = None,
                 wall: Callable[[], float] = time.time,
                 heartbeat_s: Optional[float] = None) -> None:
        self._sync = sync
        self._confirmation = confirmation
        self._run = er.EmptyRun(route=route, address=address)
        self._on_status = on_status
        self._wall = wall
        self._heartbeat_s = heartbeat_s
        self._heartbeat: Optional[asyncio.TimerHandle] = None
        self._timers: dict = {}
        self._tasks: set = set()
        self._done = asyncio.Event()

    @property
    def status(self) -> er.EmptyStatus:
        return self._run.status

    async def run(self) -> er.EmptyStatus:
        """Run until the run ends; return how it ended. Cancelling this ends the run first."""
        try:
            try:
                await self._sync.subscribe_replies(self._on_reply)
            except Exception as exc:  # noqa: BLE001 - the link failed before any delete
                log.warning("Empty pendant could not subscribe to replies: %s: %s",
                            type(exc).__name__, exc)
                self._run.handle(er.Start(), now=self._wall())   # begun, nothing sent
                self._feed(er.LinkLost())
                return self.status
            self._feed(er.Start())
            self._beat_later()
            await self._done.wait()
        finally:
            if not self._done.is_set():
                self._feed(er.LinkLost())      # cancelled from outside (shutdown)
            await self._sync.unsubscribe_replies()
        return self.status

    def cancel(self) -> None:
        self._feed(er.Cancel())

    def link_lost(self) -> None:
        self._feed(er.LinkLost())

    # -- executing actions --------------------------------------------------------

    def _on_reply(self, data: bytes) -> None:
        if self._done.is_set():
            log.info("Empty pendant: reply %s after the run ended; ignored", data.hex())
            return
        self._feed(er.Reply(data))

    def _feed(self, event) -> None:
        before = self._run.status
        for action in self._run.handle(event, now=self._wall()):
            if isinstance(action, er.ReadStatus):
                self._spawn(self._read())
            elif isinstance(action, er.Delete):
                self._spawn(self._delete())
            elif isinstance(action, er.StartTimer):
                self._timers[action.id] = asyncio.get_running_loop().call_later(
                    action.seconds, self._fire, action.id)
            elif isinstance(action, er.Log):
                log.log(action.level, action.message)
            elif isinstance(action, er.Ended):
                self._finish()
        # Every event of a live run publishes, changed or not, so the age of the last status
        # shows the run is alive (MEPCR-01); an ended run publishes its end once, then nothing.
        status = self._run.status
        if self._on_status is not None and (status.active or status != before):
            self._on_status(status)

    def _fire(self, timer_id: int) -> None:
        self._timers.pop(timer_id, None)
        self._feed(er.TimerFired(timer_id))

    def _beat_later(self) -> None:
        if self._heartbeat_s is not None and not self._done.is_set():
            self._heartbeat = asyncio.get_running_loop().call_later(self._heartbeat_s, self._beat)

    def _beat(self) -> None:
        self._heartbeat = None
        if self._done.is_set():
            return
        if self._on_status is not None:
            self._on_status(self._run.status)
        self._beat_later()

    def _finish(self) -> None:
        self._confirmation.revoke()
        if self._heartbeat is not None:
            self._heartbeat.cancel()
            self._heartbeat = None
        for handle in self._timers.values():
            handle.cancel()
        self._timers.clear()
        for task in list(self._tasks):
            task.cancel()
        self._done.set()

    async def _read(self) -> None:
        try:
            _used, count = await self._sync.read_status()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the run, which ends
            self._feed(er.StatusReadFailed(f"{type(exc).__name__}: {exc}"))
            return
        self._feed(er.StatusRead(count))

    async def _delete(self) -> None:
        try:
            await self._sync.delete_index_zero(self._confirmation)
        except StorageRefusedError as exc:
            self._feed(er.DeleteRefused(str(exc)))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the run, which ends
            self._feed(er.WriteFailed(f"{type(exc).__name__}: {exc}"))

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

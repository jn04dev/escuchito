"""The device runtime thread: one asyncio loop, one BLE link, one extra DB connection.

WHY A THREAD AT ALL. The supervisor's tick loop is synchronous and single-threaded on
the main thread, and Slice A proved that shape works: every capture side effect is
reachable only by dispatching a command row (I8), and every DB write happens on the
main thread against the main connection. The BLE stack is asyncio and must run
continuously (the standby manager holds a link warm for the whole daemon lifetime in
range, reconnecting under backoff). Those two facts do not compose in one thread, so the
BLE half gets its own thread hosting its own loop, and the two halves talk over
explicitly-typed queues rather than by touching each other's objects.

WHAT RUNS HERE: ``StandbyManager.run()`` (the hold/reconnect loop), the vitals timer,
the drain orchestrator's spawned tasks, the button-notify listener, and haptic writes.

THE SECOND DB CONNECTION IS DELIBERATE, NOT A SHORTCUT. sqlite3 connections are not
safe to use across threads, and the failure mode is silent rather than loud: the Slice A
heartbeat gate caught exactly this class, an audio-callback thread writing through the
main-thread connection where the error is swallowed. So this thread calls ``open_db``
itself and owns that connection for its lifetime. Standby's meta/event writes and the
drain's publish transactions run on it; the main-thread connection is never touched from
here. This is not a new concurrency class for the store: the supervisor and worker are
already separate PROCESSES sharing it, and ``connect()`` sets WAL plus a 30 s busy
timeout precisely so contending writers wait rather than error.

DIRECTION OF TRAVEL, both ways:
  - main thread -> runtime: ``run_coroutine_threadsafe`` with a BOUNDED wait. A wedged
    BLE stack must never hang the supervisor tick, so every bridged call has a timeout
    and reports failure rather than blocking forever.
  - runtime -> main thread: ONE thread-safe queue carrying both taps and link deaths, drained in arrival order by
  the tick -- two queues could not express their relative order, which was the bug.
    Nothing here calls into a main-thread object directly, and nothing here decides
    policy: a tap becomes a queued event, and the tick turns it into a command row.

WHAT THIS MODULE DOES NOT DO: it does not open sessions, write segments, or decide when
to capture. It exposes ``request_capture``/``stop_capture`` and reports what happened;
the capture controller (B1c) owns the DB lifecycle on the main thread. Keeping that
split is what preserves I8 -- audio can only start because a command row said so.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import math
import queue
import threading
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .. import objc_memory
from ..db.migrations import open_db
from ._log import get
from .device_control import BUTTON_CHAR, ButtonClassifier, HapticWriter, Tap
from .device_meta import M_DEVICE_INFO, M_LAST_SEEN_AT, M_STORAGE_FILES, M_STORAGE_USED, M_STORAGE_UPDATED_AT
from .standby import CAPTURING, StandbyManager

log = get("capture.device_runtime")

# How long a bridged main-thread call waits on the runtime loop before giving up. Sized
# above the standby manager's own 5 s BLE ownership bound so a bridged call normally
# outlives the operation it is waiting for and only trips when the loop itself is stuck.
DEFAULT_CALL_TIMEOUT_S = 8.0

# Vitals cadence. Drives BOTH standby's own poll (battery/RSSI/status to meta) and the
# orchestrator's files-present drain re-trigger, from ONE timer: two timers reading the
# same characteristics on one link is contention for no benefit.
DEFAULT_VITALS_INTERVAL_S = 8.0

# How long the drain pauses between files while audio is streaming. Small on purpose:
# the measured drain-to-record rate margin is roughly 8x, so a pause of this size still
# leaves the drain outrunning accumulation, while giving the audio stream a clear slice
# of BLE airtime between two storage READs. It is a PAUSE, never a wait-for-capture-to-end
# (see drain_throttle).
DEFAULT_THROTTLE_PAUSE_S = 0.25

# meta keys this runtime persists for the storage guard (task 59 / B4). Declared ONCE in
# device_meta, which both this writer and the database-only guard import; see that module
# for why a second copy here was a silent-failure risk rather than a tidiness issue.
# Re-exported so existing importers of device_runtime keep working.


@dataclass(frozen=True)
class TapEvent:
    """An actionable tap, stamped with when it happened on the audio clock.

    ``at_monotonic`` is captured on the notify callback rather than when the tick drains
    the queue, so a marker lands where the user tapped even if the tick is a second
    behind."""

    tap: Tap
    at_monotonic: float


@dataclass(frozen=True)
class LinkDeath:
    """The identity of a capture link that died, for ``FailoverEngine.source_died``.

    Carrying BOTH the segment id and the nonce is the point: failover refuses to act on
    an identity that is not the current recording segment's live binding, so a delayed
    death notice from an already-superseded link cannot stop a healthy successor."""

    segment_id: int
    nonce: str


class DeviceRuntime:
    """Owns the BLE thread. Constructed on the main thread, started once, stopped once."""

    def __init__(
        self,
        paths,
        *,
        link_factory: Callable[[], Any],
        standby_factory: Optional[Callable[..., StandbyManager]] = None,
        orchestrator_factory: Optional[Callable[[Any], Any]] = None,
        conn_factory: Optional[Callable[[], Any]] = None,
        haptics: Optional[HapticWriter] = None,
        classifier: Optional[ButtonClassifier] = None,
        vitals_interval_s: float = DEFAULT_VITALS_INTERVAL_S,
        call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
        throttle_pause_s: float = DEFAULT_THROTTLE_PAUSE_S,
        standby_enabled: bool = True,
        now_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._paths = paths
        self._link_factory = link_factory
        self._standby_factory = standby_factory
        self._orchestrator_factory = orchestrator_factory
        self._conn_factory = conn_factory or (lambda: open_db(paths.store))
        self._haptics = haptics if haptics is not None else HapticWriter()
        self._classifier = classifier if classifier is not None else ButtonClassifier()
        self._vitals_interval_s = vitals_interval_s
        self._call_timeout_s = call_timeout_s
        self._throttle_pause_s = throttle_pause_s
        self._standby_enabled = standby_enabled
        self._now_fn = now_fn

        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # Every task this runtime creates, so shutdown can cancel them rather than let
        # loop.close() destroy them mid-flight. asyncio's "Task was destroyed but it is
        # pending!" is emitted with no attribution, which is precisely the undiagnosable
        # symptom standby's detached-task accounting exists to remove; producing it here
        # would put it straight back. Distinct from standby's DETACHED tasks, which are
        # deliberately never awaited because cancellation-resistant BLE work may never
        # complete -- these are our own, and they cancel promptly.
        self._tasks: set = set()
        self._ready = threading.Event()
        self._started_error: Optional[BaseException] = None
        self._stopping = False
        self._capture_req_gen = 0

        self.conn = None            # the runtime thread's OWN connection
        self.standby: Optional[StandbyManager] = None
        self.orchestrator: Any = None

        # Queues the supervisor tick drains on the main thread. Unbounded by choice: the
        # producers are a human tapping a button and a link dropping, so the arrival rate
        # is bounded by physics, and dropping either event silently is worse than a queue
        # that grows if the tick stalls.
        # ONE queue for both event kinds, not one each. Taps and deaths are causally
        # related -- a tap can arrive just before the link carrying it drops -- and two
        # queues cannot express that order at all. See drain_events.
        self._events: "queue.Queue" = queue.Queue()

        # The link the manager last announced, kept so shutdown can close it without
        # reaching into the manager's private state. None whenever no link is live.
        self._link: Any = None
        # The live capture binding (segment id + failover nonce), set by the controller
        # when capture starts and cleared when it stops. Read on the runtime thread when a
        # link dies; a plain attribute, since a single reference assignment is atomic
        # under the GIL and a torn read is not possible.
        self._binding: Optional[LinkDeath] = None

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        """Spawn the thread and block until the loop, the connection and the standby
        manager exist. Raises if the runtime failed to come up, rather than leaving the
        caller with a half-built object that fails later at an unrelated call site."""
        if self._thread is not None:
            raise RuntimeError("device runtime already started")
        self._thread = threading.Thread(
            target=self._run, name="escuchito-device-runtime", daemon=True
        )
        self._thread.start()
        self._ready.wait(self._call_timeout_s)
        if self._started_error is not None:
            raise RuntimeError("device runtime failed to start") from self._started_error
        if self._loop is None:
            raise RuntimeError("device runtime did not come up within the timeout")

    def stop(self, timeout_s: float = DEFAULT_CALL_TIMEOUT_S) -> None:
        """Wind the runtime down: stop the manager, close the link, close the loop, join.

        Safe to call twice and safe to call on a runtime that never started. A join that
        times out is logged rather than raised: the thread is a daemon, so a wedged BLE
        stack delays nothing at interpreter exit, and raising here would mask whatever
        actually caused the shutdown."""
        self._stopping = True
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
            future.result(timeout_s)
        except Exception as e:  # noqa: BLE001 - shutdown is best effort by design
            log.warning("device runtime shutdown raised: %s: %s", type(e).__name__, e)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout_s)
        if thread.is_alive():
            log.warning("device runtime thread did not join within %.1fs; abandoning it "
                        "(daemon thread, so it cannot block interpreter exit)", timeout_s)
        self._thread = None
        self._loop = None

    def _run(self) -> None:
        """The thread body: build everything the loop owns, then run the loop.

        The loop drains an Objective-C autorelease pool on every pass (``objc_memory``).
        bleak delivers each Bluetooth advertisement to THIS thread and reads it through
        PyObjC; on a plain asyncio loop nothing it autoreleased was ever freed, which is
        how an idle supervisor reached 2.2 GB in a week (1.3.1)."""
        loop = objc_memory.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            self.conn = self._conn_factory()
            self.standby = self._build_standby()
            if self._orchestrator_factory is not None:
                self.orchestrator = self._orchestrator_factory(self.conn)
            self._loop = loop
        except BaseException as exc:  # noqa: BLE001 - report to the starter, do not hang it
            self._started_error = exc
            self._ready.set()
            loop.close()
            log.exception("device runtime failed to start")
            return

        self._track(loop.create_task(self._supervise(self.standby.run(), "standby.run")))
        self._track(loop.create_task(self._supervise(self._vitals_loop(), "vitals")))
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            self._close_conn()
            loop.close()

    async def _supervise(self, coro, what: str) -> None:
        """Run one long-lived task, logging an escape rather than losing it silently.

        A bare ``create_task`` whose coroutine raises produces asyncio's
        'Task exception was never retrieved' at garbage-collection time, attributed to
        nothing. If the hold loop dies, the daemon is deaf to the device and the only
        honest thing is to say so in the log the moment it happens."""
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a dead loop must be attributable
            log.exception("device runtime task %s died", what)

    async def _shutdown(self) -> None:
        # Capture the link reference BEFORE stopping the manager. standby.stop() retires
        # the announcement, which runs our own on_client_lost and clears self._link, so
        # reading it afterwards finds None and the link is left OPEN -- holding the single
        # central slot against the next process start. Order, not defensiveness.
        link = self._link
        if self.standby is not None:
            await self.standby.stop()
        # standby.stop() winds the manager down but deliberately does NOT tear a live link
        # down (run() breaks out of the hold loop instead), so closing the link is ours.
        # The reference comes from the announce rather than reaching into the manager's
        # private state, which also means we only ever close a link we were told about.
        self._link = None
        if link is not None:
            try:
                await link.disconnect()
            except Exception as e:  # noqa: BLE001 - teardown is best effort
                log.warning("link disconnect on shutdown raised: %s: %s",
                            type(e).__name__, e)
        orchestrator = self.orchestrator
        if orchestrator is not None and hasattr(orchestrator, "shutdown"):
            orchestrator.shutdown()
        await self._cancel_tasks()

    async def _cancel_tasks(self) -> None:
        """Cancel and reap every task this runtime owns, bounded.

        Bounded because a task that ignores cancellation must not hold shutdown open;
        anything still running past the bound is reported by task name, which is the
        whole difference between this and the anonymous warning asyncio would emit."""
        tasks = [t for t in self._tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if not tasks:
            return
        done, pending = await asyncio.wait(tasks, timeout=self._call_timeout_s)
        for task in done:
            if task.cancelled():
                continue
            exc = task.exception()
            if exc is not None:
                log.warning("device runtime task ended with %s: %s", type(exc).__name__, exc)
        if pending:
            log.warning("%d device runtime task(s) did not cancel within %.1fs: %s",
                        len(pending), self._call_timeout_s,
                        ", ".join(sorted(t.get_name() for t in pending)))

    def _close_conn(self) -> None:
        conn = self.conn
        self.conn = None
        if conn is None:
            return
        try:
            conn.close()
        except Exception as e:  # noqa: BLE001 - the loop is going away regardless
            log.warning("closing the runtime DB connection raised: %s: %s",
                        type(e).__name__, e)

    # -- construction ----------------------------------------------------------

    def _build_standby(self) -> StandbyManager:
        kwargs = dict(
            standby_enabled=self._standby_enabled,
            on_client_announced=self._on_client_announced,
            on_client_lost=self._on_client_lost,
        )
        if self._standby_factory is not None:
            return self._standby_factory(self.conn, self._link_factory, **kwargs)
        return StandbyManager(self.conn, self._link_factory, **kwargs)

    # -- rider wiring (runs on the runtime thread) -----------------------------

    def _on_client_announced(self, link: Any) -> None:
        """Wire every rider onto the freshly-settled link.

        ORDER: ``set_device`` before ``set_client``. The orchestrator schedules its whole
        connect sequence (RTC guard, cap health, auto-drain) off ``set_client``, and that
        sequence waits on device info it will only have if ``set_device`` already ran; the
        reverse order costs a 5 s timeout and a drain that reports no device.

        The raw BleakClient is resolved HERE rather than in the manager, which is what
        keeps ``standby.py`` free of any bleak knowledge. A link with no ``client``
        attribute (a test fake, or a future non-bleak transport) simply gets no riders,
        which is the honest outcome: riders speak raw GATT."""
        self._link = link
        client = getattr(link, "client", None)
        # A link still re-reading its firmware or model string (BleakOmiLink.identity_retry)
        # has no final identity yet. The link and its other riders are wired now; only the
        # identity, and the drain orchestrator that gates storage commands on it, wait.
        pending = getattr(link, "identity_retry", None)
        waiting = pending is not None and not pending.done()
        if not waiting:
            self._record_identity(link)
        if client is None:
            log.debug("link announced with no raw client; riders not wired")
            return
        self._haptics.set_client(client)
        if waiting:
            pending.add_done_callback(lambda _done: self._identity_settled(link, client))
        else:
            self._wire_orchestrator(link, client)
        self._spawn(self._subscribe_buttons(link), "button subscribe")

    def _record_identity(self, link: Any) -> None:
        # Reuse the identity read by this Bluetooth owner; never open another link.
        info = getattr(link, "device_info", None)
        if info is not None and self.conn is not None:
            observation = {
                "address": getattr(info, "address", None),
                "firmware_revision": getattr(info, "firmware_revision", None),
                "hardware_revision": getattr(info, "hardware_revision", None),
                "model_number": getattr(info, "model_number", None),
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                self.conn.execute(
                    "INSERT INTO meta(key,value) VALUES (?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (M_DEVICE_INFO, json.dumps(observation)),
                )
            except Exception as exc:  # Observability must not prevent capture.
                log.warning("persisting device identity failed: %s", type(exc).__name__)

    def _wire_orchestrator(self, link: Any, client: Any) -> None:
        orchestrator = self.orchestrator
        if orchestrator is not None:
            device_info = getattr(link, "device_info", None)
            if device_info is not None:
                orchestrator.set_device(device_info)
            orchestrator.set_client(client)
            # Recover pulls stranded by a previous crash before the first trigger fires.
            # request_drain at the end of the connect sequence would find them eventually,
            # but only once; an explicit call means a stranded pull is reclaimed on every
            # connect, which is the Wave-3 startup-reconciliation obligation's live half.
            self._spawn(orchestrator.reconcile_pending(), "reconcile_pending")

    def _identity_settled(self, link: Any, client: Any) -> None:
        """The link's identity retry ended: publish the identity, unless the link is gone."""
        if self._link is not link or getattr(link, "client", None) is not client:
            return
        try:
            self._record_identity(link)
            self._wire_orchestrator(link, client)
        except Exception as e:  # noqa: BLE001 - same contract as the announce hook
            log.warning("wiring the drain after the identity retry raised: %s: %s",
                        type(e).__name__, e)

    def _on_client_lost(self) -> None:
        """Retire riders first, clear standby capture intent if live, then queue death."""
        self._link = None
        self._haptics.set_client(None)
        orchestrator = self.orchestrator
        if orchestrator is not None:
            orchestrator.set_client(None)
        binding = self._binding
        self._binding = None
        if binding is not None:
            if self.standby is not None:
                self.standby.clear_capture_intent()
            self._events.put(binding)
            log.info("capture link died with segment %d live; queued for failover",
                     binding.segment_id)

    async def _subscribe_buttons(self, link: Any) -> None:
        """Listen for taps on the live link. A failure here is NOT fatal: the buttons are
        a convenience surface, and a device that will not deliver them still records."""
        def _on_button(_char: str, data: bytes) -> None:
            at = self._now_fn()
            try:
                tap = self._classifier.feed(bytes(data), at)
            except Exception as e:  # noqa: BLE001 - never let a garbled payload kill notify
                log.warning("button classify raised: %s: %s", type(e).__name__, e)
                return
            if tap is not None:
                self._events.put(TapEvent(tap=tap, at_monotonic=at))

        try:
            await link.start_notify(BUTTON_CHAR, _on_button)
        except Exception as e:  # noqa: BLE001 - taps are not load-bearing for recording
            log.warning("button subscribe failed; taps unavailable this connection: %s: %s",
                        type(e).__name__, e)

    # -- the single vitals timer ----------------------------------------------

    async def _vitals_loop(self) -> None:
        """One timer, two consumers, plus the meta the storage guard reads.

        standby's poll writes battery/RSSI/status; the orchestrator's cycle re-evaluates
        files-present and re-fires a drain (FR-56's periodic non-starvable trigger). Both
        are wrapped: a read failure on one must not stop the other or end the loop. While
        a drain or Empty pendant run is active (``transfer_active``), skip GATT reads and
        ``on_vitals_cycle`` (already a no-op during both) while still stamping
        ``last_seen_at`` so connection liveness stays fresh."""
        while not self._stopping:
            standby = self.standby
            if standby is not None and standby.connected:
                orchestrator = self.orchestrator
                if orchestrator is not None and getattr(orchestrator, "transfer_active", False):
                    # Keep last_seen_at fresh without GATT reads during an active storage transfer.
                    self._persist_device_meta(None)
                else:
                    status = None
                    try:
                        vitals = await standby.poll_vitals_once()
                        status = (vitals or {}).get("status")
                    except Exception as e:  # noqa: BLE001
                        log.warning("standby vitals poll raised: %s: %s", type(e).__name__, e)
                    self._persist_device_meta(status)
                    if orchestrator is not None:
                        try:
                            await orchestrator.on_vitals_cycle()
                        except Exception as e:  # noqa: BLE001
                            log.warning("orchestrator vitals cycle raised: %s: %s",
                                        type(e).__name__, e)
            await self._sleep(self._vitals_interval_s)

    def _persist_device_meta(self, status: Optional[str]) -> None:
        """Write the storage-guard inputs (B4's contract).

        ``last_seen_at`` is stamped on every cycle with a live link and is what makes the
        guard's staleness clock work while BLE is down: the guard reads how long ago the
        device was last seen, which is a question the link cannot answer once it is gone.
        Storage numbers come from the adapter's status JSON; a cycle that could not read
        them leaves the previous values rather than writing a zero, because a stale number
        is recoverable and a fabricated 'empty device' is not."""
        conn = self.conn
        if conn is None:
            return
        rows = [(M_LAST_SEEN_AT, str(int(time.time())))]
        if status:
            try:
                parsed = json.loads(status)
                if not isinstance(parsed, dict):
                    raise ValueError("storage status is not an object")
                used, files = parsed.get("storage_used"), parsed.get("storage_files")
                if (isinstance(used, (int, float)) and not isinstance(used, bool)
                        and isinstance(files, (int, float)) and not isinstance(files, bool)
                        and math.isfinite(float(used)) and math.isfinite(float(files))
                        and used >= 0 and files >= 0
                        and int(used) == used and int(files) == files):
                    rows.extend(((M_STORAGE_USED, str(int(used))),
                                 (M_STORAGE_FILES, str(int(files))),
                                 (M_STORAGE_UPDATED_AT, datetime.now(timezone.utc).isoformat())))
            except (ValueError, TypeError, OverflowError) as e:
                log.debug("status field was not the storage JSON (%s); recording last_seen "
                          "only", e)
        try:
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                rows,
            )
        except Exception as e:  # noqa: BLE001 - observability must not end the loop
            log.warning("persisting device meta raised: %s: %s", type(e).__name__, e)

    async def _sleep(self, seconds: float) -> None:
        """Interruptible sleep so ``stop()`` is not held up for a whole vitals interval."""
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            raise

    # -- live-priority throttle (FR-56's pacing seam) --------------------------

    async def drain_throttle(self) -> None:
        """Yield a bounded slice of BLE airtime between drained files while capturing.

        THE CONTRACT IS THAT IT ALWAYS RETURNS. It may SLOW the drain; it may never stall
        it. Awaiting a capture-end signal here would reintroduce exactly the starvation
        FR-56 exists to prevent -- the V1 orchestrator deferred the drain whenever a
        capture was open, the device is ambient so a capture was always open, the drain
        window never opened, and the flash filled to 100% with a week of audio on it.

        The orchestrator cannot ask this question itself: it is deliberately built with no
        way to observe capture state, so that no future change can make the drain wait for
        capture again. This is the one place that knows, and all it is permitted to do
        with the knowledge is pause briefly."""
        standby = self.standby
        if standby is None or standby.state != CAPTURING:
            return
        await asyncio.sleep(self._throttle_pause_s)

    # -- main-thread API (sync -> async bridge) --------------------------------

    def request_capture(self, timeout_s: Optional[float] = None) -> bool:
        """Ask for audio; True once a first frame lands, clearing intent on failure."""
        standby = self.standby
        if standby is None:
            return False

        async def _req() -> bool:
            self._capture_req_gen += 1
            gen = self._capture_req_gen
            ok = False
            try:
                ok = await standby.request_capture()
                return ok
            finally:
                if not ok and self._capture_req_gen == gen:
                    standby.clear_capture_intent()

        return bool(self._call(_req(), "request_capture", timeout_s, default=False))

    def stop_capture(self, timeout_s: Optional[float] = None) -> None:
        standby = self.standby
        if standby is None:
            return

        async def _stop() -> None:
            self._capture_req_gen += 1
            await standby.stop_capture()

        self._call(_stop(), "stop_capture", timeout_s, default=None)

    def set_frame_sink(self, sink) -> None:
        """Install the audio sink. Deliberately NOT bridged: it is one attribute write,
        the notify callback reads it per frame, and routing it through the loop would add
        a bounded wait to the hot path of starting a segment for no safety gain."""
        standby = self.standby
        if standby is not None:
            standby.set_frame_sink(sink)

    def bind_capture(self, segment_id: int, nonce: str) -> None:
        """Record which segment (and failover nonce) the live link is currently carrying,
        so a drop can be reported with an identity failover will accept."""
        self._binding = LinkDeath(segment_id=int(segment_id), nonce=str(nonce))

    def clear_capture_binding(self) -> None:
        """Capture ended normally. Clearing this is what stops a LATER, ordinary
        disconnect from being reported as the death of a capture that already ended."""
        self._binding = None

    def sync_now(self, *, wake_reconnect: bool = False) -> bool:
        """Start a drain (or wake standby reconnect when away). True iff DISPATCHED.

        DELIBERATELY NOT BRIDGED THROUGH ``_call``: a real drain takes minutes and the 8 s
        tick bound would cancel it before ``_finish_idle`` / ``record_drain_success``. The
        return value means DISPATCH, not completion; callers must not log True as "drained"
        (see ``DeviceCaptureController.sync_now``). When ``wake_reconnect`` is True and no
        link is live, wakes standby's backoff sleep instead of recording a no-device error."""
        orchestrator = self.orchestrator
        loop = self._loop
        if orchestrator is None or loop is None:
            return False
        if wake_reconnect:
            def _wake_or_drain() -> None:
                standby = self.standby
                if standby is not None and not standby.connected:
                    standby.wake_reconnect()
                    return
                self._spawn(orchestrator.manual_drain(), "sync_now")

            try:
                loop.call_soon_threadsafe(_wake_or_drain)
            except RuntimeError as e:  # loop closed between the check and the call
                log.warning("sync_now not dispatched (runtime loop is gone): %s", e)
                return False
            return True
        coro = orchestrator.manual_drain()
        try:
            loop.call_soon_threadsafe(lambda: self._spawn(coro, "sync_now"))
        except RuntimeError as e:  # loop closed between the check and the call
            coro.close()
            log.warning("sync_now not dispatched (runtime loop is gone): %s", e)
            return False
        return True

    def sync_cancel(self) -> None:
        """Request cancellation of an in-flight drain. Synchronous by nature (it sets a
        flag the drain loop reads), so it needs no bridge."""
        orchestrator = self.orchestrator
        if orchestrator is not None:
            orchestrator.request_cancel()

    def empty_pendant(self, payload) -> Optional[str]:
        """Hand a confirmed Empty pendant run to the runtime loop. None if it started, else
        the reason code it was refused with.

        Like ``sync_now``, the run is spawned on the loop and is not bridged through
        ``_call``: it takes minutes and the tick's bound must never cancel it. What is
        waited for is only the orchestrator's answer, which it gives synchronously with no
        await. If that wait times out (a wedged loop), the request is withdrawn before it
        can run (the future is cancelled), so a loop that wakes late cannot start a run the
        bus has already recorded as failed; once the check is running it cannot be
        withdrawn, and its answer is microseconds away.
        """
        orchestrator, loop = self.orchestrator, self._loop
        if orchestrator is None or loop is None:
            return "not_connected"
        answer: concurrent.futures.Future = concurrent.futures.Future()

        def decide() -> None:
            if not answer.set_running_or_notify_cancel():
                return
            try:
                answer.set_result(orchestrator.request_empty(payload))
            except BaseException as exc:  # noqa: BLE001 - handed to the waiting thread
                answer.set_exception(exc)

        try:
            loop.call_soon_threadsafe(decide)
        except RuntimeError:              # the loop closed between the check and the call
            return "not_connected"
        try:
            return answer.result(self._call_timeout_s)
        except concurrent.futures.TimeoutError:
            if answer.cancel():
                log.error("empty_pendant: the runtime loop did not answer within %.1fs; the "
                          "request is withdrawn and nothing was sent", self._call_timeout_s)
                return "runtime_unresponsive"
            return answer.result()

    def empty_pendant_cancel(self) -> None:
        """Ask the Empty pendant run to stop after the delete in flight."""
        orchestrator, loop = self.orchestrator, self._loop
        if orchestrator is None or loop is None:
            return
        try:
            loop.call_soon_threadsafe(orchestrator.request_empty_cancel)
        except RuntimeError:
            pass

    def buzz(self, kind: str, timeout_s: Optional[float] = None) -> None:
        """Fire a haptic ack. Fire-and-forget from the tick's point of view: the buzz is
        feedback, so waiting on it would let a slow write pace the supervisor loop."""
        method = {
            "started": self._haptics.capture_started,
            "stopped": self._haptics.capture_stopped,
            "marker": self._haptics.marker_ack,
        }.get(kind)
        if method is None:
            raise ValueError(f"unknown haptic kind {kind!r}")
        loop = self._loop
        if loop is None:
            return
        loop.call_soon_threadsafe(lambda: self._spawn(method(), f"buzz:{kind}"))

    # -- runtime -> main thread ------------------------------------------------

    def drain_events(self) -> list:
        """Every runtime event since the last tick, IN THE ORDER THEY HAPPENED.

        Taps and link deaths share ONE queue precisely so this ordering is structural
        rather than conventional. They used to be two queues drained separately, with
        all deaths handled before any tap, which destroyed the relative order of events
        the BLE thread observed a millisecond apart. The consequence is not academic: a
        double tap that arrived BEFORE its link died is a request to STOP the capture
        that was still live at the time, but replayed after the death it reads as a
        request to START a new one. One queue makes that reordering unrepresentable.

        Called on the main thread; the producers are the BLE thread.
        """
        return self._drain(self._events)

    @staticmethod
    def _drain(q: "queue.Queue") -> list:
        items = []
        while True:
            try:
                items.append(q.get_nowait())
            except queue.Empty:
                return items

    # -- internals -------------------------------------------------------------

    def _spawn(self, coro, what: str) -> None:
        """Schedule work on the runtime loop from the runtime thread itself."""
        loop = self._loop
        if loop is None:
            coro.close()
            return
        self._track(loop.create_task(self._supervise(coro, what), name=what))

    def _track(self, task) -> None:
        """Hold a strong reference until the task finishes.

        Two reasons, both real: asyncio only holds WEAK references to running tasks, so an
        untracked task can be garbage-collected mid-flight, and shutdown needs the handle
        to cancel it."""
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _call(self, coro, what: str, timeout_s: Optional[float], default):
        """Run ``coro`` on the runtime loop from the MAIN thread and wait, bounded.

        Returns ``default`` on timeout or error. The bound is the whole point: the
        supervisor tick is the only thing that dispatches commands, sweeps idle sessions
        and expires failover offers, so a tick blocked on a wedged GATT op stops all
        three. A timed-out call also leaves the coroutine running rather than cancelling
        it, matching the standby manager's own hard-bound discipline: cancellation of BLE
        work is cooperative and may never complete, so ownership is released on time and
        the abandoned op is left to finish or not on its own."""
        loop = self._loop
        if loop is None:
            coro.close()
            return default
        timeout = self._call_timeout_s if timeout_s is None else timeout_s
        # Capture the underlying asyncio task so an abandoned call stays ACCOUNTABLE. A
        # bare run_coroutine_threadsafe hands back only a concurrent Future, whose
        # cancel() does nothing once the work is running -- so a timed-out call would sit
        # pending until loop.close() destroyed it and asyncio printed an unattributed
        # "Task was destroyed but it is pending!". Holding the task means shutdown can
        # cancel it and, if it resists, name it.
        holder: dict = {}

        async def _runner():
            task = asyncio.current_task()
            # Name it, so the shutdown report says WHICH bridged call refused to cancel
            # rather than printing an opaque "Task-207".
            task.set_name(f"bridged:{what}")
            holder["task"] = task
            return await coro

        try:
            future = asyncio.run_coroutine_threadsafe(_runner(), loop)
        except RuntimeError as e:  # loop closed between the check and the call
            log.warning("%s not scheduled (runtime loop is gone): %s", what, e)
            return default
        try:
            return future.result(timeout)
        except TimeoutError:
            log.error("%s exceeded %.1fs on the device runtime; abandoning the call so "
                      "the supervisor tick keeps running", what, timeout)
            # Abandon, but do NOT wait for the cancellation to land: cancelling BLE work
            # is cooperative and may never complete, which is the same reason standby
            # detaches rather than awaits. Tracking it is what turns a silent leak into a
            # named line at shutdown.
            task = holder.get("task")
            if task is not None:
                loop.call_soon_threadsafe(task.cancel)
                self._track(task)
            return default
        except Exception as e:  # noqa: BLE001 - a BLE failure is not a tick failure
            log.warning("%s raised on the device runtime: %s: %s", what, type(e).__name__, e)
            return default

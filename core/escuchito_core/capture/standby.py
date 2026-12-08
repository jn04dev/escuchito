"""Standby-link manager (plan task 58, FR-55).

The standby manager keeps the Omi BLE link UP even when nothing is being captured,
so that when the user (or voice detection) asks to record, capture starts against an
already-live link instead of paying a cold scan+connect+prime every time. It owns a
small presence state machine, a bounded-backoff reconnect loop, a periodic vitals
poll, an RTC-delta reading at each connect, and -- the load-bearing safety piece --
a FIRST-FRAME WATCHDOG that refuses to call capture "live" until a real audio frame
has actually been observed on the link.

Relationship to the rest of capture. This layer sits ABOVE the raw BLE plumbing and,
since the Slice B ownership ruling (2026-07-27), it is the SOLE OWNER of the one BLE
client for the whole daemon lifetime in range. Production wires ``omi_link.BleakOmiLink``
into the ``BleLink`` seam below; the drain orchestrator, the button listener and the
haptics writer are RIDERS that receive that live client through the announce hooks
(``on_client_announced`` / ``on_client_lost``). ``OmiBleSource.events()`` is retired from
the production path -- the handoff model this docstring used to describe cannot work,
because the CV1 stops advertising while connected and every handoff gap is both an audio
hole and a flash-write window. To keep this module fully unit-testable with no bleak
import, the manager only ever drives the thin injected ``BleLink`` Protocol: production
wires a bleak-backed adapter into it; tests inject a deterministic fake. This mirrors how
``supervisor`` keeps its ``CaptureController`` behind a Protocol and how V1's
SyncOrchestrator took its StorageSync/rtc seams injectable.

TWO ADDITIVE SEAMS support that ownership without touching the FSM:
  - ``frame_sink``: the per-attempt audio notify callback forwards every payload to a
    sink the capture controller swaps per segment. The manager itself still only cares
    that A frame arrived (the watchdog); where the bytes go is not its business.
  - ``on_client_announced`` / ``on_client_lost``: fired EXACTLY ONCE per connection so a
    rider can wire itself up and tear itself down. The announce carries the ``BleLink``,
    not a raw client, so this module stays free of bleak knowledge; the device runtime
    resolves the underlying handle.

PRESENCE FSM (four states, meta key ``standby.presence``):
    out_of_range  -- no connectable device (initial state, and after any disconnect
                     or a failed connect attempt). The reconnect loop backs off here.
    connecting    -- a connect attempt is in flight (scan + GATT connect).
    standby       -- connected, link held, audio NOT subscribed (warm, not recording).
    capturing     -- connected AND at least one real audio frame has been observed
                     since the audio subscribe (see the first-frame watchdog).

    Legal transitions:
        out_of_range -> connecting            (a connect attempt begins)
        connecting   -> standby               (connect succeeds; capture not (yet) wanted)
        connecting   -> out_of_range          (connect fails/out of range -> backoff)
        standby      -> capturing             (audio subscribe yields a first frame)
        standby      -> out_of_range          (disconnect / range loss)
        capturing    -> standby               (capture stopped; link stays up)
        capturing    -> out_of_range          (disconnect / range loss)
        (standby|capturing) -> out_of_range   (first-frame watchdog forces a reconnect)

    ``capturing`` is entered ONLY from ``standby`` and ONLY once a frame is seen; a
    subscribe that never yields a frame NEVER reaches ``capturing`` (see below).

BACKOFF. Reconnect uses bounded exponential backoff: 1 s, 2, 4, 8, 16, 32, then
capped at 60 s, resetting to 1 s on any successful connect. Every failed attempt is
followed by exactly one interruptible sleep (``_sleep`` waits on the stop event with
a timeout), so the loop never busy-spins and ``stop()`` cancels a pending backoff
immediately.

DEFAULT-ON with a connect-on-demand fallback (``standby_enabled``):
    - ON (default): the manager proactively holds the link warm even with no capture
      request; ``stop_capture`` returns to ``standby`` and keeps the link.
    - OFF (connect-on-demand): the manager stays disconnected until capture is
      actually requested; on ``request_capture`` it connects, and when capture ends
      it drops the link again.

RTC-DELTA. On each connect the device RTC (u32 LE epoch, per the Omi CV1 protocol,
verified in V1 device_sync/rtc.py) is read and the host-vs-device offset recorded to
``meta`` (``standby.rtc_delta_s``). Unlike V1's ensure_rtc this does NOT write the
device clock (that is the sync path's CON-4 mutation); standby only RECORDS the delta
so downstream timestamping can correct for a drifted device clock.

FIRST-FRAME WATCHDOG (added requirement, routed from the 2026-07-20 Codex flip, risk
12). A warm audio resubscribe can succeed at the GATT layer -- ``start_notify``
returns, the client believes it is subscribed -- while NO frame ever flows (a wedged
characteristic, a half-open link). Without a check the manager would declare itself
``capturing`` and silently record nothing: silent recording loss. So after
subscribing to the audio characteristic the manager AWAITS the first frame with a
timeout. On timeout it: clears the subscribed state, stops notifications, emits a
``standby_first_frame_timeout`` failure event, and forces a reconnect (tears the link
down so the backoff loop rebuilds it). Only when a real frame arrives within the
timeout is ``capturing`` entered.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Protocol

from . import protocol, standby_telemetry
from ._log import get
from .device_meta import M_BATTERY_UPDATED_AT  # noqa: F401 - re-exported for test callers
from .standby_telemetry import (  # noqa: F401 - re-exported for standby.* callers/tests
    BATTERY_CHAR,
    M_BATTERY as _M_BATTERY,
    M_DEVICE_RTC as _M_DEVICE_RTC,
    M_LAST_CONNECT as _M_LAST_CONNECT,
    M_RSSI as _M_RSSI,
    M_RTC_DELTA as _M_RTC_DELTA,
    M_RTC_VALID as _M_RTC_VALID,
    M_STATUS as _M_STATUS,
    M_VITALS as _M_VITALS,
    M_VITALS_AT as _M_VITALS_AT,
    RTC_MIN_EPOCH,
    RTC_READ_CHAR,
)

log = get("capture.standby")

# -- Presence FSM states (also the values written to meta 'standby.presence') --
OUT_OF_RANGE = "out_of_range"
CONNECTING = "connecting"
STANDBY = "standby"
CAPTURING = "capturing"

# meta keys (all namespaced under 'standby.')
_M_PRESENCE = "standby.presence"
_M_ENABLED = "standby.enabled"
_M_LAST_DISCONNECT = "standby.last_disconnect_at"
_M_DETACHED_BLE = "standby.detached_ble_ops"

# Retained-detached-op count past which the condition is escalated to ERROR.
# THIS IS AN ALARM, NOT A LIMIT: see _retain_detached_ble_task for why past-threshold
# tasks stay retained (contrast asr._probe_process.MAX_ABANDONED_LAUNCHES, a hard cap).
DETACHED_BLE_TASKS_ALARM_THRESHOLD = 16

# event kinds written to the events table (no CHECK constraint on kind in schema).
_E_PRESENCE = "presence_changed"
_E_FIRST_FRAME_TIMEOUT = "standby_first_frame_timeout"


class BleLink(Protocol):
    """The thin BLE seam the standby manager drives. A production adapter wraps a
    bleak scan + BleakClient; tests inject a deterministic fake. Kept minimal and
    injectable so the whole presence/backoff/watchdog policy is unit-testable with no
    Bluetooth stack present (the same seam discipline supervisor.CaptureController
    and V1 SyncOrchestrator use).

    ``on_disconnect`` is an optional attribute the manager assigns before connect; the
    adapter invokes it (no args) on a spontaneous link drop so the hold loop can react.
    """

    on_disconnect: Optional[Callable[[], None]]
    audio_char: Optional[str]
    rtc_read_char: Optional[str]

    async def connect(self) -> bool:
        """Scan + connect. True if the device was in range and the link is up; False
        if out of range or the attempt failed (the manager then backs off)."""

    async def disconnect(self) -> None: ...
    async def start_notify(self, char: str, callback: Callable[[str, bytes], None]) -> None: ...
    async def stop_notify(self, char: str) -> None: ...
    async def read_gatt_char(self, char: str) -> bytes: ...
    async def read_rssi(self) -> Optional[int]: ...
    async def read_status(self) -> Optional[str]: ...


LinkFactory = Callable[[], BleLink]
NowFn = Callable[[], float]
# One raw audio notification payload (counter + fragment index + Opus bytes, still
# unassembled). The manager does not interpret it; the capture controller's sink runs it
# through FrameAssembler and the decoder.
FrameSink = Callable[[bytes], None]


class StandbyManager:
    def __init__(
        self,
        conn,
        link_factory: LinkFactory,
        *,
        standby_enabled: bool = True,
        first_frame_timeout_s: float = 5.0,
        reconnect_initial_s: float = 1.0,
        reconnect_max_s: float = 60.0,
        reconnect_seen_max_s: float = 8.0,
        vitals_interval_s: float = 60.0,
        ble_op_timeout_s: float = 5.0,
        now_fn: NowFn | None = None,
        frame_sink: FrameSink | None = None,
        on_client_announced: Callable[[Any], None] | None = None,
        on_client_lost: Callable[[], None] | None = None,
    ) -> None:
        self._conn = conn
        self._link_factory = link_factory
        # Where audio payloads go. Swapped per capture segment via set_frame_sink; None
        # between segments, which is the normal state (a warm standby link with no
        # capture still delivers frames to the watchdog, they simply go nowhere else).
        self._frame_sink: FrameSink | None = frame_sink
        self._on_client_announced = on_client_announced
        self._on_client_lost = on_client_lost
        # Guards the exactly-once [announce, lost] pairing across every teardown path.
        self._client_announced = False
        self.standby_enabled = standby_enabled
        self.first_frame_timeout_s = first_frame_timeout_s
        self.reconnect_initial_s = reconnect_initial_s
        self.reconnect_max_s = reconnect_max_s
        self.reconnect_seen_max_s = reconnect_seen_max_s
        self.vitals_interval_s = vitals_interval_s
        # Hard upper bound on any SINGLE ownership-changing BLE call (start_notify /
        # stop_notify / disconnect) made while holding _subscribe_lock. A wedged GATT op
        # would otherwise hold the lock forever and stall every newer capture request behind
        # it. At the bound the op is cancelled but NOT awaited further: cancellation-resistant
        # work remains detached on the abandoned client, so ownership is released on time.
        # Sized in the same seconds magnitude as first_frame_timeout_s: a healthy
        # start/stop/disconnect completes in well under 1s, so 5s is a generous "genuinely
        # wedged" threshold, not a normal-path wait.
        self.ble_op_timeout_s = ble_op_timeout_s
        self._now_fn: NowFn = now_fn if now_fn is not None else _default_now

        self._state = OUT_OF_RANGE
        self._link: BleLink | None = None
        self._audio_subscribed = False
        self._capture_requested = False
        self._connecting = False  # guards against two concurrent _attempt_connect calls
        self._connecting_link: BleLink | None = None
        self._backoff = reconnect_initial_s
        self._last_attempt_saw_device = False
        self._in_backoff_sleep = False

        # asyncio.Event objects are safe to construct without a running loop.
        self._stopped_evt = asyncio.Event()
        self._wake = asyncio.Event()            # nudges the hold loop out of an idle wait
        self._disconnected = asyncio.Event()    # set on a spontaneous link drop
        self._first_frame = asyncio.Event()     # set by the audio notify callback
        self._connect_done = asyncio.Event()    # clear while _attempt_connect is in flight
        self._connect_done.set()
        self._intent_cleared = asyncio.Event()  # set when capture intent is withdrawn
        self._reconnect_now = asyncio.Event()   # wakes _sleep_backoff only (never _sleep)

        # Each audio-subscribe attempt gets a monotonic GENERATION plus a per-attempt
        # cancellation token. stop_capture() / _teardown_link() / _force_reconnect() bump
        # the generation and set the token, which INVALIDATES any in-flight first-frame
        # watchdog: a late (already-queued) audio callback then can no longer resurrect
        # CAPTURING after capture intent has been cleared and the link stopped/torn down.
        self._subscribe_gen = 0
        self._subscribe_cancel = asyncio.Event()
        # start_notify and stop_notify mutate one global characteristic subscription.
        # Hold this lock across each ownership handoff so a stale generation's cleanup
        # must finish before a newer generation can install its callback. Every BLE await
        # taken under this lock is bounded by ble_op_timeout_s (see _bounded_ble): a wedged
        # cleanup can no longer hold the lock -- or stall newer captures -- indefinitely; on
        # timeout the wedged link is abandoned (fresh reconnect), never torn down by an older
        # generation, so the newer-generation-wins guarantee holds.
        self._subscribe_lock = asyncio.Lock()
        # Timed-out BLE tasks are deliberately detached because asyncio cancellation is
        # cooperative. Retain them until completion and consume late exceptions, but never
        # await them from subscription ownership or shutdown: they belong to abandoned links.
        self._detached_ble_tasks: set[asyncio.Future[Any]] = set()

        # Publish the starting presence + preference so a reader (UI/meta scan) has a
        # value before the first connect attempt.
        self._set_meta(_M_PRESENCE, self._state)
        self._set_meta(_M_ENABLED, "1" if self.standby_enabled else "0")

    # -- observable state ------------------------------------------------------

    @property
    def state(self) -> str:
        return self._state

    @property
    def connected(self) -> bool:
        return self._link is not None

    @property
    def audio_subscribed(self) -> bool:
        return self._audio_subscribed

    def set_frame_sink(self, sink: FrameSink | None) -> None:
        """Install (or clear) the sink audio payloads are forwarded to.

        Called by the capture controller when a segment opens, rotates, or closes. It is
        deliberately a plain attribute write with no lock: the notify callback reads the
        attribute once per frame, so a swap takes effect on the next frame and can never
        tear (a single reference assignment is atomic under the GIL). Frames that arrive
        between the subscribe and the sink being installed are DROPPED by design -- they
        predate the segment they would belong to."""
        self._frame_sink = sink

    def _should_hold_link(self) -> bool:
        """The link should be held up whenever standby is ON, or whenever a capture is
        requested (the connect-on-demand path). When neither holds, the manager stays
        disconnected and the hold loop idles."""
        return self.standby_enabled or self._capture_requested

    # -- meta / events ---------------------------------------------------------

    def _set_meta(self, key: str, value: str) -> None:
        # The store is opened in autocommit (isolation_level=None), so this self-commits;
        # no explicit commit, matching sessions.py's reliance on autocommit.
        self._conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def _emit_event(self, kind: str, payload: dict) -> None:
        self._conn.execute(
            "INSERT INTO events (kind, payload, created_at) VALUES (?, ?, ?)",
            (kind, json.dumps(payload), self._iso()),
        )

    def _iso(self) -> str:
        return datetime.fromtimestamp(self._now_fn(), tz=timezone.utc).isoformat()

    def _set_state(self, new: str) -> None:
        """Single funnel for every presence transition: updates the in-memory state,
        the ``standby.presence`` meta key, and emits a ``presence_changed`` event. A
        no-op self-transition writes nothing (no spurious event)."""
        old = self._state
        if new == old:
            return
        self._state = new
        self._set_meta(_M_PRESENCE, new)
        self._emit_event(_E_PRESENCE, {"from": old, "to": new})
        log.info("presence %s -> %s", old, new)

    # -- connection lifecycle --------------------------------------------------

    async def _attempt_connect(self) -> bool:
        """One connect attempt. CONNECTING -> STANDBY on success (then, if capture is
        wanted, the audio subscribe + watchdog); CONNECTING -> OUT_OF_RANGE on failure.

        Returns True only when the link is up AND (capture not wanted, or the
        first-frame watchdog passed). Returns False on a failed connect OR when the
        watchdog tore the link back down -- in both cases the caller (the hold loop)
        applies backoff and retries, so a wedged-audio link is treated exactly like an
        out-of-range one: back off and rebuild.

        CONCURRENCY GUARD. Only one connect may ever be in flight. In connect-on-demand
        mode ``request_capture`` connects inline AND wakes ``run()``, which would other-
        wise also connect -- two link_factory() calls, a leaked link, a corrupted FSM.
        The ``_connecting`` flag (set synchronously before the first await) makes any
        second, concurrent attempt an immediate no-op, so exactly one connect runs."""
        if self._connecting:
            # Another attempt is already in flight; a second concurrent connect would
            # leak a link and corrupt the FSM. No-op, and let the in-flight one own it.
            return False
        self._connecting = True
        self._connect_done.clear()
        self._last_attempt_saw_device = False
        try:
            self._set_state(CONNECTING)
            # Create the fresh _disconnected event BEFORE arming on_disconnect / connecting,
            # so a real (threaded) disconnected_callback that fires during connect() sets
            # the event we will actually wait on, rather than one we then overwrite (a lost
            # disconnect signal that would leave run() holding a dead link).
            self._disconnected = asyncio.Event()
            disconnected_evt = self._disconnected
            link = self._link_factory()
            self._connecting_link = link
            try:
                # Bind the callback to the exact client + event that registered it. A BLE
                # backend may deliver this callback after the client was superseded; that late
                # event must not signal whichever newer link happens to be current then.
                link.on_disconnect = (
                    lambda _link=link, _evt=disconnected_evt:
                    self._on_link_dropped(_link, _evt)
                )
            except Exception:  # a Protocol impl that does not allow the attr; non-fatal
                pass
            try:
                ok = await link.connect()
            except Exception as e:  # noqa: BLE001 - any connect error is a failed attempt
                log.warning("connect raised: %s: %s", type(e).__name__, e)
                ok = False
            if not ok:
                self._last_attempt_saw_device = (
                    bool(getattr(link, "saw_device", False))
                    and not bool(getattr(link, "unsupported_codec", False))
                )
                self._set_state(OUT_OF_RANGE)
                return False

            self._link = link
            self._audio_subscribed = False
            if self._stopped_evt.is_set() or not self._should_hold_link():
                await self._teardown_link("connect_cancelled")
                return False
            await self._record_connect(link)
            if self._link is not link:
                return False
            self._set_state(STANDBY)

            if self._capture_requested:
                got_frame = await self._subscribe_audio_watchdog()
                if not got_frame:
                    if (self._link is link and self.standby_enabled
                            and not self._stopped_evt.is_set()):
                        self._backoff = self.reconnect_initial_s
                        self._announce_client(link)
                        if self._in_backoff_sleep:
                            self._reconnect_now.set()
                        else:
                            self._reconnect_now.clear()
                        return True
                    return False

            # Announce riders only after RTC delta and audio priming settle (V1 B2, FR-57).
            self._backoff = self.reconnect_initial_s
            self._announce_client(link)
            if self._in_backoff_sleep:
                self._reconnect_now.set()
            else:
                self._reconnect_now.clear()
            return True
        finally:
            self._connecting_link = None
            self._connecting = False
            self._connect_done.set()
            if self._link is None and self._state == CONNECTING:
                self._set_state(OUT_OF_RANGE)

    async def _record_connect(self, link: BleLink) -> None:
        """Stamp last_connect_at and record the RTC delta (never blocks connect)."""
        await standby_telemetry.record_connect_telemetry(
            link,
            now_fn=self._now_fn,
            iso_fn=self._iso,
            set_meta=self._set_meta,
        )

    def _announce_client(self, link: BleLink) -> None:
        """Hand the settled link to the riders, exactly once per connection.

        Paired with ``_announce_client_lost`` by ``_client_announced``, so every teardown
        path (clean disconnect, wedged-link abandonment, manager stop) retires exactly the
        announcements it made. A rider that never hears ``lost`` keeps a reference to a
        dead client and every drain it attempts fails on a closed handle; one that hears
        ``lost`` without an ``announce`` tears down state it never built."""
        if self._on_client_announced is None or self._client_announced:
            return
        self._client_announced = True
        try:
            self._on_client_announced(link)
        except Exception as e:  # noqa: BLE001 - a rider must never break the link loop
            log.warning("on_client_announced raised: %s: %s", type(e).__name__, e)

    def _announce_client_lost(self) -> None:
        """Retire the announced link. Idempotent, and a no-op if nothing was announced."""
        if not self._client_announced:
            return
        self._client_announced = False
        if self._on_client_lost is None:
            return
        try:
            self._on_client_lost()
        except Exception as e:  # noqa: BLE001 - a rider must never break the teardown path
            log.warning("on_client_lost raised: %s: %s", type(e).__name__, e)

    def _on_link_dropped(self, link: BleLink, disconnected_evt: asyncio.Event) -> None:
        """Handle a spontaneous drop only for the client that registered this callback.

        Backends may deliver a disconnect late, after ``link`` has been abandoned and a
        replacement has become healthy. The captured client identity prevents that stale
        callback from setting the replacement's event and tearing its subscription down. A
        callback during ``connect()`` remains valid through ``_connecting_link`` so the
        existing no-lost-connect-time-disconnect guarantee is preserved.
        """
        if self._link is not link and self._connecting_link is not link:
            log.info("ignoring disconnect from superseded link")
            return
        disconnected_evt.set()
        self._wake.set()

    async def _teardown_link(self, reason: str) -> None:
        """Drop the current link and return to OUT_OF_RANGE. Idempotent: a no-op if
        there is no live link. Stamps last_disconnect_at and clears the audio
        subscription so a later connect comes up clean."""
        link = self._link
        self._link = None
        self._audio_subscribed = False
        # Invalidate any in-flight first-frame watchdog: this link is gone, so a straggler
        # frame must not promote the (now dead) subscribe to CAPTURING.
        self._invalidate_subscription()
        # Retire the link with the riders BEFORE the disconnect await: a rider holding a
        # client it believes is live would otherwise keep issuing GATT ops against a
        # handle we are in the middle of closing.
        self._announce_client_lost()
        if link is not None:
            try:
                # Bounded: _teardown_link runs under _subscribe_lock on the watchdog path
                # (via _force_reconnect), so a wedged disconnect here would hold the lock too.
                # The link is already dereferenced above, so a timeout simply abandons it.
                completed = await self._bounded_ble(link.disconnect(), f"disconnect ({reason})")
                if not completed:
                    log.warning("disconnect during teardown (%s) timed out; link abandoned",
                                reason)
            except Exception as e:  # noqa: BLE001 - teardown must not raise
                log.warning("disconnect during teardown (%s) raised: %s: %s",
                            reason, type(e).__name__, e)
        self._set_meta(_M_LAST_DISCONNECT, self._iso())
        self._set_state(OUT_OF_RANGE)

    # -- audio subscribe + first-frame watchdog --------------------------------

    def _invalidate_subscription(self) -> None:
        """Invalidate any in-flight first-frame watchdog. Bumping the generation makes the
        watchdog's success path fail its ``same generation`` check, so a late (already
        queued) audio callback can no longer promote a stopped/torn-down subscribe to
        CAPTURING; setting the cancel token wakes a parked watchdog so it unwinds promptly
        instead of holding for the full first_frame_timeout_s. Called by stop_capture(),
        _teardown_link(), and (transitively, via _teardown_link) _force_reconnect()."""
        self._subscribe_gen += 1
        self._subscribe_cancel.set()

    async def _bounded_ble(self, coro, what: str) -> bool:
        """Await ONE ownership-changing BLE op (start_notify / stop_notify / disconnect) under
        a hard ``ble_op_timeout_s`` ownership bound. Returns True if it completed, False if it
        timed out. Unlike ``asyncio.wait_for``, this does NOT wait for cooperative cancellation
        to finish: a task that catches ``CancelledError`` is retained as detached work, while
        the caller abandons its client and releases ``_subscribe_lock``. Non-timeout exceptions
        propagate so callers keep their existing failed-op handling."""
        task = asyncio.ensure_future(coro)
        try:
            done, _pending = await asyncio.wait({task}, timeout=self.ble_op_timeout_s)
        except asyncio.CancelledError:
            # The ownership holder itself was cancelled. Do not orphan the BLE task or wait
            # for it cooperatively; it must not extend the lock lifetime either.
            task.cancel()
            self._retain_detached_ble_task(task, what)
            raise
        if task in done:
            await task  # propagate the BLE operation's own exception to the existing caller
            return True
        task.cancel()
        self._retain_detached_ble_task(task, what)
        log.warning("BLE op %s exceeded %.3fs; abandoning link", what, self.ble_op_timeout_s)
        return False

    def _retain_detached_ble_task(self, task: asyncio.Future[Any], what: str) -> None:
        """Retain cancellation-resistant BLE tasks until done, counting and alarming past
        ``DETACHED_BLE_TASKS_ALARM_THRESHOLD`` without raising on the teardown path."""
        self._detached_ble_tasks.add(task)
        self._publish_detached_ble_count()
        count = len(self._detached_ble_tasks)
        if count > DETACHED_BLE_TASKS_ALARM_THRESHOLD:
            log.error(
                "detached BLE ops (%d) exceeded alarm threshold %d after %s; the adapter "
                "is not completing ownership-changing operations and the link is wedged",
                count, DETACHED_BLE_TASKS_ALARM_THRESHOLD, what,
            )

        def _finished(done: asyncio.Future[Any]) -> None:
            self._detached_ble_tasks.discard(done)
            self._publish_detached_ble_count()
            if done.cancelled():
                return
            try:
                done.result()
            except Exception as e:  # noqa: BLE001 - detached old-link work is best effort
                log.warning("detached BLE op %s raised: %s: %s",
                            what, type(e).__name__, e)

        task.add_done_callback(_finished)

    def _publish_detached_ble_count(self) -> None:
        """Surface the retained-detached-op count through the meta publish the UI already
        reads. Best-effort: this runs on teardown and shutdown paths where the store may
        already be closing, and losing an observability write must never mask the BLE
        fault it is reporting."""
        try:
            self._set_meta(_M_DETACHED_BLE, str(len(self._detached_ble_tasks)))
        except Exception:  # noqa: BLE001 - observability must not break teardown
            pass

    async def _abandon_wedged_link(self, link: BleLink, reason: str) -> None:
        """A BLE op on ``link`` wedged (timed out) while we held ``_subscribe_lock``. Drop the
        link WITHOUT awaiting it further and invalidate the current generation, so the lock is
        released promptly and a newer capture is never stalled behind the hang. Crucially this
        does NOT reopen finding #4: the wedged op is on THIS (now abandoned) link object, and the
        hold loop rebuilds a FRESH link via link_factory() -- a straggler op completing on the
        dead link can never disable the newer subscription (different link, different
        characteristic handle). If a newer teardown/generation has already taken ownership of the
        link (self._link is not this link), leave that newer state untouched and only invalidate;
        the wedged op is likewise isolated to the old link."""
        # This attempt is dead regardless; bump the generation so no straggler can resurrect it.
        self._invalidate_subscription()
        if self._link is not link:
            # A newer teardown/generation already owns link state. Nothing of ours to tear down;
            # the wedged op is isolated to the old link object and cannot reach the newer one.
            return
        # Abandon the wedged link. Do NOT await link.disconnect() -- it is the wedged link, and a
        # further await under the lock is exactly what we are avoiding. Drop the reference and let
        # the hold loop reconnect a fresh link under backoff.
        self._link = None
        self._audio_subscribed = False
        # This path bypasses _teardown_link entirely, so it owes the riders their own
        # ``lost``. Without it a wedged link is the ONE teardown that leaves riders holding
        # a dead client -- and a wedged link is precisely when they must stop using it.
        self._announce_client_lost()
        self._set_meta(_M_LAST_DISCONNECT, self._iso())
        self._set_state(OUT_OF_RANGE)
        self._disconnected.set()  # nudge the hold loop parked on this event
        self._wake.set()
        log.warning("abandoned wedged link (%s); hold loop will reconnect fresh", reason)

    async def _subscribe_audio_watchdog(self) -> bool:
        """Subscribe to AUDIO_CHAR and guard with the first-frame watchdog.

        CAPTURING is entered ONLY when a real frame arrives AND the attempt is still the
        current, intended, live one. On timeout: clear subscribed state, stop notify,
        emit ``standby_first_frame_timeout``, force reconnect, and return False.

        CONCURRENCY / late-first-frame resurrection: each attempt gets a generation and
        per-attempt event so a straggler callback from a torn-down generation cannot
        re-enter CAPTURING after stop_capture() or teardown."""
        # The device exposes one global notify subscription for this characteristic:
        # stop_notify has no generation/callback argument. Keep start_notify through its
        # post-start ownership check (and any compensating stale stop_notify) under one
        # lock, so a newer generation cannot subscribe until stale cleanup has completed.
        async with self._subscribe_lock:
            link = self._link
            if link is None or self._audio_subscribed:
                return False

            # Stamp this attempt with a fresh generation + cancellation token. A prior
            # invalidation's (set) token is replaced by this fresh unset one, so it does not
            # pre-cancel a legitimate new attempt.
            self._subscribe_gen += 1
            gen = self._subscribe_gen
            frame_evt = asyncio.Event()
            self._first_frame = frame_evt
            cancel_evt = asyncio.Event()
            self._subscribe_cancel = cancel_evt

            # Bind the callback to THIS attempt's event instance so a straggler notification
            # from a torn-down subscribe cannot set a newer attempt's live first-frame event.
            #
            # The payload is ALSO forwarded to the current frame sink (the capture
            # controller's segment writer). Two ordering rules matter here. The watchdog
            # event is set FIRST, so a sink that raises can never stop a real frame from
            # being recognised as a real frame -- otherwise a buggy writer would present
            # as a wedged characteristic and force pointless reconnects. And the sink is
            # read from the instance on EVERY notification rather than captured in this
            # closure, so a mid-attempt segment rotation swaps it without resubscribing.
            def _on_frame(_char: str, data: bytes, _evt: asyncio.Event = frame_evt) -> None:
                _evt.set()
                sink = self._frame_sink
                if sink is None:
                    return
                try:
                    sink(data)
                except Exception as e:  # noqa: BLE001 - a sink fault must not kill the link
                    log.warning("frame sink raised: %s: %s", type(e).__name__, e)

            audio_char = getattr(link, "audio_char", protocol.AUDIO_CHAR)
            if not audio_char:
                log.info("device link exposes no live audio characteristic")
                return False
            try:
                started = await self._bounded_ble(
                    link.start_notify(audio_char, _on_frame), "audio start_notify")
            except Exception as e:  # noqa: BLE001 - a failed subscribe is a failed attempt
                log.warning("audio start_notify failed: %s: %s", type(e).__name__, e)
                await self._force_reconnect("audio_subscribe_failed")
                return False
            if not started:
                # start_notify wedged past the bound. Abandon this link (do not await it) and
                # let the hold loop reconnect fresh; the lock is released as this returns.
                await self._abandon_wedged_link(link, "audio_subscribe_timeout")
                return False

            # STOP-DURING-SUBSCRIBE guard. Revalidate the INSTANT start_notify returns and
            # BEFORE touching the shared _audio_subscribed flag. A concurrent stop_capture()
            # / _teardown_link() / _force_reconnect() that ran WHILE start_notify was still
            # pending saw _audio_subscribed still False (the set below had not run yet), so it
            # did NOT call stop_notify -- it bumped the generation via _invalidate_subscription
            # (and, for stop_capture, cleared intent) instead. If we now UNCONDITIONALLY set
            # _audio_subscribed=True we strand a LIVE subscription (device still streaming)
            # with the manager in standby, and every future request_capture short-circuits on
            # the stale flag. So if this attempt was SUPERSEDED (generation bumped or the link
            # object moved -- both of which every stop/teardown path performs, and which also
            # coincide with the intent-clear), tear down the just-established subscription here
            # and leave the shared flag False, consistent with the torn-down state. The lock
            # keeps that cleanup atomic with respect to every newer start_notify.
            if not (self._subscribe_gen == gen and self._link is link):
                log.info(
                    "subscribe superseded during start_notify (gen=%d live_gen=%d "
                    "same_link=%s); tearing down the stale subscription",
                    gen, self._subscribe_gen, self._link is link,
                )
                stopped = True
                try:
                    stopped = await self._bounded_ble(
                        link.stop_notify(audio_char), "stale stop_notify")
                except Exception as e:  # noqa: BLE001 - best-effort teardown of a stale notify
                    log.warning("stop_notify on superseded subscribe raised: %s: %s",
                                type(e).__name__, e)
                if not stopped:
                    # The stale unsubscribe wedged while holding the lock -- the very deadlock
                    # this bound closes. Abandon the old link so the lock frees and newer
                    # captures proceed; the hung op is on this dead link, so it can never tear
                    # down a newer generation's subscription (finding #4 stays closed).
                    await self._abandon_wedged_link(link, "stale_stop_notify_timeout")
                return False
            self._audio_subscribed = True

        # Race the first-frame wait against the stop event AND this attempt's cancel token,
        # so stop() / stop_capture() / teardown all unblock this promptly instead of parking
        # here for up to first_frame_timeout_s (default 5s). asyncio.wait does not raise on
        # timeout: an empty done set means the timeout elapsed (the genuine watchdog case).
        frame_task = asyncio.ensure_future(frame_evt.wait())
        stopped_task = asyncio.ensure_future(self._stopped_evt.wait())
        cancel_task = asyncio.ensure_future(cancel_evt.wait())
        try:
            await asyncio.wait(
                {frame_task, stopped_task, cancel_task},
                timeout=self.first_frame_timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            frame_task.cancel()
            stopped_task.cancel()
            cancel_task.cancel()

        # Revalidate atomically (no await between here and the transition). still_current:
        # the same link object AND the same subscribe generation (a concurrent
        # stop_capture/teardown/_force_reconnect bumps the generation).
        still_current = self._subscribe_gen == gen and self._link is link

        # (1) Happy path: a real frame AND the attempt is still current, intended, and live.
        if (frame_evt.is_set() and still_current
                and self._capture_requested and self._audio_subscribed):
            self._set_state(CAPTURING)
            return True

        # (2) Full manager stop() interrupted the wait before a frame or a timeout. This is
        # a clean shutdown, not a wedged link: do not emit a watchdog-timeout event and do
        # not force a reconnect; just unwind and let stop()/run() wind the manager down.
        if self._stopped_evt.is_set():
            log.info("first-frame wait interrupted by stop()")
            return False

        # (3) Superseded by a concurrent stop_capture() / teardown / _force_reconnect:
        # intent was cleared, the subscription was dropped, or the generation/link moved on.
        # The stop path already drove the FSM to the correct non-capturing state (STANDBY if
        # the link is held warm, OUT_OF_RANGE if it was torn down). Unwind WITHOUT
        # resurrecting CAPTURING and WITHOUT a watchdog-timeout event: this is not a wedged
        # link. This is the late-first-frame resurrection guard.
        if not still_current or not self._capture_requested or not self._audio_subscribed:
            log.info(
                "first-frame attempt superseded (gen=%d current=%s intended=%s live=%s)",
                gen, still_current, self._capture_requested, self._audio_subscribed,
            )
            return False

        # (4) WATCHDOG FIRED: subscribed, still current + intended, but no frame within the
        # timeout. A warm resubscribe that never streams is silent recording loss; refuse to
        # call it capturing, and force a reconnect to rebuild the link.
        log.warning("first-frame watchdog fired after %.3fs; forcing reconnect",
                    self.first_frame_timeout_s)
        async with self._subscribe_lock:
            # A stop/teardown may have superseded this timeout while it waited for the
            # ownership lock. In that case its cleanup owns the characteristic already.
            if not (self._subscribe_gen == gen and self._link is link
                    and self._capture_requested and self._audio_subscribed):
                return False
            self._audio_subscribed = False
            stopped = True
            try:
                stopped = await self._bounded_ble(
                    link.stop_notify(audio_char), "watchdog stop_notify")
            except Exception as e:  # noqa: BLE001 - best-effort teardown of the notify
                log.warning("stop_notify after watchdog raised: %s: %s", type(e).__name__, e)
            self._emit_event(_E_FIRST_FRAME_TIMEOUT, {
                "timeout_s": self.first_frame_timeout_s,
                "reason": "no_first_frame",
            })
            if not stopped:
                # The unsubscribe wedged; abandon the link directly rather than await a further
                # (also unbounded) disconnect via _force_reconnect while holding the lock.
                await self._abandon_wedged_link(link, "watchdog_stop_notify_timeout")
            else:
                await self._force_reconnect("first_frame_watchdog")
        return False

    async def _force_reconnect(self, reason: str) -> None:
        """Tear the link down so the hold loop rebuilds it under backoff. Deliberately
        does NOT itself re-connect (which would recurse on a persistently wedged link);
        the run() loop owns the retry, exactly as it does for a plain failed connect."""
        log.info("forcing reconnect: %s", reason)
        await self._teardown_link(reason)
        self._disconnected.set()  # in case the hold loop is parked on this event
        self._wake.set()

    # -- capture intent (connect-on-demand + start/stop) -----------------------

    async def request_capture(self) -> bool:
        """Capture is wanted; waits for an in-flight connect instead of failing fast."""
        self._capture_requested = True
        self._intent_cleared.clear()
        self._wake.set()
        if self._connecting:
            await self._wait_in_flight_connect()
            if self._stopped_evt.is_set() or not self._capture_requested or self._link is None:
                return False
        if self._link is not None:
            if self._audio_subscribed:
                return self._state == CAPTURING
            return await self._subscribe_audio_watchdog()
        return (await self._attempt_connect()) and self._state == CAPTURING

    async def _wait_in_flight_connect(self) -> None:
        waiters = {
            asyncio.ensure_future(self._connect_done.wait()),
            asyncio.ensure_future(self._stopped_evt.wait()),
            asyncio.ensure_future(self._intent_cleared.wait()),
        }
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in waiters:
                if not task.done():
                    task.cancel()

    def clear_capture_intent(self) -> None:
        """Synchronously drop capture intent on link loss before run() reconnects."""
        self._capture_requested = False
        self._intent_cleared.set()
        self._invalidate_subscription()

    def wake_reconnect(self) -> None:
        """Interrupt any backoff sleep and retry connecting immediately."""
        self._backoff = self.reconnect_initial_s
        if self._link is None and self._should_hold_link():
            self._reconnect_now.set()
            self._wake.set()

    async def stop_capture(self) -> None:
        """Capture is no longer wanted. Unsubscribe audio and return to STANDBY. When
        standby is OFF (connect-on-demand), also drop the link entirely."""
        self._capture_requested = False
        self._intent_cleared.set()
        # Invalidate + wake any in-flight first-frame watchdog BEFORE stopping notifications,
        # so a late audio callback queued during this stop cannot resurrect CAPTURING.
        self._invalidate_subscription()
        if self._link is not None and self._audio_subscribed:
            async with self._subscribe_lock:
                link = self._link
                if link is not None and self._audio_subscribed:
                    # Publish the unsubscribe before its await: a newer request then takes
                    # the subscribe path and waits on this lock instead of short-circuiting
                    # as though the old subscription were still safely CAPTURING.
                    self._audio_subscribed = False
                    self._set_state(STANDBY)
                    stopped = True
                    audio_char = getattr(link, "audio_char", protocol.AUDIO_CHAR)
                    try:
                        stopped = await self._bounded_ble(
                            link.stop_notify(audio_char), "stop_capture stop_notify")
                    except Exception as e:  # noqa: BLE001 - unsubscribe must not raise
                        log.warning("stop_notify on stop_capture raised: %s: %s",
                                    type(e).__name__, e)
                    if not stopped:
                        # A wedged unsubscribe would hold the lock forever; abandon the link so
                        # the lock frees and a fresh reconnect can serve later captures.
                        await self._abandon_wedged_link(link, "stop_capture_stop_notify_timeout")
        if not self.standby_enabled and self._link is not None:
            await self._teardown_link("capture_ended_standby_off")
        self._wake.set()

    # -- vitals ----------------------------------------------------------------

    async def poll_vitals_once(self) -> Optional[dict]:
        """Read status / battery / RSSI off the live link and write them to meta."""
        return await standby_telemetry.poll_link_vitals(
            self._link,
            iso_fn=self._iso,
            set_meta=self._set_meta,
        )

    async def vitals_loop(self) -> None:
        """Poll vitals at ``vitals_interval_s`` while the manager runs. Interruptible via
        the same stop-aware ``_sleep`` as the reconnect backoff, so it never busy-spins
        and ``stop()`` ends it promptly."""
        while not self._stopped_evt.is_set():
            if self._link is not None:
                try:
                    await self.poll_vitals_once()
                except Exception as e:  # noqa: BLE001 - a vitals read must never kill the loop
                    log.warning("vitals poll raised: %s: %s", type(e).__name__, e)
            await self._sleep(self.vitals_interval_s)

    # -- the hold loop ---------------------------------------------------------

    async def run(self) -> None:
        """Supervised hold loop. Keeps the link up per ``_should_hold_link`` with
        bounded-exponential reconnect backoff, holding a live link until it drops or
        ``stop()`` is called. When standby is OFF and no capture is requested, it parks
        on the wake event instead of connecting (connect-on-demand)."""
        self._backoff = self.reconnect_initial_s
        prev_saw = False
        while not self._stopped_evt.is_set():
            if not self._should_hold_link():
                await self._wait_wake()
                continue
            if self._link is None:
                self._reconnect_now.clear()
                ok = await self._attempt_connect()
                if not ok:
                    if self._link is not None:
                        continue
                    if self._last_attempt_saw_device:
                        if not prev_saw:
                            self._backoff = self.reconnect_initial_s
                        seen_cap = min(self.reconnect_seen_max_s, self.reconnect_max_s)
                        self._backoff = min(self._backoff, seen_cap)
                    prev_saw = self._last_attempt_saw_device
                    self._in_backoff_sleep = True
                    try:
                        await self._sleep_backoff(self._backoff)
                    finally:
                        self._in_backoff_sleep = False
                    if self._reconnect_now.is_set():
                        self._reconnect_now.clear()
                        self._backoff = self.reconnect_initial_s
                        prev_saw = False
                        continue
                    cap = (min(self.reconnect_seen_max_s, self.reconnect_max_s)
                           if self._last_attempt_saw_device else self.reconnect_max_s)
                    self._backoff = min(self._backoff * 2, cap)
                    continue
                self._backoff = self.reconnect_initial_s
                prev_saw = False
            self._reconnect_now.clear()
            # Hold the live link until it drops or we are told to stop.
            await self._wait_disconnect_or_stop()
            if self._stopped_evt.is_set():
                break
            await self._teardown_link("ble_disconnect")

    async def stop(self) -> None:
        """Wind the manager down: unblock every wait (backoff sleep, idle park, hold)
        and let run()/vitals_loop() return.

        Also ACCOUNTS for still-pending detached BLE work. These tasks are deliberately
        not awaited -- they are cancellation-resistant by the premise that made them
        detached, so awaiting here would reintroduce exactly the shutdown hang the hard
        ownership bound exists to prevent. But leaving with pending tasks and saying
        nothing is what made a wedged adapter undiagnosable: the loop closed and asyncio
        emitted ``Task was destroyed but it is pending!`` with no attribution. Log the
        count and publish it, so the state is attributable to this manager."""
        self._stopped_evt.set()
        self._wake.set()
        self._disconnected.set()
        # run() breaks out of the hold loop on stop WITHOUT tearing a live link down, so
        # this is the only place a shutdown-with-live-link can retire the announcement.
        # Riders must stop issuing GATT ops when the manager stops managing the link, even
        # though the link itself is closed by whoever owns the loop.
        self._announce_client_lost()
        pending = len(self._detached_ble_tasks)
        if pending:
            log.warning(
                "stopping with %d detached BLE op(s) still pending; they are abandoned "
                "deliberately (not awaited) and may surface as pending-task warnings at "
                "loop close", pending,
            )
        self._publish_detached_ble_count()

    async def _wait_wake(self) -> None:
        """Park until a capture request (or stop) nudges us. No busy-spin."""
        await self._wake.wait()
        self._wake.clear()

    async def _wait_disconnect_or_stop(self) -> None:
        # try/finally, not a bare post-wait cancel: when the hold loop itself is
        # CANCELLED (which is how the device runtime shuts this manager down), the await
        # below raises CancelledError and a cancel placed after it never runs, leaking
        # both waiters to be destroyed pending at loop close -- asyncio's unattributed
        # "Task was destroyed but it is pending!". The finally retires them on every exit
        # path, including that one.
        waiters = {
            asyncio.ensure_future(self._disconnected.wait()),
            asyncio.ensure_future(self._stopped_evt.wait()),
        }
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in waiters:
                if not task.done():
                    task.cancel()

    async def _sleep_backoff(self, seconds: float) -> None:
        """Reconnect backoff sleep: woken by stop() or wake_reconnect(). Delegates to
        ``_sleep`` whenever a test overrides ``_sleep`` to capture backoff schedules."""
        if type(self)._sleep is not StandbyManager._sleep or "_sleep" in self.__dict__:
            await self._sleep(seconds)
            return
        waiters = {
            asyncio.ensure_future(self._stopped_evt.wait()),
            asyncio.ensure_future(self._reconnect_now.wait()),
        }
        try:
            await asyncio.wait(waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in waiters:
                if not task.done():
                    task.cancel()

    async def _sleep(self, seconds: float) -> None:
        """Interruptible sleep: waits on the stop event with a timeout, so a pending
        backoff or vitals gap is cancelled the moment stop() fires. Overridable per
        instance in tests to capture the backoff schedule deterministically."""
        try:
            await asyncio.wait_for(self._stopped_evt.wait(), timeout=seconds)
        except (asyncio.TimeoutError, TimeoutError):
            pass


def _default_now() -> float:
    return time.time()

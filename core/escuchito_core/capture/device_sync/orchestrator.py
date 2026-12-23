"""Daemon-resident offline-drain orchestrator (FR-56): the NON-STARVABLE drain.

This is the incident fix for the 2026-07-14 device-fill (the Omi flash reached 100%, its
LittleFS wedged, and ~a week of audio including two meetings was lost). The V1 orchestrator
DEFERRED the storage drain whenever a live capture session was open or intended. Because the
Omi is ambient and continuous, a live session opened ~1s after every connect, so the deferral
gate was essentially always closed, the drain window never opened, and the flash filled. That
capture-defer policy is DELETED here, not bypassed:

  - V1 constructed with two callables that reported capture state and a predicate that
    consulted them to STAND DOWN a drain. Those constructor parameters, that predicate, and
    every call site that deferred a drain (or stopped a drain between files) for capture are
    GONE. This orchestrator has no knowledge of, and no way to observe, capture state, so it
    is structurally incapable of deferring for it.
  - V1 also stashed a capture START that arrived mid-drain and ran it only after the current
    file (so audio never interleaved a storage READ). That entire stash-and-defer apparatus is
    GONE too: in V2 a capture start begins IMMEDIATELY and runs CONCURRENTLY with the drain.

What replaces the deferral is (a) publishing offline rows in their terminal state so they
never contend for the live 'open'/'recording' slots (see pipeline.publish_file), and (b) a
bounded live-priority THROTTLE seam: when audio is streaming the drain paces itself to cede
BLE airtime, but the throttle always returns -- it can slow the drain, never stall it.

Triggers (each independent; any one drains a files-present device):
  - on reconnect: set_client -> the per-connection connect sequence -> request_drain.
  - each vitals cycle: on_vitals_cycle re-evaluates link-up AND files-present and fires.
  - manual: request_drain("manual") / manual_drain(), the sync_now command.

It never scans, connects, or disconnects: the single BLE central is the daemon's, and the
live connected client arrives via set_client, the device identity via set_device.

EMPTY PENDANT on the paired device (design rulings D52 and D58) also runs here, on the link
this orchestrator already holds, and only when the person confirmed it: ``request_empty``,
reached from the ``empty_pendant`` command row. It refuses, and does not wait, while a drain
or the reconcile before one runs, while storage is preparing, while the connection is
refused, while the connect sequence or a clock check is under way, and for a confirmation
that is stale or names another link or device. While a run is active nothing else touches
storage on the link: every drain trigger, the vitals cycle, the clock check and reconcile
are held. A link or device change ends the run, and nothing restarts it.
"""

import asyncio
import inspect
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from .._log import get
from .. import rtc_evidence
from ..device_address import InvalidAddress, canonical_address, same_address
from .empty_driver import EmptyRunDriver
from .empty_eligibility import EmptyFacts, empty_refusal
from .empty_run import EmptyConfirmation, EmptyStatus
from .firmware_gate import refusal_code, storage_refusal
from ...pipeline import storage_guard
from .pipeline import DrainSummary, StalledReads, drain, reconcile, synced_file_ts_set
from .protocol import BATTERY_CHAR, MAX_STORAGE_BYTES
from . import rtc as rtc_mod
from .storage_sync import (
    ListError,
    ListShapeRefused,
    ProtocolEraError,
    PullIncompleteError,
    PullStalledError,
    StorageNotReadyError,
    StorageRefusedError,
    StorageSync,
)

log = get("device_sync.orchestrator")


async def _maybe_await(result):
    if inspect.isawaitable(result):
        return await result
    return result


_CAP_WARN_FRACTION = 0.9      # warn once used storage crosses 90% of the firmware cap
_MIN_OK_KBPS = 40.0          # a real pull below this is logged as slow
_MAX_BAD_FRAME_RATIO = 0.005  # healthy pulls sit ~0.1%; warn only past 0.5%
_VITALS_INTERVAL_S = 8.0     # min gap between device-vitals reads (battery/storage)

# How long no READ goes out on a connection after one was answered STORAGE_NOT_READY. That
# answer means the pendant's SD worker is busy, almost always with the whole-card scan it runs
# after a power-on: 10 to 50+ s at 100-200 MB by the firmware's own comment (sd_card.c:1241-1260),
# and about 40 s at 211 MB on 2026-10-14, when READs every 9 s were refused until it finished.
# 90 s covers the observed scan with margin; a READ sent sooner only earns another refusal.
READ_NOT_READY_WAIT_S = 90.0

# How long the person's Empty pendant confirm stays good on the command bus (ruling 3). A
# row the bus re-dispatches after a crash is older than this, and is refused.
EMPTY_CONFIRM_TTL_S = 30.0
M_EMPTY_STATUS = "device.empty_status"
# While a run is active its status is published at least this often, besides on every event,
# so the app, which calls a run "contact lost" after 60 s without one, never does so while
# this loop runs (MEPCR-01, coordinator ruling C13).
EMPTY_STATUS_HEARTBEAT_S = 15.0


class SyncOrchestrator:
    """Stateful wrapper the capture daemon owns around the pure ``pipeline.drain`` loop.

    Publishes drained device files as kind='offline' sessions/segments against ``conn``,
    staging pull blocks under ``staging_dir`` and writing the final audio containers under
    ``media_dir``. The drain is NON-STARVABLE: no live-capture state can defer or stop it.
    """

    def __init__(
        self,
        conn,
        media_dir,
        staging_dir,
        *,
        device_id: str = "default",
        throttle: Callable[[], Awaitable[None]] | None = None,
        on_progress: Callable[[int], None] | None = None,
        storage_sync_factory: Callable[[object], object] | None = None,
        rtc_fn: Callable[[object], object] | None = None,
        prepare_backoff_base_s: float = 15.0,
        prepare_backoff_cap_s: float = 120.0,
        device_wait_s: float = 5.0,
        wall: Callable[[], float] = time.time,
    ):
        self._conn = conn
        self._media_dir = Path(media_dir)
        self._staging_dir = Path(staging_dir)
        # Namespaces the offline dedup key/uuids so a multi-device fleet never collides on a
        # shared epoch-second file_ts. "default" is the single-device sentinel; task 22's claim
        # flow supplies the persistent per-device identifier.
        self._device_id = device_id
        # Bounded live-priority pacing seam. The daemon injects a hook that, WHILE audio is
        # streaming, yields a bounded slice of BLE airtime before the next file; when idle it
        # returns immediately. CONTRACT: the throttle applies a bounded delay and RETURNS. It
        # must never await a capture-end signal -- that would reintroduce the starvation this
        # class exists to prevent. The orchestrator itself never inspects capture state.
        self._throttle = throttle
        self._on_progress = on_progress
        # Seams kept injectable so tests drive the whole policy with fakes and no BLE.
        self._storage_sync_factory = storage_sync_factory or self._default_storage_sync
        self._rtc_fn = rtc_fn or self._sync_clock
        self._next_clock_check = 0.0
        self._clock_check_lock = asyncio.Lock()
        self._prep_base = prepare_backoff_base_s
        self._prep_cap = prepare_backoff_cap_s
        self._device_wait_s = device_wait_s
        self._read_not_ready_wait_s = READ_NOT_READY_WAIT_S
        self._wall = wall                  # the Empty pendant status's clock (tests move it)

        self._client = None
        self._device = None
        self._sync = None
        self._drain_sync = None            # the sync the in-flight drain began on
        self._drain_link: str | None = None  # and the link it began on
        self._device_ready = asyncio.Event()

        self._draining = False
        self._replay: tuple[str, str] | None = None  # (link, reason) refused by an old link's drain
        self._cancel_requested = False
        self._unsupported = False          # sticky per connection once refused (any reason)
        self._refusal_error = "unsupported"  # the error code that refusal is reported under
        self._prepare_attempt = 0          # boot-GC retry counter (per connection)

        # per-run progress accounting
        self._run_total_unsynced = 0
        self._run_published = 0
        self._run_bytes = 0
        self._transfer_bytes = 0
        self._progress_at = 0.0
        self._waiting_files = 0
        self._deferred_files: dict = {}
        self._stalled_reads = StalledReads()
        self._reads_held_until = 0.0       # monotonic; no READ before it on this connection
        self._cap_warning: str | None = None

        # observable sync state (in-memory; the daemon/RPC layer surfaces it to the UI).
        self._state = "idle"
        self._error: str | None = None
        self._last_summary: DrainSummary | None = None
        self._last_sync_ts: int | None = None
        self._vitals: dict = {}

        self._bg_tasks: set = set()
        self._retries: set = set()         # retry tasks still waiting to drain (see _retry_after)
        self._last_vitals_t = 0.0

        # Empty pendant: a random id for the live link (never a counter, which restarts with
        # the process and could match an old command row), whether the connect sequence or
        # a reconcile is under way, and the run on this link with its last published state.
        self._link_id: str | None = None
        self._connecting = False
        self._reconciling = False
        self._empty: EmptyRunDriver | None = None
        self._empty_address: str | None = None
        self._empty_last: dict = {"state": "idle"}
        self._end_orphaned_empty_run()

    def _default_storage_sync(self, client):
        return StorageSync(client, self._staging_dir,
                           identity=lambda: self._identity_of(client),
                           on_progress=self._transfer_progress)

    def _identity_of(self, client):
        """The identity storage commands on ``client`` are gated by (see ``StorageSync``).

        The one announced for this connection, and only while ``client`` is still the live
        client: a retired link, and a link whose identity never arrived, have none.
        """
        return self._device if self._client is client else None

    def _transfer_progress(self, received: int) -> None:
        self._transfer_bytes = received
        # BLE reports every block; limit UI persistence to once a second.
        current = time.monotonic()
        if current - self._progress_at >= 1.0:
            self._progress_at = current
            self._persist_status()
        if self._on_progress is not None:
            self._on_progress(received)

    # -- observable state ------------------------------------------------------

    @property
    def sync_state(self) -> str:
        return self._state

    @property
    def sync_error(self) -> str | None:
        return self._error

    @property
    def last_summary(self) -> DrainSummary | None:
        return self._last_summary

    @property
    def vitals(self) -> dict:
        return dict(self._vitals)

    @property
    def transfer_active(self) -> bool:
        return self._draining or self._empty_active()

    @property
    def empty_active(self) -> bool:
        """The transfer is an Empty pendant run (``pendant_quiesce`` tells the user which)."""
        return self._empty_active()

    # -- connection lifecycle (sync callbacks from the capture layer) ---------

    def set_client(self, client) -> None:
        """OmiBleSource.on_client sink: a live client, or None on teardown.

        A new client resets the per-connection policy and schedules the connect sequence +
        auto-drain. None drops the reference and the identity that came with it: the next
        connection must announce its own before any storage command is sent.
        """
        self._end_empty_run("the link ended or was replaced")
        self._drop_waiting_drains()
        if client is None:
            self._client = None
            self._sync = None
            self._device = None
            self._device_ready.clear()
            self._link_id = None
            self._connecting = False
            self._persist_empty_status()
            return
        self._client = client
        self._sync = None
        self._link_id = secrets.token_hex(8)
        self._connecting = True
        # Do NOT clear device info here: the Connected event (set_device) precedes this
        # announce, so clearing would wipe info that already arrived and dead-end the drain.
        self._reset_connection_policy()
        self._persist_empty_status()
        self._spawn(self._connect_and_drain(client))

    def set_device(self, device) -> None:
        """CaptureService.on_connected sink: the DeviceInfo publish_file needs (codec etc.)."""
        if self._empty_address is not None and not same_address(
                self._empty_address, getattr(device, "address", None)):
            self._end_empty_run("another device is on the link")
        self._device = device
        self._device_ready.set()

    def _reset_connection_policy(self) -> None:
        # Replace, not clear: a retiring drain may still hold its old cache reference.
        self._deferred_files = {}
        self._stalled_reads = StalledReads()
        self._reads_held_until = 0.0
        self._waiting_files = 0
        self._next_clock_check = 0.0
        self._cancel_requested = False
        self._unsupported = False
        self._prepare_attempt = 0
        self._cap_warning = None

    async def _connect_and_drain(self, client) -> None:
        """Per-connection sequence: RTC guard -> cap-health -> auto-drain."""
        try:
            await self._check_clock(client)
            if self._client is not client:
                return  # disconnected while we were priming
            self._sync = self._storage_sync_factory(client)
            await self._cap_health()
            try:
                await asyncio.wait_for(self._device_ready.wait(), timeout=self._device_wait_s)
            except asyncio.TimeoutError:
                log.warning("device info not received within %.0fs; drain may report no device",
                            self._device_wait_s)
            if self._client is not client:
                return
        finally:
            if self._client is client:
                self._connecting = False   # from here the drain's own flag holds Empty pendant
                self._persist_empty_status()
        await self.request_drain("reconnect")

    def _invalidate_clock_evidence(self) -> None:
        # Do not reinterpret pre-correction files with a post-correction offset.
        # A fresh connection re-measures the clock; already frozen per-file
        # evidence and stored recording timestamps are untouched.
        self._conn.execute(
            "INSERT INTO meta(key,value) VALUES (?, '0') "
            "ON CONFLICT(key) DO UPDATE SET value='0'", (rtc_evidence.M_RTC_VALID,))

    async def _sync_clock(self, client):
        def before_write():
            if self._client is not client:
                raise RuntimeError("device disconnected before clock update")
            self._invalidate_clock_evidence()
        result = await rtc_mod.check_rtc(client, before_write=before_write)
        if self._client is client:
            self._conn.execute(
                "INSERT INTO meta(key,value) VALUES ('device.clock_status',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(result.to_dict()),))
        return result

    async def _check_clock(self, client) -> None:
        async with self._clock_check_lock:
            if self._client is not client or self._draining or self._empty_active():
                return
            self._persist_empty_status()   # the clock check holds the link: no run starts
            retry = False
            try:
                result = await self._rtc_fn(client)
                retry = isinstance(result, rtc_mod.ClockCheck) and not result.verified
            except Exception:
                retry = True
                log.exception("device clock check failed; capture and sync remain available")
            if self._client is client:
                self._next_clock_check = time.monotonic() + (
                    rtc_mod.RETRY_INTERVAL_S if retry else rtc_mod.CHECK_INTERVAL_S)
        self._persist_empty_status()

    async def _cap_health(self) -> None:
        """Warn when on-device storage is nearly full (the fill the incident let run to 100%)."""
        self._cap_warning = None
        try:
            used, _count = await self._sync.read_status()
        except Exception:
            log.exception("cap-health read_status failed; skipping fill check")
            return
        self._maybe_cap_warn(used)

    def _maybe_cap_warn(self, used) -> None:
        if used is None:
            return
        if used > _CAP_WARN_FRACTION * MAX_STORAGE_BYTES:
            pct = used / MAX_STORAGE_BYTES
            self._cap_warning = f"device storage {pct * 100:.0f}% full"
            log.warning("device storage %.0f%% full (%d/%d bytes)",
                        pct * 100, used, MAX_STORAGE_BYTES)

    # -- vitals-cycle trigger (the periodic non-starvable heartbeat) ----------

    async def on_vitals_cycle(self) -> None:
        """Called on the daemon's vitals timer. Reads battery/storage and, when the link is up
        AND the device still holds files with audio in them, (re)fires a drain. Evaluated
        EVERY cycle with no capture gate, so a files-present device is always drained -- the
        property the incident violated. Self-throttled; a no-op while a drain is already in
        flight (that drain is the progress). While the connection is sticky-unsupported it
        reads nothing and only saves the refused status again, so the app keeps showing it
        (M2DCR-01)."""
        client = self._client
        if client is None or self._sync is None:
            self._vitals = {}
            self._last_vitals_t = 0.0
            return
        if self._draining or self._empty_active():
            return
        now = time.monotonic()
        if now - self._last_vitals_t < _VITALS_INTERVAL_S:
            return
        self._last_vitals_t = now
        if self._unsupported:
            # The app treats a status older than 60 s as stale and falls back to its
            # resting text; a refusal must stay on screen for as long as the link is up.
            self._persist_status()
            return
        # Same BLE owner; skip clock work during a transfer and run when idle.
        if now >= self._next_clock_check:
            await self._check_clock(client)
            if self._client is not client or self._sync is None:
                return

        vitals: dict = {}
        used = None
        count = None
        try:
            raw = await client.read_gatt_char(BATTERY_CHAR)
            if raw:
                vitals["battery"] = int(raw[0])
        except Exception:
            pass  # device may not expose the standard battery service; omit the chip
        try:
            used, count = await self._sync.read_status()
            vitals["storage_used"] = int(used)
            vitals["storage_files"] = int(count)
        except Exception:
            pass
        self._vitals = vitals
        self._maybe_cap_warn(used)

        # Trigger: link-up (client + sync present, checked above) AND files-present.
        if count is not None and count > 0:
            if used == 0:
                # Every file on the pendant is empty (DRN-FU4). On 3.0.19, the one firmware the
                # gate passes, ``used`` is the sum of the listed sizes, from the same cache the
                # LIST reports (sd_card.c:1015-1023, 1080-1106; storage.c:146-170). A drain
                # would LIST twice and READ nothing (a 0-byte file is never READ). A file that
                # gains audio raises ``used`` and the next cycle drains it; reconnect and
                # Check device drain whatever the status says.
                log.debug("vitals: %d file(s), all at 0 bytes; no drain", count)
                return
            await self.request_drain("vitals-cycle")

    # -- drain entry point ----------------------------------------------------

    def _persist_status(self) -> None:
        """Expose actual transfer outcomes to the desktop, never command acceptance."""
        summary = self._last_summary
        value = {"state": self._state, "error": self._error,
                 "updated_at": time.time(),
                 "bytes_received": self._transfer_bytes if self._draining else 0,
                 "waiting_files": self._waiting_files,
                 "files_imported": summary.files_published if summary else 0,
                 "files_deferred": summary.files_deferred if summary else 0}
        try:
            self._conn.execute(
                "INSERT INTO meta(key,value) VALUES ('device.sync_status',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(value),))
        except Exception:
            log.warning("could not persist device sync status", exc_info=True)

    async def manual_drain(self) -> None:
        """The sync_now command surface."""
        await self.request_drain("manual")

    async def request_drain(self, reason: str) -> None:
        """The single drain trigger (reconnect / vitals-cycle / manual / boot-GC retry).

        Gates, in order: an Empty pendant run -> held; no link -> error; sticky-unsupported ->
        no-op; firmware gate -> refused for this connection; already draining -> ignore, or,
        when that drain began on a link that has since dropped, run when it ends; a READ on
        this connection answered STORAGE_NOT_READY -> held until its wait is over. The
        firmware check here only reports the refusal early (state, error code, WARNING); what
        enforces it is ``StorageSync``, which refuses every storage command for a refused
        identity whichever caller asks. There is DELIBERATELY no capture gate: a live or
        intended capture never defers this drain (FR-56). A drain requested with no live link
        is simply an error and does NOT need re-queuing: the next reconnect auto-drains on its
        own via the connect sequence's request_drain("reconnect"). Otherwise run the drain and
        translate its outcome into observable state.
        """
        # Serialize manual/reconnect drains behind any clock write already in flight.
        async with self._clock_check_lock:
            pass
        if self._empty_active():
            # Every trigger arrives here; the next vitals cycle after the run drains the rest.
            log.info("drain held: an empty run is active (%s)", reason)
            return
        if self._client is None or self._sync is None or self._device is None:
            log.warning("drain requested (%s) with no connected device; ignoring", reason)
            self._state = "error"
            self._error = "no_device"
            self._persist_status()
            return
        if self._unsupported:
            log.info("drain requested (%s) but this connection is sticky-unsupported", reason)
            self._persist_status()  # "Check device" must bring the refusal back on screen
            return
        refusal = storage_refusal(self._device)
        if refusal is not None:
            self._enter_unsupported(refusal, error=refusal_code(self._device))
            self._persist_status()
            return
        if self._draining:
            if self._drain_link != self._link_id:
                # The drain in flight began on a link that has since dropped, and is still
                # ending (a READ waits out its timeout, for one). One drain at a time stays the
                # rule: drains share the staging folder, the dedup set and reconcile. So this
                # request waits and runs when that drain ends (DRNADV-1). The vitals cycle
                # cannot stand in for it: it drains only while the pendant counts a file, and
                # this request may be the reconnect drain that reconciles a pull the old link
                # left staged.
                self._replay = (self._link_id, reason)
                log.info("drain requested (%s) while the last link's drain ends; it runs then",
                         reason)
                return
            log.info("drain requested (%s) while already draining; ignoring", reason)
            return
        held_for = self._reads_held_until - time.monotonic()
        if held_for > 0:
            # A READ on this connection was answered STORAGE_NOT_READY; every trigger waits
            # until the retry _hold_reads scheduled. Saved again so the app keeps showing it.
            log.info("drain held (%s): storage not ready; next READ in %.0fs", reason, held_for)
            self._persist_status()
            return

        # The drain keeps the sync it began on: a link that replaces this one mid-drain is
        # never handed this drain's commands, and a cancel reaches this sync only. What its
        # outcome sets up for later (the wait on READs, a retry) is for its own link only.
        sync = self._drain_sync = self._sync
        link = self._drain_link = self._link_id
        self._draining = True
        self._cancel_requested = False
        self._run_published = 0
        self._run_bytes = 0
        self._transfer_bytes = 0
        # Metadata-only checks keep the truthful waiting state. A selected file
        # switches to importing through _on_file_start below.
        self._state = "idle" if self._deferred_files else "syncing"
        self._error = None
        self._last_summary = None
        self._persist_status()
        self._persist_empty_status()
        try:
            # Heal any pull stranded by a prior failed confirm/publish or crash BEFORE the fresh
            # drain (crash-recovery). A no-op when the staging dir holds no markers -- it does not
            # even touch the device in that case, so it adds no cost to the common path.
            await self._reconcile_pending(sync)
            files = await sync.list_files()
            synced = synced_file_ts_set(self._conn, self._device_id)
            self._run_total_unsynced = sum(1 for f in files if f.file_ts not in synced)
            summary = await drain(
                sync, self._conn, self._media_dir, self._device,
                on_file_done=self._on_file_done,
                on_file_start=self._on_file_start,
                deferred_files=self._deferred_files,
                stalled_reads=self._stalled_reads,
                should_continue=self._should_continue,
                throttle=self._throttle,
                device_id=self._device_id,
            )
            self._post_drain(summary, reason, link)
        except StorageNotReadyError:
            self._enter_preparing(reason, link)
            return
        except ProtocolEraError as e:
            self._enter_unsupported(str(e), error=(
                "list_shape_refused" if isinstance(e, ListShapeRefused) else "unsupported"))
            return
        except StorageRefusedError as e:
            # The command boundary refused (see StorageSync). For the live link that is the
            # firmware gate; for a link that was replaced mid-drain it only ends this drain,
            # and says nothing about the connection that replaced it.
            if sync is self._sync:
                self._enter_unsupported(str(e), error=refusal_code(self._device) or "firmware_refused")
            else:
                log.info("drain (%s) ended: its link is gone (%s)", reason, e)
                self._state = "error"
                self._error = "stalled"
            return
        except PullStalledError as e:
            # DELIBERATELY NOT LATCHED as a command timeout. An earlier version of this
            # handler called storage_guard.latch_command_timeout here, reasoning that a
            # stall is the firmware's in-flight-latch signature (L7-L10). Three facts
            # make that wiring dangerous, and all three were missed:
            #
            #   1. The PullStalledError that reaches HERE is a LIST stall, which this
            #      module and storage_sync both document as RETRYABLE. Its everyday
            #      cause is the user walking out of BLE range mid-drain. (A per-file
            #      READ stall never arrives here: drain() catches it, holds the file and
            #      goes on, and reports stopped_reason="stalled" only at the third stall
            #      in a row or under a cancel.)
            #   2. latch_command_timeout is TERMINAL. Once set, StorageGuard.tick takes
            #      the suppression branch and the sync_now enqueue below it becomes
            #      unreachable.
            #   3. Nothing clears it. record_drain_success pops only storage_not_ready,
            #      and clear_wedge_suspect_after_reboot has no callers anywhere.
            #
            # So one range-loss permanently disabled the FR-56 forced drain: the device
            # fills, and per L10 a 100%-full LittleFS wedges the SD worker at boot, so
            # every recording on it becomes unrecoverable over BLE. That is the
            # 2026-07-14 device-fill incident with its remedy switched off.
            #
            # A retryable error must not arm an unclearable latch. Wiring this properly
            # needs the READ-stall path AND a post-reboot clear that does not exist yet;
            # until both land, this recorder stays dormant, exactly as it was before.
            log.warning("drain stalled: %s", e)
            self._state = "error"
            self._error = "stalled"
            return
        except ListError as e:
            # A non-authoritative LIST reply (0xff / unexpected status). RETRYABLE: surface it as an
            # error state and let the next reconnect/vitals cycle re-drain. Nothing was published or
            # dedup-marked, so no partial-snapshot data loss (re-gate fix).
            log.warning("drain list error: %s", e)
            self._state = "error"
            self._error = "list_error"
            return
        except PullIncompleteError as e:
            log.error("drain incomplete: %s", e)
            self._state = "error"
            self._error = "incomplete"
            return
        except Exception as e:  # noqa: BLE001 - any drain failure is surfaced, not fatal
            log.exception("drain failed (%s)", reason)
            self._state = "error"
            self._error = f"{type(e).__name__}: {e}"
            return
        finally:
            self._draining = False
            self._drain_sync = None
            self._drain_link = None
            if self._unsupported:
                # However this drain ended, the connection is refused and that is what the
                # app must show: a drain left over from the previous link can end here as
                # "stalled" after the link came back refused.
                self._state = "unsupported"
                self._error = self._refusal_error
            self._persist_status()
            self._persist_empty_status()
            self._replay_refused_drain()

    def _replay_refused_drain(self) -> None:
        """Run the drain the link now up asked for while an old link's drain was ending."""
        replay, self._replay = self._replay, None
        if replay is not None and replay[0] == self._link_id:
            log.info("drain (%s) asked for while the last link's drain ended: running it now",
                     replay[1])
            self._spawn(self.request_drain(replay[1]))

    def _should_continue(self) -> bool:
        """Polled by drain between files. Stops ONLY for an explicit cancel (sync_cancel).

        Note what is ABSENT: V1 also stopped here for a live/intended capture. That check is
        removed -- a live capture never stops this drain. Cancel is the sole reason to stop."""
        return not self._cancel_requested

    def _on_file_start(self, entry) -> None:
        self._state = "syncing"
        self._transfer_bytes = 0
        self._persist_status()

    def _on_file_done(self, entry, session_id) -> None:
        if session_id is not None:
            self._run_published += 1
        self._run_bytes += entry.size
        # Reported per file, not when the run ends: the vitals loop reads storage while the
        # drain runs, so a removal reported only at the end (and never for a run that ends
        # stalled or not-ready) reached the guard as an unexplained fall (DRN-FU3).
        self._record_guard_outcome(
            lambda conn: storage_guard.record_file_removed(conn, entry.size), "file removal"
        )
        if session_id is not None:
            self._record_guard_outcome(storage_guard.record_drain_success, "drain success")

    # -- crash recovery -------------------------------------------------------

    async def reconcile_pending(self) -> None:
        """Startup hook: recover any pull stranded by a prior run's failed confirm/publish or
        crash. Needs an authoritative device LIST, so it is a no-op until a client is connected and
        the device identity has arrived. Also invoked automatically at every drain start, so a
        daemon that always reaches a drain need not call this explicitly; call it directly only to
        recover stranded audio at boot BEFORE the first drain trigger fires."""
        if self._client is None or self._sync is None or self._device is None:
            log.info("reconcile_pending: no connected device yet; nothing to reconcile")
            return
        if self._empty_active():
            log.info("reconcile held: an empty run is active")
            return
        refusal = storage_refusal(self._device)  # early report; StorageSync enforces it
        if refusal is not None:
            log.warning("reconcile_pending refused: %s; markers left in place", refusal)
            return
        self._reconciling = True
        self._persist_empty_status()
        try:
            await self._reconcile_pending(self._sync)
        finally:
            self._reconciling = False
            self._persist_empty_status()

    async def _reconcile_pending(self, sync) -> None:
        """Best-effort reconcile pass over the staging dir. A failure here must NEVER sink the
        drain that follows: reconcile leaves its markers in place for the next pass, so we log and
        continue rather than propagate."""
        try:
            summary = await reconcile(
                sync, self._conn, self._media_dir, self._staging_dir, self._device,
                device_id=self._device_id,
            )
        except Exception:  # noqa: BLE001 - recovery is best-effort; never abort the drain
            log.exception("pending-pull reconcile failed; markers left for the next pass")
            return
        if summary.removed_files:
            # The READ that removed these files ended its run before the drain could report
            # them; the guard learns of them now, or warns of a fall the drain caused (C22).
            self._record_guard_outcome(
                lambda conn: storage_guard.record_file_removed(
                    conn, summary.removed_bytes, files=summary.removed_files),
                "reconciled file removal",
            )
        if summary.recovered or summary.discarded or summary.invalid:
            log.info("reconcile: recovered=%d discarded=%d invalid=%d already-resolved=%d",
                     summary.recovered, summary.discarded, summary.invalid,
                     summary.already_resolved)

    # -- outcome handling -----------------------------------------------------

    def _post_drain(self, summary, reason: str, link: str | None) -> None:
        self._prepare_attempt = 0  # a completed LIST means boot-GC is done
        self._last_summary = summary
        self._waiting_files = summary.files_deferred
        if summary.stopped_reason == "cancelled":
            self._cancel_requested = False
            log.info("sync cancelled; %d file(s) published before stop", summary.files_published)
            self._finish_idle(summary)
            return
        if summary.stopped_reason == "stalled":
            self._state = "error"
            self._error = "stalled"
            return
        if summary.stopped_reason == "incomplete":
            self._state = "error"
            self._error = "incomplete"
            return
        if summary.stopped_reason == "not-ready":
            # Every refused READ reaches the guard, whichever link it came on: a pendant that
            # still answers LIST but never serves a READ is a wedge LIST alone cannot show (D69).
            self._record_guard_outcome(
                lambda conn: storage_guard.record_storage_not_ready(conn, operation="READ"),
                "READ STORAGE_NOT_READY",
            )
            if link == self._link_id:
                self._hold_reads(reason)
            else:
                # The refusal came on a link that has since been replaced. The wait was that
                # link's; the link now up starts without it (DRNCR-03).
                log.info("drain (%s): READ refused on a link that is gone; no wait", reason)
            return
        self._check_quality(summary)
        self._finish_idle(summary)

    def _check_quality(self, summary) -> None:
        if summary.bytes_total > 0 and 0 < summary.kbps_avg < _MIN_OK_KBPS:
            log.warning("sync throughput low: %.1f KB/s (< %.0f); check BLE conditions",
                        summary.kbps_avg, _MIN_OK_KBPS)
        total = summary.frames_ok_total + summary.frames_bad_total
        if total > 0:
            ratio = summary.frames_bad_total / total
            if ratio > _MAX_BAD_FRAME_RATIO:
                log.warning("sync bad-frame ratio %.2f%% (> %.1f%%): %d/%d; check device health",
                            ratio * 100, _MAX_BAD_FRAME_RATIO * 100,
                            summary.frames_bad_total, total)

    def _finish_idle(self, summary) -> None:
        self._last_sync_ts = int(time.time())
        self._state = "idle"
        # The drain's success is reported to the storage guard in _on_file_done, per
        # published file, so a run that published nothing reports nothing.

    def _record_guard_outcome(self, recorder, what: str) -> None:
        """Report one device outcome to the storage guard, never fatally.

        This runs on the BLE thread's own connection. A guard write that fails must not
        take down a drain that otherwise succeeded -- the guard degrades to a staler view,
        which is strictly better than losing the drain.
        """
        try:
            recorder(self._conn)
        except Exception:  # noqa: BLE001 - telemetry must never break the drain
            log.warning("could not record %s for the storage guard", what, exc_info=True)

    def _enter_preparing(self, reason: str, link: str | None) -> None:
        """STORAGE_NOT_READY is boot housekeeping; wait patiently, never power-cycle."""
        # Persist it for the guard BEFORE backing off: a device that answers LIST with
        # STORAGE_NOT_READY indefinitely is the 2026-07-14 wedge, and the guard's WEDGED
        # health is how that becomes visible instead of looking like a quiet device.
        self._record_guard_outcome(
            storage_guard.record_storage_not_ready, "STORAGE_NOT_READY"
        )
        self._prepare_attempt += 1
        retry_in = min(self._prep_base * (2 ** (self._prepare_attempt - 1)), self._prep_cap)
        self._state = "preparing"
        self._error = None
        self._last_retry_in_s = retry_in
        log.info("device storage preparing (attempt %d); retrying in %.0fs",
                 self._prepare_attempt, retry_in)
        self._schedule_retry(reason, retry_in, link)

    def _hold_reads(self, reason: str) -> None:
        """A READ was answered STORAGE_NOT_READY: send no READ on this connection for a while.

        Before 2026-10-14 this ended the drain as "incomplete" and the next vitals cycle READ
        again about 9 s later, into the same refusal, until the start-up scan finished. Now
        every trigger is held until one retry after ``_read_not_ready_wait_s``. A new
        connection starts without the hold.
        """
        wait = self._read_not_ready_wait_s
        self._reads_held_until = time.monotonic() + wait
        self._state = "preparing"
        self._error = None
        log.info("device storage busy on READ (STORAGE_NOT_READY); next READ in %.0fs", wait)
        self._schedule_retry(reason, wait, self._link_id)

    def _enter_unsupported(self, reason: str, *, error: str = "unsupported") -> None:
        self._unsupported = True  # refuse for the rest of this connection
        self._refusal_error = error
        self._state = "unsupported"
        self._error = error
        log.warning("refusing sync for this connection: %s", reason)

    def _schedule_retry(self, reason: str, delay: float, link: str | None) -> None:
        if link != self._link_id:
            return  # the refused link is gone; the link now up has its own triggers
        self._retries.add(self._spawn(self._retry_after(reason, delay, link=link)))

    async def _retry_after(self, reason: str, delay: float, *, link: str | None) -> None:
        """Request a drain after ``delay``, on ``link`` only.

        The retry belongs to the link whose refusal scheduled it: a new link starts without
        it (``set_client`` drops it while it waits) and never receives it (DRNTN-1). Once
        the wait is over the retry leaves ``_retries``, so a drain it has started is never
        cancelled with it.
        """
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        finally:
            self._retries.discard(asyncio.current_task())
        if link != self._link_id or self._unsupported:
            return  # that link ended, or was refused, while we waited
        await self.request_drain(reason)

    def _drop_waiting_drains(self) -> bool:
        """Drop every drain waiting to start: the retries, and a drain refused while an old
        link's drain ends. Returns whether there was one."""
        waiting = bool(self._retries) or self._replay is not None
        for task in self._retries:
            task.cancel()
        self._retries.clear()
        self._replay = None
        return waiting

    # -- cancel (sync_cancel command) -----------------------------------------

    def request_cancel(self) -> None:
        """Abort the in-flight drain: STOP the READ if one is out (0x03 keeps the file); wind down.

        STOP goes to the sync the drain began on, never to whatever link is current now
        (M2DADV-3), and through that sync's firmware gate like every storage command.

        The pulled-but-uncommitted file re-reads from offset 0 on the next drain, and the
        dedup set keeps that from double-publishing anything already committed.

        Every drain waiting to start is dropped too, with or without a drain in flight: a
        retry (DRNADV-2), and a drain refused while an old link's drain ends. Either would
        otherwise start a drain after the person cancelled. A wait on READs after
        STORAGE_NOT_READY stays: it is about the pendant, not the person."""
        if self._drop_waiting_drains():
            log.info("sync cancel requested; dropped the drain that was waiting to start")
        if not self._draining:
            log.info("cancel requested with no drain in progress; nothing to stop")
            return
        self._cancel_requested = True
        log.info("sync cancel requested; stopping the READ if one is out, and between files")
        if self._drain_sync is not None:
            self._spawn(self._safe_stop(self._drain_sync))

    async def _safe_stop(self, sync) -> None:
        try:
            await sync.stop()
        except Exception:
            log.exception("CMD_STOP during cancel failed")

    # -- Empty pendant on the paired device (rulings 2, 3, 7, 10) ----------------

    @property
    def empty_status(self) -> dict:
        """What ``device.empty_status`` holds: the last run or refusal, and this link."""
        return {"state": "idle", "address": None, "deleted": 0, "remaining": None,
                "first_count": None, "outcome": None, "reason": None, "reply": None,
                "delete_unanswered": False, "started_at": None, "ended_at": None,
                **self._empty_last, "link": self._link_id,
                "device": self._live_address(),
                "blocked": empty_refusal(self._link_facts(needs_count=False)),
                "updated_at": self._wall()}

    def request_empty(self, payload, *, now: float | None = None) -> str | None:
        """Start Empty pendant for the confirmation in ``payload``, or say why not.

        Synchronous on the runtime loop: every check and the run that holds the drain are
        set with no await between them, so a run and a drain cannot both start (ruling 2).
        Returns None when the run started, else a reason code, which is also logged and
        published in ``device.empty_status``. Nothing here waits for a better moment.
        """
        now = self._wall() if now is None else now
        refusal, confirmation = self._check_empty(payload, now)
        if refusal is not None:
            log.warning("Empty pendant refused on the paired link: %s", refusal)
            address = payload.get("address") if isinstance(payload, dict) else None
            self._empty_last = {"state": "refused", "reason": refusal,
                                "address": address if isinstance(address, str) else None,
                                "requested_at": now}
            self._persist_empty_status()
            return refusal
        driver = EmptyRunDriver(self._sync, confirmation, route="paired",
                                address=confirmation.address, wall=self._wall,
                                heartbeat_s=EMPTY_STATUS_HEARTBEAT_S,
                                on_status=lambda status: self._on_empty_status(driver, status))
        self._empty, self._empty_address = driver, confirmation.address
        self._empty_last = {"state": "starting", "address": confirmation.address,
                            "requested_at": now}
        self._spawn(self._run_empty(driver))
        return None

    def request_empty_cancel(self) -> str | None:
        """Cancel the run: no new delete; one already out is waited for. None if done."""
        driver = self._empty
        if driver is None or not self._empty_active():
            return "no_run"
        driver.cancel()
        return None

    def _check_empty(self, payload, now: float):
        if not isinstance(payload, dict):
            return "confirmation_invalid", None
        try:
            address = canonical_address(payload.get("address"))
        except InvalidAddress:
            return "confirmation_invalid", None
        link, count, at = payload.get("link"), payload.get("count"), payload.get("confirmed_at")
        if (not isinstance(link, str) or type(count) is not int or count < 0
                or isinstance(at, bool) or not isinstance(at, (int, float))):
            return "confirmation_invalid", None
        if not 0 <= now - at <= EMPTY_CONFIRM_TTL_S:
            return "confirmation_expired", None
        if self._client is None or self._device is None:
            return "not_connected", None
        if link != self._link_id:
            return "link_changed", None
        if not same_address(address, self._live_address()):
            return "device_changed", None
        refusal = empty_refusal(self._link_facts(count=count))
        if refusal is not None:
            return refusal, None
        return None, EmptyConfirmation(address, link)

    def _link_facts(self, *, count: int | None = None, needs_count: bool = True) -> EmptyFacts:
        """What this link says about starting a run (the app adds what it knows)."""
        refused = self._refusal_error if self._unsupported else None
        if refused is None and self._device is not None:
            refused = refusal_code(self._device)
        return EmptyFacts(
            connected=self._client is not None and self._device is not None,
            refused=refused,
            importing=self._draining or self._reconciling,
            # The connect sequence builds the link's StorageSync; until then it is preparing.
            preparing=(self._connecting or self._sync is None or self._state == "preparing"
                       or self._clock_check_lock.locked()),
            run_active=self._empty_active(),
            needs_count=needs_count, count=count)

    def _live_address(self) -> str | None:
        try:
            return canonical_address(getattr(self._device, "address", None))
        except InvalidAddress:
            return None

    def _empty_active(self) -> bool:
        driver = self._empty
        return driver is not None and driver.status.state != "ended"

    def _end_empty_run(self, why: str) -> None:
        if self._empty_active():
            log.warning("Empty pendant: %s; the run ends and nothing restarts it", why)
            self._empty.link_lost()

    async def _run_empty(self, driver: EmptyRunDriver) -> None:
        try:
            await driver.run()
        finally:
            if self._empty is driver:
                self._empty = None
            self._empty_address = None
            self._persist_empty_status()

    def _on_empty_status(self, driver: EmptyRunDriver, status) -> None:
        if self._empty is not driver:
            return
        self._empty_last = {**status.to_dict(), "address": self._empty_address,
                            "requested_at": self._empty_last.get("requested_at")}
        if status.state == "ended":
            self._record_empty(status, self._empty_address)
        self._persist_empty_status()

    def _end_orphaned_empty_run(self) -> None:
        """End the run a stopped supervisor left active (MEPRG1C-01, coordinator ruling C16).

        Called once, as the orchestrator is built: before the runtime loop serves a command,
        with no run of its own. The supervisor builds it under its single-instance lock, so
        a run the stored status still calls active has no supervisor left to end it. It ends
        as a lost link ends a run, its counts kept, with its row in ``events``. An idle,
        refused or ended status is left exactly as it is.
        """
        try:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key=?", (M_EMPTY_STATUS,)).fetchone()
            last = json.loads(row[0]) if row else None
        except Exception:  # noqa: BLE001 - never stop the runtime; the app reads it as no run
            log.warning("could not read the Empty pendant status at start", exc_info=True)
            return
        if (not isinstance(last, dict)
                or last.get("state") not in ("starting", "running", "stopping")):
            return
        # The run's own rule for a lost link (``EmptyRun``): a run asked to stop ends cancelled.
        status = EmptyStatus(
            state="ended", outcome="cancelled" if last["state"] == "stopping" else "link_lost",
            reply=last.get("reply"), deleted=last.get("deleted"), remaining=last.get("remaining"),
            first_count=last.get("first_count"), delete_unanswered=last.get("delete_unanswered"),
            started_at=last.get("started_at"), ended_at=self._wall())
        address = last.get("address")
        log.warning("Empty pendant: the run on %s started at %s was still active when the last "
                    "supervisor stopped; it ends %s: %s deleted, %s left", address,
                    status.started_at, status.outcome, status.deleted, status.remaining)
        self._empty_last = {**status.to_dict(), "address": address,
                            "requested_at": last.get("requested_at")}
        self._record_empty(status, address)
        self._persist_empty_status()

    def _record_empty(self, status, address) -> None:
        """The run's row in ``events`` (ruling 10). Counts and codes only."""
        row = {"route": "paired", "address": address, "outcome": status.outcome,
               "deleted": status.deleted, "remaining": status.remaining,
               "started_at": status.started_at, "ended_at": status.ended_at}
        try:
            self._conn.execute(
                "INSERT INTO events(kind,payload,created_at) VALUES "
                "('device_emptied',?,datetime('now'))", (json.dumps(row),))
        except Exception:  # noqa: BLE001 - the log line is the record of last resort
            log.warning("could not record the Empty pendant run in events", exc_info=True)

    def _persist_empty_status(self) -> None:
        try:
            self._conn.execute(
                "INSERT INTO meta(key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (M_EMPTY_STATUS, json.dumps(self.empty_status)))
        except Exception:
            log.warning("could not persist the Empty pendant status", exc_info=True)

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def shutdown(self) -> None:
        for task in list(self._bg_tasks):
            task.cancel()

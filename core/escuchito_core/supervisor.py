"""Capture daemon (plan task 12 skeleton).

The daemon owns the capture sources (Omi BLE, mic), session lifecycle, markers,
and the away-sync orchestrator. It is the ONLY process that consumes
capture-lifecycle commands, and capture actions are reachable ONLY by consuming a
command row (invariant I8). The real source wiring (BLE port, mic) lands in the
capture tasks; this module provides the command-gated dispatch that everything
routes through, plus a run skeleton.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Protocol

from . import commands, runtime
from .capture.pendant_handoff import supervisor_handoff_quiesced
from .pipeline.failover import FailoverEngine
from .pipeline.sessions import SessionEngine
from .pipeline.storage_guard import CRITICAL, EMERGENCY, GuardResult, StorageGuard

log = logging.getLogger(__name__)

# How long the run loop waits between ticks when nothing is pending. The command bus
# is polled rather than notified: SQLite has no cross-process notification and the
# shell writes command rows from another process, so a short poll is the portable
# mechanism. One second is well under any human-perceptible latency for start/stop
# while costing a trivial number of no-op queries.
DEFAULT_TICK_INTERVAL_S = 1.0

# How long a tick waits for a store another process keeps locked, and between two tries.
# Each try has itself waited the connection's ``busy_timeout`` (30 s).
LOCK_PATIENCE_S = 300.0
LOCK_RETRY_S = 1.0


class CaptureController(Protocol):
    """The capture side effects, one method per capture-lifecycle command. The
    real implementation drives BLE and mic sources; tests inject a fake. The
    daemon reaches these methods only via dispatch_capture_commands, so a capture
    source cannot open without an audited command row (I8)."""

    def start_capture(self, payload: Optional[dict]) -> None: ...
    def stop_capture(self, payload: Optional[dict]) -> None: ...
    def end_session(self, payload: Optional[dict]) -> None: ...
    def switch_source(self, payload: Optional[dict]) -> None: ...
    def accept_failover(self, payload: Optional[dict]) -> None: ...
    def decline_failover(self, payload: Optional[dict]) -> None: ...
    def sync_now(self, payload: Optional[dict]) -> Optional[commands.CommandOutcome]:
        """START a drain. This command does NOT wait for one: a real drain runs for
        minutes and the tick cannot be held that long.

        Returns a FAILED CommandOutcome when the drain could not even be started, and a
        SUCCESSFUL one carrying a detail when it was started, so the audit row records
        dispatch rather than a bare `ok`. Both matter for the same reason: returning None
        unconditionally writes a false record of success onto the bus, and a bare `ok`
        reads as "the device was drained" when it means only "a drain began".
        Completion is reported by the storage guard, not by this command."""
        ...
    def sync_cancel(self, payload: Optional[dict]) -> None: ...
    def add_marker(self, payload: Optional[dict]) -> None: ...
    def empty_pendant(self, payload: Optional[dict]) -> Optional[commands.CommandOutcome]:
        """START an Empty pendant run on the paired link for the confirmation in ``payload``.

        Returns a FAILED outcome whose detail is the reason code when the run is refused (a
        stale confirmation, another link or device, a drain under way, ...), so the row
        reads ``failed: <reason>``. It does not wait for the run, which takes minutes; its
        end is recorded in ``events`` (``device_emptied``) and ``device.empty_status``."""
        ...
    def empty_pendant_cancel(self, payload: Optional[dict]) -> None: ...

    def pump_heartbeat(self) -> None:
        """Periodic MAIN-THREAD call (not a command): stamp the capture heartbeat if
        audio has advanced since the last stamp. Driven by the run loop, one call per
        tick, so the heartbeat DB write never happens on the audio callback thread."""
        ...

    def rotate_capture(self) -> Optional[int]:
        """Periodic time-driven call (not a command): if the live segment has reached
        the rotation interval, roll it over to a fresh segment + WAV in the same
        session and return the new segment id, else None. Owned by the controller
        because it must swap the audio source in lockstep with the DB segment pair."""
        ...

    def poll_device_events(self) -> List[int]:
        """Periodic MAIN-THREAD call (not a command): consume anything the device
        runtime's background thread has reported since the last tick -- capture links
        that died AND device button taps -- and turn each into its DB transition, in the
        order the runtime observed them. Returns the session ids that were offered a
        continuation; a tap contributes none. A controller with no device path returns
        []."""
        ...


def _finalization(outcome: object) -> tuple[str, int]:
    """The audit ``result`` string and the log level for one handler's return value.

    Three tiers, and the middle one is why this is not a boolean. A handler that returns
    None did its job. One that returns a FAILED ``CommandOutcome`` did not, and said so
    WITHOUT raising: ``sync_now`` reports failure that way when the device runtime has no
    event loop or no drain orchestrator, so recording it as ``ok`` wrote a false record of
    success onto a bus whose whole purpose is that capture side effects are auditable, and
    it compounded under storage pressure where the guard asks repeatedly (gate 2). One that
    returns an OK outcome carrying a detail did something NARROWER than its name suggests,
    and the row has to say which: a bare ``ok`` on ``sync_now`` reads as "the device was
    drained" when it means only "a drain began".

    A non-``CommandOutcome`` return is treated as plain success, which is what every
    None-returning handler in the protocol relies on.
    """
    if not isinstance(outcome, commands.CommandOutcome):
        return "ok", logging.INFO
    if not outcome.ok:
        # A bare "failed" rather than "failed: " when a handler supplies no detail; the
        # dangling separator reads like a truncated message in the audit row.
        return (f"failed: {outcome.detail}" if outcome.detail else "failed"), logging.WARNING
    return (f"ok: {outcome.detail}" if outcome.detail else "ok"), logging.INFO


def dispatch_capture_commands(
    conn: sqlite3.Connection,
    controller: CaptureController,
    owner: Optional[str] = None,
    priority_command_id: Optional[int] = None,
) -> int:
    """Claim and dispatch every pending capture-lifecycle command.
    Returns the number finalized. Commands are FIFO except for an exact
    critical/emergency storage-guard ``sync_now`` id, which ``take_next`` orders to the
    front to satisfy its data-loss-prevention priority. This is the single entry point
    to capture side effects; nothing else in the daemon calls the controller (I8).

    Dispatch is derived from the command kind directly: every ``CAPTURE_LIFECYCLE``
    kind is a method name on ``CaptureController`` (``take_next`` guarantees the
    kind is in that set), so ``getattr`` routes without a second hand-synced table.

    Each handler runs in error isolation: a handler that raises is caught, the
    command is finalized with an error ``result``, and the loop continues to the
    next command. Without this, a raising handler would propagate out leaving the
    claimed row ``taken_at``-set / ``done_at``-NULL (stranded forever, since
    ``take_next`` only sees unclaimed rows) and would abort every command queued
    behind it. Finalizing on error keeps the queue live and audits the failure;
    retry/backoff for transient capture errors is a higher-level policy that lands
    with the capture wiring (a fresh command), not a silent in-loop retry.

    EVERY COMMAND THAT REACHES THIS LOOP IS LOGGED, exactly once, at a level tracking its
    outcome (see ``_finalization``). Before this, none of them were: the loop wrote the
    outcome to ``commands.result`` and offered it to no logger at any level, so a total
    capture failure was completely silent. ``DispatchLoggingTests`` holds the account of
    the 2026-07-29 incident that motivated it and is the artifact that fails if the lesson
    is forgotten; the one-line version is that an exception naming its own cause sat in a
    database column while the app appeared to do nothing.

    THE SCOPE OF "EVERY" IS THIS LOOP, and one real path finalizes outside it:
    ``storage_guard._suppress_pending_sync`` stamps ``done_at`` and a ``blocked:`` result
    directly on pending drains when the device is wedged, so those rows are never claimed
    here. That path logs for itself; this docstring does not cover it.

    ON VOLUME, because the first version of this docstring asserted safety and was measured
    wrong. These lines are not low-volume by nature; they are low-volume because a defect
    was fixed to make them so. The storage guard's ``_sync_already_pending`` dedup tests
    ``done_at IS NULL``, and ``tick`` runs the guard and then dispatches in the SAME pass,
    so the row was finalized before the next tick looked and sustained pressure re-enqueued
    a drain at 1 Hz. Measured at tier HIGH with these lines added: 43 MB/day with a device
    present, and 97 MB/day on a mic-only daemon with stale device meta, where every one of
    those drains raises and logs a traceback -- against ``logsetup``'s 5 x 4 MiB budget,
    rotating the whole diagnostic window away in 11.7 h and 5.2 h. FIXED at the source
    (``storage_guard.sync_request_repeat_s``, 2026-07-31) rather than by throttling the
    log, because the churn was also writing ~86,400 command rows a day into a table nothing
    prunes. Every other enqueue site is a discrete human or device event.
    """
    processed = 0

    # A critical/emergency storage drain is the one ruled exception to ordinary FIFO
    # order: data-loss prevention must run before all other capture commands. That is
    # PRIORITY, not an exception to the bus, so it is expressed as ordering inside
    # take_next rather than as a second claim path here. Everything below -- the kind
    # filter, the single-take predicate, kind-derived dispatch, error isolation,
    # finalization -- therefore applies to the priority row identically. Lower tiers
    # pass None, which is exactly FIFO.
    while True:
        row = commands.take_next(
            conn,
            commands.CAPTURE_LIFECYCLE,
            owner=owner,
            priority_id=priority_command_id,
        )
        if row is None:
            break
        failure = None
        try:
            result, level = _finalization(
                getattr(controller, row["kind"])(commands.payload_of(row))
            )
        except Exception as exc:  # noqa: BLE001 - isolate one bad command from the batch
            failure, result, level = exc, f"error: {exc!r}", logging.ERROR
        # ONE CALL SITE, so "exactly one record per command" is structural rather than a
        # convention a later edit can quietly break. `exc_info` takes the exception OBJECT,
        # which carries its own __traceback__ -- unlike `sys.exc_info()`, which is cleared
        # when the handler block exits and would print "NoneType: None" from out here. That
        # is what lets the ERROR share this call instead of needing its own inside the
        # `except`, and it keeps one message grammar: a log grepped for "command .* ->"
        # must not silently omit the failures, which is the shape of the bug being fixed.
        # BEFORE `complete`, deliberately: if the store is dying, the reason a command
        # failed is worth more than the guarantee that the row was written first. The
        # daemon is about to die and `reclaim_inflight` re-dispatches the row on restart,
        # so the line is not lost work -- it is the only account of what happened.
        log.log(
            level, "command %s id=%s -> %s", row["kind"], row["id"], result, exc_info=failure
        )
        commands.complete(conn, row["id"], result)
        processed += 1
    return processed


def owner_tag() -> str:
    """The ``role:pid`` audit value recorded in ``commands.taken_by``."""
    return f"{runtime.SUPERVISOR}:{os.getpid()}"


@dataclass(frozen=True)
class TickResult:
    """What one tick did, for the run log and for tests to assert against."""

    dispatched: int
    idle_closed: List[int]
    offers_expired: List[int]
    rotated_to: Optional[int] = None
    links_died: List[int] = field(default_factory=list)
    storage_guard: Optional[GuardResult] = None

    @property
    def did_work(self) -> bool:
        return bool(
            self.dispatched
            or self.idle_closed
            or self.offers_expired
            or self.rotated_to
            or self.links_died
            or (self.storage_guard is not None and self.storage_guard.did_work)
        )


def tick(
    conn: sqlite3.Connection,
    controller: CaptureController,
    sessions: SessionEngine,
    failover: FailoverEngine,
    owner: Optional[str] = None,
    *,
    storage_monitor: Optional[StorageGuard] = None,
) -> TickResult:
    """One pass of the daemon's timer: run the database-only storage guard, dispatch
    pending commands, then run both time-driven expiries.

    THE TWO EXPIRIES ARE A PAIR, and this is the only place that guarantees it.
    ``SessionEngine.sweep`` idle-closes muted sessions but deliberately EXCLUDES
    ``live_state='waiting_source'``, because ``FailoverEngine`` is the sole owner of
    failover expiry. That split is correct, and it means a tick that calls only
    ``sweep`` leaves a stale failover offer open forever: the session hangs in
    ``waiting_source`` with a deadline nothing consults, and the meeting never
    publishes. Calling one without the other is the bug; calling them together here is
    the fix.

    The storage guard runs first because it is independent of the device path and a
    critical drain must be enqueued before dispatch. Dispatch still leads every
    device/session operation, so a command that arrived since the last tick (a stop,
    an accept) is honoured before the clock is allowed to expire anything out from
    under it -- an accept_failover sitting in the queue should win against its own
    deadline on the same tick rather than lose a race to it. Rotation runs right after
    dispatch for the same reason: a queued stop_capture drops the live source before
    the rotation check sees it, so a stop always wins over a same-tick rotation.

    Exceptions propagate. Per-command failures are already isolated inside
    ``dispatch_capture_commands``, so anything escaping here is a store-level failure
    (the DB is gone, the disk is full), and a daemon that logged those and kept
    ticking would look alive while silently doing nothing. Dying releases the
    single-instance lock and lets a restart run the recovery sequence properly; the app
    makes that restart (``supervisor_restart``). A lock that another process already holds
    never gets this far: ``run_loop`` waits for it BEFORE a tick, because no step in here can
    simply be repeated (a claimed command, a rotation half made and a link's death already
    taken off its queue would each be lost to the second try).
    """
    # Storage protection runs FIRST and reads only persisted meta observations.  It
    # therefore still acts when there is no device controller, Bluetooth is down, or
    # the BLE thread/API is wedged.  Running before dispatch also lets a forced
    # pressure drain enter the audited command bus and be attempted in this same tick;
    # a latched timeout can instead suppress pending retries before they reach the
    # degraded device API.
    if supervisor_handoff_quiesced(conn, controller):
        return TickResult(0, [], [])
    guard_result = (
        storage_monitor if storage_monitor is not None else StorageGuard(conn)
    ).tick()
    priority_command_id = (
        guard_result.sync_enqueued
        if guard_result.tier in (CRITICAL, EMERGENCY)
        else None
    )
    dispatched = dispatch_capture_commands(
        conn,
        controller,
        owner=owner,
        priority_command_id=priority_command_id,
    )
    rotated_to = controller.rotate_capture()
    # Device events run BEFORE the expiries and AFTER dispatch. Before, because a link
    # that just died has to reach ``waiting_source`` and arm its grace deadline in this
    # tick -- otherwise the offer it is owed is not even open when expire_offers looks.
    # After dispatch, for the same reason dispatch leads the whole tick: a stop that
    # arrived since the last tick should win against a death notice for the segment it
    # was already ending.
    links_died = controller.poll_device_events()
    idle_closed = sessions.sweep()
    offers_expired = failover.expire_offers()
    result = TickResult(
        dispatched=dispatched,
        idle_closed=idle_closed,
        offers_expired=offers_expired,
        rotated_to=rotated_to,
        links_died=list(links_died or []),
        storage_guard=guard_result,
    )
    if result.did_work:
        log.info(
            "tick: dispatched=%d idle_closed=%s offers_expired=%s rotated_to=%s "
            "links_died=%s storage_tier=%s storage_health=%s storage_staleness=%s",
            dispatched,
            idle_closed,
            offers_expired,
            rotated_to,
            result.links_died,
            guard_result.tier,
            guard_result.health,
            guard_result.staleness,
        )
    return result


def wait_until_writable(conn: sqlite3.Connection, stop: threading.Event) -> bool:
    """Wait while another process holds the store's write lock. True once the store can be
    written, False when ``stop`` is set first.

    Audio already being recorded goes on meanwhile: its writer is a file, on its own thread.
    Taking the lock and letting it go writes nothing. Any other failure propagates, and so
    does the lock itself after ``LOCK_PATIENCE_S`` (each try has waited ``busy_timeout``)."""
    since = None
    while not stop.is_set():
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            now = time.monotonic()
            if since is None:
                since = now
                log.warning("another process holds the store's lock (%s); waiting for it", exc)
            if now - since >= LOCK_PATIENCE_S:
                raise
            stop.wait(LOCK_RETRY_S)
            continue
        conn.execute("ROLLBACK")
        if since is not None:
            log.info("the store can be written again")
        return True
    return False


def run_loop(
    state,
    controller: CaptureController,
    *,
    stop: threading.Event,
    sessions: Optional[SessionEngine] = None,
    failover: Optional[FailoverEngine] = None,
    interval_s: float = DEFAULT_TICK_INTERVAL_S,
) -> int:
    """Tick until ``stop`` is set. ``state`` is the ``startup.Startup`` handle.

    The engines default to fresh ones over the startup connection; they are injectable
    so a test can supply a fake clock. Returns the number of ticks run.

    ``stop.wait(interval_s)`` rather than ``sleep``: a shutdown signal must not have to
    wait out a full interval, and this is what makes the loop terminate promptly when
    the supervisor is asked to quit for an update (``shutdown_for_update``).
    """
    conn = state.conn
    sessions = sessions if sessions is not None else SessionEngine(conn)
    failover = (
        failover
        if failover is not None
        else FailoverEngine(conn, session_engine=sessions)
    )
    owner = owner_tag()
    ticks = 0
    while not stop.is_set() and wait_until_writable(conn, stop):
        tick(conn, controller, sessions, failover, owner=owner)
        # Stamp the capture heartbeat on THIS (main) thread if audio advanced, so the
        # write never rides the audio callback thread against the main connection.
        controller.pump_heartbeat()
        ticks += 1
        stop.wait(interval_s)
    log.info("supervisor run loop stopped after %d tick(s)", ticks)
    return ticks


# V1's state directory. V2's own root is deliberately disjoint from it (see config.py), and
# this is the ONE place V2 looks inside V1's, for the one thing that cannot be answered any
# other way: whether V1 currently owns the radio.
_V1_HOME = Path("~/Library/Application Support/omi-scribe").expanduser()
_V1_DAEMON_PID = _V1_HOME / "daemon.pid"


def _v1_daemon_pid() -> Optional[int]:
    """The pid of a RUNNING V1 daemon, or None. Missing, unreadable, malformed, or a stale
    pid all read as None: this guard must never refuse capture on a leftover file."""
    try:
        pid = int(_V1_DAEMON_PID.read_text().strip())
    except (OSError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)  # signal 0 tests existence and permission, sends nothing
    except OSError:
        return None
    return pid


def device_link_refusal(address: Optional[str]) -> Optional[str]:
    """Why the device link must NOT be opened, or None if it may be.

    TWO REFUSALS, both from the 2026-07-29 incident, where a V2 supervisor started for a MIC
    test connected to the operator's Omi and destructively drained 12 files off it.

    1. NO CLAIM. An unclaimed address makes ``BleakOmiLink`` scan for and connect to ANY Omi
       in range, and a drain is a one-shot destructive READ: the device copy is gone. So an
       unclaimed daemon could consume recordings from a device it was never bound to, which
       for the multi-user V2 target means somebody else's. ``claim`` (task 22) exists to bind
       one physical device and is cheap to run; refusing without it costs an operator one
       command and buys a guarantee that the daemon only ever eats audio it owns.

    2. V1 IS RUNNING. The wearable accepts ONE central at a time, and V1 is still the
       operator's production tool sharing this machine and this device (plan risk 7). Whoever
       connects first wins, so a V2 daemon started while V1 is live either steals the link
       mid-recording -- leaving a gap in a real meeting -- or takes files V1 would have
       published into the vault inbox, stranding them in V2's separate store. Both happened
       on 2026-07-29.

    A stale pid file, an unreadable one, or a dead pid all pass: this guard exists to stop a
    known collision, not to make capture fragile.
    """
    if not address:
        return (
            "no device is claimed, so opening the link would scan for and connect to ANY Omi "
            "in range, and a drain is a destructive one-shot READ. Run "
            "'escuchito-core claim' to bind this installation to one device"
        )
    pid = _v1_daemon_pid()
    if pid is not None:
        return (
            f"the V1 daemon is running (pid {pid}) and the wearable accepts one connection at "
            f"a time, so starting here would take the link from the tool of record and could "
            f"strand its recordings in V2's separate store. Stop V1 first"
        )
    return None


def build_device_side(conn, paths, sessions, failover, *, standby_enabled: bool = True):  # pragma: no cover - builds BLE
    """Build the device runtime + controller, or return ``(None, None)`` if it cannot.

    Returning rather than raising is the point. A missing bleak, a machine with no
    Bluetooth adapter, or a platform where the drain is out of scope (Windows is
    capture-and-transcribe only for V2.0) must degrade to a mic-only daemon that still
    records, rather than refusing to start at all. What it must NOT do is degrade
    silently: the failure is logged at ERROR with the reason, and any command that
    explicitly targets the device then fails loudly through ``CaptureRouter``.
    """
    from .capture.adapter import get_adapter, read_claimed_adapter
    from .capture.device_address import claimed_address
    from .capture.device_controller import DeviceCaptureController
    from .capture.device_runtime import DeviceRuntime

    device_runtime = None
    try:
        # In its one canonical form (M2DRG1C-01); a stored claim that is not an address
        # gives None and is refused below as no claim at all.
        address = claimed_address(conn)

        refusal = device_link_refusal(address)
        if refusal is not None:
            log.error(
                "device capture path REFUSED: %s. Continuing with the mic only; Omi capture "
                "and the on-device drain are both disabled for this run",
                refusal,
            )
            return None, None

        adapter = get_adapter(read_claimed_adapter(conn))
        device_runtime = DeviceRuntime(
            paths,
            link_factory=lambda: adapter.create_link(paths.staging_dir, address),
            orchestrator_factory=lambda rt_conn: adapter.create_orchestrator(
                rt_conn, paths, device_runtime,
            ),
            standby_enabled=standby_enabled,
        )
        device_runtime.start()
    except Exception:  # noqa: BLE001 - a mic-only daemon is better than none
        log.exception(
            "device capture path unavailable; continuing with the mic only. Omi capture "
            "and the on-device drain are BOTH disabled for this run"
        )
        if device_runtime is not None:
            device_runtime.stop()
        return None, None

    controller = DeviceCaptureController(conn, paths, sessions, device_runtime, failover)
    log.info("device capture path up (claimed=%s)", address or "unclaimed")
    return device_runtime, controller


def run_supervisor(args) -> int:  # pragma: no cover - drives real audio + signals
    """The ``supervisor`` argv role: run the recovery sequence, then the capture loop.

    Acquires the supervisor's single-instance lock, opens + migrates the store,
    re-attaches any crashed session, reclaims in-flight commands (all via
    ``startup.role_startup``), then drives the ``CaptureRouter`` -- mic and device -- on
    the tick loop until a signal sets ``stop``. Imports the controllers / config lazily
    so the supervisor module (and ``supervisor.tick`` tests) do not pull the mic/numpy or
    BLE stacks at import.
    """
    from .capture.controller import MicCaptureController
    from .capture.device_controller import CaptureRouter
    from .config import load as load_paths
    from .startup import role_startup

    paths = load_paths()
    stop = threading.Event()
    runtime.install_stop_signals(stop)

    with role_startup(runtime.SUPERVISOR, paths) as state:
        # One SessionEngine shared by the controllers and the run loop's sweep/failover,
        # so all of them read the same clock and session state.
        sessions = SessionEngine(state.conn)
        failover = FailoverEngine(state.conn, session_engine=sessions)
        try:
            from .settings import load_settings
            standby_enabled = bool(load_settings(paths.home).standby_enabled)
        except (ImportError, AttributeError, ValueError):
            standby_enabled = True
        mic = MicCaptureController(state.conn, paths, sessions, failover=failover)
        device_runtime, device = build_device_side(
            state.conn, paths, sessions, failover, standby_enabled=standby_enabled
        )
        from .capture.adapter import claimed_supports_live
        controller = CaptureRouter(mic, device, device_supports_live=claimed_supports_live(state.conn))
        log.info("supervisor started: %s", state.summary())
        try:
            run_loop(state, controller, stop=stop, sessions=sessions, failover=failover)
        finally:
            # Stop the BLE thread before the store connection closes under it: the
            # runtime writes meta on its own connection, but the orchestrator's in-flight
            # publish transactions are the reason this is ordered rather than left to
            # interpreter exit.
            if device_runtime is not None:
                device_runtime.stop()
    return 0

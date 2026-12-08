"""Acting device-storage pressure guard and connection-independent staleness alarm.

This module is deliberately database-only.  The supervisor calls it on its main
thread, including when Bluetooth is absent or its worker thread is wedged, and the
guard reads only the last observations persisted in ``meta``.  It never calls the
device.

Both bytes and un-drained file count are pressure axes.  The byte defaults are the
measured roughly-42%-per-worn-day envelope.  The 20/30/40/46 file-count ladder was
RATIFIED by the owner on 2026-07-29 and is no longer provisional; it stays exposed
through ``GuardConfig`` (and ``DEFAULT_FILE_THRESHOLDS``) rather than repeated as
literals at call sites, for pilot recalibration.

Read the file ladder against the firmware's two count boundaries, not against bytes.
Stock firmware rotates on a 30-minute wall clock, so count grows at a fixed ~48
files/day REGARDLESS of how much audio is recorded.  There are two boundaries and they
are different in kind:

* **50 files** is where the drain STOPS SEEING THE WHOLE DEVICE.
  ``STORAGE_LIST_MAX_FILES_PER_RESPONSE`` is 50 with no paging offset, so above 50 a
  single LIST returns a subset.  This is why EMERGENCY sits at 46: it is the last tier
  boundary at which one LIST still shows everything the drain is reasoning about.  That
  matters because the drain's SELECTION and its stop condition are both computed from a
  LIST (``pipeline.drain``: ``min(candidates, key=size)`` over the listed files, stopping
  when that candidate set is empty), so above 50 both reason from a partial view.

  DO NOT restate this as "largest-first selection (L15) and the ``sig == prev_sig``
  no-progress guard (L14)", which is what it said until 2026-07-29 and is false twice
  over.  Selection is SMALLEST-first as of commit 15a16ce, two commits after this
  paragraph was written, and L15 is the lesson that CONDEMNS largest-first rather than
  the authority for it.  And ``prev_sig`` does not exist anywhere in V2: the LIST-signature
  heuristic was deliberately not ported (L14 says "any V2 port of this loop must not carry
  the check across"), and "no-progress" here means an empty candidate set.  Anyone grepping
  ``largest`` for consistency will find only that comment and may "fix" the code back to
  ``max``; anyone hunting the signature guard will find nothing and may add it back.
* **100 files** is where addressing degrades.  ``refresh_file_cache`` keeps the first
  ``MAX_AUDIO_FILES`` (100) in raw directory order and sorts only afterwards, so past
  100 an arbitrary subset is invisible to any single pass.  It is NOT permanent loss:
  deleting cached entries lets a later refresh surface others.  What made 2026-07-14
  permanent was the full-filesystem wedge much further out (mount failure, then a
  reformat on reboot), not this truncation.

So the honest runway is ~2.1 worn-days to the 100-file knee and roughly twice that to
the terminal byte/wedge wall.  All four tiers still land inside about 13 hours of wear,
so none is well-separated from its neighbour; the ladder was ratified knowing that,
because past the 100-file knee the drain is realistically losing the race and warning
early is the correct bias.  The 2026-07-14 incident was a week-long silent fill.  What
actually retires this failure class is firmware-side (size-based rotation, or an
evict-oldest ring) or a scheduled drain that never lets count climb -- not a better
choice of thresholds here.

The drain layer owns facts this module cannot infer AT ALL, and calls in to report
them.  The orchestrator reports three: ``record_file_removed`` for each file a READ took
off the device (or, if its run ended first, when reconcile publishes it from staging),
``record_drain_success`` for each file the drain published, and
``record_storage_not_ready`` on a LIST or a READ that came back not-ready.
``latch_command_timeout`` is deliberately still DORMANT -- see the PullStalledError
handler in ``device_sync.orchestrator`` for why arming a terminal, unclearable latch
from a retryable error was worse than leaving it uncalled.  Consequently ``health`` can
reach DEGRADED only through repeated storage-not-ready signals, and WEDGED only through
the wedge threshold; a latched command timeout is not currently reachable in production.

A DECREASE IN STORAGE IS NOT A DRAIN, and is no longer treated as one.  Be precise about
what that changed: the pressure TIER is a pure function of the current used/files
observations, so it was never affected.  What an inferred drain moved was
``M_LAST_DRAIN_OK_AT``, which feeds the STALENESS alarm -- so a power-cycle reformat or
the L8 all-zeros read used to silence the "nothing has drained in N hours" escalation by
manufacturing a drain that never happened.  Nothing observable distinguishes a drain
from a wipe: both show storage falling.  Only the drain layer knows, so only the drain
layer says; an uncorroborated decrease is logged as the anomaly it is.

How a fall in the readings is matched against what the drain reports (credit for each
removed file, a grace for the order they arrive in, the start-up clean-up of empty
files) lives in ``storage_credit``; this module calls it once per tick.

Note what this does NOT do: after a reformat the tier still follows the observations
down to NORMAL, because that is what the observations now measure.  Latching the tier
against an uncorroborated collapse is a separate, unmade decision.

Command timeouts latch a degraded state and are never silently retried; only an
explicit post-reboot clear may remove that latch, and this module never calls it
itself.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Optional

from .. import commands
from ..capture.device_meta import (
    M_LAST_SEEN_AT,
    M_STORAGE_FILES,
    M_STORAGE_UPDATED_AT,
    M_STORAGE_USED,
)
from ..capture.device_sync.protocol import MAX_STORAGE_BYTES
from ..db.tx import immediate_transaction
# The meta helpers live in the ledger, which the guard imports and never the reverse;
# record_file_removed is re-exported because the drain layer reports through this module.
from .storage_credit import (  # noqa: F401 - record_file_removed is the drain-layer API
    Clock,
    _get_meta,
    _now_epoch,
    _set_meta,
    judge_decrease,
    observed_epoch,
    record_file_removed,
)

log = logging.getLogger(__name__)

# Pressure tiers, ordered by severity. UNKNOWN means "not measured yet", which is
# deliberately distinct from NORMAL -- an unmeasured device is not a safe one.
UNKNOWN = "unknown"
NORMAL = "normal"
ELEVATED = "elevated"
HIGH = "high"
CRITICAL = "critical"
EMERGENCY = "emergency"
# WEDGED is a tier AND a health state: a device whose command API is latched busy is
# both maximally urgent and unfixable by this app.
WEDGED = "wedged"

# Health: whether the device's command API is answering.
HEALTHY = "healthy"
DEGRADED = "degraded"

# Staleness: how long since the device was last seen or drained, independent of health.
FRESH = "fresh"
NOTICE = "notice"
ESCALATING = "escalating"

_TIER_RANK = {
    UNKNOWN: -1,
    NORMAL: 0,
    ELEVATED: 1,
    HIGH: 2,
    CRITICAL: 3,
    EMERGENCY: 4,
    WEDGED: 5,
}

_PRESSURE_TIERS = (ELEVATED, HIGH, CRITICAL, EMERGENCY)

# The tiers whose notice REPEATS on `high_notice_repeat_s` rather than firing once on
# transition. Named rather than inlined at the two emit sites because the GUIDANCE table
# below advertises this same set through its `notification` field, and the two silently
# disagreed until 2026-07-29. A test binds the table to this tuple; keep them one fact.
#
# WEDGED IS IN THE SET, added 2026-07-29, and its absence was a severity inversion at the
# very top of the ladder. `tier = WEDGED if is_wedged else measured_tier` a few hundred
# lines below means WEDGED reaches this membership test, so excluding it made the TERMINAL,
# unrepairable, DO-NOT-POWER-CYCLE state fire exactly ONCE on transition and then go silent,
# while EMERGENCY -- one rank LESS severe, same `foreground_dialog` class -- nagged hourly.
# The concrete failure: the device wedges at 03:00, one notice fires and is dismissed or
# slept through, nothing re-fires for eight hours, and a morning power-cycle reformats full
# storage and destroys every recording on it. That is the 2026-07-14 mechanism exactly (L10).
#
# Note this tuple answers ONE question -- does the notice repeat -- for the pressure ladder
# AND for WEDGED, which the pressure ladder never sized. That conflation is why the name is
# not `_PRESSURE_REPEAT_TIERS`: the repeat rule genuinely is tier-membership-wide in the emit
# path. If a future tier needs a repeat rule that differs from its pressure semantics, split
# the two questions rather than widening this tuple further.
_REPEATING_TIERS = (HIGH, CRITICAL, EMERGENCY, WEDGED)

# Every string a person reads about device storage lives below, keyed by the tier names
# above. Keeping the words next to the decisions is deliberate: they were split into
# storage_copy/storage_tiers on 2026-07-27 and folded back the next day, because the
# import cycle the split existed to break was created BY the split, and 77% of the
# 1000-line ceiling is not a breach. The one real gain of that split is kept: the
# staleness advice appears exactly once, not inlined verbatim at two call sites where a
# correction had to be made twice or silently diverge.
#
# Spanish is not a translation afterthought: the pilot is in Los Cabos, and the EMERGENCY
# and WEDGED strings carry a DO-NOT-POWER-CYCLE instruction whose failure mode is the
# permanent loss of every recording on the device (2026-07-14). Both languages must carry
# that force.
#
# TRAP, for whoever wires the UI. `notification` and `presentation` are advisory metadata
# for a consumer that DOES NOT EXIST YET -- nothing in production BRANCHES on either field,
# so they cannot be trusted to have been kept honest by use. They are still EMITTED (the
# pressure payload is `dict(GUIDANCE[tier])`), and `presentation` carries real design intent
# that is not recoverable from anywhere else -- note WEDGED's `foreground_dialog_terminal` is
# deliberately distinct from EMERGENCY's `foreground_dialog`. So they are kept rather than
# deleted, which a 2026-07-29 review recommended on the grounds that no consumer reads them.
#
# `notification` is the dangerous one, because the repeat it describes is NOT implemented
# here: the actual hourly repeat is driven by tier membership in `_REPEATING_TIERS` in the
# emit path below. This field has now been wrong TWICE, both times in the direction of the
# most urgent tiers going quietest. Before 2026-07-29, CRITICAL and EMERGENCY read
# `must_notify` while only HIGH read `must_notify_repeated`. The correction that day aligned
# the table to the emit path but ratified the emit path's own inversion at WEDGED, where the
# emit path was the thing that was wrong (see `_REPEATING_TIERS`). If you change the repeat
# rule, change it in BOTH places; a test binds them, and it must not be satisfied by editing
# only the table.
GUIDANCE: Mapping[str, dict] = {
    UNKNOWN: {
        "en": "Device storage has not been measured yet.",
        "es": "El almacenamiento del dispositivo aún no se ha medido.",
        "presentation": "status",
        "notification": "none",
    },
    NORMAL: {
        "en": "Device storage is below the pressure thresholds.",
        "es": "El almacenamiento del dispositivo está por debajo de los umbrales de presión.",
        "presentation": "status",
        "notification": "none",
    },
    ELEVATED: {
        "en": "Storage is elevated. Keep the device near this Mac while a forced sync runs.",
        "es": "El almacenamiento está elevado. Mantén el dispositivo cerca de esta Mac mientras se ejecuta una sincronización forzada.",
        "presentation": "badge",
        "notification": "must_notify",
    },
    HIGH: {
        "en": "Storage is high. Keep the device near this Mac; syncing will continue until storage is below 50%.",
        "es": "El almacenamiento está alto. Mantén el dispositivo cerca de esta Mac; la sincronización continuará hasta que baje del 50 %.",
        "presentation": "os_notification",
        "notification": "must_notify_repeated",
    },
    CRITICAL: {
        "en": "Data-loss risk is critical. Keep the device near this Mac until sync completes. The drain has highest priority.",
        "es": "El riesgo de pérdida de datos es crítico. Mantén el dispositivo cerca de esta Mac hasta que termine la sincronización. El vaciado tiene la máxima prioridad.",
        "presentation": "foreground_dialog",
        "notification": "must_notify_repeated",
    },
    EMERGENCY: {
        "en": "EMERGENCY: DO NOT POWER CYCLE the device. Keep it powered and near this Mac until sync completes; rebooting may reformat full storage and destroy all on-device audio.",
        "es": "EMERGENCIA: NO APAGUES NI REINICIES el dispositivo. Déjalo encendido y cerca de esta Mac hasta que termine la sincronización; reiniciarlo puede reformatear el almacenamiento lleno y destruir todo el audio guardado.",
        "presentation": "foreground_dialog",
        "notification": "must_notify_repeated",
    },
    WEDGED: {
        "en": "Device storage appears wedged and the app cannot repair it. Sync has NOT succeeded. DO NOT POWER CYCLE; keep the device powered and seek recovery support.",
        "es": "El almacenamiento parece bloqueado y la aplicación no puede repararlo. La sincronización NO tuvo éxito. NO APAGUES NI REINICIES el dispositivo; mantenlo encendido y solicita ayuda de recuperación.",
        "presentation": "foreground_dialog_terminal",
        # Repeated, like every tier above it. A terminal state that nags is correct: the
        # instruction it carries (do not power-cycle) has to survive being dismissed.
        "notification": "must_notify_repeated",
    },
}

DEGRADED_GUIDANCE = {
    "en": "A device command timed out and its API is latched busy. Automatic retries are blocked. DO NOT POWER CYCLE while storage may be full.",
    "es": "Un comando del dispositivo agotó el tiempo y su API quedó bloqueada como ocupada. Los reintentos automáticos están bloqueados. NO APAGUES NI REINICIES mientras el almacenamiento pueda estar lleno.",
}

NOT_READY_GUIDANCE = {
    "en": "LIST has repeatedly returned STORAGE_NOT_READY. The device is under observation for a storage wedge; no drain has been reported as successful.",
    "es": "LIST ha devuelto STORAGE_NOT_READY repetidamente. Se está vigilando un posible bloqueo del almacenamiento; ningún vaciado se ha reportado como exitoso.",
}

READ_NOT_READY_GUIDANCE = {
    "en": "READ has repeatedly returned STORAGE_NOT_READY while the device still lists its files. The device is under observation for a storage wedge; no drain has been reported as successful.",
    "es": "READ ha devuelto STORAGE_NOT_READY repetidamente aunque el dispositivo sigue listando sus archivos. Se está vigilando un posible bloqueo del almacenamiento; ningún vaciado se ha reportado como exitoso.",
}

STALENESS_GUIDANCE = {
    "en": "Bring the device near this Mac and allow sync to complete.",
    "es": "Acerca el dispositivo a esta Mac y permite que termine la sincronización.",
}

# The three observation keys are the runtime's to write and this module's to read, so
# they are declared once in capture.device_meta (stdlib-only by design: importing the
# runtime itself would drag the BLE stack into a module whose entire value is that it
# still works when BLE is down). The keys below are this guard's own.
M_LAST_DRAIN_OK_AT = "device.last_drain_ok_at"
M_WEDGE_SUSPECT = "device.wedge_suspect"

M_PRESSURE_TIER = "device.storage_pressure_tier"
M_GUIDANCE = "device.storage_guidance"
M_HEALTH = "device.storage_health"
M_STALENESS = "device.storage_staleness"
M_LAST_PRESSURE_NOTICE_AT = "device.storage_last_pressure_notice_at"
M_GUARD_USED = "device.storage_guard_last_used"
M_GUARD_FILES = "device.storage_guard_last_files"
# When a pressure drain was last REQUESTED. Distinct from M_LAST_DRAIN_OK_AT, which is
# when one last SUCCEEDED: the cooldown must hold even when every request is failing,
# which is exactly the case that produced a request per second.
M_LAST_SYNC_REQUEST_AT = "device.storage_last_sync_request_at"

E_PRESSURE = "device_storage_pressure"
E_HEALTH = "device_storage_health"
E_STALENESS = "device_storage_staleness"

DAY_S = 24.0 * 60.0 * 60.0

# Byte thresholds are the measured roughly-42%-per-worn-day envelope. The file-count
# ladder was ratified 2026-07-29 (see the module docstring for the two-day-fuse
# reasoning); it stays exposed through GuardConfig for pilot recalibration rather than
# repeated as literals at call sites.
DEFAULT_BYTE_THRESHOLDS = (0.50, 0.70, 0.85, 0.95)
DEFAULT_FILE_THRESHOLDS = (20, 30, 40, 46)

@dataclass(frozen=True)
class GuardConfig:
    """All policy constants, injectable for tests and pilot recalibration."""

    max_storage_bytes: int = MAX_STORAGE_BYTES
    byte_thresholds: tuple[float, float, float, float] = DEFAULT_BYTE_THRESHOLDS
    file_thresholds: tuple[int, int, int, int] = DEFAULT_FILE_THRESHOLDS
    notice_after_s: float = DAY_S
    escalate_after_s: float = 2.0 * DAY_S
    byte_growth_fraction_per_day: float = 0.42
    file_growth_per_day: float = 48.0
    high_notice_repeat_s: float = 60.0 * 60.0
    # How long to wait before ASKING FOR A DRAIN AGAIN while pressure persists. The
    # queue-based dedup below cannot express this on its own: `sync_now` only STARTS a
    # drain (it returns in milliseconds and the drain then runs for minutes), so its
    # command row is finalized almost immediately and "no unfinished row" is true again
    # on the very next tick. 60 s is chosen against what the re-ask is FOR: if the drain
    # started, the guard learns that from falling observations, not from the queue, and
    # asking again sooner cannot help; if it never started, one minute is a prompt retry.
    sync_request_repeat_s: float = 60.0
    wedged_byte_fraction: float = 0.99
    wedged_file_count: int = 99
    storage_not_ready_persistent_count: int = 3
    # READ refusals in a row before health is DEGRADED (D69). Higher than LIST's 3 because
    # the drain waits 90 s between READs: five is about 7.5 minutes of refusals, past any
    # measured start-up scan (10 to 60+ s), which is the everyday cause of a refusal.
    read_not_ready_persistent_count: int = 5
    # How long a fall in the readings waits for the drain to report the files behind it
    # before it is logged as a loss. It must cover the drain's LIST and publish after the
    # READ that deleted the file (normally under a second; a LIST stall is 10 s).
    decrease_grace_s: float = 30.0

    def __post_init__(self) -> None:
        if self.max_storage_bytes <= 0:
            raise ValueError("max_storage_bytes must be positive")
        if (
            len(self.byte_thresholds) != 4
            or tuple(sorted(self.byte_thresholds)) != self.byte_thresholds
        ):
            raise ValueError("byte_thresholds must contain four ascending values")
        if (
            len(self.file_thresholds) != 4
            or tuple(sorted(self.file_thresholds)) != self.file_thresholds
        ):
            raise ValueError("file_thresholds must contain four ascending values")
        if self.notice_after_s <= 0 or self.escalate_after_s <= self.notice_after_s:
            raise ValueError("staleness escalation must follow its notice")
        if self.storage_not_ready_persistent_count < 1:
            raise ValueError("storage_not_ready_persistent_count must be positive")
        if self.read_not_ready_persistent_count < 1:
            raise ValueError("read_not_ready_persistent_count must be positive")
        if self.sync_request_repeat_s < 0:
            raise ValueError("sync_request_repeat_s must be non-negative")
        if self.decrease_grace_s < 0:
            raise ValueError("decrease_grace_s must be non-negative")


@dataclass(frozen=True)
class GuardResult:
    tier: str
    measured_tier: str
    previous_tier: Optional[str]
    health: str
    staleness: str
    transitioned: bool = False
    sync_enqueued: Optional[int] = None
    suppressed_sync_ids: tuple[int, ...] = ()
    event_ids: tuple[int, ...] = ()
    projected_fill_percent: Optional[float] = None
    projected_file_count: Optional[float] = None
    stale_age_s: Optional[float] = None

    @property
    def terminal(self) -> bool:
        return self.tier == WEDGED

    @property
    def degraded(self) -> bool:
        return self.health in (DEGRADED, WEDGED)

    @property
    def did_work(self) -> bool:
        return bool(
            self.transitioned
            or self.sync_enqueued is not None
            or self.suppressed_sync_ids
            or self.event_ids
        )


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _optional_number(raw: Optional[str], cast):
    if raw is None:
        return None
    try:
        value = cast(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value >= 0 else None


def _emit(conn: sqlite3.Connection, kind: str, payload: dict, now: float) -> int:
    cur = conn.execute(
        "INSERT INTO events (kind, payload, created_at) VALUES (?, ?, ?)",
        (kind, json.dumps(payload, separators=(",", ":"), sort_keys=True), _iso(now)),
    )
    return int(cur.lastrowid)


def _signal_document(raw: Optional[str]) -> dict:
    if not raw or raw.strip().lower() in ("0", "false", "none", "healthy"):
        return {"signals": {}}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        lowered = raw.lower()
        if "storage_not_ready" in lowered:
            return {"signals": {"storage_not_ready": {"count": 1}}}
        return {"signals": {"command_timeout": {"count": 1, "operation": raw}}}
    if isinstance(parsed, dict) and isinstance(parsed.get("signals"), dict):
        return parsed
    if isinstance(parsed, dict):
        reason = str(parsed.get("reason", "command_timeout")).lower()
        return {"signals": {reason: parsed}}
    if parsed:
        return {"signals": {"command_timeout": {"count": 1}}}
    return {"signals": {}}


def _write_signal(
    conn: sqlite3.Connection,
    signal: str,
    *,
    operation: Optional[str],
    now: float,
) -> None:
    document = _signal_document(_get_meta(conn, M_WEDGE_SUSPECT))
    signals = document.setdefault("signals", {})
    current = signals.get(signal)
    current = current if isinstance(current, dict) else {}
    count = int(current.get("count", 0)) + 1
    current.update(
        {
            "count": count,
            "first_at": float(current.get("first_at", now)),
            "last_at": now,
            "retry_allowed": False,
        }
    )
    if operation is not None:
        current["operation"] = str(operation)
    signals[signal] = current
    _set_meta(
        conn,
        M_WEDGE_SUSPECT,
        json.dumps(document, separators=(",", ":"), sort_keys=True),
    )


def _sync_already_pending(conn: sqlite3.Connection) -> bool:
    """Whether an un-finished ``sync_now`` is already queued or in flight.

    The guard ticks once a second, so while pressure persists it enqueued a fresh
    ``sync_now`` EVERY tick: 60 rows in 60 ticks, ~86,400 a day, and nothing prunes the
    commands table. The queue is not the right place to express "still under pressure" --
    one outstanding request already says that, and a second adds nothing the first will
    not do. An in-flight row (claimed, not yet completed) counts as pending too, so a
    slow drain does not accumulate a queue behind itself.

    THIS PREDICATE ALONE DOES NOT DELIVER THAT, which is why ``_sync_requested_recently``
    exists beside it and both are consulted. ``supervisor.tick`` runs this guard and THEN
    ``dispatch_capture_commands`` in the same pass, and ``sync_now`` only starts a drain,
    so the row enqueued here is finalized before the next tick looks at it: ``done_at IS
    NULL`` is false again one second later and the dedup window is zero ticks. The
    behaviour this docstring described was therefore never reached in production, and the
    test asserting it (``test_pressure_enqueues_one_sync_not_one_per_tick``) passes only
    because it never dispatches. Found 2026-07-31 when per-command logging made the churn
    audible at 2-3 log lines per second.
    """
    row = conn.execute(
        "SELECT 1 FROM commands WHERE kind='sync_now' AND done_at IS NULL LIMIT 1"
    ).fetchone()
    return row is not None


def _sync_requested_recently(
    conn: sqlite3.Connection, now: float, repeat_after_s: float
) -> bool:
    """Whether a drain was requested too recently to be worth asking again.

    The half of the dedup that survives dispatch. Keyed on the REQUEST time rather than
    on the command row, because the row stops being evidence the moment it is finalized
    while the drain it started is still running.

    ``repeat_after_s == 0`` disables the cooldown (every tick may ask), which is what the
    tests that want to observe the queue-based half in isolation pass.
    """
    if repeat_after_s <= 0:
        return False
    last = _optional_number(_get_meta(conn, M_LAST_SYNC_REQUEST_AT), float)
    if last is None:
        return False
    # A clock that jumped backwards (NTP step, an RTC correction) must not latch the
    # cooldown on forever: treat any future-dated stamp as "not recent".
    return 0.0 <= now - last < repeat_after_s


def latch_command_timeout(
    conn: sqlite3.Connection,
    operation: str,
    *,
    clock: Optional[Clock] = None,
) -> None:
    """Latch one DELETE/READ/flush/create timeout as non-retryable degradation."""

    now = _now_epoch(clock)
    with immediate_transaction(conn):
        _write_signal(conn, "command_timeout", operation=operation, now=now)


# The signal each refused operation is counted under. Two signals, not one: the firmware
# answers LIST from a copy it made at start-up (sd_card.c:2247-2260) while READs queue
# behind the SD worker, so a worker that never comes free (the L10 wedge) refuses every
# READ while LIST still answers, and READ has its own threshold (D69).
_NOT_READY_SIGNALS = {"LIST": "storage_not_ready", "READ": "read_not_ready"}


def record_storage_not_ready(
    conn: sqlite3.Connection,
    *,
    operation: str = "LIST",
    clock: Optional[Clock] = None,
) -> None:
    """Record one LIST or READ ``STORAGE_NOT_READY`` outcome for persistence tracking."""

    signal = _NOT_READY_SIGNALS[operation]
    now = _now_epoch(clock)
    with immediate_transaction(conn):
        _write_signal(conn, signal, operation=operation, now=now)


def clear_wedge_suspect_after_reboot(conn: sqlite3.Connection) -> None:
    """Explicitly clear the firmware command latch after a confirmed device reboot.

    The guard never calls this itself.  In particular, emergency guidance must not
    recommend rebooting merely to clear a timeout.
    """

    conn.execute("DELETE FROM meta WHERE key=?", (M_WEDGE_SUSPECT,))


def record_drain_success(
    conn: sqlite3.Connection,
    *,
    clock: Optional[Clock] = None,
) -> None:
    """Persist the drain layer's authoritative successful-drain timestamp."""

    now = _now_epoch(clock)
    with immediate_transaction(conn):
        _set_meta(conn, M_LAST_DRAIN_OK_AT, now)
        document = _signal_document(_get_meta(conn, M_WEDGE_SUSPECT))
        for signal in _NOT_READY_SIGNALS.values():
            document.get("signals", {}).pop(signal, None)
        if document.get("signals"):
            _set_meta(
                conn,
                M_WEDGE_SUSPECT,
                json.dumps(document, separators=(",", ":"), sort_keys=True),
            )
        else:
            conn.execute("DELETE FROM meta WHERE key=?", (M_WEDGE_SUSPECT,))


def _axis_tier(value: Optional[float], thresholds) -> str:
    if value is None:
        return UNKNOWN
    tier = NORMAL
    for candidate, threshold in zip(_PRESSURE_TIERS, thresholds):
        if value >= threshold:
            tier = candidate
    return tier


def _max_tier(*tiers: str) -> str:
    return max(tiers, key=lambda tier: _TIER_RANK[tier])


def _pressure_tier(
    used: Optional[int], files: Optional[int], config: GuardConfig
) -> str:
    byte_fraction = (
        None if used is None else float(used) / float(config.max_storage_bytes)
    )
    byte_tier = _axis_tier(byte_fraction, config.byte_thresholds)
    file_tier = _axis_tier(files, config.file_thresholds)
    if byte_tier == UNKNOWN and file_tier == UNKNOWN:
        return UNKNOWN
    return _max_tier(byte_tier, file_tier)


def _staleness(
    *,
    now: float,
    last_seen: Optional[float],
    last_drain: Optional[float],
    files: Optional[int],
    config: GuardConfig,
) -> tuple[str, Optional[float], list[str]]:
    ages: list[tuple[str, float]] = []
    if last_seen is not None:
        ages.append(("unseen", max(0.0, now - last_seen)))
    if last_drain is not None and (files is None or files > 0):
        ages.append(("undrained", max(0.0, now - last_drain)))
    if not ages:
        return FRESH, None, []
    age = max(value for _reason, value in ages)
    reasons = [reason for reason, value in ages if value > config.notice_after_s]
    if age > config.escalate_after_s:
        day = max(1, math.ceil((age - config.escalate_after_s) / DAY_S))
        return f"{ESCALATING}:{day}", age, reasons
    if age > config.notice_after_s:
        return NOTICE, age, reasons
    return FRESH, age, []


def _projected(
    used: Optional[int],
    files: Optional[int],
    unseen_age_s: Optional[float],
    config: GuardConfig,
) -> tuple[Optional[float], Optional[float], str]:
    if unseen_age_s is None:
        return None, None, UNKNOWN
    days = max(0.0, unseen_age_s) / DAY_S
    projected_percent = None
    projected_files = None
    if used is not None:
        projected_percent = (
            100.0 * used / config.max_storage_bytes
            + 100.0 * config.byte_growth_fraction_per_day * days
        )
    if files is not None:
        projected_files = files + config.file_growth_per_day * days
    projected_tier = _pressure_tier(
        None
        if projected_percent is None
        else round(projected_percent * config.max_storage_bytes / 100.0),
        None if projected_files is None else math.floor(projected_files),
        config,
    )
    return projected_percent, projected_files, projected_tier


def _guidance_payload(
    tier: str,
    health: str,
    *,
    timeout_latched: bool = False,
    not_ready_persistent: bool = False,
    read_not_ready_persistent: bool = False,
) -> dict:
    payload = dict(GUIDANCE[tier])
    if timeout_latched:
        payload["degraded"] = dict(DEGRADED_GUIDANCE)
    elif not_ready_persistent and health == DEGRADED:
        payload["degraded"] = dict(NOT_READY_GUIDANCE)
    elif read_not_ready_persistent and health == DEGRADED:
        payload["degraded"] = dict(READ_NOT_READY_GUIDANCE)
    return payload


def _signal_count(signals: dict, name: str) -> int:
    signal = signals.get(name)
    return int(signal.get("count", 0)) if isinstance(signal, dict) else int(bool(signal))


def _suppress_pending_sync(
    conn: sqlite3.Connection, now: float, reason: str
) -> tuple[int, ...]:
    """Finalize pending drains the device cannot serve, and SAY SO.

    This is the one place a capture command reaches a terminal state without passing
    through ``supervisor.dispatch_capture_commands``: the rows are stamped
    ``done_at``/``result`` here, so the dispatcher never claims them and never logs them.
    Until 2026-07-31 that made this the last remaining instance of the 2026-07-29 shape --
    an outcome that exists only in a database column -- and it sat at the TOP of the
    storage ladder, on the wedged/timeout-latched branch, where the operator most needs to
    know why a drain they are waiting for is not being attempted.
    """
    rows = conn.execute(
        "SELECT id FROM commands "
        "WHERE kind='sync_now' AND taken_at IS NULL AND done_at IS NULL ORDER BY id"
    ).fetchall()
    ids = tuple(int(row[0]) for row in rows)
    if not ids:
        return ()
    placeholders = ",".join("?" for _ in ids)
    stamp = _iso(now)
    conn.execute(
        f"UPDATE commands SET taken_at=?, taken_by='storage_guard', done_at=?, result=? "
        f"WHERE id IN ({placeholders}) AND taken_at IS NULL AND done_at IS NULL",
        (stamp, stamp, f"blocked: {reason}; no device retry attempted", *ids),
    )
    log.warning(
        "blocked %d pending drain command(s) %s without attempting the device: %s",
        len(ids),
        list(ids),
        reason,
    )
    return ids


class StorageGuard:
    """Evaluate and act on persisted device observations once per supervisor tick."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        clock: Optional[Clock] = None,
        config: Optional[GuardConfig] = None,
    ) -> None:
        self.conn = conn
        self._clock = clock
        self.config = config if config is not None else GuardConfig()

    def tick(self) -> GuardResult:
        now = _now_epoch(self._clock)
        config = self.config
        event_ids: list[int] = []
        sync_id: Optional[int] = None
        suppressed: tuple[int, ...] = ()

        with immediate_transaction(self.conn):
            used = _optional_number(_get_meta(self.conn, M_STORAGE_USED), int)
            files = _optional_number(_get_meta(self.conn, M_STORAGE_FILES), int)
            last_seen = _optional_number(_get_meta(self.conn, M_LAST_SEEN_AT), float)
            last_drain = _optional_number(
                _get_meta(self.conn, M_LAST_DRAIN_OK_AT), float
            )

            prior_used = _optional_number(_get_meta(self.conn, M_GUARD_USED), int)
            prior_files = _optional_number(_get_meta(self.conn, M_GUARD_FILES), int)
            # A DECREASE IS NOT EVIDENCE OF A DRAIN. It used to be taken as exactly that,
            # and stamped M_LAST_DRAIN_OK_AT -- which dropped the tier from emergency to
            # normal for the two cases that most need the alarm: a power-cycle reformat
            # (which this guard's own guidance warns destroys every recording on the
            # device) and the L8 all-zeros status read, both of which look like storage
            # falling to nothing. The guard cannot tell a drain from a wipe by
            # observation, because they look identical: only the drain layer knows, and
            # it says so file by file via record_file_removed. A fall that its credit does
            # not explain is logged as the anomaly it is rather than silently clearing
            # the alarm.
            judge_decrease(
                self.conn,
                now=now,
                prior=(prior_used, prior_files),
                current=(used, files),
                observed_at=observed_epoch(_get_meta(self.conn, M_STORAGE_UPDATED_AT)),
                grace_s=config.decrease_grace_s,
            )
            if used is not None:
                _set_meta(self.conn, M_GUARD_USED, used)
            if files is not None:
                _set_meta(self.conn, M_GUARD_FILES, files)

            measured_tier = _pressure_tier(used, files, config)
            signals = _signal_document(
                _get_meta(self.conn, M_WEDGE_SUSPECT)
            ).get("signals", {})
            timeout_latched = bool(signals.get("command_timeout"))
            not_ready_persistent = (
                _signal_count(signals, "storage_not_ready")
                >= config.storage_not_ready_persistent_count
            )
            read_not_ready_persistent = (
                _signal_count(signals, "read_not_ready")
                >= config.read_not_ready_persistent_count
            )
            near_full = (
                used is not None
                and used >= config.wedged_byte_fraction * config.max_storage_bytes
            ) or (
                files is not None and files >= config.wedged_file_count
            )
            is_wedged = near_full and (not_ready_persistent or read_not_ready_persistent)
            degraded_signal = (
                timeout_latched or not_ready_persistent or read_not_ready_persistent
            )
            health = WEDGED if is_wedged else DEGRADED if degraded_signal else HEALTHY
            tier = WEDGED if is_wedged else measured_tier

            previous_tier = _get_meta(self.conn, M_PRESSURE_TIER)
            previous_health = _get_meta(self.conn, M_HEALTH)
            transitioned = previous_tier is not None and previous_tier != tier
            initial_alert = previous_tier is None and tier not in (NORMAL, UNKNOWN)
            _set_meta(self.conn, M_PRESSURE_TIER, tier)
            _set_meta(self.conn, M_HEALTH, health)

            guidance = _guidance_payload(
                tier,
                health,
                timeout_latched=timeout_latched,
                not_ready_persistent=not_ready_persistent,
                read_not_ready_persistent=read_not_ready_persistent,
            )
            _set_meta(
                self.conn,
                M_GUIDANCE,
                json.dumps(guidance, separators=(",", ":"), sort_keys=True),
            )

            pressure_payload = {
                "type": "transition",
                "from": previous_tier,
                "to": tier,
                "measured_tier": measured_tier,
                "used_bytes": used,
                "capacity_bytes": config.max_storage_bytes,
                "fill_percent": (
                    None
                    if used is None
                    else 100.0 * used / config.max_storage_bytes
                ),
                "file_count": files,
                "guidance": guidance,
                "must_notify": tier not in (NORMAL, UNKNOWN),
                "terminal": tier == WEDGED,
                "sync_succeeded": False if tier == WEDGED else None,
            }
            if transitioned or initial_alert:
                event_ids.append(_emit(self.conn, E_PRESSURE, pressure_payload, now))
                if tier in _REPEATING_TIERS:
                    _set_meta(self.conn, M_LAST_PRESSURE_NOTICE_AT, now)
            elif tier in _REPEATING_TIERS:
                last_notice = _optional_number(
                    _get_meta(self.conn, M_LAST_PRESSURE_NOTICE_AT), float
                )
                if (
                    last_notice is None
                    or now - last_notice >= config.high_notice_repeat_s
                ):
                    reminder = dict(pressure_payload)
                    reminder["type"] = "reminder"
                    event_ids.append(_emit(self.conn, E_PRESSURE, reminder, now))
                    _set_meta(self.conn, M_LAST_PRESSURE_NOTICE_AT, now)

            # Seeding the unseen state with the QUIET default collapses what were two
            # verbatim payloads differing only in `from`. A first observation that is
            # already unhealthy still alarms (HEALTHY != health), and a first observation
            # that is healthy stays silent -- which is exactly what the two branches said,
            # said once. `from` keeps reporting None for a first observation, because
            # there genuinely was no previous state.
            if (previous_health if previous_health is not None else HEALTHY) != health:
                event_ids.append(
                    _emit(
                        self.conn,
                        E_HEALTH,
                        {
                            "from": previous_health,
                            "to": health,
                            "retry_allowed": not timeout_latched and health != WEDGED,
                            "terminal": health == WEDGED,
                            "guidance": guidance,
                            "sync_succeeded": False if health == WEDGED else None,
                        },
                        now,
                    )
                )

            staleness, stale_age, stale_reasons = _staleness(
                now=now,
                last_seen=last_seen,
                last_drain=last_drain,
                files=files,
                config=config,
            )
            unseen_age = (
                None if last_seen is None else max(0.0, now - last_seen)
            )
            projected_percent, projected_files, projected_tier = _projected(
                used, files, unseen_age, config
            )
            previous_staleness = _get_meta(self.conn, M_STALENESS)
            _set_meta(self.conn, M_STALENESS, staleness)
            if (
                previous_staleness if previous_staleness is not None else FRESH
            ) != staleness:
                event_ids.append(
                    _emit(
                        self.conn,
                        E_STALENESS,
                        {
                            "from": previous_staleness,
                            "to": staleness,
                            "age_hours": (
                                None if stale_age is None else stale_age / 3600.0
                            ),
                            "reasons": stale_reasons,
                            "last_seen_at": last_seen,
                            "last_drain_ok_at": last_drain,
                            "projected_fill_percent": projected_percent,
                            "projected_file_count": projected_files,
                            "projected_tier": projected_tier,
                            "projection_assumes_worn": True,
                            "guidance": dict(STALENESS_GUIDANCE),
                            "must_notify": staleness != FRESH,
                        },
                        now,
                    )
                )

            if timeout_latched or health == WEDGED:
                reason = (
                    "terminal wedged storage"
                    if health == WEDGED
                    else "device command API is degraded after a timeout or storage failure"
                )
                suppressed = _suppress_pending_sync(self.conn, now, reason)
            elif (
                _TIER_RANK[tier] >= _TIER_RANK[ELEVATED]
                and not _sync_already_pending(self.conn)
                and not _sync_requested_recently(
                    self.conn, now, config.sync_request_repeat_s
                )
            ):
                _set_meta(self.conn, M_LAST_SYNC_REQUEST_AT, now)
                sync_id = commands.enqueue(
                    self.conn,
                    "sync_now",
                    {
                        "reason": "storage_pressure",
                        "tier": tier,
                        "priority": "data_loss_prevention"
                        if tier in (CRITICAL, EMERGENCY)
                        else "forced",
                        "target": {
                            "byte_fraction_below": config.byte_thresholds[0],
                            "file_count_below": config.file_thresholds[0],
                        },
                    },
                )

        return GuardResult(
            tier=tier,
            measured_tier=measured_tier,
            previous_tier=previous_tier,
            health=health,
            staleness=staleness,
            transitioned=transitioned,
            sync_enqueued=sync_id,
            suppressed_sync_ids=suppressed,
            event_ids=tuple(event_ids),
            projected_fill_percent=projected_percent,
            projected_file_count=projected_files,
            stale_age_s=stale_age,
        )


def run(
    conn: sqlite3.Connection,
    *,
    clock: Optional[Clock] = None,
    config: Optional[GuardConfig] = None,
) -> GuardResult:
    """Functional entry point for callers that do not retain a guard instance."""

    return StorageGuard(conn, clock=clock, config=config).tick()

"""The audited command bus (plan task 12, rulings R4 and I8).

The shell and other processes never call capture code directly. They write a row
to the ``commands`` table; the daemon (for capture-lifecycle commands) or the
worker's coordinator thread (for everything else) claims it with single-take
semantics and acts. This is invariant I8: a capture source can never open without
a corresponding, auditable command row. Claiming uses V1's proven
``UPDATE ... WHERE id=? AND taken_at IS NULL`` single-take pattern so two
consumers never process the same command.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Optional

from . import runtime

log = logging.getLogger(__name__)

# Empty pendant on the paired device (design rulings D52 and D58). The row carries the
# person's confirmation, not a request: ``empty_pendant`` is enqueued from one site only,
# the guarded ``device.empty.start`` RPC, and the generic ``command`` RPC refuses both kinds.
# The supervisor refuses a row whose confirmation is stale, so one this bus re-dispatches
# after a crash (``reclaim_inflight``) never runs.
EMPTY_PENDANT_KINDS = frozenset({"empty_pendant", "empty_pendant_cancel"})

# Commands that act on the currently selected wearable and must NOT be enqueued
# while a cross-process wearable switch/forget handoff is active in SQLite.
WEARABLE_HANDOFF_KINDS = frozenset({
    "start_capture", "switch_source", "sync_now", "sync_cancel",
    "empty_pendant", "empty_pendant_cancel",
})
_HANDOFF_REQ_KEY = "device.handoff_request"
_HANDOFF_ACK_KEY = "device.handoff_ack"
_HANDOFF_TTL_S = 15.0


class WearableHandoffActiveError(ValueError):
    """Raised when a wearable command is refused because a wearable switch handoff is active."""


def has_pending_wearable_command(conn: sqlite3.Connection) -> bool:
    """True when any incomplete wearable-targeting command row exists in ``commands``."""
    kinds = tuple(sorted(WEARABLE_HANDOFF_KINDS))
    placeholders = ",".join("?" for _ in kinds)
    try:
        return (
            conn.execute(
                f"SELECT 1 FROM commands WHERE done_at IS NULL AND kind IN ({placeholders}) LIMIT 1",
                kinds,
            ).fetchone()
            is not None
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise

# Capture-lifecycle commands: consumed by the capture daemon ONLY.
CAPTURE_LIFECYCLE = frozenset({
    "start_capture", "stop_capture", "end_session", "switch_source",
    "accept_failover", "decline_failover", "sync_now", "sync_cancel", "add_marker",
}) | EMPTY_PENDANT_KINDS

# Everything else: consumed by the worker's coordinator thread.
WORKER_COMMANDS = frozenset({
    "set_title", "rename_session", "retry_segment", "retry_session",
    "ingest_paths", "reingest_file", "shutdown_for_update",
})

ALL_COMMANDS = CAPTURE_LIFECYCLE | WORKER_COMMANDS

# Which kinds each role is allowed to consume, and therefore to reclaim. A role may
# only ever reclaim its OWN kinds: the two roles share one store, so a supervisor
# clearing the worker's claims (or vice versa) would double-dispatch rows the other
# process is mid-execution on -- the exact failure the single-instance lock rules out
# WITHIN a role but cannot rule out ACROSS roles. reclaim_inflight enforces this from
# the presented lock token's role rather than trusting the caller's ``kinds`` argument.
ROLE_COMMANDS = {
    runtime.SUPERVISOR: CAPTURE_LIFECYCLE,
    runtime.WORKER: WORKER_COMMANDS,
}


@dataclass(frozen=True)
class CommandOutcome:
    """A handler's report that it did NOT do what the command asked, without raising.

    The bus finalizes a handler that returns None as ``ok``, which is right for handlers
    whose only failure mode is an exception. It is wrong for one that can DECLINE the work
    without raising: ``sync_now`` returns a failed outcome when the device runtime has no
    event loop or no drain orchestrator, so the drain may never have happened while nothing
    raised. Recording that as ``ok`` writes a false record of success onto a bus whose
    entire purpose is that capture side effects are auditable, and it compounds under
    storage pressure, where a drain is requested repeatedly.

    This paragraph used to describe ``sync_now`` as crossing "a timeout-bounded bridge that
    returns its default when the runtime is wedged". That was true when this class was
    written, and ``27b95bd`` removed it: bounding the wait cancelled every drain about eight
    seconds in, so ``DeviceRuntime.sync_now`` is now deliberately NOT bridged and has no
    ``timeout_s`` at all. Corrected 2026-07-31, after the stale phrasing was copied out of
    here into two new places before anyone checked it.

    Handlers that can fail quietly return this instead; everything else keeps returning
    None and is unaffected.
    """

    ok: bool
    detail: str = ""


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _in_clause(kinds: Iterable[str]) -> tuple[str, tuple[str, ...]]:
    """Build the `?,?,...` placeholder string and the value tuple for a
    `kind IN (...)` clause. One home for the idiom the claim/reclaim paths share."""
    wanted = tuple(kinds)
    return ",".join("?" for _ in wanted), wanted


def _handoff_blocks_enqueue(conn: sqlite3.Connection) -> bool:
    """True when a live wearable-switch handoff in ``meta`` forbids wearable commands."""
    try:
        rows = dict(
            conn.execute(
                "SELECT key, value FROM meta WHERE key IN (?, ?)",
                (_HANDOFF_REQ_KEY, _HANDOFF_ACK_KEY),
            ).fetchall()
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise
    raw_req = rows.get(_HANDOFF_REQ_KEY)
    if not raw_req:
        return False
    try:
        req = json.loads(raw_req)
        tok = str(req["token"])
        pid = req.get("pid")
        raw_ts = req.get("ts")
    except (ValueError, TypeError, KeyError):
        return False
    if isinstance(pid, int) and pid > 0:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        except OSError:
            return False
    raw_ack = rows.get(_HANDOFF_ACK_KEY)
    if raw_ack:
        try:
            ack = json.loads(raw_ack)
            if isinstance(ack, dict) and ack.get("token") == tok and ack.get("status") == "quiesced":
                return True
        except (ValueError, TypeError):
            pass
    if isinstance(raw_ts, str):
        try:
            stamp = datetime.fromisoformat(raw_ts)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - stamp).total_seconds() <= _HANDOFF_TTL_S:
                return True
        except ValueError:
            pass
    return False


def enqueue(conn: sqlite3.Connection, kind: str, payload: Optional[dict] = None) -> int:
    """Write a command row. Returns the command id. Raises on an unknown kind so a
    typo cannot silently enqueue a no-op, or when a wearable switch handoff is active."""
    if kind not in ALL_COMMANDS:
        raise ValueError(f"unknown command kind: {kind!r}")
    payload_json = json.dumps(payload) if payload is not None else None
    now_iso = _now()
    if kind in WEARABLE_HANDOFF_KINDS:
        own_txn = not getattr(conn, "in_transaction", False)
        if own_txn:
            conn.execute("BEGIN IMMEDIATE")
        try:
            if _handoff_blocks_enqueue(conn):
                raise WearableHandoffActiveError("wait for wearable switch to finish")
            cur = conn.execute(
                "INSERT INTO commands (kind, payload, created_at) VALUES (?,?,?)",
                (kind, payload_json, now_iso),
            )
            command_id = int(cur.lastrowid)
            if own_txn:
                conn.commit()
        except BaseException:
            if own_txn and getattr(conn, "in_transaction", False):
                conn.rollback()
            raise
    else:
        cur = conn.execute(
            "INSERT INTO commands (kind, payload, created_at) VALUES (?,?,?)",
            (kind, payload_json, now_iso),
        )
        command_id = int(cur.lastrowid)
    # INFO, and the ONLY log call in this module. It answers "was the command ever
    # WRITTEN?", which is a different question from "was it DISPATCHED?" and cannot be
    # answered by the supervisor's per-command line: a supervisor that is stopped, wedged,
    # or filtering the kind never reaches that line at all, and before this the row's
    # existence was recorded nowhere but the table.
    #
    # For the three `cli` sites the two questions are also answered in different FILES,
    # because `record` is its own role with its own `record.log`. The other three
    # (`device_controller` x2, `storage_guard`) run inside the supervisor process and land
    # in `supervisor.log` beside the dispatch line; there the value is the pairing, not the
    # separation. An earlier version of this comment claimed the cross-process split for
    # all six and was wrong for half of them.
    #
    # INFO AND NOT DEBUG, which is what this line said first and was self-defeating:
    # `logsetup.DEFAULT_LEVEL` is INFO, so at DEBUG the line is absent from every default
    # production run -- exactly the never-dispatched case it exists to catch would still
    # leave no evidence anywhere. A breadcrumb that only appears when an operator already
    # suspected the problem and re-ran with ESCUCHITO_LOG_LEVEL=DEBUG is not a breadcrumb.
    #
    # ON VOLUME. All six production call sites are event-driven: three in `cli` (an
    # operator command), two in `device_controller` (both tap-driven -- `_handle_tap`; the
    # link-death path enqueues nothing), and the storage guard's. The last one WAS
    # per-tick under sustained pressure, at 1 Hz, because its dedup only asked whether an
    # unfinished row existed and dispatch finalizes the row in the same tick; that is
    # fixed at the source by `sync_request_repeat_s`, not papered over here.
    log.info("enqueued command %s id=%s", kind, command_id)
    return command_id


def take_next(
    conn: sqlite3.Connection,
    kinds: Iterable[str],
    owner: Optional[str] = None,
    priority_id: Optional[int] = None,
) -> Optional[sqlite3.Row]:
    """Claim the oldest unclaimed command whose kind is in ``kinds``, atomically.
    Returns the claimed row, or None if there is nothing to do. Safe against a
    second consumer racing for the same row: the conditional UPDATE makes the
    claim exclusive, and we retry past rows another consumer won. ``owner``
    (``role:pid``) is recorded in ``taken_by`` as an audit trail of who claimed
    the row; it is not a lock (single-instance-per-role is enforced structurally
    by runtime.single_instance_lock, not by this column).

    ``priority_id`` moves ONE specific row to the front and does nothing else: it is
    queue ordering, not a second claim path. That row still passes the same kind
    filter, takes the same conditional UPDATE, and is finalized by the same caller
    loop, so it cannot skip a guard the FIFO rows go through. ``None`` (the default)
    is exactly FIFO: ``id IS NULL`` is false for every real row, so the CASE
    collapses to a constant and the order is unchanged.
    """
    placeholders, wanted = _in_clause(kinds)
    if not wanted:
        return None
    while True:
        row = conn.execute(
            f"SELECT id, kind, payload FROM commands "
            f"WHERE taken_at IS NULL AND kind IN ({placeholders}) "
            f"ORDER BY CASE WHEN id IS ? THEN 0 ELSE 1 END, id LIMIT 1",
            (*wanted, priority_id),
        ).fetchone()
        if row is None:
            return None
        cur = conn.execute(
            "UPDATE commands SET taken_at=?, taken_by=? WHERE id=? AND taken_at IS NULL",
            (_now(), owner, row["id"]),
        )
        if cur.rowcount == 1:
            return row
        # Lost the race for this row; another consumer took it. Try the next.


def complete(conn: sqlite3.Connection, command_id: int, result: Optional[str] = None) -> None:
    conn.execute(
        "UPDATE commands SET done_at=?, result=? WHERE id=?",
        (_now(), result, command_id),
    )


def reclaim_inflight(
    conn: sqlite3.Connection, kinds: Iterable[str], lock: runtime.InstanceLock
) -> list[sqlite3.Row]:
    """Recover commands of the given ``kinds`` that were claimed but never
    completed, clearing their claim so they are re-dispatched. Returns them.

    ``take_next`` claims a row (stamps ``taken_at``) and ``complete`` finishes it
    (stamps ``done_at``) in two separate autocommit transactions. If the consumer
    process dies between the two -- a crash, an OOM kill, a forced update -- the row
    is left ``taken_at IS NOT NULL AND done_at IS NULL``. Without recovery,
    ``take_next`` (which filters ``taken_at IS NULL``) would never see it again and
    the command would be lost forever: an interrupted ``stop_capture`` or
    ``end_session`` would strand the capture source open or the session in 'open'.

    SAFETY CONTRACT (load-bearing, and now ENFORCED by this signature). This may be
    called ONLY at role startup, while the caller holds its
    ``runtime.single_instance_lock(path, role=...)``, before its first ``take_next``,
    passing its OWN command set. The lock guarantees no other same-role consumer is
    alive, so every claimed-incomplete row of that role's kinds is PROVABLY abandoned
    by a dead predecessor, not stolen from a live peer. Without the lock this would be
    unsafe (it could clear a claim a live consumer is mid-execution on,
    double-dispatching); the lock is what makes it correct, which is why no per-row
    owner/lease check is needed here.

    Two of those three conditions are checked here rather than trusted:

    * ``lock`` must be a HELD ``runtime.InstanceLock``. It cannot be forged from a
      truthy stand-in, and a token whose context has already exited is refused, so
      "under the lock" is a property of the call, not of the caller's discipline.
    * ``kinds`` must be a subset of the presented role's own ``ROLE_COMMANDS``. A
      supervisor token cannot reclaim worker rows even if the caller passes
      ``WORKER_COMMANDS`` explicitly. The lock cannot establish this by itself: the
      two roles hold DIFFERENT locks and are legitimately alive at the same time, so
      cross-role kind-scoping is a separate guarantee that has to be checked.

    The remaining condition -- "before its first ``take_next``" -- is genuinely
    ordering, not a property of any argument, and stays the caller's obligation; the
    startup sequence in ``escuchito_core.startup`` is the one place that satisfies it.

    Because a reclaimed command may have partially executed before the crash,
    handlers MUST be idempotent (re-running ``stop_capture`` on an already-stopped
    source is a no-op, etc.). The clear-and-return is a single atomic statement
    (``UPDATE ... RETURNING``), so the rows returned are exactly the rows cleared;
    they are sorted oldest-first (SQLite does not order RETURNING rows) for a
    FIFO recovery log.
    """
    runtime.require_lock(lock, "reclaim_inflight")
    wanted_kinds = frozenset(kinds)
    permitted = ROLE_COMMANDS[lock.role]
    if not wanted_kinds <= permitted:
        raise ValueError(
            f"role {lock.role!r} may not reclaim {sorted(wanted_kinds - permitted)}; "
            f"a role reclaims only its own kinds (see ROLE_COMMANDS)"
        )
    # sorted(): a frozenset iterates in arbitrary order, and the bound parameters end
    # up in logs and test assertions. Order is irrelevant to an IN clause, so pin it.
    placeholders, wanted = _in_clause(sorted(wanted_kinds))
    if not wanted:
        return []
    rows = conn.execute(
        f"UPDATE commands SET taken_at=NULL, taken_by=NULL "
        f"WHERE taken_at IS NOT NULL AND done_at IS NULL AND kind IN ({placeholders}) "
        f"RETURNING id, kind, payload",
        wanted,
    ).fetchall()
    return sorted(rows, key=lambda r: r["id"])


def payload_of(row: sqlite3.Row) -> Optional[dict]:
    raw = row["payload"]
    return json.loads(raw) if raw else None

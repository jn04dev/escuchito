"""The one ordered startup sequence both long-running roles use (plan task 18).

Every crash-recovery mechanism this core has built is correct, tested, and was until
now UNREACHABLE: the run loops were stubs, so nothing acquired a lock, nothing
reconciled, nothing re-attached. This module is the production entry point those
mechanisms were waiting for, and it exists as ONE sequence rather than as two
hand-written role startups so the ordering cannot drift apart between them.

THE ORDER, AND WHY IT IS THIS ORDER
-----------------------------------
1. **Acquire the role's single-instance lock**, BEFORE opening the store. Every step
   below infers "abandoned by a dead predecessor" from leftover state; that inference
   is only sound once acquisition has proven no other instance of the role is alive.
   Opening the store first would mean a losing contender had already attached to the
   DB before discovering it must exit.
2. **Open and migrate the store.**
3. **Reconcile durable crash state** (worker only). Filesystem-and-DB repair: quarantine
   transition intents and publish intents. This runs BEFORE anything can gate, purge or
   publish, which is the precondition ``pipeline.quarantine`` relies on.
4. **Re-attach the session layer** (supervisor only): finalize the segment that was
   in flight when the previous process died, then either re-arm the session as
   resumable or close it.
5. **Reclaim in-flight commands LAST.** Reclaiming makes abandoned command rows
   dispatchable again, so it is the step that re-arms *future work*. Doing it after
   the repair steps means the first dispatch of that work sees an already-repaired
   world: a reclaimed ``end_session`` acts on a session whose crashed segment has been
   finalized, not on one still holding a phantom recorder.

ROLE SPLIT. The supervisor owns capture and session lifecycle; the worker owns
transcription, quarantine and publish. Steps 3 and 4 are therefore role-scoped, and
step 3's role assignment is load-bearing rather than tidy: two processes reconciling
concurrently is an actual hazard (see ``pipeline.recovery``), so exactly one role does
it. Both roles run steps 1, 2 and 5, each over its OWN command kinds.
"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator, Optional

from . import commands, runtime
from .config import Paths
from .db.migrations import open_db
from .pipeline.recovery import reconcile_all
from .pipeline.sessions import SessionEngine, Thresholds
from .pipeline.transcribe import reclaim_transcribing

log = logging.getLogger(__name__)


@dataclass
class Startup:
    """What the startup sequence acquired and repaired, handed to the run loop.

    ``lock`` is live for as long as the ``role_startup`` context is open and is the
    token the run loop passes to any further lock-gated operation.
    """

    role: str
    paths: Paths
    lock: runtime.InstanceLock
    conn: sqlite3.Connection
    reclaimed: list = field(default_factory=list)
    recovery: Optional[dict] = None
    reattached_session_id: Optional[int] = None
    reclaimed_segments: list = field(default_factory=list)

    def summary(self) -> str:
        """One log line describing what recovery actually did, for the run log."""
        parts = [f"role={self.role}", f"reclaimed={len(self.reclaimed)}"]
        if self.recovery is not None:
            errors = self.recovery.get("errors") or {}
            parts.append(f"recovery_passes={len(self.recovery) - 1}")
            parts.append(f"recovery_errors={len(errors)}")
        if self.reattached_session_id is not None:
            parts.append(f"reattached_session={self.reattached_session_id}")
        if self.reclaimed_segments:
            parts.append(f"reclaimed_segments={len(self.reclaimed_segments)}")
        return " ".join(parts)


@contextmanager
def role_startup(
    role: str,
    paths: Paths,
    *,
    now=None,
    thresholds: Optional[Thresholds] = None,
) -> Iterator[Startup]:
    """Run the startup sequence for ``role`` and yield the resulting handle.

    Raises ``runtime.AlreadyRunningError`` if another instance of the role holds the
    lock, which is the correct outcome: the second instance exits rather than becoming
    a second consumer of the same store. The store connection is closed and the lock
    released when the context exits.
    """
    if role not in runtime.LOCKED_ROLES:
        raise ValueError(
            f"role must be one of {sorted(runtime.LOCKED_ROLES)}, got {role!r}"
        )
    paths.ensure_dirs()

    # 1. lock BEFORE the store.
    with runtime.single_instance_lock(paths.lock_file(role), role=role) as lock:
        # 2. store.
        conn = open_db(paths.store)
        try:
            state = Startup(role=role, paths=paths, lock=lock, conn=conn)

            # 3. durable crash state (worker only).
            if role == runtime.WORKER:
                state.recovery = reconcile_all(
                    conn,
                    paths.home,
                    paths.staging_dir,
                    vault_root=paths.transcripts_dir,
                    lock=lock,
                )
                errors = state.recovery.get("errors") or {}
                for name, message in errors.items():
                    # reconcile_all isolates a failing pass so the others still run; a
                    # pass that failed is a real unrepaired artefact, so surface it at
                    # startup rather than leaving it only in the returned dict.
                    log.error("startup recovery pass %s did not complete: %s", name, message)

                # Revert segments a dead predecessor left stranded in 'transcribing'
                # back to 'captured' so this worker re-transcribes them. Like the
                # command reclaim below it re-arms abandoned work and so is done here,
                # under the lock, before the run loop makes its first claim.
                state.reclaimed_segments = reclaim_transcribing(conn, lock)

            # 4. session layer (supervisor only).
            if role == runtime.SUPERVISOR:
                engine = SessionEngine(conn, now, thresholds)
                state.reattached_session_id = engine.reattach(lock)

            # 5. commands last, over this role's own kinds.
            state.reclaimed = commands.reclaim_inflight(
                conn, commands.ROLE_COMMANDS[role], lock
            )
            log.info("startup complete: %s", state.summary())
            yield state
        finally:
            conn.close()

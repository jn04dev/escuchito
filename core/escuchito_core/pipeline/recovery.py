"""The single startup-recovery entry point: run every crash reconciler, in order.

WHY THIS EXISTS. Crash recovery had grown several reconcilers, each correct, each
tested, and each **unwired** -- and the only registry of that obligation was a sentence
inside each one's own docstring saying "NOT YET WIRED". Every new recovery mechanism
added an item to a checklist that nothing enforced, and each independently re-stated its
own caveat. That is how a mechanism ships built, proven and inert.

Registration is by construction here. Wiring the daemon (plan tasks 18/26) means calling
ONE function. Adding a reconciler later means adding one line to this module, which
cannot be forgotten the way "remember to also call it from startup" can be.

CURRENT STATUS: WIRED (Slice A unit 4, plan task 18). ``startup.role_startup`` calls this
for the worker role, in order and under the single-instance lock, and ``cli.main`` routes
the ``worker`` argv role into ``role_startup`` (``worker.run_worker``), so it runs on every
worker start. The HALF-WIRED notes each reconciler carried are cleared with this wiring.

WHAT IS *NOT* IN THIS LIST, AND WHY. Only two passes belong here, not five.
``reconcile_gate_intents`` is already the umbrella for the whole quarantine side: it
calls ``reconcile_delete_tombstones``, ``scavenge_partial_copies`` and
``scavenge_abandoned_reservations`` itself. Calling any of them again from here would be
duplicate work, and for the reservation scavenger it would be actively DESTRUCTIVE:
``protected`` must be the complete set of reservations referenced by intents that
committed, and the gate pass is the only place holding that view (it derives the set
from the raw intent rows before resolving them). A second call from here could only pass
a poorer set, and a reservation missing from ``protected`` is deleted while still live.
The correct registry is therefore smaller than the number of reconcilers, which is
exactly the kind of thing this module exists to make explicit rather than leave to a
caller's judgement.

ORDER. Gate intents first: they resolve quarantine transitions on hash evidence and can
move audio between the source and quarantine directories, so the publish pass should see
settled media. Publish intents last, because publish is the end of the pipeline. The two
are otherwise independent (different directories, different evidence).

Every reconciler requires an AUTOCOMMIT connection and takes the writer lock itself
where it needs one, so this must not be called inside a transaction.

LOCK-GATED, AND WHY IT MATTERS MORE HERE THAN IT LOOKS. Both passes decide, from
durable evidence, that an artefact is abandoned and may be resolved or deleted. That
inference is only sound when no other instance of the role is alive to be mid-flight
on the very artefact being judged -- and one pass is actively destructive:
``reconcile_gate_intents`` drives ``scavenge_partial_copies``, which unlinks the
abandoned-reservation namespace outright. So this takes a held ``InstanceLock`` as a
required argument, the same structural enforcement ``commands.reclaim_inflight`` uses.

WHICH ROLE RUNS IT. Exactly ONE, and it is the WORKER: it owns the two pipelines these
reconcilers repair (transcription's failed-quarantine transitions, and publish). Two
roles reconciling concurrently would be a genuine hazard rather than merely wasted
work, because ``reconcile_gate_intents`` derives the ``protected`` reservation set from
the intent rows it is resolving; a second concurrent pass can observe a set that no
longer matches the filesystem it is about to scavenge. The supervisor's startup
therefore does NOT call this (see ``escuchito_core.startup``).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Union

from .. import runtime
from ..db.tx import require_autocommit
from .gated_transition import reconcile_gate_intents
from .publish_intent import reconcile_publish_intents

log = logging.getLogger(__name__)


def reconcile_all(
    conn,
    app_support_root: Union[str, Path],
    staging_dir: Union[str, Path],
    *,
    vault_root: Union[str, Path],
    lock: runtime.InstanceLock,
) -> dict:
    """Run every crash reconciler and return a per-pass summary.

    Requires the WORKER's held single-instance lock (see the module docstring for why
    the role is pinned rather than merely "some lock").

    Each pass is isolated: one raising must not stop the others, because a single
    unrecoverable artefact should not block recovery of everything else. Failures are
    recorded under ``errors`` and logged with a traceback, never swallowed silently.
    """
    runtime.require_lock(lock, "startup recovery", runtime.WORKER)
    require_autocommit(conn, "startup recovery")
    summary: dict = {"errors": {}}

    def _run(name: str, fn) -> None:
        try:
            summary[name] = fn()
        except Exception as exc:  # noqa: BLE001 - one failed pass must not block the rest
            log.exception("startup recovery pass %s failed", name)
            summary["errors"][name] = f"{type(exc).__name__}: {exc}"

    _run("gate_intents", lambda: reconcile_gate_intents(
        conn, app_support_root, vault_root=vault_root))
    _run("publish_intents", lambda: reconcile_publish_intents(conn, staging_dir))
    return summary

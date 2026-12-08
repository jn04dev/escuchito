"""Kept audio: convert, check, record, remove the source; and daily expiry (AUD-1 to AUD-10).

``reconcile_step`` keeps the audio of one segment transcribed by 1.0.0 (never a
``legacy`` one, AUD-10); ``expire_loop`` deletes kept audio older than
``audio_retention_days`` once a day, as an app task (``app_tasks``). Lane L03 wrote the
stubs; lane L09 fills them.
"""
from __future__ import annotations

from . import convert, expire


def reconcile_step(ctx) -> int:
    """One unit of work; returns how much was done (0 when there was nothing to do).

    Called once per worker tick by ``reconciler.tick`` with a
    ``reconciler.ReconcileContext``. It must be idempotent, do at most one unit per call,
    and may raise: the reconciler logs the error and goes on to the next step (LIB-9,
    NFR-6)."""
    return convert.keep_one(ctx)


def expire_loop(ctx) -> None:
    """Daily expiry of kept audio (AUD-5). An app task: ``ctx`` is the
    ``services.ServiceContext`` and the loop ends when ``ctx.stop`` is set."""
    expire.loop(ctx)

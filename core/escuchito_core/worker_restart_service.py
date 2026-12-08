"""``processes.restart_worker``: a short call that resets the hour's count of unexpected worker exits and starts the worker again (ENG-12; spec appendix B).

A service module of the service list (``services.py``, plan 6.2), filled by lane L04: the
restart action of "Transcription stopped". It asks the app's restart guard
(``worker_restart.WorkerRestarts.restart``), which resets the hour's count and starts the
worker if none runs, and returns ``{"started": <bool>}``. It is refused before consent (no
child role starts before it), in a client app, and while the app shuts down.

The service list's context (``services.ServiceContext``, final in lane L03) carries no
handle on the app's children, so the app binds its guard to its own context before it
registers its services (``bind``). The binding is weak: it lasts as long as the context.
A context nobody bound has no worker to restart, and the call says so.
"""
from __future__ import annotations

import weakref

_GUARDS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def bind(ctx, restarts) -> None:
    """Give ``ctx`` the app's restart guard; the app calls it before registering."""
    _GUARDS[ctx] = restarts


def handlers(ctx) -> dict:
    """Method name to handler, each taking the request's params. ``ctx`` is the
    ``services.ServiceContext``."""

    def restart_worker(params) -> dict:
        if params not in (None, {}):
            raise ValueError("processes.restart_worker takes no params")
        restarts = _GUARDS.get(ctx)
        if restarts is None:
            raise RuntimeError("this process runs no worker to restart")
        if not ctx.settings().consent_accepted:
            raise ValueError("consent must be accepted before transcription starts")
        return restarts.restart()

    return {"processes.restart_worker": restart_worker}

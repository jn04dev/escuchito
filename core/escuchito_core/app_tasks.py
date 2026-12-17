"""The app process's periodic work: one thread for each entry of ``TASKS`` (plan 6.2).

``AppService.run`` calls ``start`` once, after the monitor thread, and only in the app
(never as a ``--client``). Each task is ``fn(ctx)`` with the ``services.ServiceContext``
and runs until ``ctx.stop`` is set. A task that raises is logged and ends alone: no task
can stop capture, the monitor or another task (NFR-6).

| Thread | Task | Filled by |
|---|---|---|
| ``local-review`` | the summary loop, moved out of ``app_service.py`` unchanged | L08 |
| ``audio-expiry`` | daily expiry of kept audio | L09 |
| ``library-fill`` | the first build of the index and of ``logical_day`` | L10 |
| ``auto-update`` | install updates automatically when idle (``updater/auto.py``) | v1.3 |
"""
from __future__ import annotations

import logging
import threading
from typing import Callable

from . import audio_store, summary_loop
from .library import index
from .updater import auto as auto_update

log = logging.getLogger(__name__)

TASKS = (
    ("local-review", summary_loop.run),
    ("audio-expiry", audio_store.expire_loop),
    ("library-fill", index.fill_job),
    ("auto-update", auto_update.run),
)


def _run(name: str, task: Callable, ctx) -> None:
    try:
        task(ctx)
    except Exception:  # noqa: BLE001 - one task's failure must not reach the others
        log.exception("app task %s stopped on an error", name)


def start(ctx, *, thread=threading.Thread) -> list:
    """Start every task on its own daemon thread, in ``TASKS`` order; returns the threads."""
    started = []
    for name, task in TASKS:
        worker = thread(target=_run, args=(name, task, ctx), name=name, daemon=True)
        worker.start()
        started.append(worker)
    return started

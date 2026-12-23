"""The worker's fresh start after a quiet spell: memory given back, a process at a time.

Unloading a model frees its weights, but not the engine under it: once a worker has
transcribed or labelled a recording, the native libraries, their caches and (on a Mac) the
engine's Metal threads stay until the process ends, about 200 MB for a worker that then does
nothing. So a worker that has loaded an engine and has had nothing to do for ``IDLE_S`` ends
itself with ``RECYCLE_EXIT``, and the app starts a new one at once, which loads no engine
until there is work. Folder and USB watchers, commands and timers run on in the new worker.

When it is due (``IdleRecycle.due``), all of:

* the app started this worker and restarts one that ends this way (``ENV``; a worker run by
  hand never ends itself);
* an engine was imported in this process: a worker that has done nothing has nothing to
  give back, so an idle app does not restart its worker over and over;
* nothing was done for ``IDLE_S``, and the worker is at least ``MIN_UPTIME_S`` old, which
  bounds the restarts whatever keeps loading an engine;
* nothing is under way or waiting: no open recording, no segment captured or being
  transcribed, no import half copied, no command for the worker.

It ends between two ticks, so no work is unfinished and no crash is counted: PD-4's marker is
not needed. ``worker_restart`` starts the next worker and counts no restart. The process
leaves with ``os._exit`` once its connection, lock and watchers are closed and the log is
flushed, so a native library that fails as it is torn down cannot turn this into a crash.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from typing import Callable

from . import commands

log = logging.getLogger(__name__)

RECYCLE_EXIT = 75      # sysexits.h's "try again"; nothing else in the core exits with it
IDLE_S = 120.0
MIN_UPTIME_S = 600.0
ENV = "ESCUCHITO_WORKER_RECYCLE"
ENGINES = ("transcribe_cpp", "sherpa_onnx")

_BUSY = (
    "SELECT EXISTS(SELECT 1 FROM sessions WHERE status = 'open') "
    "OR EXISTS(SELECT 1 FROM segments WHERE status IN ('recording', 'captured', 'transcribing')) "
    "OR EXISTS(SELECT 1 FROM ingest_files WHERE status = 'queued') "
    f"OR EXISTS(SELECT 1 FROM commands WHERE done_at IS NULL AND kind IN ({','.join('?' * len(commands.WORKER_COMMANDS))}))"
)


def engine_loaded() -> bool:
    """Whether this process has imported a speech or speaker engine."""
    return any(sys.modules.get(name) is not None for name in ENGINES)


class IdleRecycle:
    """Says when one worker process should end and be started afresh; see the module."""

    def __init__(self, conn, *, enabled=None, clock: Callable[[], float] = time.monotonic,
                 loaded: Callable[[], bool] = engine_loaded) -> None:
        self._conn, self._clock, self._loaded = conn, clock, loaded
        self._enabled = os.environ.get(ENV) == "1" if enabled is None else enabled
        self._started = self._last_work = clock()
        self.fired = False

    def worked(self) -> None:
        """The worker did something in this tick."""
        self._last_work = self._clock()

    def due(self) -> bool:
        """True when the worker should end now; it then ends with ``leave``."""
        now = self._clock()
        if (not self._enabled or now - self._last_work < IDLE_S
                or now - self._started < MIN_UPTIME_S or not self._loaded()):
            return False
        if self._conn.execute(_BUSY, tuple(commands.WORKER_COMMANDS)).fetchone()[0]:
            self._last_work = now
            return False
        log.info("idle for %d s with an engine loaded: ending, for the app to start a fresh worker",
                 now - self._last_work)
        self.fired = True
        return True


def leave() -> None:
    """End the process with ``RECYCLE_EXIT``, the log flushed (see the module docstring)."""
    logging.shutdown()
    os._exit(RECYCLE_EXIT)

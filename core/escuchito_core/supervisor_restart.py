"""The app starts its recorder (the ``supervisor`` child) again when it exits by itself.

The supervisor ends on a failure it cannot work through (``supervisor.tick``): its next start
runs the recovery sequence, which closes the part that was being recorded and keeps its
session open, paused, for 15 minutes. Before this, that next start was the app's next launch,
and the pendant and the microphone did nothing until then.

``worker_restart`` does the same for the worker, and the limit is the same: three restarts in
any hour. Two things differ:

* They are spaced (``DELAYS_S``: at once, after 30 s, after 5 minutes), because what ends a
  supervisor often lasts: a store another process keeps locked, or the supervisor of an app
  that has just quit and still holds the role's lock.
* After the third it is not given up. Nothing on screen starts a supervisor, so the next
  restart is made when the hour allows one. Until then ``status`` reports the exit, as before.

A stop the app makes needs no notice here: ``AppService._end_child`` forgets the child under
``lock``, which ``watch`` holds too, so only an exit nobody asked for is ever seen.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from .worker_restart import WINDOW_S

log = logging.getLogger(__name__)

DELAYS_S = (0.0, 30.0, 300.0)   # before the hour's first, second and third restart


class SupervisorRestarts:
    """The restart policy for one app's supervisor child; see the module docstring.

    ``start`` starts the child; ``current`` returns the one the app holds, or None; ``lock``
    is the app's one-start-or-stop-at-a-time lock (``WorkerRestarts.lock``); ``stop`` is set
    when the app shuts down; ``client`` is true in a client app, which owns no children."""

    def __init__(self, *, start: Callable[[], None], current: Callable[[], Any],
                 lock: Any, stop: threading.Event, client: Callable[[], bool],
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._start, self._current, self._lock = start, current, lock
        self._stop, self._client, self._clock = stop, client, clock
        self._restarts: deque = deque()         # clock times of the restarts in the window
        self._seen: Any = None                  # the exited child a restart is planned for
        self._start_at: Optional[float] = None  # when; None once it was made

    def watch(self) -> None:
        """One monitor pass: plan a restart when the child has exited, and make it when due."""
        if not self._lock.acquire(blocking=False):
            return   # a start or stop is under way; the next pass sees its result
        try:
            child = self._current()
            if (self._client() or self._stop.is_set() or child is None
                    or child.poll() is None):
                return
            now = self._clock()
            if child is not self._seen:
                self._seen, self._start_at = child, self._next_start(now)
                log.warning("the supervisor exited by itself (code %s); starting it again in "
                            "%.0f s", child.returncode, self._start_at - now)
            if self._start_at is None or now < self._start_at:
                return
            self._restarts.append(now)
            self._start_at = None
            try:
                self._start()
            except Exception:  # noqa: BLE001 - the monitor loop must outlive a failed start
                log.exception("could not restart the supervisor; trying again later")
                self._seen = None   # the next pass plans the next one
        finally:
            self._lock.release()

    def _next_start(self, now: float) -> float:
        while self._restarts and now - self._restarts[0] >= WINDOW_S:
            self._restarts.popleft()
        made = len(self._restarts)
        return now + DELAYS_S[made] if made < len(DELAYS_S) else self._restarts[0] + WINDOW_S

"""ENG-12: the app restarts a worker that exits unexpectedly, at most three times an hour.

Without this, a native crash in the engine or the speaker runtime stalls the queue until
the app is restarted (0.2.10 only reported the dead child). ``app_service.AppService``
owns the worker child and holds one ``WorkerRestarts``; its monitor loop calls ``watch``
every half second.

WHAT COUNTS. An exit is unexpected unless the app started the stop itself or the worker
lost its lock to another worker:

* A stop the app makes (shutdown, an update, consent turned off, a settings restart) is
  announced with ``stopping(child)`` before it happens. That writes PD-4's marker first
  (``asr.attempts.mark_deliberate_stop``), so the next worker start counts no crash
  (ENG-7, SPK-1), and the child's exit is neither restarted nor counted. A worker that
  has already exited when the app stops it is not announced: its exit was a crash. An
  update is a request the worker acts on by itself (``stop_by_request``): announced just
  before the request is made, and taken back if making it fails, so nothing stays marked.
* A worker started while another holds the worker lock dies in the frozen
  ``runtime.single_instance_lock`` with ``AlreadyRunningError``: exit code 1. So an exit
  with a positive code while another process holds the lock file's ``flock`` is not
  counted. The kernel's lock decides, not the PID the file names: that PID stays after
  its holder exits, and may be reused. The guard starts the worker again after
  ``LOCK_RETRY_S``, in case the other was a worker of an app that has just quit (with its
  parent gone it stops at the end of its current tick) and this app would otherwise have
  no worker until it restarts. After ``LOCK_RETRIES`` such exits in a row the next counts
  as unexpected, so a lock that stays held ends in "Transcription stopped", not a retry
  every 30 s for ever. A counted lock-held exit is started again after ``LOCK_RETRY_S``
  too, so the hour's restarts take minutes, not seconds, while an orphaned worker finishes
  its queue. A stop the app makes starts a new run: the lock-held exits before it no
  longer count toward the ones in a row.
* A worker that has been idle ends itself to give its engine's memory back
  (``worker_idle``), with the exit code ``RECYCLE_EXIT``. A new one is started on the same
  pass, and it is not counted. An update asked for just as it ended is not lost: its request
  waits in the store, the new worker answers it, and that worker's exit is the expected one.
* Any other exit (a signal, a plain ``kill``, a raised exception) is restarted while fewer
  than ``RESTART_LIMIT`` restarts happened in the last ``WINDOW_S`` seconds. The fourth is
  not: ``stopped`` turns true, which the app's status carries as "Transcription stopped",
  and recording and the pendant are untouched (the supervisor is another child). A restart
  that cannot start the worker shows the same state, so the user gets the restart action;
  so does one refused because consent is off (no child role starts without it).

A marker that cannot be written is logged and the stop goes on: one stop may then count.

``restart`` is ``processes.restart_worker`` (``worker_restart_service``): it resets the
hour's count and starts the worker if none runs, through the same start as a restart, so
a start that fails keeps "Transcription stopped" and raises. A client app (``app
--client``) owns no children, so its guard watches nothing and refuses a restart.

ONE START OR STOP AT A TIME. ``lock`` serialises every start and stop of a child: the app
takes it in ``_start_child`` and ``_stop_child``. ``watch`` only tries it and skips the pass
when a start or stop is under way, so a restart never interleaves with a settings restart
and the monitor never waits behind a stop.
"""
from __future__ import annotations

import fcntl
import logging
import os
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from .asr import attempts
from .config import ConfigError
from .worker_idle import RECYCLE_EXIT

log = logging.getLogger(__name__)

RESTART_LIMIT = 3
WINDOW_S = 3600.0
LOCK_RETRY_S = 30.0
LOCK_RETRIES = 3


class WorkerRestarts:
    """The restart policy for one app's worker child; see the module docstring.

    ``start`` starts the worker child; ``current`` returns the child the app holds, or None;
    ``paths`` returns the app's ``config.Paths``; ``stop`` is set when the app shuts down;
    ``client`` is true in a client app; ``consent`` is the user's consent, without which
    the guard starts no worker (the app passes its setting). ``clock`` is monotonic seconds."""

    def __init__(self, *, start: Callable[[], None], current: Callable[[], Any],
                 paths: Callable[[], Any], stop: threading.Event, client: Callable[[], bool],
                 consent: Callable[[], bool], clock: Callable[[], float] = time.monotonic) -> None:
        self._start, self._current, self._paths = start, current, paths
        self._stop, self._client, self._consent, self._clock = stop, client, consent, clock
        self.lock = threading.RLock()
        self._restarts: deque = deque()     # clock times of the restarts in the window
        self._expected: Any = None          # the child the app is stopping, or asked to stop
        self._seen: Any = None              # the last exited child handled
        self._gave_up: Any = None           # the child whose exit was not restarted
        self._retry_at: Optional[float] = None   # when to start after a lock-held exit
        self._held_in_a_row = 0             # consecutive lock-held exits

    @property
    def restarts(self) -> int:
        """Restarts in the last hour."""
        with self.lock:
            self._prune()
            return len(self._restarts)

    @property
    def stopped(self) -> bool:
        """True while the worker the guard did not restart is still the app's worker."""
        return self._gave_up is not None and self._current() is self._gave_up

    def recycling(self, child) -> bool:
        """``child`` ended itself while idle and the next ``watch`` starts its successor."""
        return child.poll() == RECYCLE_EXIT and not self.stopped and not self._client()

    def stopping(self, child) -> bool:
        """The app is about to stop ``child`` on purpose. True when this wrote the marker."""
        if child is None or child.poll() is not None:
            return False
        with self.lock:
            self._expected = child
            self._held_in_a_row, self._retry_at = 0, None   # the next start begins a new run
            try:
                return attempts.mark_deliberate_stop(self._paths())
            except Exception:  # noqa: BLE001 - the stop goes on; the next start may count it
                log.exception("could not write the deliberate-stop marker; the next worker "
                              "start may count this stop as a crash")
                return False

    def stop_by_request(self, request: Callable[[], Any]) -> Any:
        """Ask the worker to stop with ``request()`` (it then exits by itself): ``stopping``
        first, so the marker is on disk before the worker can exit, then the request. If the
        request raises, the child is no longer expected and a marker this call wrote is
        removed, so a later crash is restarted and counted; a removal that fails is logged,
        and the marker then stays until the next worker start clears it. Refused, with
        nothing asked or marked, in a client app (the desktop app's guard would restart the
        worker it stops) and while no worker runs (the next one would answer the request,
        and its exit would count)."""
        if self._client():
            raise RuntimeError("ask for the update in the desktop app")
        with self.lock:
            child = self._current()
            if child is None or child.poll() is not None:
                raise RuntimeError("no worker is running to stop for the update")
            expected, wrote = self._expected, self.stopping(child)
            try:
                return request()
            except BaseException:
                self._expected = expected
                if wrote:
                    try:
                        attempts.clear_stop_marker(self._paths())
                    except Exception:  # noqa: BLE001 - the request's own error is raised
                        log.exception("could not remove the deliberate-stop marker")
                raise

    def watch(self) -> None:
        """One monitor pass: act on the worker's exit, once per exit."""
        if not self.lock.acquire(blocking=False):
            return   # a start or stop is under way; the next pass sees its result
        try:
            child = self._current()
            if (self._client() or self._stop.is_set() or child is None
                    or child.poll() is None):
                return
            if child is self._seen:
                if self._retry_at is not None and self._clock() >= self._retry_at:
                    self._retry_at = None
                    log.info("starting the worker again after it lost its lock")
                    self._start_or_give_up(child)
                return
            self._seen, self._retry_at = child, None
            if child.returncode == RECYCLE_EXIT:
                asked = child is self._expected
                if self._start_or_give_up(child) is None and asked:
                    self._expected = self._current()
                return
            held = child is not self._expected and self._lost_the_lock(child)
            self._held_in_a_row = self._held_in_a_row + 1 if held else 0
            if child is self._expected:
                return
            if held and self._held_in_a_row <= LOCK_RETRIES:
                self._retry_at = self._clock() + LOCK_RETRY_S
                log.info("the worker exited because another worker holds its lock; "
                         "starting it again in %d s", LOCK_RETRY_S)
                return
            if held:
                log.warning("the worker lost its lock %d times in a row; this exit counts",
                            self._held_in_a_row)
            self._prune()
            if len(self._restarts) >= RESTART_LIMIT:
                self._gave_up = child
                log.error("the worker exited unexpectedly (code %s), %d times within an hour; "
                          "not restarting it: transcription stopped",
                          child.returncode, RESTART_LIMIT + 1)
                return
            self._restarts.append(self._clock())
            log.warning("the worker exited unexpectedly (code %s); restart %d of %d this hour",
                        child.returncode, len(self._restarts), RESTART_LIMIT)
            if held:   # spaced as the uncounted retries are; the pass above starts it
                self._retry_at = self._clock() + LOCK_RETRY_S
                return
            self._start_or_give_up(child)
        finally:
            self.lock.release()

    def _start_or_give_up(self, child) -> Optional[Exception]:
        """Start the worker, for a restart or a restart request; if that fails, or consent is
        off (C5: no child role starts without it), show "Transcription stopped" so the user
        gets the restart action, rather than leave a dead worker with nothing on screen, and
        return the error."""
        try:
            if not self._consent():
                raise RuntimeError("consent must be accepted before transcription starts")
            self._start()
        except Exception as exc:  # noqa: BLE001 - the monitor loop must outlive a failed start
            log.exception("could not restart the worker: transcription stopped")
            self._gave_up = child
            return exc
        return None

    def restart(self) -> dict:
        """``processes.restart_worker``: start the worker if none runs; reset the hour's count.
        A start that fails raises its error and resets nothing: the hour's count and any
        pending lock-held retry stay, and the guard shows "Transcription stopped"."""
        if self._client():
            raise RuntimeError("restart the worker in the desktop app")
        if self._stop.is_set():
            raise RuntimeError("the app is shutting down")
        with self.lock:
            child = self._current()
            started = child is None or child.poll() is not None
            if started:
                log.info("restarting the worker on request")
                error = self._start_or_give_up(child)
                if error is not None:
                    raise error
            self._restarts.clear()
            self._gave_up = self._retry_at = None
            self._held_in_a_row = 0
            return {"started": started}

    def _prune(self) -> None:
        now = self._clock()
        while self._restarts and now - self._restarts[0] >= WINDOW_S:
            self._restarts.popleft()

    def _lost_the_lock(self, child) -> bool:
        """Exit code 1 (any positive code) while another process holds the worker lock: a
        non-blocking ``flock`` probe of the lock file, held only for an instant, while no
        start can run (both hold ``lock``)."""
        if (child.returncode or 0) <= 0:
            return False
        try:
            fd = os.open(self._paths().lock_file("worker"), os.O_RDONLY)
        except (OSError, ConfigError):   # ConfigError: PD-5 refused the lock path
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # released by the close
        except BlockingIOError:
            return True
        except OSError:
            return False
        finally:
            os.close(fd)
        return False

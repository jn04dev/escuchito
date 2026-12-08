"""Long calls off the RPC read loop (spec appendix B, SAT-28).

The core answers every method on one read loop (``rpc/server.py``), and the shell gives a
method 30 seconds (``main.rs:78``). So a call that can take longer than a second
(``models.download``, ``export.write``, the first index build, anything slow) does not do
its work in the handler: it calls ``ctx.jobs.submit(kind, fn)``, returns
``{"job_id": id}`` at once, and the job reports through the ``job_progress`` push. This
replaces the one special case the server had, which ran ``jev.connect`` and ``jev.test`` on
threads of their own.

A job's ``fn(job)`` runs on its own daemon thread. It may call ``job.progress(**fields)``
as it goes, and should read ``job.cancelled`` (set by ``cancel``) between units of work.
Every push is ``{"job_id", "kind", "state", ...}``: ``running`` with ``progress``, then one
of ``done`` (with ``result``), ``failed`` (with ``error``) or ``cancelled``. A push that
fails (the front end has gone) is logged and the job carries on.

A job is ``cancelled`` only if ``fn`` read ``job.cancelled`` as set (``is_set`` or
``wait``), which is how it learns to stop early. A cancel that comes after its last look
cannot stop it: the work is done, and so is the push, with its result. A job whose thread
cannot be started is forgotten and reported ``failed``, and ``submit`` raises the error.
"""
from __future__ import annotations

import itertools
import logging
import threading
from typing import Any, Callable

log = logging.getLogger(__name__)

PUSH = "job_progress"


class _CancelFlag(threading.Event):
    """``Job.cancelled``: an ``Event`` that records whether the job has read it as set."""
    seen = False

    def is_set(self) -> bool:
        self.seen = self.seen or super().is_set()
        return self.seen

    def wait(self, timeout: float | None = None) -> bool:
        self.seen = self.seen or super().wait(timeout)
        return self.seen


class Job:
    """What a job's ``fn`` gets: its id and kind, ``progress`` and ``cancelled``."""

    def __init__(self, job_id: int, kind: str, report: Callable[..., None]) -> None:
        self.id = job_id
        self.kind = kind
        self.cancelled = _CancelFlag()
        self._report = report

    def progress(self, **fields: Any) -> None:
        self._report(self, "running", {"progress": fields})


def _thread(target: Callable[[], None], name: str) -> None:
    threading.Thread(target=target, name=name, daemon=True).start()


class JobRunner:
    def __init__(self, push: Callable[[str, dict], None], *, start: Callable = _thread) -> None:
        self._push = push
        self._start = start
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._running: dict[int, Job] = {}
        self._blocked_kinds: frozenset[str] = frozenset()

    def block_kinds(self, kinds: frozenset[str]) -> None:
        """Atomically refuse new jobs in ``kinds`` (e.g., during update shutdown handoff)."""
        with self._lock:
            self._blocked_kinds = frozenset(kinds)

    def submit(self, kind: str, fn: Callable[[Job], Any]) -> int:
        """Start ``fn`` on its own thread and return the job's id at once."""
        if not isinstance(kind, str) or not kind:
            raise ValueError("a job needs a kind")
        with self._lock:
            if kind in self._blocked_kinds:
                raise RuntimeError("Escuchito is restarting to install an update")
            job = Job(next(self._ids), kind, self._report)
            self._running[job.id] = job
        try:
            self._start(lambda: self._run(job, fn), f"job-{kind}")
        except Exception as exc:
            with self._lock:
                self._running.pop(job.id, None)
            self._report(job, "failed", {"error": f"{type(exc).__name__}: {exc}"})
            raise
        return job.id

    def cancel(self, job_id: int) -> bool:
        """Ask a running job to stop; False when no such job is running."""
        with self._lock:
            job = self._running.get(job_id)
        if job is None:
            return False
        job.cancelled.set()
        return True

    def has_active_kinds(self, kinds: frozenset[str] | set[str]) -> bool:
        """True when any running job has a kind in ``kinds``."""
        with self._lock:
            return any(job.kind in kinds for job in self._running.values())

    def _run(self, job: Job, fn: Callable[[Job], Any]) -> None:
        try:
            result = fn(job)
        except Exception as exc:  # noqa: BLE001 - a job's failure is reported, not raised
            log.warning("job %s (%s) failed", job.id, job.kind, exc_info=True)
            state, fields = "failed", {"error": f"{type(exc).__name__}: {exc}"}
        else:
            state, fields = "done", {"result": result}
        finally:
            with self._lock:
                self._running.pop(job.id, None)
        if job.cancelled.seen:
            state, fields = "cancelled", {}
        if not self._report(job, state, fields) and state == "done":
            self._report(job, "failed", {"error": "the job's result could not be sent"})

    def _report(self, job: Job, state: str, fields: dict) -> bool:
        try:
            self._push(PUSH, {"job_id": job.id, "kind": job.kind, "state": state, **fields})
            return True
        except Exception:  # noqa: BLE001 - a lost front end must not stop the job
            log.warning("job %s (%s): %s push not sent", job.id, job.kind, state, exc_info=True)
            return False

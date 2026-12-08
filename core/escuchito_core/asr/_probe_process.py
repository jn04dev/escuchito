"""Killable child-process execution for ASR benchmark probes."""
from __future__ import annotations

import logging
import multiprocessing
import pickle
import signal
import threading
import time
from multiprocessing.connection import Connection
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .backend import ASRBackend

log = logging.getLogger(__name__)

# Hung launch boundaries tolerated before the runner refuses to spawn another worker.
# Each one is a daemon thread parked inside Process.start() holding a Process, its
# pickled target payload and pipe state, none of which the parent can reclaim. One is
# already a platform-level fault; a handful means process creation is wedged and every
# further probe would add to the pile rather than measure anything.
MAX_ABANDONED_LAUNCHES = 4

if TYPE_CHECKING:
    from .benchmark import BenchmarkCandidate


class ProbeWatchdogTimeout(TimeoutError):
    """Raised when an isolated probe stage exceeds its real-time bound."""


class ProbeWorkerError(RuntimeError):
    """Raised when an isolated probe worker fails without a local exception."""

    def __init__(self, message: str, *, ram_failure: bool = False) -> None:
        super().__init__(message)
        self.ram_failure = ram_failure


class ProbeWorkerReclaimError(RuntimeError):
    """Raised when an isolated probe worker cannot be stopped and reaped."""


def _probe_stage_timeout(
    candidate_key: str,
    stage: str,
    timeout_seconds: float,
) -> ProbeWatchdogTimeout:
    """Build the consistent timeout reported for a backend probe stage."""

    return ProbeWatchdogTimeout(
        f"probe queue item {candidate_key!r} backend {stage} did not return "
        f"within {timeout_seconds:.3f}s"
    )


_RAM_FAILURE_EXIT_CODES = frozenset(
    {
        -int(signal.SIGKILL),
        -int(signal.SIGABRT),
        128 + int(signal.SIGKILL),
        128 + int(signal.SIGABRT),
    }
)


def _reclaim_process(
    worker: multiprocessing.Process,
    candidate_key: str,
    timeout_seconds: float,
    *,
    terminate_first: bool,
) -> None:
    """Stop and reap a worker using independently bounded escalation steps."""

    if terminate_first and worker.is_alive():
        worker.terminate()
    worker.join(timeout_seconds)
    if worker.is_alive():
        worker.terminate()
        worker.join(timeout_seconds)
    if worker.is_alive():
        worker.kill()
        worker.join(timeout_seconds)
    if worker.is_alive():
        raise ProbeWorkerReclaimError(
            f"probe worker for {candidate_key!r} could not be reclaimed"
        )


class _ProcessStartState:
    """Coordinate a bounded caller with the thread performing ``start``."""

    def __init__(
        self,
        worker: multiprocessing.Process,
        candidate_key: str,
        reclaim_timeout_seconds: float,
    ) -> None:
        self.worker = worker
        self.candidate_key = candidate_key
        self.reclaim_timeout_seconds = reclaim_timeout_seconds
        self.done = threading.Event()
        self.error: BaseException | None = None
        self._lock = threading.Lock()
        self._finished = False
        self._cancelled = False

    def start(self) -> None:
        """Start the process, reclaiming it later if the caller timed out."""

        try:
            self.worker.start()
        except BaseException as error:
            self.error = error
        with self._lock:
            self._finished = True
            cancelled = self._cancelled
            self.done.set()

        if not cancelled:
            return
        try:
            if self.worker.pid is not None:
                _reclaim_process(
                    self.worker,
                    self.candidate_key,
                    self.reclaim_timeout_seconds,
                    terminate_first=True,
                )
        finally:
            if self.worker.pid is not None and not self.worker.is_alive():
                self.worker.close()

    def cancel_if_pending(self) -> bool:
        """Transfer eventual worker cleanup to the launch thread if still busy."""

        with self._lock:
            if self._finished:
                return False
            self._cancelled = True
            return True


class _ReadWatchdog:
    """Kill a worker out-of-band if a framed ``recv`` misses its deadline."""

    def __init__(
        self,
        worker: multiprocessing.Process,
        timeout_seconds: float,
    ) -> None:
        self.worker = worker
        self.timeout_seconds = timeout_seconds
        self._cancelled = threading.Event()
        self._timed_out = threading.Event()
        self._thread = threading.Thread(
            target=self._watch,
            name=f"{worker.name}-read-watchdog",
            daemon=True,
        )

    @property
    def timed_out(self) -> bool:
        return self._timed_out.is_set()

    def start(self) -> None:
        self._thread.start()

    def cancel(self) -> None:
        self._cancelled.set()
        self._thread.join()

    def _watch(self) -> None:
        if self._cancelled.wait(self.timeout_seconds):
            return
        self._timed_out.set()
        try:
            if self.worker.is_alive():
                self.worker.kill()
        except (OSError, ValueError):
            # A concurrent worker exit also closes the pipe and releases recv().
            pass


def _worker_exit_is_ram_failure(
    exitcode: int | None,
    *,
    construction_succeeded: bool,
) -> bool:
    """Classify an unreported worker exit without conflating watchdog kills.

    A KNOWN exit code is authoritative: only codes consistent with an out-of-memory
    kill count as RAM. This was previously ``construction_succeeded or exitcode in
    ...``, and the post-construction caller passes True, so EVERY unreported death
    was reported as a RAM failure. A segfault on a corrupt model, or an illegal
    instruction, then steered the user to "free RAM / use a smaller model" for a
    problem no amount of memory fixes.

    An UNKNOWN exit code (``None``: the child vanished without a status) is the
    genuinely ambiguous case, and there RAM is the useful reading, but only once the
    child had got past construction."""

    if exitcode is None:
        return construction_succeeded
    return exitcode in _RAM_FAILURE_EXIT_CODES


def _send_worker_failure(connection: Connection, error: BaseException) -> None:
    """Send a backend failure without depending on arbitrary exception pickling."""

    if isinstance(error, MemoryError):
        connection.send(("memory_error", str(error)))
        return
    try:
        pickle.dumps(error)
    except BaseException:
        connection.send(
            (
                "remote_error",
                type(error).__module__,
                type(error).__qualname__,
                str(error),
            )
        )
    else:
        connection.send(("exception", error))


def _probe_worker_main(
    backend_factory_payload: bytes,
    connection: Connection,
) -> None:
    """Own one backend for its complete probe lifecycle in a child process."""

    try:
        try:
            backend_factory = pickle.loads(backend_factory_payload)
            backend = backend_factory()
            if not isinstance(backend, ASRBackend):
                raise TypeError("candidate factory must return an ASRBackend")
        except BaseException as error:
            _send_worker_failure(connection, error)
            return
        connection.send(("ok", None))

        while True:
            try:
                command, argument = connection.recv()
            except EOFError:
                return
            if command == "stop":
                return
            try:
                if command == "load":
                    backend.load()
                elif command == "transcribe":
                    backend.transcribe(argument)
                else:
                    raise ValueError(
                        f"unknown probe worker command: {command!r}"
                    )
            except BaseException as error:
                _send_worker_failure(connection, error)
                return
            connection.send(("ok", None))
    finally:
        connection.close()


class _ProcessProbeRunner:
    """Run a candidate in a persistent, killable child process.

    ``stage_timeout_seconds`` separately bounds process launch, backend
    construction, and every load or transcription command. The reclaim timeout
    bounds each wait for graceful exit, termination, or forced kill.
    """

    def __init__(self, *, reclaim_timeout_seconds: float) -> None:
        if reclaim_timeout_seconds <= 0:
            raise ValueError("reclaim timeout must be positive")
        self.reclaim_timeout_seconds = float(reclaim_timeout_seconds)
        self._context = multiprocessing.get_context("spawn")
        # Launch threads whose Process.start() never returned. Cleanup is delegated to
        # the launch thread and only runs once start() returns, so a permanently hung
        # start retains the daemon thread, the Process, its target payload and pipe
        # state forever. See _start_worker for why they are tracked rather than freed.
        self._abandoned_launches: list[_ProcessStartState] = []
        self._abandoned_lock = threading.Lock()

    def abandoned_launch_count(self) -> int:
        """Launch boundaries still held by a hung ``Process.start``.

        Non-zero means the platform did not return from process creation, which no
        amount of parent-side timeout can undo. Exposed so a caller (and the benchmark
        harness in particular) can surface the condition instead of inferring it from
        growing memory."""
        with self._abandoned_lock:
            self._abandoned_launches = [
                state for state in self._abandoned_launches if not state.done.is_set()
            ]
            return len(self._abandoned_launches)

    def _record_abandoned_launch(self, state: "_ProcessStartState") -> None:
        """Retain a hung launch boundary, and refuse to start more once they pile up.

        The state object is kept deliberately: the launch thread still references the
        Process, so dropping our reference frees nothing and only removes our ability
        to observe it. Completed entries are reaped on every call, so a launch that
        eventually returns costs nothing.

        Past the cap this RAISES on the next probe rather than launching another
        worker. Repeated benchmark retries against a wedged process-creation path were
        the accumulation the leak actually produced; continuing to spawn into it turns
        a diagnosable stall into unbounded resource growth."""
        with self._abandoned_lock:
            self._abandoned_launches = [
                item for item in self._abandoned_launches if not item.done.is_set()
            ]
            self._abandoned_launches.append(state)
            count = len(self._abandoned_launches)
        log.error(
            "probe worker launch abandoned with Process.start() still pending "
            "(%d outstanding); the platform has not returned from process creation",
            count,
        )

    def __call__(
        self,
        candidate: BenchmarkCandidate,
        wav_path: str | Path,
        samples: int,
        clock: Callable[[], float],
        stage_timeout_seconds: float,
    ) -> float:
        if stage_timeout_seconds <= 0:
            raise ValueError("stage timeout must be positive")
        parent_connection, child_connection = self._context.Pipe(duplex=True)
        worker = self._context.Process(
            target=_probe_worker_main,
            args=(candidate._backend_factory_payload, child_connection),
            name=f"benchmark-probe-{candidate.key}",
        )
        started = False
        try:
            self._start_worker(
                worker,
                candidate.key,
                stage_timeout_seconds,
            )
            started = worker.pid is not None
            child_connection.close()

            construction_deadline = time.monotonic() + stage_timeout_seconds
            self._receive_stage(
                parent_connection,
                worker,
                candidate.key,
                "construction",
                construction_deadline,
                stage_timeout_seconds,
            )

            self._run_stage(
                parent_connection,
                worker,
                candidate.key,
                "load",
                None,
                stage_timeout_seconds,
            )

            elapsed = 0.0
            for _ in range(samples):
                started_at = clock()
                self._run_stage(
                    parent_connection,
                    worker,
                    candidate.key,
                    "transcribe",
                    str(wav_path),
                    stage_timeout_seconds,
                )
                sample_elapsed = clock() - started_at
                if sample_elapsed < 0:
                    raise ValueError("monotonic clock moved backwards")
                elapsed += sample_elapsed

            parent_connection.send(("stop", None))
            _reclaim_process(
                worker,
                candidate.key,
                self.reclaim_timeout_seconds,
                terminate_first=False,
            )
            return elapsed
        except BaseException:
            if started:
                _reclaim_process(
                    worker,
                    candidate.key,
                    self.reclaim_timeout_seconds,
                    terminate_first=True,
                )
            raise
        finally:
            parent_connection.close()
            child_connection.close()
            if started and not worker.is_alive():
                worker.close()

    def _start_worker(
        self,
        worker: multiprocessing.Process,
        candidate_key: str,
        timeout_seconds: float,
    ) -> None:
        """Start a worker without letting ``Process.start`` pin the caller.

        KNOWN REMAINING GAP. Cleanup is delegated to the launch thread and runs only
        once ``worker.start()`` RETURNS. If process creation hangs permanently the
        thread, Process, target payload and pipe state are retained for the life of the
        process, and a partially-created OS child may have no usable PID to reclaim.
        The parent cannot fix that from here: no timeout can unwind a thread parked in
        the platform's spawn path. The durable fix is to run process creation behind a
        killable SUPERVISOR PROCESS so a timed-out parent can terminate and reap the
        whole launcher boundary; that is a redesign of process creation and is still
        tracked in the Wave-4 carry-forward PIC (item 5), NOT done here.

        What IS closed here is the accumulation, which is the part that actually reached
        users: repeated benchmark retries used to pile up one hung launcher each, with
        nothing counting them. They are now tracked, logged, and capped, so a wedged
        spawn path fails loudly and finitely instead of growing silently."""

        outstanding = self.abandoned_launch_count()
        if outstanding >= MAX_ABANDONED_LAUNCHES:
            raise ProbeWatchdogTimeout(
                f"refusing to launch probe queue item {candidate_key!r}: "
                f"{outstanding} previous worker launch(es) are still pending inside "
                f"Process.start() and cannot be reclaimed; process creation is wedged"
            )

        state = _ProcessStartState(
            worker,
            candidate_key,
            self.reclaim_timeout_seconds,
        )
        launch_thread = threading.Thread(
            target=state.start,
            name=f"{worker.name}-launcher",
            daemon=True,
        )
        launch_thread.start()
        if not state.done.wait(timeout_seconds):
            if state.cancel_if_pending():
                # Cancellation transfers eventual cleanup to the launch thread.
                # Give it one independently bounded reclaim window to disclose a
                # genuine launch failure that happened just after the deadline.
                if (
                    not state.done.wait(self.reclaim_timeout_seconds)
                    or state.error is None
                ):
                    if not state.done.is_set():
                        # start() is STILL parked: this boundary is unreclaimable, so
                        # record it rather than dropping it silently on the way out.
                        self._record_abandoned_launch(state)
                    raise ProbeWatchdogTimeout(
                        f"probe queue item {candidate_key!r} process launch did "
                        f"not return within {timeout_seconds:.3f}s"
                    )
            else:
                # ``start`` completed on the deadline boundary before cancellation
                # took ownership. Consume its result rather than report a false
                # timeout or leak a successfully started worker.
                state.done.wait()

        if state.error is not None:
            raise state.error

    @classmethod
    def _run_stage(
        cls,
        connection: Connection,
        worker: multiprocessing.Process,
        candidate_key: str,
        stage: str,
        argument: object,
        timeout_seconds: float,
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        try:
            connection.send((stage, argument))
        except (BrokenPipeError, EOFError, OSError) as error:
            worker.join(0)
            raise ProbeWorkerError(
                f"probe worker for {candidate_key!r} exited before {stage} "
                f"with code {worker.exitcode}",
                ram_failure=_worker_exit_is_ram_failure(
                    worker.exitcode,
                    construction_succeeded=True,
                ),
            ) from error
        cls._receive_stage(
            connection,
            worker,
            candidate_key,
            stage,
            deadline,
            timeout_seconds,
        )

    @staticmethod
    def _receive_stage(
        connection: Connection,
        worker: multiprocessing.Process,
        candidate_key: str,
        stage: str,
        deadline: float,
        timeout_seconds: float,
    ) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not connection.poll(remaining):
            raise _probe_stage_timeout(candidate_key, stage, timeout_seconds)
        read_remaining = deadline - time.monotonic()
        if read_remaining <= 0:
            raise _probe_stage_timeout(candidate_key, stage, timeout_seconds)
        watchdog = _ReadWatchdog(worker, read_remaining)
        watchdog.start()
        response: object | None = None
        read_error: EOFError | OSError | None = None
        try:
            response = connection.recv()
        except (EOFError, OSError) as error:
            read_error = error
        finally:
            # Cancel and join first so ``timed_out`` is a settled result. A timeout
            # that killed the child takes precedence over exit/RAM classification;
            # an independent pipe failure is classified only below.
            watchdog.cancel()

        if watchdog.timed_out:
            raise _probe_stage_timeout(
                candidate_key,
                stage,
                timeout_seconds,
            ) from read_error
        if read_error is not None:
            worker.join(0)
            raise ProbeWorkerError(
                f"probe worker for {candidate_key!r} exited during {stage} "
                f"with code {worker.exitcode}",
                ram_failure=_worker_exit_is_ram_failure(
                    worker.exitcode,
                    construction_succeeded=stage != "construction",
                ),
            ) from read_error
        if not isinstance(response, tuple) or not response:
            raise ProbeWorkerError(
                f"probe worker for {candidate_key!r} returned an invalid response"
            )

        response_kind = response[0]
        if response_kind == "ok":
            return
        if response_kind == "memory_error":
            raise MemoryError(response[1])
        if response_kind == "exception":
            error = response[1]
            if isinstance(error, BaseException):
                raise error
        if response_kind == "remote_error" and len(response) == 4:
            module_name, type_name, message = response[1:]
            raise ProbeWorkerError(
                f"backend {stage} raised {module_name}.{type_name}: {message}"
            )
        raise ProbeWorkerError(
            f"probe worker for {candidate_key!r} returned an invalid failure"
        )

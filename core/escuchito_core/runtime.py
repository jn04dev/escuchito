"""Process runtime helpers shared by the roles (plan task 12)."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Union

# The roles that take a single-instance lock. The cli role is a short-lived client
# and takes none; it reaches the core over RPC rather than opening the store.
SUPERVISOR = "supervisor"
WORKER = "worker"
LOCKED_ROLES = frozenset({SUPERVISOR, WORKER})


class AlreadyRunningError(RuntimeError):
    """Raised when a role's single-instance lock is already held by another process."""


class LockNotHeldError(RuntimeError):
    """Raised when an operation requiring the single-instance lock is handed a token
    that is not (or is no longer) held, or one belonging to a different role."""


class InstanceLock:
    """Proof of possession of a role's single-instance lock.

    This exists to make a precondition STRUCTURAL that was previously prose. Several
    recovery operations -- ``commands.reclaim_inflight``, ``pipeline.recovery.reconcile_all``,
    ``SessionEngine.reattach`` -- are correct ONLY when no other instance of the role
    is alive, because each treats leftover in-flight state as provably abandoned by a
    dead predecessor rather than as work a live peer is mid-execution on. Taking this
    token as a REQUIRED argument means a caller cannot reach those operations without
    having actually acquired the lock: the ordering is enforced by the call signature
    instead of by a docstring nobody re-reads.

    A token is only obtainable from ``single_instance_lock`` (which mints it after the
    ``flock`` succeeds) and is marked not-held when that context exits, so a token
    captured and used after release fails loudly rather than silently authorising an
    unguarded reclaim.
    """

    __slots__ = ("role", "path", "_held")

    def __init__(self, role: str, path: Path) -> None:
        self.role = role
        self.path = path
        self._held = True

    @property
    def held(self) -> bool:
        """True while the owning ``single_instance_lock`` context is still open."""
        return self._held

    def _release(self) -> None:
        self._held = False

    def require_held(self, operation: str, role: Union[str, None] = None) -> None:
        """Raise unless this token is still held (and, if ``role`` is given, belongs
        to that role). Call at the top of any operation whose safety argument rests on
        single-instance-ness."""
        if not self._held:
            raise LockNotHeldError(
                f"{operation} requires a HELD single-instance lock; the token for role "
                f"{self.role!r} was already released (its context exited)"
            )
        if role is not None and self.role != role:
            raise LockNotHeldError(
                f"{operation} requires the {role!r} single-instance lock, but the token "
                f"presented belongs to role {self.role!r}"
            )

    def __repr__(self) -> str:  # pragma: no cover - diagnostic only
        state = "held" if self._held else "released"
        return f"<InstanceLock role={self.role!r} {state} path={str(self.path)!r}>"


def require_lock(value, operation: str, role: Union[str, None] = None) -> InstanceLock:
    """Validate that ``value`` is a held ``InstanceLock`` and return it.

    Rejects a non-token outright (``None``, ``True``, a path, a stub object with a
    ``held`` attribute) so a caller cannot satisfy the signature with a value that
    proves nothing. This is the single home for the check every lock-gated operation
    performs.
    """
    if not isinstance(value, InstanceLock):
        raise LockNotHeldError(
            f"{operation} requires a runtime.InstanceLock obtained from "
            f"single_instance_lock(); got {type(value).__name__}"
        )
    value.require_held(operation, role)
    return value


@contextmanager
def single_instance_lock(
    path: Union[str, Path], *, role: str
) -> Iterator[InstanceLock]:
    """Hold an exclusive advisory lock for this process's lifetime, or refuse.

    Yields an :class:`InstanceLock` token to pass to the lock-gated operations; see
    that class for why the token exists.

    This is the structural single-instance guarantee the command-bus recovery
    depends on: a role (supervisor / worker) MUST acquire its lock BEFORE opening
    the store and hold it for the whole run. Acquisition failure means another
    instance of that role is alive, so this one exits (raise AlreadyRunningError)
    rather than run a second consumer against the same DB.

    The lock is a BSD ``flock`` bound to the open file description, so the KERNEL
    releases it on ANY process death (crash, kill, power loss) with no stale-lock
    cleanup and no PID-reuse hazard. That is what lets ``commands.reclaim_inflight``
    treat every claimed-incomplete row as provably abandoned: at the moment this
    lock is acquired, no prior holder is alive.

    POSIX only (macOS/Linux); the Windows equivalent lands with the Windows
    runtime primitives (plan task 54) behind this same seam. ``fcntl`` is imported
    lazily so this module stays importable on Windows.
    """
    import fcntl

    if role not in LOCKED_ROLES:
        raise ValueError(
            f"role must be one of {sorted(LOCKED_ROLES)}, got {role!r}; the token's role "
            f"is what scopes a reclaim to its own command kinds, so it cannot be free text"
        )
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # Open WITHOUT truncating (no O_TRUNC): a losing contender must not blank the
    # live holder's recorded PID before its own flock fails. The lock file is a
    # STABLE inode we never unlink -- unlinking on release opens a flock+unlink race
    # where a successor locks the still-linked inode, the departing holder unlinks
    # the path, and a third process then creates a FRESH inode at the same path and
    # locks that, leaving two "exclusive" holders (the exact double-instance this
    # lock exists to prevent).
    fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)
    f = os.fdopen(fd, "r+")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        f.close()
        raise AlreadyRunningError(
            f"another instance already holds the lock at {p} "
            f"(is a {p.stem} already running?)"
        ) from exc
    token = InstanceLock(role, p)
    try:
        # We hold the lock now: safe to (over)write our PID as the audit value.
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
        yield token
    finally:
        # Mark the token released BEFORE dropping the kernel lock, so a token retained
        # past the context can never be presented during the window where the lock is
        # already gone but the token still claims to be held.
        token._release()
        # Release by unlocking + closing only; the file stays on disk (stable inode).
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        f.close()


@contextmanager
def pidfile(path: Union[str, Path]) -> Iterator[None]:
    """Write this process's PID to ``path`` for the run, remove it on exit.

    A real liveness check (is the PID actually our process, guarding against PID
    reuse) is a per-OS concern built in the capture/runtime tasks; this only
    manages the file lifecycle.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(os.getpid()), encoding="utf-8")
    try:
        yield
    finally:
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def install_stop_signals(stop) -> None:
    """Install SIGINT/SIGTERM handlers that set the ``stop`` event, so a run loop
    exits cleanly (releasing its single-instance lock and letting a restart run
    recovery). One home for the handler the supervisor, worker, and record client
    each need. Best-effort: ``signal.signal`` raises ValueError off the main thread
    (some test harnesses), which is fine -- the caller drives ``stop`` directly then."""
    import signal

    watch_parent(stop)

    def _handler(_signum, _frame):
        stop.set()

    try:
        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)
    except ValueError:
        pass


def watch_parent(stop, *, interval_s: float = 1.0):
    """Stop a child role if the app that owns it dies, including SIGKILL.

    The app sets its own PID in the child's environment. A changed parent is
    sufficient evidence: reparenting happens before that PID could be reused.
    Standalone CLI roles deliberately have no parent contract.
    """
    import threading
    value = os.environ.get("ESCUCHITO_PARENT_PID")
    if not value:
        return None
    try:
        parent = int(value)
    except ValueError:
        raise ValueError("ESCUCHITO_PARENT_PID must be an integer") from None
    if parent <= 1:
        raise ValueError("ESCUCHITO_PARENT_PID must identify the owning app")

    def observe():
        while not stop.wait(interval_s):
            if os.getppid() != parent:
                stop.set()
                break

    thread = threading.Thread(target=observe, name="escuchito-parent", daemon=True)
    thread.start()
    return thread

"""Log handler wiring: the ``setup()`` half that the capture port deferred.

``capture/_log.py`` rehomed V1's ``omi_scribe.log.get`` accessor and said outright that
"the ``setup()`` half of V1's log module (root handler wiring) is owned by the daemon
runtime, not this port". Nothing ever came to own it, so until 2026-07-29 this package had
**33 loggers and 206 call sites and NOT ONE HANDLER**.

BE PRECISE ABOUT WHAT THAT COST, twice over, because both of the obvious summaries are
wrong and this project treats a confident false comment as a defect class.

**It was not "every log call went nowhere".** With no handler anywhere, Python falls back
to ``logging.lastResort``, a stderr handler fixed at WARNING with no formatter (so
``Formatter()``'s default ``"%(message)s"``). The **121 sites at WARNING and above did
reach stderr**, just bare: no timestamp, no logger name, no level, and nowhere but the
terminal of a foreground process someone happened to be watching. The **85 sites at DEBUG
and INFO** (15 + 70) were dropped earlier still, by ``isEnabledFor`` against the root's
default WARNING. Those are the ones carrying the ordinary progress of a capture.

**And 2026-07-29 was not silent because "nothing raised".** It DID raise.
``DeviceCaptureController.start_capture`` saw ``_await_first_frame()`` return False, called
``_abandon(writer)`` (which deliberately leaves the empty 44-byte staging WAV for the
sweep) and raised ``RuntimeError("device audio produced no frame; capture not started")``.
``supervisor.dispatch_capture_commands`` caught it and wrote it to the ``commands.result``
column, and **``commands.py`` contains no log calls at all**. So the evidence existed, in
the database, naming its own cause, and was never offered to any logger at any level.

That matters for scope: installing handlers did NOT close that gap, and this module never
claimed to. It was closed separately on 2026-07-31, where it belonged -- in
``supervisor.dispatch_capture_commands``, which now logs every command outcome (ok at
INFO, a non-raising failure at WARNING, a raise at ERROR with its traceback), and in
``commands.enqueue``, which records that a row was written at all. Handlers are what make
those reachable; they are not what created them. What handlers DO buy on their own is the
tier that was truly discarded: the ``CaptureRouter`` routing decision is INFO, and it is
the one fact that would have named the bug in seconds instead of a permissions test, an
in-process controller run and a staging-filename comparison.

FOUR CHOICES HERE ARE DELIBERATE.

1. **The ``escuchito_core`` logger is configured, never the root logger.** A library that
   configures the root logger steals the output of whatever embeds it, and the Tauri shell
   (task 34) will embed this core. Same shape as V1, which configured a named
   ``omi_scribe`` root. ``propagate`` is off so records stop here rather than reaching an
   ambient root handler and printing twice.

2. **One install site, in ``cli.main``, for every role it dispatches.** Not three calls in
   ``run_supervisor`` / ``run_worker`` / ``run_record``. L17 in this project's lessons is
   exactly that failure: the RTC guard was wired into the daemon connect path and not the
   CLI one, so it was absent from precisely the path an operator uses when the daemon is
   down.

   **Two honest limits on that claim, because as first written it was false.** (a) The
   frozen binary is the intended packaging and DOES NOT EXIST YET -- there is no
   PyInstaller spec, no ``pyproject.toml``, no ``console_scripts``; RUNBOOK.md still reads
   "TODO: PyInstaller onedir of the core". Today the only entry is ``__main__.py`` ->
   ``cli.main``, so the claim holds by accident of there being nothing else, and task 41
   must be WRITTEN to preserve it rather than assumed to. (b) ``asr/_probe_process.py``
   already spawns children via ``multiprocessing.get_context("spawn")``, and a spawned
   child inherits no handlers. It calls ``backend.load()`` / ``backend.transcribe()``,
   which is where ``mlx_backend``'s INFO lines live, so those records vanish. Nothing in
   ``escuchito_core`` calls the benchmark today, so this is latent; it goes live the moment
   first-run calibration is wired, and the fix then is a ``QueueHandler`` to the parent
   rather than a second ``install`` in the child (two processes must not append to one
   role file -- see ``logfile_for``).

3. **A bad ``ESCUCHITO_LOG_LEVEL`` warns and falls back; it does not raise.** ``config``
   hard-fails on a malformed ``config.toml`` because a typo there silently redirects
   TRANSCRIPTS, and silent divergence of output location is the failure this core is built
   to avoid. A log level is a different class: refusing to start a capture daemon over a
   mistyped diagnostic setting would lose audio to protect nothing. Silently ignoring it is
   also wrong -- an operator who sets DEBUG, sees no DEBUG, and concludes the code path
   never ran has been actively misled -- so the bad value is named on stderr at WARNING.

   **``0`` and ``NOTSET`` are refused for that exact reason.** They parse cleanly, so the
   first version accepted them without complaint -- and ``setLevel(0)`` on a non-root
   logger means "inherit", which with ``propagate=False`` resolves to the root's WARNING.
   An operator typing the conventional "log everything" value therefore got LESS than the
   default, in silence: choice 3's own stated failure, delivered by choice 3's own code.

4. **The log file rotates.** ``{home}/logs/`` shares a volume with ``staging/`` (the only
   host copy of pulled audio) and the SQLite store. Measured growth is slow -- 104
   bytes/minute on a live supervisor, about 52 MiB/year, against 116 GiB free -- so this is
   insurance rather than a live risk, and the earlier "unbounded growth is an accepted
   operational limit" note was a comment standing in for a one-argument fix. Note there is
   NO host disk-space guard anywhere in this core (``disk_usage``/``statvfs`` appear
   nowhere); the storage guard watches the DEVICE's flash. That gap is real and is not this
   module's to close.

Still out of scope, deliberately: structured JSON and log shipping.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from typing import Optional, TextIO, Tuple

from .config import Paths

# Override the level for every role. Names (case-insensitive) or a positive integer.
ENV_LEVEL = "ESCUCHITO_LOG_LEVEL"

# The package logger this module owns. Every logger in the core is a child of it: 19
# modules use `logging.getLogger(__name__)` under `escuchito_core.*`, and the capture
# port's `_log.get` manufactures 15 more names under `escuchito_core.capture.*`. So
# configuring this one point captures all 34. (18/33 until 2026-07-31, when `commands`
# gained the enqueue line; recount rather than adjust if a module is added or removed.)
PACKAGE_LOGGER = "escuchito_core"

# V1's format plus the PID. The PID is not decoration: `run_cli` spawns a child in the
# WORKER role, so two processes can hold the same role file open, and without a PID an
# operator reads the child's startup and recovery lines as a restart of the live daemon.
FORMAT = "%(asctime)s %(levelname)s [%(process)d] %(name)s %(message)s"

DEFAULT_LEVEL = logging.INFO

# Rotation bounds (choice 4). Five files of 4 MiB caps the role at 20 MiB, which is about
# four months of supervisor INFO at the measured rate.
MAX_BYTES = 4 * 1024 * 1024
BACKUP_COUNT = 4


def resolve_level(raw: Optional[str]) -> Tuple[int, Optional[str]]:
    """Turn an ``ESCUCHITO_LOG_LEVEL`` value into a level, plus a complaint or None.

    Returned rather than logged here so the caller can emit the complaint AFTER the
    handler exists; a warning about the log configuration that is itself discarded by
    the missing log configuration would be a poor joke.
    """
    if raw is None:
        return DEFAULT_LEVEL, None
    text = raw.strip()
    if not text:
        return DEFAULT_LEVEL, None

    try:
        # An integer is a legal level and lets an operator ask for something between the
        # named tiers; logging itself treats levels as ints throughout.
        value = int(text)
    except ValueError:
        pass
    else:
        # Refused, not accepted: see choice 4 in the module docstring. <= 0 is NOTSET or
        # nonsense, and NOTSET on this logger means "inherit", which with propagate=False
        # lands on the root's WARNING -- quieter than the default, from a value an operator
        # typed meaning "everything".
        if value <= 0:
            return DEFAULT_LEVEL, (
                f"{ENV_LEVEL}={raw!r} is not a usable level: {value} means NOTSET/inherit, "
                f"which resolves QUIETER than the default here (WARNING, since this logger "
                f"does not propagate). Use DEBUG for maximum verbosity. "
                f"Using {logging.getLevelName(DEFAULT_LEVEL)}"
            )
        return value, None

    named = logging.getLevelNamesMapping().get(text.upper())
    if named is not None and named > 0:
        return named, None
    if named is not None:  # "NOTSET" by name, same trap as 0 above
        return DEFAULT_LEVEL, (
            f"{ENV_LEVEL}={raw!r} means NOTSET/inherit, which resolves QUIETER than the "
            f"default here. Use DEBUG for maximum verbosity. "
            f"Using {logging.getLevelName(DEFAULT_LEVEL)}"
        )
    return DEFAULT_LEVEL, (
        f"{ENV_LEVEL}={raw!r} is not a level name or an integer; "
        f"using {logging.getLevelName(DEFAULT_LEVEL)}"
    )


def logfile_for(paths: Paths, role: str) -> "os.PathLike[str]":
    """The role's log file, delegated to ``config``, which owns the state-root layout.

    One file per ROLE rather than per process, matching ``Paths.lock_file``: the supervisor
    and worker run concurrently by design and a shared file would interleave them. That is
    NOT a guarantee of one writer per file -- ``run_cli`` spawns a child in the worker role,
    which opens the same ``worker.log`` as a running worker daemon. The FORMAT carries the
    PID so those lines stay attributable; keeping two processes out of one file is the
    RPC design's problem, not this function's.
    """
    return paths.log_file(role)


def install(
    role: str,
    paths: Optional[Paths] = None,
    *,
    stream: Optional[TextIO] = None,
) -> logging.Logger:
    """Install handlers on the ``escuchito_core`` logger for this process.

    ``stream`` defaults to ``sys.stderr`` and gets records unless it is the role file
    itself (then the file handler alone writes them, once); it is injectable so a test
    can capture output without monkeypatching ``sys.stderr``. ``paths`` additionally
    writes a rotating ``{home}/logs/<role>.log``, which is the half that matters for the
    supervisor and worker: they are daemons nobody is watching, so their stderr goes
    nowhere a human reads.

    Pass ``paths=None`` for a role that owns no state, or when the configuration could not
    be resolved. Stderr-only logging is strictly better than the silence it replaces, and
    it means this function never manufactures a state directory for a role that would not
    otherwise create one.

    Idempotent: prior handlers are closed and removed first, so a second call replaces
    rather than duplicating (and so ``uninstall`` has something to undo).
    """
    resolved_level, complaint = resolve_level(_env_level())

    logger = logging.getLogger(PACKAGE_LOGGER)
    _clear(logger)
    logger.setLevel(resolved_level)
    logger.propagate = False  # see choice 1: never hand records to an ambient root handler

    formatter = logging.Formatter(FORMAT)
    stream_handler = logging.StreamHandler(sys.stderr if stream is None else stream)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    # From here on the logger works, so problems can be reported through it.
    if complaint is not None:
        logger.warning("%s", complaint)

    if paths is not None:
        from .real_home_guard import RealHomeRefused, refuse_real_home

        path = paths.logs_dir / f"{role}.log"  # the name Paths.log_file hands out, for the warning
        try:
            path = logfile_for(paths, role)
            # PD-5 at the write: the folder or the file can be a link into a protected home
            # (B1 of lane L02's round-1 gates). A refusal costs file logging only, as an
            # unwritable folder does; the role's own path check then refuses the run.
            refuse_real_home(paths.logs_dir, what="log folder")
            refuse_real_home(path, what="log file")
            # The role's own ensure_dirs has not run yet at install time (this is called
            # from cli.main, before the role), so create the directory here rather than
            # depend on ordering that a future role could change.
            paths.logs_dir.mkdir(parents=True, exist_ok=True)
            file_handler = _RoleFileHandler(
                path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
            )
        except (OSError, RealHomeRefused) as exc:
            # An unwritable state directory is a real problem, but it is the ROLE's problem
            # to fail on: it is about to try to open the store in the same tree. Losing
            # file logging must not be what takes the process down, and least of all
            # silently, so this is loud and continues on stderr.
            logger.warning(
                "file logging unavailable at %s (%s); logging to stderr only", path, exc
            )
        else:
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
            # The app starts the supervisor and worker with stderr appended to this same
            # file (``AppService._start_child``), so the stream handler would write every
            # record a second time (IF-1, 2026-10-14). The file handler stays, for its
            # rotation. Stderr stays pointed at the role file so a crash traceback, a
            # ``warnings`` message or native output lands there; the handler moves it
            # onto the new file at each rollover, or it would stay on the renamed one
            # (LOGCR-1, 2026-10-14).
            if _same_file(stream_handler.stream, file_handler.stream):
                logger.removeHandler(stream_handler)
                file_handler.follow(stream_handler.stream)

    return logger


def uninstall() -> None:
    """Remove and CLOSE the handlers ``install`` added, and restore propagation.

    Closing is the point, not the removal: a ``RotatingFileHandler`` holds an open fd, so a
    caller that re-installs without closing leaks one descriptor per install. Exists for
    in-process callers of ``cli.main`` -- today only tests -- where a handler outliving its
    ``TemporaryDirectory`` would swallow every later test's records into a deleted file.
    """
    logger = logging.getLogger(PACKAGE_LOGGER)
    _clear(logger)
    logger.setLevel(logging.NOTSET)
    logger.propagate = True


def _env_level() -> Optional[str]:
    return os.environ.get(ENV_LEVEL)


def _same_file(a: TextIO, b: TextIO) -> bool:
    """True when both streams are open on one file. A stream with no descriptor (a
    ``StringIO`` in a test) is never the role file."""
    try:
        sa, sb = os.fstat(a.fileno()), os.fstat(b.fileno())
    except (AttributeError, OSError, ValueError):
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


class _RoleFileHandler(logging.handlers.RotatingFileHandler):
    """A ``RotatingFileHandler`` that can carry a stream open on the role file with it.

    A rollover renames ``<role>.log`` to ``.1`` and opens a new ``<role>.log``, but a
    descriptor opened elsewhere (the child's stderr, from ``AppService._start_child``)
    stays on the renamed file. ``follow`` names that stream; each rollover then flushes it
    and ``dup2``s the new file onto its descriptor, so raw stderr keeps landing next to the
    records. The new file is opened in append mode, and ``dup2`` shares that.
    """

    _followed: Optional[TextIO] = None

    def follow(self, stream: TextIO) -> None:
        self._followed = stream

    def doRollover(self) -> None:
        followed = self._followed
        if followed is not None:
            followed.flush()  # what was written before the rollover stays in the old file
        super().doRollover()
        if followed is not None and self.stream is not None:
            os.dup2(self.stream.fileno(), followed.fileno())


def _clear(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

"""The worker's reconciler: the work every published recording needs, whatever published it.

LIB-9: indexing, keeping audio and the speaker steps must not hang on one publish path
(the worker's ``_publish_ready``, ``reconcile_publish_intents`` at worker start, the
``stranded`` and ``quarantine`` roles). So none of them is called from a publish path.
The worker runs one ``Reconciler.tick`` after its start-up reclaims, before its first
claim, and ends every tick with one more. Each runs the four steps of ``STEPS`` in order,
each finding its own work from the store:

| Step | Module | Filled by |
|---|---|---|
| ``index``: index the lines of a published or failed recording, and of an ``ended`` one from its transcribed parts; clear a trashed one's rows | ``library/index.py`` | L10 |
| ``keep_audio``: convert, check, record, remove the source | ``audio_store.py`` | L09 |
| ``speakers``: label who spoke when | ``speakers/job.py`` | L11 |
| ``voiceprints``: voiceprints for named people, and suggestions | ``speakers/voice_job.py`` | L12 |

A step is ``reconcile_step(ctx) -> int`` (the work done). It is idempotent, does at most one
unit per call, and may raise: the error is logged and the next step runs, so no step can
hold up a transcript or another step (NFR-6). After each step, raising or not, a
transaction it left open is rolled back with a warning, so the drain's next ``BEGIN
IMMEDIATE`` does not fail on it; a rollback that raises is logged and stops no later
step. A pass that finds the connection already in a transaction runs no step (a warning):
a step must never run inside, or roll back, its caller's writes. No step starts once
``ctx.stop`` is set.

``ReconcileContext``: the worker's connection and paths; the settings, read again when the
settings file changes, so a change in Settings reaches the steps without a worker
restart (a broken or missing file keeps the last good settings); a ``clock`` tests can replace;
``first_tick``, true on every pass after a worker start until one pass has run every step
(the start-up clean-up AUD-2 and SPK-1 ask for: a pass whose setup fails, a busy store
say, does not use it up; a step that raises still counts as run); ``transcription_waiting``,
true while a segment waits for transcription; ``between_units()``, which answers pending
worker commands during a long step (call it with no transaction open: the commands use
the same connection); ``stop``, set when the worker is stopping (a step that sees it
puts its work back and returns); and ``stop_marker_at_start``, whether PD-4's marker was
there when this worker started (None only in a context built by hand, whose reclaims
read the marker as it is now).

The first pass and PD-4's marker (ENG-7, plan 6.2). The worker runs ``first_pass`` after
its start-up reclaims and before its first claim. It notes whether the deliberate-stop
marker is there and, if it is, clears it (``asr.attempts.clear_stop_marker``), both
before any step runs; then it runs one pass. A step's start-up reclaim counts against
what was noted (``asr.attempts.count_found``), on whichever pass it runs, so a reclaim
that runs late (the first pass's setup failed, a busy store say) still sees a deliberate
stop; a crash during the first pass finds the marker gone and counts at the next start;
and a marker the app writes while this worker runs stays for the next start. A clear that fails is retried, three tries in all; then the
worker exits non-zero, for ENG-12's guard to restart it. A ``tick`` alone, with no
``first_pass`` before it, notes and clears the same way, one try. A first-tick reclaim
(SPK-1's speaker reclaim, AUD-2's start-up clean-up) runs whatever
``transcription_waiting`` says; a step with one idles while a segment waits only after
it (SPK-1 starts no speaker job then). A step that idled at ``first_tick`` would spend
the first pass and lose its reclaim.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from . import audio_store
from .asr import attempts
from .library import index
from .settings import Settings, load_settings, settings_path
from .speakers import job, voice_job

log = logging.getLogger(__name__)

# ``load_settings`` returns its ``defaults`` object itself when the file is missing, so
# passing this one tells a missing file from one that holds the default values.
_ABSENT = Settings()
# The settings file's key before the first read: no key equals it, so the first pass
# always reads the file, whatever was saved after the worker loaded its settings.
_UNREAD = object()
# How long ``Reconciler.first_pass`` waits before it tries a failed marker clear again, and
# how many tries it makes before the worker gives up and exits (C6).
CLEAR_RETRY_S = 5.0
CLEAR_TRIES = 3

STEPS = (
    ("index", index.reconcile_step),
    ("keep_audio", audio_store.reconcile_step),
    ("speakers", job.reconcile_step),
    ("voiceprints", voice_job.reconcile_step),
)


class MarkerNotCleared(RuntimeError):
    """PD-4's marker could not be cleared at a worker start (``Reconciler.first_pass``)."""


@dataclass(frozen=True)
class ReconcileContext:
    conn: Any
    paths: Any
    settings: Any
    clock: Callable[[], datetime]
    first_tick: bool
    transcription_waiting: bool
    between_units: Callable[[], Any]
    stop: threading.Event
    stop_marker_at_start: Optional[bool] = None

    def transcription_waiting_now(self) -> bool:
        """``transcription_waiting`` read again now. The pass reads it once, before its
        steps run: a step about to start long work asks again (a segment may have been
        captured during the steps ahead of it)."""
        return segment_waiting(self.conn)


def segment_waiting(conn) -> bool:
    """Whether a segment waits for transcription."""
    return bool(conn.execute(
        "SELECT EXISTS(SELECT 1 FROM segments WHERE status IN ('captured','transcribing'))").fetchone()[0])


def _local_now() -> datetime:
    return datetime.now().astimezone()


def tick(ctx: ReconcileContext) -> dict:
    """Run every step once on ``ctx``; return each step's work done (0 when it raised).
    A pass skipped because a transaction is open returns ``{}``."""
    if ctx.conn.in_transaction:
        log.warning("a transaction is open; the reconciler skips this pass")
        return {}
    done: dict = {}
    for name, step in STEPS:
        if ctx.stop.is_set():
            break
        try:
            done[name] = int(step(ctx) or 0)
        except Exception:  # noqa: BLE001 - one step must never stop the others (NFR-6)
            log.exception("reconciler step %s failed; the next step runs", name)
            done[name] = 0
        _end_transaction(ctx.conn, name)
    if any(done.values()):
        log.info("reconciler: %s", done)
    return done


def _end_transaction(conn, name: str) -> None:
    """Roll back a transaction step ``name`` left open; a failure here stops no step."""
    try:
        if conn.in_transaction:
            log.warning("reconciler step %s left a transaction open; rolling it back", name)
            conn.rollback()
    except Exception:  # noqa: BLE001 - one step must never stop the others (NFR-6)
        log.exception("rolling back after reconciler step %s failed", name)


class Reconciler:
    """Holds what lasts between ticks: the first-tick flag and the settings."""

    def __init__(self, conn, paths, *, settings=None, clock: Optional[Callable[[], datetime]] = None,
                 between_units: Optional[Callable[[], Any]] = None,
                 stop: Optional[threading.Event] = None) -> None:
        self.conn = conn
        self.paths = paths
        self._clock = clock or _local_now
        self._between_units = between_units or (lambda: None)
        self.stop = stop if stop is not None else threading.Event()
        self._first = True
        self._marker_at_start: Optional[bool] = None   # noted once, before any step runs
        self._marker_cleared = False
        self._clear_tries = 0
        self._settings = settings   # what the steps get while no file has been read
        self._settings_key = _UNREAD

    def tick(self) -> dict:
        """One reconciler pass. Never raises: the worker's own loop must outlive it."""
        if self._marker_at_start is None:
            self._note_marker()
        try:
            waiting = segment_waiting(self.conn)
            done = tick(ReconcileContext(self.conn, self.paths, self._current_settings(),
                                         self._clock, self._first, waiting,
                                         self._between_units, self.stop, self._marker_at_start))
        except Exception:  # noqa: BLE001 - see the docstring
            log.exception("reconciler pass failed; the worker carries on")
            return {}
        if self._first and len(done) == len(STEPS):   # every step ran: the first pass is done
            self._first = False
        return done

    def first_pass(self) -> dict:
        """The worker's first pass, after its start-up reclaims and before its first claim:
        PD-4's marker noted and cleared, then one ``tick``, so no step works and no claim
        starts with the marker there: a crash then would not count. A clear that fails
        is tried again every ``CLEAR_RETRY_S``, ``CLEAR_TRIES`` tries in all, unless ``stop``
        is set (the worker is stopping, and claims nothing). When every try fails it raises
        ``MarkerNotCleared`` before any step runs: the worker exits non-zero, so ENG-12's
        guard restarts it, and after the hour's restarts shows "Transcription stopped"
        (UI-17), rather than leave a worker that waits unseen."""
        if self._marker_at_start is None:
            self._note_marker()   # the first try of the clear
        while not self._marker_cleared and not self.stop.is_set():
            if self._clear_tries >= CLEAR_TRIES:
                log.error("could not clear the deliberate-stop marker in %d tries; the worker "
                          "exits", CLEAR_TRIES)
                raise MarkerNotCleared(f"the marker stayed after {CLEAR_TRIES} tries")
            self.stop.wait(CLEAR_RETRY_S)   # the last try failed: wait before the next
            self._clear_marker()
        return self.tick()

    def _note_marker(self) -> None:
        """Once per worker start, before any step: whether PD-4's marker is there, kept for
        the steps' reclaims, and a first try to clear it. An absent marker is not cleared:
        one the app writes from now on is for the next start."""
        self._marker_at_start = attempts.stop_marker_present(self.paths)
        self._marker_cleared = not self._marker_at_start
        self._clear_marker()

    def _clear_marker(self) -> bool:
        """Clear the marker once per worker start; True once it is cleared."""
        if not self._marker_cleared:
            self._clear_tries += 1
            try:
                attempts.clear_stop_marker(self.paths)
                self._marker_cleared = True
            except Exception:  # noqa: BLE001 - see the docstring
                log.exception("could not clear the deliberate-stop marker")
        return self._marker_cleared

    def _file_key(self):
        try:
            stat = settings_path(self.paths.home).stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _current_settings(self):
        key = self._file_key()
        if key == self._settings_key:
            return self._settings
        seen, self._settings_key = self._settings_key, key   # each state reported once
        try:
            loaded = load_settings(self.paths.home, defaults=_ABSENT)
        except (OSError, ValueError):
            log.warning("settings file unreadable; the reconciler keeps the last good "
                        "settings (the defaults if none)", exc_info=True)
        else:
            if loaded is not _ABSENT:
                self._settings = loaded
            elif seen is not _UNREAD:   # gone while the worker runs: keep the last good
                log.warning("settings file missing; the reconciler keeps the last good settings")
        if self._settings is None:
            self._settings = Settings()
        return self._settings

"""The voiceprint step's failure count (SPK-1, PD-4; ruling P4), kept in ``meta``: a
``Count`` holds, under its own key, the unit under way and the failures in a row of each
id its units count against. ``UNITS`` (``STATE``) counts the step's units, each against
its recording; ``CUTS`` (``CUT_STATE``) counts the clip cuts the step makes first
(``clip_job``), each against its speaker, apart from the units, so a death in a cut is
never counted against a voiceprint unit (ruling F4 of the L12 gates).

A unit that kills the worker would repeat at every start. The step (``voice_job``)
records the unit it is working on before it loads its model, so a death in the load
counts as one in the unit does, and clears it after (``set_running``); one found there
at the first call after a worker start (``reclaim``) counts as a failure of that unit,
unless PD-4's marker says the app stopped the worker on purpose (read through
``asr.attempts``, as the speaker step reads it), and so does a unit that raises
(``count_failure``). A unit that failed ``attempts.FAIL_AT`` times in a row is passed
over (``failed``) until the work changes: a new naming, a voiceprint stored or removed,
or an edit of the recording makes a new unit, whose count starts at 0
(``voice_job._key``); a unit that runs to its end ends the count.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from ..asr import attempts
from ..db.tx import immediate_transaction

log = logging.getLogger(__name__)

STATE = "speakers.voice_job"
CUT_STATE = "speakers.clip_job"


def _json_object(text) -> dict:
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class Count:
    """One kind of unit's count in ``meta`` under ``state``. A unit has a ``session_id``
    (its recording), a ``who`` (the id its failures count against) and a ``key`` (what it
    is). ``what`` names ``who`` in the log, for example ``"voiceprints: recording"``."""

    def __init__(self, state: str, what: str) -> None:
        self.state, self.what = state, what

    def _read(self, conn) -> dict:
        """``running``: the unit under way (``{"session", "who", "unit"}``) or None;
        ``failures``: per ``who``, the unit that failed and how many times in a row
        (``{"unit", "n"}``)."""
        data = _json_object((conn.execute("SELECT value FROM meta WHERE key = ?", (self.state,)).fetchone()
                             or [None])[0])
        running, failures = data.get("running"), data.get("failures")
        ok = (isinstance(running, dict) and isinstance(running.get("session"), int)
              and isinstance(running.get("who", running.get("session")), int))
        return {"running": running if ok else None, "failures": failures if isinstance(failures, dict) else {}}

    def _save(self, conn, data: dict) -> None:
        conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (self.state, json.dumps(data)))

    def set_running(self, conn, unit, *, ended: Optional[int] = None) -> None:
        """Record ``unit`` as under way (None: none is). ``ended``: a ``who`` whose unit
        ran to its end, so its failures in a row end too."""
        with immediate_transaction(conn):
            data = self._read(conn)
            data["running"] = None if unit is None else {"session": unit.session_id, "who": unit.who,
                                                         "unit": unit.key}
            if ended is not None:
                data["failures"].pop(str(ended), None)
            self._save(conn, data)

    def count_failure(self, conn, who: int, key) -> int:
        """One more failure of the unit ``key`` of ``who``; a failure of another unit of
        that ``who`` starts the count again."""
        with immediate_transaction(conn):
            data = self._read(conn)
            data["running"] = None
            last = data["failures"].get(str(who))
            same = isinstance(last, dict) and last.get("unit") == key and isinstance(last.get("n"), int)
            n = last["n"] + 1 if same else 1
            data["failures"][str(who)] = {"unit": key, "n": n}
            self._save(conn, data)
        if n >= attempts.FAIL_AT:
            log.warning("%s %s failed %d times; it is passed over until its work changes", self.what, who, n)
        return n

    def failed(self, conn) -> dict:
        """``{who: unit key}`` of the units that failed ``attempts.FAIL_AT`` times in a row."""
        return {int(who): e.get("unit") for who, e in self._read(conn)["failures"].items()
                if isinstance(e, dict) and isinstance(e.get("n"), int) and e["n"] >= attempts.FAIL_AT}

    def reclaim(self, conn, paths, marker_at_start=None) -> bool:
        """At worker start: whether a unit was found under way. It was cut short, by a
        crash unless PD-4's marker was there when the worker started (``marker_at_start``,
        the reconciler's ``ReconcileContext.stop_marker_at_start``; None reads it now), and
        only a crash counts as a failure of that unit."""
        running = self._read(conn)["running"]
        if running is None:
            return False
        sid, who = running["session"], running.get("who", running["session"])
        if marker_at_start if marker_at_start is not None else _deliberate_stop(conn, sid, paths):
            log.info("%s %s was left at a stop the app made; not counted (PD-4)", self.what, who)
            self.set_running(conn, None)
        else:
            log.warning("%s %s was cut short at the last worker stop", self.what, who)
            self.count_failure(conn, who, running.get("unit"))
        return True


UNITS = Count(STATE, "voiceprints: recording")
CUTS = Count(CUT_STATE, "clips: the cut of speaker")


def _deliberate_stop(conn, session_id: int, paths) -> bool:
    """Whether PD-4's marker says the app stopped the worker on purpose. ``asr.attempts``
    reads it only inside ``count_reclaim`` (lane L03's stub here, lane L04's fill on
    ``main``), which counts in the speaker job's column; the step asks it as the speaker
    step does and rolls that count back, so ``speaker_attempts`` stays the speaker job's."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        return attempts.count_reclaim(conn, "speakers", session_id, paths) == "not_counted"
    except LookupError:   # raised only with no marker: the recording is gone for good
        return False
    finally:
        conn.execute("ROLLBACK")

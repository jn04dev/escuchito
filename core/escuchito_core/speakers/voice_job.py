"""Voiceprints for named people, and name suggestions: the reconciler's fourth step
(SPK-9, SPK-10, SPK-15, SPK-16; spec section 2; plan 6.2).

THE SWITCH. While ``suggest_names`` is off this step does no voice work at all: it loads
no model, compares no voices and writes no voiceprint and no suggestion (SPK-9). It reads
the switch from ``ctx.settings`` at each call and again from the settings file inside
the transaction that stores, once it holds the store's write lock, so a switch turned
off while a recording was being read, or while the step waited for that lock, stores,
compares and marks nothing. Settings writes a switch-off under the same lock
(``app_service``), so once that has returned no step acts on "on". Whatever the switch
says, each pass first does ``clip_job``'s work, a clip an edit left stale cut again
(SPK-5), and does no voice work when that did any.

ONE UNIT OF WORK is one recording whose audio is still kept, that is labelled
(``ready``) and not in Deleted or the Trash, and that holds speakers needing work:

* a **named** speaker with no voiceprint taken from it gets one for its person, taken
  once per naming: when the step has taken it, or found too little speech, it marks the
  speaker (``voiceprints.MARK``) and does not come back until an edit changes that
  speaker. So turning the switch on takes voiceprints for the people already named,
  and "Delete all saved voices" is not undone by the step taking them again;
* an **unnamed**, undismissed speaker is compared with every person's profile
  (``profile``: since v1.3 a weighted, outlier-trimmed centroid of their voiceprints) and,
  while the opt-in ``auto_approve_speakers`` is on and every gate passes, named by the
  step itself (``auto_match``); otherwise given the suggestion ``suggest.choose`` makes, or
  none. Its mark keeps the match's diagnostics (and the gates that failed). It is checked
  again whenever the stored voiceprints change. Its own voiceprint is never stored (spec
  section 2), nor is one taken from it while it stays auto-matched (no profile drift).

Both need 30 to 60 seconds of the speaker's speech with nobody else speaking
(``voiceprints.plan``); a speaker with less gets neither. Speakers with less talk than
that in all are not looked at. Recordings with named speakers to take come first, so
suggestions are checked against them; then the newest recording first, as the queue
lists voices.

THE AUDIO (SPK-15). Only the kept ``.m4a`` segments that hold the chosen speech are
decoded, by lane L11's ``diarize.SessionAudio`` (the speaker step's own decoder, so the
step, its retries and the suggestions hear the same audio), into
``<home>/voiceprints-tmp/<recording>/``, made new through L11's ``clips.own_folder``
check (AUD-7); the folder is removed before and after each unit and at worker start.
What a failed clean-up left there is the step's own and counts against no recording;
one that cannot be removed is a set-up fault.

STORING. Everything a unit found is stored in one transaction, and only if the
recording's speakers, names and turns are what they were when the unit read them: an edit
made meanwhile wins, and the next call does the work again. A voiceprint is stored only
for the person its speaker still has: a speaker named otherwise (or un-named) since the
unit chose it stores nothing and is marked nothing, so it is due again.

ORDER AND MEMORY. The step waits while a segment waits for transcription (SPK-1) and
while a speaker job waits or runs, so the speaker step's models are released before this
step loads its one model; it releases it at the end of every unit. It cannot hold it
longer: the worker's drain runs between two passes and may load the speech model for a
segment that arrived after this pass looked, and in the next pass the speaker step loads
its models before this step runs. One load per recording is the cost. A set-up fault
(the model fails to load, or its temporary folder is a link) is logged and tried again
after ``SETUP_RETRY_S``, and counts against no recording.

CRASHES. A unit that kills the worker would repeat at every start. The step records the
unit it is working on before it loads its model, so a death in the load counts too, and
clears it after, or at once when the unit cannot start (the model is not installed, a
set-up fault). One found there at the first call after a worker start counts as a
failure of that unit, unless PD-4's marker, as the worker found it at its start, says the
app stopped the worker on purpose, and so does a unit that raises; a unit that failed
twice in a row is passed over until the work changes (``_key``). ``voice_failures`` keeps that count. A stop during a unit is
clean: it stores nothing and counts nothing.
"""
from __future__ import annotations

import hashlib
import json
import logging
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..db.tx import immediate_transaction
from ..library import change_mark
from ..settings import load_settings
from . import auto_match, clip_job, clips, constants, embed, profile, store, suggest, voice_failures, voiceprints
from .diarize import SessionAudio

log = logging.getLogger(__name__)

EMBEDDER = voiceprints.Embedder()
TEMP_DIR = "voiceprints-tmp"
SETUP_RETRY_S = 600.0   # after a set-up fault the step waits this long before trying again
_held_since: Optional[float] = None

_CANDIDATES = (
    "SELECT k.id, k.session_id, k.person_id, k.dismissed, m.value FROM speakers k "
    "JOIN sessions s ON s.id = k.session_id LEFT JOIN meta m ON m.key = ? || k.id "
    "WHERE k.merged_into IS NULL AND k.talk_s >= ? AND s.speakers_status = 'ready' "
    "AND NOT EXISTS (SELECT 1 FROM segments g WHERE g.session_id = s.id AND g.status = 'transcribed' "
    "AND (g.kept_audio_state IS NOT 'kept' OR g.kept_audio_path IS NULL)) "
    "ORDER BY s.started_at DESC, s.id DESC, k.label")


@dataclass
class _Unit:
    session_id: int
    take: dict = field(default_factory=dict)    # named speaker id -> person id
    check: list = field(default_factory=list)   # unnamed speaker ids
    key: str = ""                               # what the unit is (``_key``): its failures count against it

    @property
    def who(self) -> int:
        """Its failures count against its recording (``voice_failures``)."""
        return self.session_id


def reconcile_step(ctx) -> int:
    """One unit of work; returns how much was done (0 when no unit ran).

    Called once per worker tick by ``reconciler.tick`` with a
    ``reconciler.ReconcileContext``. Idempotent, at most one recording per call; it may
    raise, and the reconciler then logs the error and goes on (LIB-9, NFR-6)."""
    if ctx.first_tick:
        return _start_up(ctx)
    conn = ctx.conn
    if ctx.transcription_waiting:
        EMBEDDER.release()
        return 0
    clipped = clip_job.reconcile(ctx)   # SPK-5 after an edit, whatever the switch says
    if clipped or not _on(ctx.settings) or _labelling(conn):
        EMBEDDER.release()
        return clipped
    unit = _next_unit(conn)
    if unit is None:
        EMBEDDER.release()
        return 0
    if _held() or not EMBEDDER.installed(ctx.paths):
        return 0   # a set-up fault, or the model is not installed: the work waits, writing nothing
    try:
        return _run(ctx, unit)
    finally:
        EMBEDDER.release()   # never held into the drain or the next pass (ruling Q2, NFR-2)


def _held() -> bool:
    return _held_since is not None and time.monotonic() - _held_since < SETUP_RETRY_S


def _hold(what: str) -> None:
    """A set-up fault (the model fails to load; the temporary folder is not the step's
    own): it is no recording's fault, so none is counted; the step waits
    ``SETUP_RETRY_S`` rather than fail recording after recording or fill the log."""
    global _held_since
    _held_since = time.monotonic()
    log.exception("voiceprints: %s; the step waits %d s", what, SETUP_RETRY_S)


def _load(paths) -> bool:
    global _held_since
    try:
        loaded = EMBEDDER.load(paths)
    except Exception:  # noqa: BLE001 - a set-up fault waits; it never fails a recording
        _hold("the voiceprint model could not be loaded")
        return False
    _held_since = None
    return loaded


def _on(settings) -> bool:
    return getattr(settings, "suggest_names", False) is True


def _still_on(ctx) -> tuple:
    """``(suggestions on, auto-match on)`` as ``settings.json`` holds them now; an
    unreadable file counts as both off. Auto-matching needs the suggestions switch too."""
    try:
        now = load_settings(ctx.paths.home, defaults=ctx.settings)
    except ValueError:
        return False, False
    on = _on(now)
    return on, on and getattr(now, "auto_approve_speakers", False) is True


def _labelling(conn) -> bool:
    return store.next_pending(conn) is not None or bool(store.running(conn))


# -- What needs work ----------------------------------------------------------------------

def _json_object(text) -> dict:
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _next_unit(conn) -> Optional[_Unit]:
    model = EMBEDDER.model_id
    prints = voiceprints.key(conn, model)
    taken = voiceprints.taken_from(conn, model)
    skip = voice_failures.UNITS.failed(conn)
    units: dict = {}
    for k, sid, person, dismissed, text in conn.execute(
            _CANDIDATES, (voiceprints.MARK, constants.STORED_VOICEPRINT_MIN_S)).fetchall():
        mark = _json_object(text)
        if person is not None:
            done = (mark.get("person") == person and mark.get("model") == model
                    and mark.get("outcome") in ("taken", "short", auto_match.OUTCOME))
            if k not in taken and not done:
                units.setdefault(sid, _Unit(sid)).take[k] = person
        elif not dismissed and prints[0]:
            done = mark.get("person") is None and mark.get("model") == model and (
                mark.get("outcome") == "short" or (mark.get("outcome") == "checked" and mark.get("prints") == prints))
            if not done:
                units.setdefault(sid, _Unit(sid)).check.append(k)
    ready = [u for sid, u in units.items()
             if not store.deleted(conn, sid) and not (sid in skip and skip[sid] == _key(conn, u, prints))]
    unit = next((u for u in ready if u.take), None) or next(iter(ready), None)
    if unit is not None:
        unit.key = _key(conn, unit, prints)
    return unit


def _key(conn, unit: _Unit, prints: list) -> str:
    """What a unit is: whom it takes and checks, against which stored voiceprints, in which
    state of its recording. Its failures count against this; a new naming, a voiceprint
    stored or removed, or any edit of the recording makes a new unit, whose count is 0."""
    text = json.dumps([sorted(unit.take.items()), sorted(unit.check), prints, _recording(conn, unit.session_id)])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# -- One unit -----------------------------------------------------------------------------

def _recording(conn, session_id: int) -> tuple:
    """What the unit's result depends on: the recording's speakers and turns."""
    return (tuple(tuple(r) for r in conn.execute(
                "SELECT id, person_id, merged_into, dismissed FROM speakers WHERE session_id = ? ORDER BY id",
                (session_id,))),
            tuple(tuple(r) for r in conn.execute(
                "SELECT speaker_id, start_s, end_s FROM speaker_turns WHERE session_id = ? "
                "ORDER BY start_s, end_s, speaker_id", (session_id,))))


def _run(ctx, unit: _Unit) -> int:
    """1 when ``unit`` ran. It is recorded as under way before the model loads, so a death
    in the load counts as one in the unit does (ruling F1-R); 0 when it could not start
    (the model gone since the check, a set-up fault), with that record cleared."""
    conn, sid = ctx.conn, unit.session_id
    voice_failures.UNITS.set_running(conn, unit)
    if not _load(ctx.paths):
        voice_failures.UNITS.set_running(conn, None)
        return 0
    try:
        _remove_tree(ctx.paths)   # what a failed clean-up left is the step's own, no recording's
    except OSError:
        _hold("its temporary folder could not be cleared")
        voice_failures.UNITS.set_running(conn, None)
        return 0
    try:
        found = _listen(ctx, unit)
        if found is not None:
            _store(ctx, unit, *found)
        voice_failures.UNITS.set_running(conn, None, ended=None if found is None else sid)
    except store.AudioGone:
        log.info("voiceprints: recording %s lost its kept audio meanwhile", sid)
        voice_failures.UNITS.set_running(conn, None)
    except clips.NotOwnFolder:
        voice_failures.UNITS.set_running(conn, None)
        _hold("its temporary folder is a link or not a folder of its own")
    except Exception:  # noqa: BLE001 - counted, so one recording cannot fail every tick
        log.exception("voiceprints: recording %s failed", sid)
        voice_failures.UNITS.count_failure(conn, sid, unit.key)
    finally:
        try:
            _remove_tree(ctx.paths)
        except OSError:
            log.exception("voiceprints: could not remove the temporary folder")
    return 1


def _listen(ctx, unit: _Unit) -> Optional[tuple]:
    """Each speaker's voiceprint from the kept audio (None for too little speech), and
    the recording as it was read; None when the worker is stopping."""
    conn, paths, sid = ctx.conn, ctx.paths, unit.session_id
    read = _recording(conn, sid)
    segments = store.segments(conn, sid)
    turns = [(s, e, k) for k, s, e in read[1]]
    work = clips.own_folder(paths.home, paths.home / TEMP_DIR / str(sid), new=True)
    decoded: dict = {}
    found: dict = {}
    for k in [*unit.take, *unit.check]:
        chosen, seconds = voiceprints.plan(turns, segments, k)
        found[k] = None
        if seconds >= constants.STORED_VOICEPRINT_MIN_S:
            parts = [_decoded(paths, work, seg, decoded).read(offset, take) for seg, offset, take in chosen]
            wav = work / f"speaker-{k}.wav"
            heard = voiceprints.write_speech(wav, parts)
            found[k] = embed.voiceprint(wav, [(0.0, heard)], EMBEDDER, min_s=constants.STORED_VOICEPRINT_MIN_S)
            wav.unlink()
        ctx.between_units()
        if ctx.stop.is_set():
            log.info("voiceprints: recording %s left for later (the worker is stopping)", sid)
            return None
    return found, read


def _decoded(paths, work: Path, seg, decoded: dict) -> SessionAudio:
    if seg.segment_id not in decoded:
        folder = clips.own_folder(paths.home, work / str(seg.segment_id), new=True)
        decoded[seg.segment_id] = SessionAudio.decode([seg], folder)
    return decoded[seg.segment_id]


def _store(ctx, unit: _Unit, found: dict, read: tuple) -> None:
    conn, sid, model = ctx.conn, unit.session_id, EMBEDDER.model_id
    now = ctx.clock().isoformat()
    with immediate_transaction(conn):
        on, auto_on = _still_on(ctx)   # read with the write lock held: no switch read before it counts
        if not on:
            log.info("voiceprints: suggestions were turned off; recording %s stores nothing", sid)
            return
        if _recording(conn, sid) != read or store.deleted(conn, sid):
            log.info("voiceprints: recording %s changed meanwhile; it is looked at again", sid)
            return
        taken = voiceprints.taken_from(conn, model)
        named = {k: person for k, person, _into, _dismissed in read[0]}   # read is the recording as it is now
        marks = {}
        for k, person in unit.take.items():
            if named.get(k) != person:   # named otherwise since the unit chose it: due again
                log.info("voiceprints: speaker %s changed name meanwhile; it is looked at again", k)
                continue
            vp = found[k]
            if vp is not None and k not in taken:
                conn.execute("INSERT INTO voiceprints(person_id, model, vector, source_session_id, "
                             "source_speaker_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                             (person, model, voiceprints.to_blob(vp.vector), sid, k, now))
            marks[k] = {"person": person, "model": model, "outcome": "short" if vp is None else "taken"}
        key = voiceprints.key(conn, model)
        marks.update(_check(conn, unit, found, key, profile.load(conn, model), auto_on, now))
        voiceprints.set_marks(conn, list(marks), {k: json.dumps(v) for k, v in marks.items()})
        change_mark.bump(conn)
    log.info("voiceprints: recording %s: %d named and %d unnamed speaker(s) looked at",
             sid, len(unit.take), len(unit.check))


def _check(conn, unit: _Unit, found: dict, key: list, profiles: dict, auto_on: bool, now: str) -> dict:
    """Match each unnamed speaker of ``unit`` with the profiles, inside ``_store``'s
    transaction: auto-match it (``auto_match``, only while ``auto_on``) or record the
    suggestion ``suggest.choose`` makes, or none. Returns their marks, each with the
    match's diagnostics and, for one not auto-matched, the gates that failed."""
    matches = {k: profile.match(found[k].vector, profiles) for k in unit.check if found[k] is not None}
    verdicts: dict = {}
    if auto_on:
        named_here = {r[0] for r in conn.execute(
            "SELECT DISTINCT person_id FROM speakers WHERE session_id = ? AND person_id IS NOT NULL "
            "AND merged_into IS NULL", (unit.session_id,))}
        talk = dict(conn.execute(f"SELECT id, talk_s FROM speakers WHERE id IN ({','.join('?' * len(matches))})",
                                 list(matches)).fetchall()) if matches else {}
        refused = auto_match.rejected_pairs(conn, matches)
        verdicts = auto_match.settle({k: auto_match.judge(m, talk_s=talk.get(k) or 0.0, speech_s=found[k].seconds,
                                                          rejected=(k, m.person_id) in refused,
                                                          named_here=m.person_id in named_here)
                                      for k, m in matches.items() if m is not None}, matches)
    marks = {}
    for k in unit.check:
        m, v = matches.get(k), verdicts.get(k)
        if found[k] is None:
            marks[k] = {"person": None, "model": EMBEDDER.model_id, "outcome": "short", "prints": key}
        elif v is not None and v.auto:
            auto_match.apply(conn, k, m, now=now)
            marks[k] = auto_match.mark(m.person_id, EMBEDDER.model_id, m)
            log.info("voiceprints: speaker %s auto-matched (score %.3f, margin %.3f)", k, m.score, m.margin)
        else:
            suggest.record(conn, k, suggest.choose(m), now=now)
            marks[k] = {"person": None, "model": EMBEDDER.model_id, "outcome": "checked", "prints": key}
            if m is not None:
                marks[k]["match"] = m.to_dict()
            if v is not None:
                marks[k]["not_auto"] = list(v.failed)
    return marks


# -- Worker start and the temporary folder ------------------------------------------------

def _start_up(ctx) -> int:
    """At worker start: a unit found running was cut short, and counts as
    ``voice_failures.UNITS.reclaim`` says; so was a clip cut found running
    (``clip_job.start_up``). The temporary folder is removed. No unit runs in this pass."""
    found = voice_failures.UNITS.reclaim(ctx.conn, ctx.paths, ctx.stop_marker_at_start)
    try:
        _remove_tree(ctx.paths)
    except OSError:
        log.exception("voiceprints: could not remove the temporary folder")
    cut = clip_job.start_up(ctx.conn, ctx.paths, ctx.stop_marker_at_start)
    return 1 if found or cut else 0


def _remove_tree(paths) -> None:
    """Remove ``<home>/voiceprints-tmp``: a real folder only, never through a link."""
    try:
        folder = clips.own_folder(paths.home, paths.home / TEMP_DIR, make=False)
    except FileNotFoundError:
        return
    shutil.rmtree(folder)

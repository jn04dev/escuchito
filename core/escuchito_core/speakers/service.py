"""The ``speakers.*`` methods: ``queue``, ``name``, ``unname``, ``merge``, ``move_turn``, ``undo``, ``suggestion``, ``auto``, ``dismiss``, ``retry`` (SPK-6 to SPK-12; spec appendix B; ``auto`` from v1.3).

A service module of the service list (``services.py``, plan 6.2), filled by lane L12.
Every call is short (no job). A refused request raises ``people.Refused`` (a
``ValueError``), whose message names no person by name. Each edit answers with
``session_id``, ``speaker_id`` and ``undo`` (the kind of edit Undo would revert), plus
what the row below adds, and moves the library's change mark (``library_changed``).

| Method | Params | Answer |
|---|---|---|
| ``queue`` | ``limit`` (1 to 500, default 50), ``offset`` | ``voices`` (each ``speaker_id``, ``session_id``, ``label``, ``talk_s``, ``clip_path``, ``clip_at_s``, ``recorded_at``, ``suggestion``), ``total``, ``next_offset`` |
| ``name`` | ``speaker_id`` and either ``name`` (typed) or ``person_id`` (known) | ``person_id``, ``created`` |
| ``unname`` | ``speaker_id`` | |
| ``merge`` | ``speaker_id``, ``into_speaker_id`` | ``into_speaker_id``, ``person_id`` |
| ``move_turn`` | ``to_speaker_id`` and either ``turn_id`` or ``session_id``, ``speaker_id``, ``start_s``, ``end_s`` | ``to_speaker_id`` |
| ``dismiss`` | ``speaker_id`` | |
| ``suggestion`` | ``session_id``: read | ``suggestions`` (each ``speaker_id``, ``person_id``, ``name``, ``score``) |
| ``suggestion`` | ``speaker_id``, ``person_id``, ``answer`` (``yes`` or ``not_them``) | ``person_id``, ``answer`` |
| ``auto`` | ``speaker_id``, ``answer`` (``undo`` or ``keep``) of an auto-matched speaker | ``person_id``, ``answer`` |
| ``undo`` | ``session_id``; ``closed: true`` when the reader closes it | ``undone``; or ``closed`` |
| ``retry`` | ``session_id`` of a recording whose speakers are ``failed`` | ``status`` (``pending``) |

``suggestion`` (an offered "Sounds like", with the person's name) is shown, and
answered, only while the Settings switch ``suggest_names`` is on (SPK-9, SPK-10). An
auto-match (``auto_match``) is a name, not an offer: it is answered (``auto``) whatever
the switches say, so turning auto-matching off never strands one the user cannot undo.
"""
from __future__ import annotations

import logging
from contextlib import closing
from datetime import datetime

from ..asr import attempts
from ..db.tx import immediate_transaction
from ..library import change_mark
from . import constants, edits, stale_clips, store, suggest
from .people import Refused

log = logging.getLogger(__name__)

PAGE = 50
MAX_PAGE = 500


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _params(params) -> dict:
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise Refused("params must be an object")
    return params


def _count(p: dict, key: str, default: int, lowest: int, highest: int) -> int:
    value = p.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or not lowest <= value <= highest:
        raise Refused(f"{key} must be a whole number from {lowest} to {highest}")
    return value


def voices_to_name(conn, *, limit: int, offset: int, suggestions: bool) -> dict:
    """SPK-11's queue: unnamed, undismissed speakers with at least
    ``constants.QUEUE_MIN_TALK_S`` of talk, merged into none, newest recording first, in
    pages; a recording in Deleted or the Trash is left out. A clip withdrawn as stale after
    an edit (``stale_clips``) is not served: that voice has no clip until a fresh one exists.
    The clip and its withdrawal are read in the one statement that reads the row, as the
    recording read does, so a fresh cut committed meanwhile cannot pair the stale clip with
    a cleared mark."""
    rows = conn.execute(
        "SELECT k.id, k.session_id, k.label, k.talk_s, CASE WHEN w.key IS NULL THEN k.clip_path END AS clip_path, "
        "CASE WHEN w.key IS NULL THEN k.clip_at_s END AS clip_at_s, s.started_at "
        "FROM speakers k JOIN sessions s ON s.id = k.session_id LEFT JOIN meta w ON w.key = ? || k.id "
        "WHERE k.person_id IS NULL AND k.merged_into IS NULL AND k.dismissed = 0 AND k.talk_s >= ? "
        "ORDER BY s.started_at DESC, s.id DESC, k.label",
        (stale_clips.WITHDRAWN, constants.QUEUE_MIN_TALK_S)).fetchall()
    gone: dict = {}
    listed = [r for r in rows if not gone.setdefault(r["session_id"], store.deleted(conn, r["session_id"]))]
    page = listed[offset:offset + limit]
    offers = suggest.shown(conn, speaker_ids=[r["id"] for r in page]) if suggestions else {}
    voices = [{"speaker_id": r["id"], "session_id": r["session_id"], "label": r["label"], "talk_s": r["talk_s"],
               "clip_path": r["clip_path"], "clip_at_s": r["clip_at_s"],
               "recorded_at": r["started_at"], "suggestion": offers.get(r["id"])} for r in page]
    more = offset + limit < len(listed)
    return {"voices": voices, "total": len(listed), "next_offset": offset + limit if more else None}


def requeue_failed(conn, session_id) -> dict:
    """``speakers.retry`` (SPK-1): queue a recording whose speakers are unavailable
    (``failed``) again, its attempt count back to 0. Not a speaker edit: no Undo. Refused
    for a recording that already has speakers (the job never replaces them) and for one
    whose audio could not be kept (AUD-2: lane L09's ``failed``, which the job cannot mend)."""
    session_id = edits.whole(session_id, "session_id")
    with immediate_transaction(conn):
        row = conn.execute("SELECT speakers_status FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            raise Refused(f"no recording {session_id}")
        if row[0] != "failed":
            raise Refused(f"recording {session_id} has no failed speaker step to retry")
        edits.check_open(conn, session_id)
        if store.has_speakers(conn, session_id):
            raise Refused(f"recording {session_id} already has speakers; they are not replaced")
        if conn.execute("SELECT 1 FROM segments WHERE session_id = ? AND +status = 'transcribed' "
                        "AND kept_audio_state = 'failed' LIMIT 1", (session_id,)).fetchone():
            raise Refused(f"the audio of recording {session_id} could not be kept (AUD-2); "
                          f"a speaker retry cannot help")
        conn.execute("UPDATE sessions SET speakers_status = 'pending' WHERE id = ?", (session_id,))
        attempts.reset(conn, "speakers", session_id)
        change_mark.bump(conn)
    log.info("speakers: recording %s queued again for its speakers", session_id)
    return {"session_id": session_id, "status": "pending"}


def handlers(ctx) -> dict:
    """Method name to handler, each taking the request's params. ``ctx`` is the
    ``services.ServiceContext``."""
    editor = edits.editor_for(ctx)

    def switch_on() -> bool:
        return bool(getattr(ctx.settings(), "suggest_names", False))

    def name(params):
        p = _params(params)
        with closing(ctx.conn()) as conn:
            return editor.name(conn, p.get("speaker_id"), name=p.get("name"),
                               person_id=p.get("person_id"), now=_now())

    def unname(params):
        p = _params(params)
        with closing(ctx.conn()) as conn:
            return editor.unname(conn, p.get("speaker_id"), now=_now())

    def undo(params):
        p = _params(params)
        closed = p.get("closed", False)
        if not isinstance(closed, bool):
            raise Refused("closed must be true or false")
        with closing(ctx.conn()) as conn:
            return editor.undo(conn, p.get("session_id"), closed=closed)

    def merge(params):
        p = _params(params)
        with closing(ctx.conn()) as conn:
            return editor.merge(conn, p.get("speaker_id"), p.get("into_speaker_id"), now=_now())

    def move_turn(params):
        p = _params(params)
        with closing(ctx.conn()) as conn:
            return editor.move_turn(conn, to_speaker_id=p.get("to_speaker_id"), turn_id=p.get("turn_id"),
                                    session_id=p.get("session_id"), speaker_id=p.get("speaker_id"),
                                    start_s=p.get("start_s"), end_s=p.get("end_s"), now=_now())

    def queue(params):
        p = _params(params)
        limit, offset = _count(p, "limit", PAGE, 1, MAX_PAGE), _count(p, "offset", 0, 0, 1 << 31)
        with closing(ctx.conn()) as conn:
            return voices_to_name(conn, limit=limit, offset=offset, suggestions=switch_on())

    def dismiss(params):
        p = _params(params)
        with closing(ctx.conn()) as conn:
            return editor.dismiss(conn, p.get("speaker_id"), now=_now())

    def retry(params):
        p = _params(params)
        with closing(ctx.conn()) as conn:
            return requeue_failed(conn, p.get("session_id"))

    def suggestion(params):
        """With ``session_id``: the recording's offered suggestions. With ``speaker_id``,
        ``person_id`` and ``answer`` (``yes`` or ``not_them``): answer one."""
        p = _params(params)
        answer = p.get("answer")
        if answer is None:
            session_id = edits.whole(p.get("session_id"), "session_id")
            if not switch_on():
                return {"suggestions": []}
            with closing(ctx.conn()) as conn:
                offers = suggest.shown(conn, session_id=session_id)
            return {"suggestions": [{"speaker_id": k, **v} for k, v in sorted(offers.items())]}
        if answer not in ("yes", "not_them"):
            raise Refused('answer must be "yes" or "not_them"')
        if not switch_on():
            raise Refused("name suggestions are off")
        with closing(ctx.conn()) as conn:
            return editor.answer(conn, p.get("speaker_id"), p.get("person_id"), yes=answer == "yes", now=_now())

    def auto(params):
        """Answer an auto-match: ``undo`` (not them) or ``keep`` (confirmed)."""
        p = _params(params)
        answer = p.get("answer")
        if answer not in ("undo", "keep"):
            raise Refused('answer must be "undo" or "keep"')
        with closing(ctx.conn()) as conn:
            return editor.auto(conn, p.get("speaker_id"), keep=answer == "keep", now=_now())

    return {"speakers.queue": queue, "speakers.name": name, "speakers.unname": unname,
            "speakers.merge": merge, "speakers.move_turn": move_turn, "speakers.undo": undo,
            "speakers.suggestion": suggestion, "speakers.auto": auto, "speakers.dismiss": dismiss,
            "speakers.retry": retry}

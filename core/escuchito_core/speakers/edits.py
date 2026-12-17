"""Speaker edits and the one-step Undo of the open recording (SPK-6, SPK-7, SPK-12, SPK-16).

THE EDITS. Name (with a typed name, creating the person if new, or a known person),
un-name, merge two speakers, move a turn, dismiss a voice from the queue, answer a
suggestion, and (v1.3) answer an auto-match: Undo or Keep (``auto_match``). Each persists at once: one transaction that also moves the library's change
mark, so the front end refreshes. An edit of a recording in Deleted or the Trash is
refused: nothing new is done for it.

THE UNDO. Before an edit changes anything, its transaction copies the recording's
speaker state: its speakers' names, merges, talk and dismissals, its turns, its
speakers' suggestions and the voiceprint step's progress marks for them
(``edit_state.snapshot``). The copy is held in memory (``_Undo``); ``undo`` writes it
back. One copy is held per app: the next edit replaces it, ``undo(..., closed=True)``
(the reader closed the recording) and every ``people.*`` change (``ending``) drop it,
and a restart loses it, so Undo reverts the last speaker edit of the open recording
until the next edit or until it closes (SPK-7). Another app's Undo ends with its record.

VOICEPRINTS (SPK-16, C2b). A speaker whose name an edit removes or changes loses the
voiceprints taken from it; merging a named speaker into one with another name changes
its name. So does a named speaker a move takes turns from: its voiceprint may hold that
speech, and the worker's step takes a new one from what remains. The removed rows are
held in the Undo copy, and Undo puts them back, so a removed voiceprint is kept, in
memory only, until Undo is no longer possible. An undo
that itself removes or changes a name removes the voiceprints taken under that name for
good, as any change of name does; one that takes turns back from a speaker removes the
voiceprints the worker took from that speaker since the edit, made from those turns.

CLIPS (SPK-5, ruling ADV1-R). An edit that leaves a speaker's clip stale withdraws it,
and Undo restores it with the rest (``stale_clips``). The worker cuts a fresh one under
a new name and removes an old file once no Undo can name it, so each edit records its
Undo in the store and every end of the Undo releases that record (``stale_clips.hold``).

THE VOICEPRINT STEP'S MARKS. An edit that changes a speaker's name, turns, merge or
dismissal clears that speaker's progress mark (``voiceprints.MARK``), so the worker's
step looks at it again; Undo puts the old marks back with the rest.

Merged speakers keep their row (its clip stays recorded) with ``merged_into`` set to the
speaker they joined, always a speaker that is merged into none, and their turns move to
it. The speakers of one merge always share a name.
"""
from __future__ import annotations

import logging
import math
import secrets
import threading
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from ..db.tx import immediate_transaction
from ..library import change_mark
from . import auto_match, edit_state, people, stale_clips, store, suggest, voiceprints
from .people import Refused

log = logging.getLogger(__name__)


def whole(value, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise Refused(f"{what} must be a whole number")
    return value


def _seconds(value, what: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise Refused(f"{what} must be a number of seconds")
    return float(value)


def _speaker(conn, speaker_id) -> dict:
    row = conn.execute("SELECT id, session_id, person_id, merged_into, dismissed FROM speakers WHERE id = ?",
                       (whole(speaker_id, "speaker_id"),)).fetchone()
    if row is None:
        raise Refused(f"no speaker {speaker_id}")
    return dict(row)


def _person(conn, person_id) -> int:
    if not people.exists(conn, whole(person_id, "person_id")):
        raise Refused(f"no person {person_id}")
    return person_id


def check_open(conn, session_id: int) -> None:
    if store.deleted(conn, session_id):
        raise Refused(f"recording {session_id} is in Deleted or the Trash; its speakers are not edited")


@dataclass
class _Undo:
    session_id: int
    kind: str
    before: dict
    held: list                 # voiceprint rows the edit removed (SPK-16)
    created: list = field(default_factory=list)   # people the edit made
    last_print: int = 0        # the newest voiceprint row when the edit was made
    token: str = ""            # its record in the store (``stale_clips.hold``)


class Editor:
    """The speaker edits of one app, and its one Undo."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._undo: Optional[_Undo] = None

    def _edit(self, conn, speaker_id, kind: str, change) -> dict:
        """Run ``change(conn, speaker) -> (result, people created)`` as one edit of the
        speaker's recording, and hold what Undo needs."""
        with immediate_transaction(conn):
            sp = _speaker(conn, speaker_id)
            if sp["merged_into"] is not None:
                raise Refused(f"speaker {sp['id']} is merged into speaker {sp['merged_into']}; edit that one")
            sid = sp["session_id"]
            check_open(conn, sid)
            before = edit_state.snapshot(conn, sid)
            result, created = change(conn, sp)
            held = edit_state.settle(conn, before, edit_state.snapshot(conn, sid))
            last, token = voiceprints.last_id(conn), secrets.token_hex(8)
            stale_clips.hold(conn, token, sid, {Path(s["clip_path"]).name for s in before["speakers"].values()
                                                if s["clip_path"]})
            change_mark.bump(conn)
        with self._lock:
            self._undo = _Undo(sid, kind, before, held, created, last, token)
        log.info("speakers: recording %s: %s (speaker %s); %d voiceprint(s) held for Undo",
                 sid, kind, sp["id"], len(held))
        return {"session_id": sid, "speaker_id": sp["id"], "undo": kind, **result}

    def _set_person(self, conn, sp: dict, person_id) -> None:
        conn.execute("UPDATE speakers SET person_id = ? WHERE id = ? OR merged_into = ?",
                     (person_id, sp["id"], sp["id"]))

    def name(self, conn, speaker_id, *, name=None, person_id=None, now: str) -> dict:
        """Name ``speaker_id`` (all its turns at once) with a typed ``name``, creating the
        person if new, or with a known ``person_id``: exactly one of the two."""
        if (name is None) == (person_id is None):
            raise Refused("give a name or a person_id, not both")

        def change(conn, sp):
            if name is not None:
                pid, created = people.get_or_create(conn, name, now=now)
            else:
                pid, created = _person(conn, person_id), False
            self._set_person(conn, sp, pid)
            return {"person_id": pid, "created": created}, [pid] if created else []
        return self._edit(conn, speaker_id, "name", change)

    def unname(self, conn, speaker_id, *, now: str) -> dict:
        """Remove ``speaker_id``'s name: it is numbered again; the person stays."""
        def change(conn, sp):
            if sp["person_id"] is None:
                raise Refused(f"speaker {sp['id']} has no name")
            self._set_person(conn, sp, None)
            return {}, []
        return self._edit(conn, speaker_id, "unname", change)

    def merge(self, conn, speaker_id, into_speaker_id, *, now: str) -> dict:
        """Merge ``speaker_id`` (with any speakers merged into it) into
        ``into_speaker_id`` of the same recording: its turns move there. The result keeps
        the name of ``into_speaker_id``, or takes ``speaker_id``'s when it has none."""
        def change(conn, sp):
            into = _speaker(conn, into_speaker_id)
            if into["id"] == sp["id"] or into["session_id"] != sp["session_id"]:
                raise Refused("a speaker merges only into another speaker of its own recording")
            if into["merged_into"] is not None:
                raise Refused(f"speaker {into['id']} is merged into speaker {into['merged_into']}; merge into that one")
            person = into["person_id"] if into["person_id"] is not None else sp["person_id"]
            group = "id = ? OR merged_into = ?"
            conn.execute(f"UPDATE speaker_turns SET speaker_id = ?, source = 'user' WHERE speaker_id IN "
                         f"(SELECT id FROM speakers WHERE {group})", (into["id"], sp["id"], sp["id"]))
            conn.execute(f"UPDATE speakers SET merged_into = ? WHERE {group}", (into["id"], sp["id"], sp["id"]))
            self._set_person(conn, into, person)
            return {"into_speaker_id": into["id"], "person_id": person}, []
        return self._edit(conn, speaker_id, "merge", change)

    def move_turn(self, conn, *, to_speaker_id, turn_id=None, session_id=None, speaker_id=None,
                  start_s=None, end_s=None, now: str) -> dict:
        """Move one turn to another speaker of its recording: the turn ``turn_id``, or
        the part from ``start_s`` to ``end_s`` (session clock) of ``speaker_id``'s turns in
        recording ``session_id``, cutting a turn where the stretch begins or ends."""
        span = (session_id, speaker_id, start_s, end_s)
        if (turn_id is None) == all(x is None for x in span) or (turn_id is None and None in span):
            raise Refused("give a turn_id, or a session_id, speaker_id, start_s and end_s")
        if turn_id is not None:
            row = conn.execute("SELECT speaker_id FROM speaker_turns WHERE id = ?",
                               (whole(turn_id, "turn_id"),)).fetchone()
            if row is None:
                raise Refused(f"no turn {turn_id}")
            speaker_id = row[0]
        else:
            session_id = whole(session_id, "session_id")
            start_s, end_s = _seconds(start_s, "start_s"), _seconds(end_s, "end_s")
            if end_s <= start_s:
                raise Refused("end_s must be after start_s")

        def change(conn, sp):
            to = _speaker(conn, to_speaker_id)
            if to["id"] == sp["id"] or to["session_id"] != sp["session_id"] or to["merged_into"] is not None:
                raise Refused("a turn moves only to another speaker of its recording that is merged into none")
            if turn_id is not None:
                moved = conn.execute("UPDATE speaker_turns SET speaker_id = ?, source = 'user' "
                                     "WHERE id = ? AND speaker_id = ?", (to["id"], turn_id, sp["id"])).rowcount
            else:
                moved = self._move_stretch(conn, sp, to["id"], session_id, start_s, end_s)
            if not moved:
                raise Refused(f"speaker {sp['id']} has no turn there")
            return {"to_speaker_id": to["id"]}, []
        return self._edit(conn, speaker_id, "move_turn", change)

    @staticmethod
    def _move_stretch(conn, sp: dict, to_id: int, session_id: int, start_s: float, end_s: float) -> int:
        if session_id != sp["session_id"]:
            raise Refused(f"speaker {sp['id']} is not of recording {session_id}")
        rows = conn.execute("SELECT id, start_s, end_s, source FROM speaker_turns WHERE speaker_id = ? "
                            "AND start_s < ? AND end_s > ? ORDER BY start_s", (sp["id"], end_s, start_s)).fetchall()
        for tid, s, e, source in rows:
            a, b = max(s, start_s), min(e, end_s)
            conn.execute("UPDATE speaker_turns SET speaker_id = ?, start_s = ?, end_s = ?, source = 'user' "
                         "WHERE id = ?", (to_id, a, b, tid))
            for lo, hi in ((s, a), (b, e)):
                if hi > lo:
                    conn.execute("INSERT INTO speaker_turns(session_id, speaker_id, start_s, end_s, source) "
                                 "VALUES (?, ?, ?, ?, ?)", (sp["session_id"], sp["id"], lo, hi, source))
        return len(rows)

    def dismiss(self, conn, speaker_id, *, now: str) -> dict:
        """Take a voice out of the queue (SPK-12): it stays a numbered speaker."""
        def change(conn, sp):
            if sp["dismissed"]:
                raise Refused(f"speaker {sp['id']} is already dismissed")
            conn.execute("UPDATE speakers SET dismissed = 1 WHERE id = ?", (sp["id"],))
            return {}, []
        return self._edit(conn, speaker_id, "dismiss", change)

    def answer(self, conn, speaker_id, person_id, *, yes: bool, now: str) -> dict:
        """Answer the suggestion of ``person_id`` for ``speaker_id``: **Yes** names the
        speaker as that person (``accepted``); **Not them** remembers the pair
        (``rejected``) so it is not offered again (SPK-10). Only a suggestion the app shows
        is answered; the caller checks that the switch is on."""
        def change(conn, sp):
            pid = _person(conn, person_id)
            if suggest.shown(conn, speaker_ids=[sp["id"]]).get(sp["id"], {}).get("person_id") != pid:
                raise Refused(f"no suggestion of person {pid} is offered for speaker {sp['id']}")
            if yes:
                self._set_person(conn, sp, pid)
            conn.execute("UPDATE speaker_suggestions SET state = ? WHERE speaker_id = ? AND person_id = ?",
                         ("accepted" if yes else "rejected", sp["id"], pid))
            return {"person_id": pid, "answer": "yes" if yes else "not_them"}, []
        return self._edit(conn, speaker_id, "suggestion", change)

    def auto(self, conn, speaker_id, *, keep: bool, now: str) -> dict:
        """Answer an auto-match (``auto_match``): **Undo** (``keep=False``) removes the name
        and stores the pair ``rejected`` (``edit_state.settle``), so it is never matched or
        offered again; **Keep** confirms it: the mark that held it back from the profile goes,
        and the worker's step takes a voiceprint as for a name the user gave. Either is an
        edit the one-step Undo reverts."""
        def change(conn, sp):
            pid = auto_match.auto_person(conn, sp["id"])
            if pid is None:
                raise Refused(f"speaker {sp['id']} is not auto-matched")
            if keep:
                voiceprints.set_marks(conn, [sp["id"]], {})
            else:
                self._set_person(conn, sp, None)
            return {"person_id": pid, "answer": "keep" if keep else "undo"}, []
        return self._edit(conn, speaker_id, "auto_keep" if keep else "auto_undo", change)

    def undo(self, conn, session_id, *, closed: bool = False) -> dict:
        """Revert the last edit, if it was of ``session_id``. With ``closed`` the reader
        has closed that recording: its Undo is dropped and nothing is reverted."""
        session_id = whole(session_id, "session_id")
        with self._lock:
            u = self._undo
            if closed and u is not None and u.session_id == session_id:
                self._undo = u = None
        if closed:
            with immediate_transaction(conn):   # a record no live Undo of this app owns ends
                stale_clips.release(conn, keep=u.token if u is not None else None)
            return {"closed": True}
        if u is None or u.session_id != session_id:
            raise Refused(f"nothing to undo in recording {session_id}")
        with immediate_transaction(conn):
            check_open(conn, session_id)
            if (stale_clips.held(conn) or {}).get("token") != u.token:
                raise Refused(f"recording {session_id} changed since the edit; nothing to undo")
            now = edit_state.snapshot(conn, session_id)
            if set(now["speakers"]) != set(u.before["speakers"]):
                raise Refused(f"recording {session_id} changed since the edit; nothing to undo")
            wanted = {s["person_id"] for s in u.before["speakers"].values()} | {r["person_id"] for r in u.held}
            if any(pid is not None and not people.exists(conn, pid) for pid in wanted):
                raise Refused(f"a person of recording {session_id} was deleted since the edit; nothing to undo")
            renamed = [k for k, s in now["speakers"].items()
                       if s["person_id"] is not None and u.before["speakers"][k]["person_id"] != s["person_id"]]
            turns_now, turns_then = edit_state.turns_by_speaker(now), edit_state.turns_by_speaker(u.before)
            reshaped = [k for k in now["speakers"] if turns_now[k] != turns_then[k]]
            # A speaker this Undo makes auto-matched again (the Undo of a Keep, say) gives back
            # any voiceprint the step took from it since: auto-matched voices feed none (v1.3).
            auto_again = [k for k in now["speakers"] if k not in renamed and auto_match.is_auto(
                u.before["marks"].get(k), u.before["speakers"][k]["person_id"])]
            gone = (voiceprints.drop_from(conn, renamed)
                    + voiceprints.drop_from(conn, reshaped, after_id=u.last_print)
                    + voiceprints.drop_from(conn, [k for k in auto_again if k not in reshaped],
                                            after_id=u.last_print))
            edit_state.restore(conn, session_id, u.before)
            voiceprints.restore(conn, u.held)
            for pid in u.created:
                people.delete_if_unused(conn, pid)
            stale_clips.release(conn, only=u.token)
            change_mark.bump(conn)
        with self._lock:
            if self._undo is u:
                self._undo = None
        log.info("speakers: recording %s: %s undone; %d voiceprint(s) back, %d removed",
                 session_id, u.kind, len(u.held), len(gone))
        return {"session_id": session_id, "undone": u.kind}

    @contextmanager
    def ending(self, conn):
        """A write transaction that ends every Undo, of this app or another, before the
        caller's change in it: a ``people.*`` change can remove what an Undo would
        restore. The store's record goes first, so no edit can start an Undo between its
        end and the change (another app's Undo then finds its record gone and refuses);
        this app's own Undo goes once the transaction commits. If it fails, both stay."""
        with self._lock:
            mine = self._undo
        with immediate_transaction(conn):
            ended = (stale_clips.held(conn) or {}).get("token")
            stale_clips.release(conn)
            yield
        with self._lock:   # not an Undo an edit made after the release
            if self._undo is mine or (self._undo is not None and self._undo.token == ended):
                self._undo = None

    def forget(self, conn) -> None:
        """End every Undo (``ending``) in a transaction of its own."""
        with self.ending(conn):
            pass


_EDITORS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_EDITORS_LOCK = threading.Lock()


def editor_for(ctx) -> Editor:
    """The one ``Editor`` of the app whose service context is ``ctx``: both service
    modules (``speakers.*`` and ``people.*``) share it, so a ``people.*`` change can end
    the Undo it would break."""
    with _EDITORS_LOCK:
        found = _EDITORS.get(ctx)
        if found is None:
            found = _EDITORS[ctx] = Editor()
        return found

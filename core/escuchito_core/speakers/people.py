"""People: the names the user gives speakers (SPK-6, SPK-8; spec section 2).

A person exists only when the user types or accepts a name. Names are unique without
regard to case, in any alphabet: ``name_key`` is the name NFC-normalised and case-folded
(appendix A), so ``Sofía`` and ``SOFÍA`` are one person. A name is kept as typed, with its
spaces tidied (trimmed, runs of white space made one space).

No name ever reaches a log line, and no message this module raises carries one: a
refusal names the person by id.
"""
from __future__ import annotations

import logging
import unicodedata
from typing import Optional

from ..db.tx import immediate_transaction
from ..library import change_mark
from . import auto_match, heard, store, voiceprints

log = logging.getLogger(__name__)

MAX_NAME_CHARS = 200


class Refused(ValueError):
    """A speaker or people request the core refuses; the message says why and names no
    person by name."""


def clean(name) -> str:
    """``name`` as stored: NFC, trimmed, inner white space made single spaces. Refuses
    a name that is not text, is empty, is longer than ``MAX_NAME_CHARS`` or holds a
    control character."""
    if not isinstance(name, str):
        raise Refused("a name must be text")
    text = " ".join(unicodedata.normalize("NFC", name).split())
    if not text:
        raise Refused("a name must not be empty")
    if len(text) > MAX_NAME_CHARS:
        raise Refused(f"a name must be at most {MAX_NAME_CHARS} characters")
    if any(unicodedata.category(c).startswith("C") for c in text):
        raise Refused("a name must not hold control characters")
    return text


def name_key(name: str) -> str:
    """The uniqueness key of a cleaned name: NFC-normalised and case-folded."""
    return unicodedata.normalize("NFC", clean(name).casefold())


def find(conn, name: str) -> Optional[int]:
    row = conn.execute("SELECT id FROM people WHERE name_key = ?", (name_key(name),)).fetchone()
    return None if row is None else int(row[0])


def exists(conn, person_id) -> bool:
    return conn.execute("SELECT 1 FROM people WHERE id = ?", (person_id,)).fetchone() is not None


def get_or_create(conn, name: str, *, now: str) -> tuple:
    """``(person id, created)`` for ``name``, inside the caller's transaction."""
    found = find(conn, name)
    if found is not None:
        return found, False
    text = clean(name)
    pid = conn.execute("INSERT INTO people(name, name_key, created_at, updated_at) VALUES (?, ?, ?, ?)",
                       (text, name_key(text), now, now)).lastrowid
    return int(pid), True


def listing(conn, profiles: Optional[dict] = None) -> list:
    """Every person, by name: ``id``, ``name``, ``recordings`` (how many recordings name
    one of their speakers, leaving out those in Deleted or the Trash) and ``voiceprints``
    (how many are stored for them). With ``profiles`` (``profile.load``, only while names
    are suggested), also ``maturity`` (``auto_match.maturity``) and ``profile_recordings``,
    how many recordings their profile is made of; both None without a profile."""
    gone: dict = {}
    spoken: dict = {}
    for pid, sid in conn.execute("SELECT DISTINCT person_id, session_id FROM speakers "
                                 "WHERE person_id IS NOT NULL AND merged_into IS NULL"):
        if not gone.setdefault(sid, store.deleted(conn, sid)):
            spoken[pid] = spoken.get(pid, 0) + 1
    rows = conn.execute("SELECT p.id, p.name, (SELECT COUNT(*) FROM voiceprints v WHERE v.person_id = p.id) "
                        "FROM people p ORDER BY p.name_key, p.id").fetchall()
    out = []
    for pid, name, prints in rows:
        known = (profiles or {}).get(pid)
        out.append({"id": int(pid), "name": name, "recordings": spoken.get(pid, 0), "voiceprints": int(prints),
                    "maturity": None if known is None else auto_match.maturity(known.sessions),
                    "profile_recordings": None if known is None else known.sessions})
    return out


def _known(conn, person_id) -> int:
    if not isinstance(person_id, int) or isinstance(person_id, bool):
        raise Refused("person_id must be a whole number")
    if not exists(conn, person_id):
        raise Refused(f"no person {person_id}")
    return person_id


def rename(conn, person_id, name, *, now: str) -> dict:
    """Give a person a new name (SPK-8): every speaker named for them shows it. Their
    voiceprints stay: they are still that person's voice. Refused when another person
    has the name."""
    with immediate_transaction(conn):
        _known(conn, person_id)
        text = clean(name)
        other = find(conn, text)
        if other is not None and other != person_id:
            raise Refused(f"person {other} already has that name")
        conn.execute("UPDATE people SET name = ?, name_key = ?, updated_at = ? WHERE id = ?",
                     (text, name_key(text), now, person_id))
        change_mark.bump(conn)
    log.info("people: person %s renamed", person_id)
    return {"person_id": person_id}


def delete(conn, person_id) -> dict:
    """Delete a person (SPK-8): their voiceprints go for good, their speakers in every
    recording are numbered again, and every suggestion of them goes."""
    with immediate_transaction(conn):
        _known(conn, person_id)
        prints = conn.execute("DELETE FROM voiceprints WHERE person_id = ?", (person_id,)).rowcount
        named = [r[0] for r in conn.execute("SELECT id FROM speakers WHERE person_id = ?", (person_id,))]
        conn.execute("UPDATE speakers SET person_id = NULL WHERE person_id = ?", (person_id,))
        voiceprints.set_marks(conn, named, {})
        heard.drop(conn, named)
        conn.execute("DELETE FROM speaker_suggestions WHERE person_id = ?", (person_id,))
        conn.execute("DELETE FROM people WHERE id = ?", (person_id,))
        change_mark.bump(conn)
    log.info("people: person %s deleted with %d voiceprint(s); %d speaker(s) numbered again",
             person_id, prints, len(named))
    return {"person_id": person_id, "speakers": len(named), "voiceprints": prints}


def delete_if_unused(conn, person_id: int) -> bool:
    """Delete ``person_id`` if no speaker names it and no voiceprint is stored for it (a
    person an undone edit made); True if it went."""
    used = conn.execute("SELECT EXISTS(SELECT 1 FROM speakers WHERE person_id = ?) "
                        "OR EXISTS(SELECT 1 FROM voiceprints WHERE person_id = ?)",
                        (person_id, person_id)).fetchone()[0]
    if used:
        return False
    conn.execute("DELETE FROM speaker_suggestions WHERE person_id = ?", (person_id,))
    conn.execute("DELETE FROM people WHERE id = ?", (person_id,))
    return True

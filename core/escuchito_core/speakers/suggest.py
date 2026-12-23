"""Name suggestions: "Sounds like <name>" (SPK-10; spec section 2; OD-5).

THE RULE (``choose``). An unnamed speaker's voiceprint is compared with each person's
profile of the voiceprints made by the current voiceprint model (``profile``: since v1.3
the talk-weighted, outlier-trimmed centroid of the person's voiceprints, no longer the
best single one, which let one noisy voiceprint attract strangers); a person's score is
the cosine similarity to that centroid. A suggestion is offered only when the best person
scores at least ``constants.SUGGEST_MIN_SCORE`` (0.46) and beats the second-best person by
at least ``constants.SUGGEST_MIN_MARGIN`` (0.38), or scores at least
``constants.SUGGEST_HIGH_SCORE`` (0.70) and beats them by ``constants.SUGGEST_HIGH_MARGIN``
(0.10). With only one person there is no lead to measure, so the score alone must be
at least 0.70: until 2026-12-23 it was 0.46, and one named person was offered for strangers. The values are in ``constants``,
read here and never copied. A pair
the user answered **Not them** is never offered again, and the rule is not re-run without
that person: a rejected best person still counts as the second best of any other. The
stricter auto-match rule is ``auto_match``'s.

Every comparison of two voices goes through ``similarity``, the one function that
compares, so a test can prove none runs while the switch is off (SPK-9, SAT-12).

THE ROWS (``speaker_suggestions``). ``offered`` until answered; **Yes** makes it
``accepted`` and names the speaker (``edits``); **Not them** makes it ``rejected``. A
suggestion never names anyone by itself. While the switch is off nothing is shown or
answered, and the rows stay, so turning it on again shows them again (SAT-12).
"""
from __future__ import annotations

import json
from typing import Optional

import numpy as np

from . import constants
from .voiceprints import MARK

MODEL = constants.VOICEPRINT_MODEL_ID


def similarity(a, b) -> float:
    """The cosine similarity of two unit-length voiceprints: the one comparison of two
    voices in the app (see the module docstring)."""
    return float(np.dot(np.asarray(a, np.float32), np.asarray(b, np.float32)))


def choose(match) -> Optional[tuple]:
    """``(person id, score)`` to suggest for a voice whose best person is ``match``
    (``profile.match``), or None."""
    if match is None:
        return None
    if match.runner_up is None:   # nobody to lead: the score alone must be high
        return (match.person_id, match.score) if match.score >= constants.SUGGEST_HIGH_SCORE else None
    for score, margin in ((constants.SUGGEST_MIN_SCORE, constants.SUGGEST_MIN_MARGIN),
                          (constants.SUGGEST_HIGH_SCORE, constants.SUGGEST_HIGH_MARGIN)):
        if match.score >= score and match.margin >= margin:
            return match.person_id, match.score
    return None


def shown(conn, *, session_id: Optional[int] = None, speaker_ids=None) -> dict:
    """``{speaker id: {"person_id", "name", "score", "margin"}}``: the offer shown for each
    unnamed speaker of ``session_id`` (or of ``speaker_ids``) that has one. An offer is
    shown only while its person has a voiceprint of the current model. ``margin`` is the
    lead over the second-best person the step found (v1.3 diagnostics, from its mark), or
    None when the mark holds none for that person. Call it only while the switch is on."""
    if session_id is not None:
        where, args = "k.session_id = ?", [session_id]
    else:
        ids = [int(k) for k in speaker_ids or ()]
        if not ids:
            return {}
        where, args = f"k.id IN ({','.join('?' * len(ids))})", ids
    out: dict = {}
    for r in conn.execute(
            "SELECT g.speaker_id, g.person_id, p.name, g.score, m.value FROM speaker_suggestions g "
            "JOIN speakers k ON k.id = g.speaker_id JOIN people p ON p.id = g.person_id "
            "LEFT JOIN meta m ON m.key = ? || g.speaker_id "
            "WHERE g.state = 'offered' AND k.person_id IS NULL AND k.merged_into IS NULL "
            "AND EXISTS (SELECT 1 FROM voiceprints v WHERE v.person_id = g.person_id AND v.model = ?) "
            f"AND {where} ORDER BY g.speaker_id, g.score DESC, g.person_id", [MARK, MODEL, *args]):
        found = mark_match(r[4])
        margin = found.get("margin") if found.get("person") == int(r[1]) else None
        out.setdefault(int(r[0]), {"person_id": int(r[1]), "name": r[2], "score": float(r[3]),
                                   "margin": margin if isinstance(margin, (int, float)) else None})
    return out


def mark_match(text) -> dict:
    """The ``match`` diagnostics (``profile.Match.to_dict``) a voiceprint-step mark holds,
    or ``{}``: a mark written before v1.3, or one that does not read, has none."""
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        return {}
    found = value.get("match") if isinstance(value, dict) else None
    return found if isinstance(found, dict) else {}


def record(conn, speaker_id: int, choice, *, now: str) -> None:
    """Store the step's ``choice`` (``choose``'s answer) for an unnamed speaker: offer it,
    or update the score of the same offer, and withdraw any other offer. A pair already
    answered (``accepted``, ``rejected``) is left as it is: **Not them** is remembered."""
    person = None if choice is None else choice[0]
    conn.execute("DELETE FROM speaker_suggestions WHERE speaker_id = ? AND state = 'offered' "
                 "AND person_id IS NOT ?", (speaker_id, person))
    if choice is not None:
        conn.execute("INSERT INTO speaker_suggestions(speaker_id, person_id, score, state, created_at) "
                     "VALUES (?, ?, ?, 'offered', ?) ON CONFLICT(speaker_id, person_id) "
                     "DO UPDATE SET score = excluded.score WHERE state = 'offered'",
                     (speaker_id, person, round(float(choice[1]), 4), now))

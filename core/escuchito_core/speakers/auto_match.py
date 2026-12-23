"""Auto-matching a voice to a person (v1.3, the opt-in setting ``auto_approve_speakers``).

THE RULE (``judge``). The voiceprint step names an unnamed speaker by itself only when
every gate passes; each failed gate is recorded by name in the speaker's mark, so the
reason a voice was only suggested can be read back:

* ``score``: its best person's profile score (``profile.match``) is at least
  ``constants.AUTO_MIN_SCORE``, or ``constants.AUTO_MIN_SCORE_MATURE`` when that person's
  profile is mature (``maturity``): how alike the voices are and how well the person's
  voice is known are weighed together (``min_score``);
* ``margin``: that person leads the second-best by at least ``constants.AUTO_MIN_MARGIN``;
* ``sessions``: that person's kept voiceprints come from ``constants.AUTO_MIN_SESSIONS``
  or more recordings, so a profile made from one meeting (and its one room) never
  auto-matches;
* ``talk`` and ``speech``: the speaker talked at least ``constants.AUTO_MIN_TALK_S`` in
  the recording and its own voiceprint holds at least ``constants.AUTO_MIN_SPEECH_S`` of
  speech with nobody else speaking;
* ``rejected``: the user never said **Not them** to this person for this speaker, nor
  undid, removed or changed an auto-match of the pair (each stores the pair ``rejected``);
* ``named_here``: the person is not already the name of another speaker of the
  recording (one person split in two by the labelling is for the user to merge);
* ``contested``: no other speaker of the same unit would be auto-matched to the same
  person (``settle``).

The values were measured leave-one-recording-out on a real store (``constants``). A
failed gate leaves the ordinary suggestion rule (``suggest.choose``) to offer the name.

WHAT AN AUTO-MATCH IS. The speaker is named as the person, the pair is stored as an
``accepted`` suggestion, and the speaker's voiceprint-step mark says ``outcome: auto``
with the match's diagnostics. While that mark stands (``auto_person``) the speaker is
auto-matched: the reader shows "Auto-matched · Undo", and the step takes **no**
voiceprint from it, so a wrong auto-match can never feed the person's profile (no drift).
**Undo** (``edits.Editor.auto``) removes the name and stores the pair ``rejected``;
**Keep** confirms it: the mark is cleared, and the step then takes a voiceprint as for
any speaker the user named. An edit that moves turns to or from it, merges into it or
dismisses it keeps the mark (``edit_state.settle``), and the recording's Undo of a Keep
removes any voiceprint the step took since (``edits.Editor.undo``). Removing
or changing an auto-matched name stores that pair ``rejected`` (``edit_state.settle``), so
the step never puts it back. (A name the user typed and later removed is not remembered
so: it was never offered as a pair, and the old suggestion rule never remembered it either.
Were it auto-matched again, it shows as such, and its Undo is then remembered.)
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional

from . import constants
from .voiceprints import MARK

OUTCOME = "auto"
NEW, GROWING, MATURE = "new", "growing", "mature"


def maturity(recordings: int) -> str:
    """How well a voice is known, from how many recordings its profile is made of
    (``profile.Profile.sessions``): ``new`` names nobody by itself, ``growing`` does at
    ``AUTO_MIN_SCORE`` and ``mature`` at ``AUTO_MIN_SCORE_MATURE``."""
    if recordings >= constants.MATURE_RECORDINGS:
        return MATURE
    return GROWING if recordings >= constants.AUTO_MIN_SESSIONS else NEW


def min_score(recordings: int) -> float:
    return constants.AUTO_MIN_SCORE_MATURE if maturity(recordings) == MATURE else constants.AUTO_MIN_SCORE


@dataclass(frozen=True)
class Verdict:
    auto: bool
    failed: tuple   # the names of the gates that did not pass, in the module docstring's order


def judge(match, *, talk_s: float, speech_s: float, rejected: bool, named_here: bool) -> Verdict:
    """Whether ``match`` (``profile.Match``) names its speaker by itself (``contested`` is
    decided across the unit, by ``settle``)."""
    # Each gate is written as "not at least", so a NaN (a degenerate embedding) or a missing
    # value fails it: the rule fails closed.
    failed = []
    if not match.score >= min_score(match.sessions):
        failed.append("score")
    if match.runner_up is not None and not match.margin >= constants.AUTO_MIN_MARGIN:
        failed.append("margin")
    if not match.sessions >= constants.AUTO_MIN_SESSIONS:
        failed.append("sessions")
    if not (talk_s or 0.0) >= constants.AUTO_MIN_TALK_S:
        failed.append("talk")
    if not (speech_s or 0.0) >= constants.AUTO_MIN_SPEECH_S:
        failed.append("speech")
    if rejected:
        failed.append("rejected")
    if named_here:
        failed.append("named_here")
    return Verdict(not failed, tuple(failed))


def settle(verdicts: dict, matches: dict) -> dict:
    """``verdicts`` (speaker id to ``Verdict``) with every auto-match whose person another
    speaker of the unit would also be auto-matched to turned down as ``contested``."""
    winners: dict = {}
    for k, v in verdicts.items():
        if v.auto:
            winners.setdefault(matches[k].person_id, []).append(k)
    out = dict(verdicts)
    for person, ks in winners.items():
        if len(ks) > 1:
            for k in ks:
                out[k] = Verdict(False, (*verdicts[k].failed, "contested"))
    return out


def rejected_pairs(conn, speaker_ids) -> set:
    """``{(speaker id, person id)}`` answered **Not them** (or an auto-match undone)."""
    ids = [int(k) for k in speaker_ids]
    if not ids:
        return set()
    return {(int(k), int(p)) for k, p in conn.execute(
        f"SELECT speaker_id, person_id FROM speaker_suggestions WHERE state = 'rejected' "
        f"AND speaker_id IN ({','.join('?' * len(ids))})", ids)}


def apply(conn, speaker_id: int, match, *, now: str) -> None:
    """Name ``speaker_id`` (and the speakers merged into it) as ``match``'s person and
    store the pair as an ``accepted`` suggestion with its score. The caller holds the
    write transaction and writes the speaker's ``auto`` mark (``mark``) in it."""
    conn.execute("UPDATE speakers SET person_id = ? WHERE id = ? OR merged_into = ?",
                 (match.person_id, speaker_id, speaker_id))
    conn.execute("DELETE FROM speaker_suggestions WHERE speaker_id = ? AND state = 'offered'", (speaker_id,))
    conn.execute("INSERT INTO speaker_suggestions(speaker_id, person_id, score, state, created_at) "
                 "VALUES (?, ?, ?, 'accepted', ?) ON CONFLICT(speaker_id, person_id) "
                 "DO UPDATE SET state = 'accepted', score = excluded.score",
                 (speaker_id, match.person_id, round(float(match.score), 4), now))


def mark(person_id: int, model: str, match) -> dict:
    """The voiceprint-step mark of an auto-matched speaker."""
    return {"person": person_id, "model": model, "outcome": OUTCOME, "match": match.to_dict()}


def is_auto(mark_value, person_id) -> bool:
    """Whether a speaker named ``person_id`` whose mark is ``mark_value`` (its text, or a
    parsed object) is auto-matched."""
    if isinstance(mark_value, str):
        try:
            mark_value = json.loads(mark_value)
        except ValueError:
            return False
    return (isinstance(mark_value, dict) and mark_value.get("outcome") == OUTCOME
            and person_id is not None and mark_value.get("person") == person_id)


def auto_person(conn, speaker_id: int) -> Optional[int]:
    """The person ``speaker_id`` is auto-matched to, or None."""
    row = conn.execute("SELECT k.person_id, m.value FROM speakers k LEFT JOIN meta m ON m.key = ? || k.id "
                       "WHERE k.id = ?", (MARK, speaker_id)).fetchone()
    if row is None or not is_auto(row[1], row[0]):
        return None
    return int(row[0])

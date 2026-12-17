"""A person's voice profile, and how well a voice matches each person (v1.3).

A person may have many stored voiceprints, from many recordings (``voiceprints``). Before
v1.3 a person's score was the best of them, so one noisy voiceprint (a room microphone,
crosstalk, a speaker who said little) could pull a stranger's voice towards that person.
A profile instead weighs every voiceprint and leaves out the ones that disagree with the
rest:

* **Weight.** A voiceprint taken from a speaker with more talk in its recording counts
  more: ``min(1, max(PROFILE_WEIGHT_FLOOR, talk_s / PROFILE_WEIGHT_TALK_S))``. Measured on
  a real store, voiceprints of speakers with under 120 s of talk agreed less with the
  rest of their person's. A voiceprint whose speaker row is gone counts fully.
* **Trim.** With ``PROFILE_TRIM_MIN_PRINTS`` or more, a voiceprint whose similarity to the
  weighted centroid of the person's *other* voiceprints is under ``PROFILE_TRIM_BELOW`` is
  left out of the centroid, unless fewer than ``PROFILE_KEEP_AT_LEAST`` would be left. It is
  never deleted: trimming is decided again from the stored rows every time.
* **Centroid.** The unit-length weighted mean of the voiceprints kept. A voice's score for
  the person is its cosine similarity to that centroid (``match``).

``Match`` carries what a suggestion or an auto-match is decided on (``suggest``,
``auto_match``), and is stored with the voiceprint step's mark as the decision's
diagnostics. Every comparison of two voices still goes through ``suggest.similarity``
(looked up at each call), so a test can prove none runs while the switch is off (SPK-9).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

import numpy as np

from . import constants, suggest


@dataclass(frozen=True)
class Stored:
    """One stored voiceprint, as a profile reads it."""

    vector: np.ndarray
    session_id: Optional[int]   # the recording it was taken from (None: not recorded)
    talk_s: Optional[float]     # its speaker's talk in that recording (None: row gone)


@dataclass(frozen=True)
class Profile:
    person_id: int
    centroid: np.ndarray        # unit length
    kept: tuple                 # the voiceprints in the centroid
    prints: int                 # every stored voiceprint of the person
    sessions: int               # distinct recordings the kept voiceprints come from


@dataclass(frozen=True)
class Match:
    """The best person for a voice, and how clearly."""

    person_id: int
    score: float                       # similarity to the person's centroid
    margin: float                      # over the second-best person (the score, with one person)
    runner_up: Optional[int]           # the second-best person
    runner_up_score: Optional[float]
    prototype: float                   # the best single kept voiceprint of the person
    prints: int
    kept: int
    sessions: int

    def to_dict(self) -> dict:
        return {"person": self.person_id, "score": round(self.score, 4), "margin": round(self.margin, 4),
                "runner_up": self.runner_up,
                "runner_up_score": None if self.runner_up_score is None else round(self.runner_up_score, 4),
                "prototype": round(self.prototype, 4), "prints": self.prints, "kept": self.kept,
                "sessions": self.sessions}


def weight(talk_s: Optional[float]) -> float:
    if talk_s is None:
        return 1.0
    return float(min(1.0, max(constants.PROFILE_WEIGHT_FLOOR, float(talk_s) / constants.PROFILE_WEIGHT_TALK_S)))


def _unit(v: np.ndarray) -> np.ndarray:
    return (v / (np.linalg.norm(v) + 1e-12)).astype(np.float32)


def _weighted_sum(prints: Sequence[Stored]) -> np.ndarray:
    return np.sum([weight(p.talk_s) * np.asarray(p.vector, np.float32) for p in prints], axis=0)


def build(person_id: int, prints: Sequence[Stored]) -> Optional[Profile]:
    """The profile of ``person_id`` from its stored voiceprints; None without any."""
    prints = list(prints)
    if not prints:
        return None
    kept = prints
    if len(prints) >= constants.PROFILE_TRIM_MIN_PRINTS:
        total = _weighted_sum(prints)
        agree = [p for p in prints
                 if suggest.similarity(_unit(total - weight(p.talk_s) * np.asarray(p.vector, np.float32)), p.vector)
                 >= constants.PROFILE_TRIM_BELOW]
        if len(agree) >= constants.PROFILE_KEEP_AT_LEAST:
            kept = agree
    sessions = len({p.session_id for p in kept if p.session_id is not None})
    return Profile(person_id, _unit(_weighted_sum(kept)), tuple(kept), len(prints), sessions)


def load(conn, model: str) -> dict:
    """``{person id: Profile}`` from the stored voiceprints of ``model``."""
    by: dict = {}
    for pid, blob, session_id, talk_s in conn.execute(
            "SELECT v.person_id, v.vector, v.source_session_id, k.talk_s FROM voiceprints v "
            "LEFT JOIN speakers k ON k.id = v.source_speaker_id WHERE v.model = ? ORDER BY v.id", (model,)):
        by.setdefault(int(pid), []).append(Stored(np.frombuffer(blob, dtype="<f4"), session_id, talk_s))
    return {pid: build(pid, prints) for pid, prints in by.items()}


def match(vector, profiles: dict) -> Optional[Match]:
    """The best person for a voice with voiceprint ``vector``, or None with no profiles.
    Ties go to the lower person id, so the answer never depends on the order of a dict."""
    scored = sorted(((suggest.similarity(vector, p.centroid), pid) for pid, p in profiles.items() if p is not None),
                    key=lambda sp: (-sp[0], sp[1]))
    if not scored:
        return None
    score, pid = scored[0]
    best = profiles[pid]
    second = scored[1] if len(scored) > 1 else None
    prototype = max(suggest.similarity(vector, k.vector) for k in best.kept)
    return Match(pid, score, score - (second[0] if second else 0.0), second[1] if second else None,
                 second[0] if second else None, prototype, best.prints, len(best.kept), best.sessions)

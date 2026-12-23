"""SPK-14 steps 3 to 5: the repair inside each piece, the link across pieces, and SPK-2.

Each piece of a recording is labelled by itself (step 1), so the same person carries a
different label in every piece, and one person may come out as two labels inside one
piece. This module joins them, piece by piece, in recording order:

3. **Fold.** A speaker with under ``FOLD_UNDER_S`` of speech in its piece is folded into
   the most similar larger speaker of that piece, by voiceprint; into the nearest in time
   when it has no voiceprint or no larger speaker has one. When no speaker of the piece
   has ``FOLD_UNDER_S``, nothing is folded.
4. **Merge.** Groups of one piece whose voiceprints are at least ``MERGE_SIMILARITY``
   alike are merged, the most similar pair first, on voiceprints weighted by speech time.
5. **Link.** Each group left is linked, one to one and the most similar pair first, to the
   speaker of the earlier pieces it is at least ``LINK_SIMILARITY`` alike, and is a new
   speaker otherwise. A linked speaker's voiceprint is the mean of its pieces, weighted
   by speech time. A group with no voiceprint never links and is a speaker of its own.

The two limits are the ones of the model that labelled the piece (``PieceSpeaker.main``):
Nemotron 3's are ``LABELLER_MERGE_SIMILARITY`` and ``LABELLER_LINK_SIMILARITY``.

The method and its order are #17's ``link_repair`` (``build/research/speaker/
spk_round2.py``) at L = 0.5, N = 5 with merging; ``test_speakers_link`` checks the two
against each other. The voiceprints here are working data: nothing in this module is
stored, and the caller drops them when the step ends (spec section 2).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Hashable, Optional, Sequence

import numpy as np

from . import constants

Key = tuple  # (piece index, the pipeline's speaker label inside the piece)


@dataclass(frozen=True)
class PieceSpeaker:
    """One speaker of one piece: its turns, in seconds of the recording's audio, and its
    unit-length piece voiceprint (step 2), or None when it had too little solo speech."""

    piece: int
    speaker: Hashable
    turns: tuple
    vector: Optional[np.ndarray] = None
    main: bool = False   # the main labeller (Nemotron 3) labelled the piece, not the pipeline

    @property
    def key(self) -> Key:
        return (self.piece, self.speaker)

    @property
    def talk_s(self) -> float:
        return sum(e - s for s, e in self.turns)


@dataclass
class Speaker:
    """A speaker of the whole recording, numbered by first appearance (SPK-2)."""

    label: int
    turns: list
    talk_s: float
    members: list = field(default_factory=list)


@dataclass
class _Group:
    members: list
    vector: Optional[np.ndarray]


def _unit(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) + 1e-12)


def _gap(a: Sequence, b: Sequence) -> float:
    """The shortest time between any turn of ``a`` and any turn of ``b`` (0 if they touch)."""
    best = float("inf")
    for s1, e1 in a:
        for s2, e2 in b:
            best = min(best, max(0.0, s1 - e2, s2 - e1))
    return best


def _fold(row: Sequence[PieceSpeaker], talk: dict) -> dict:
    """Step 3: each speaker's representative inside its piece."""
    owner = {p.key: p.key for p in row}
    big = [p for p in row if talk[p.key] >= constants.FOLD_UNDER_S]
    if not big:
        return owner
    for p in row:
        if talk[p.key] >= constants.FOLD_UNDER_S:
            continue
        voiced = [b for b in big if b.vector is not None] if p.vector is not None else []
        if voiced:
            target = max(voiced, key=lambda b: float(_unit(p.vector) @ _unit(b.vector)))
        else:
            target = min(big, key=lambda b: _gap(p.turns, b.turns))
        owner[p.key] = target.key
    return owner


def _groups(row: Sequence[PieceSpeaker], talk: dict, owner: dict) -> dict:
    groups: dict = {}
    for p in row:
        groups.setdefault(owner[p.key], _Group([], None)).members.append(p)
    for g in groups.values():
        prints = [m.vector * max(talk[m.key], 1e-3) for m in g.members if m.vector is not None]
        g.vector = _unit(np.sum(prints, axis=0)) if prints else None
    return groups


def _merge(groups: dict, talk: dict, alike: float) -> None:
    """Step 4, in place: merge the most similar pair while it is alike enough."""
    while True:
        keys = [k for k, g in groups.items() if g.vector is not None]
        best = None
        for i, a in enumerate(keys):
            for b in keys[i + 1:]:
                sim = float(groups[a].vector @ groups[b].vector)
                if sim >= alike and (best is None or sim > best[0]):
                    best = (sim, a, b)
        if best is None:
            return
        _, a, b = best
        ga, gb = groups[a], groups.pop(b)
        wa = sum(talk[m.key] for m in ga.members)
        wb = sum(talk[m.key] for m in gb.members)
        ga.vector = _unit(ga.vector * wa + gb.vector * wb)
        ga.members += gb.members


def link_pieces(pieces: Sequence[Sequence[PieceSpeaker]]) -> dict:
    """Join the speakers of every piece into the recording's speakers.

    ``pieces`` holds each piece's speakers, pieces in recording order. Returns each piece
    speaker's ``key`` mapped to a speaker number of the recording (0-based, in order of
    creation; ``label`` numbers them for the user)."""
    sums: list = []   # per recording speaker: the speech-weighted sum of its prints, or None
    mapping: dict = {}
    for row in pieces:
        talk = {p.key: p.talk_s for p in row}
        groups = _groups(row, talk, _fold(row, talk))
        main = any(p.main for p in row)
        _merge(groups, talk, constants.LABELLER_MERGE_SIMILARITY if main else constants.MERGE_SIMILARITY)
        same = constants.LABELLER_LINK_SIMILARITY if main else constants.LINK_SIMILARITY
        weight = {k: sum(talk[m.key] for m in g.members) for k, g in groups.items()}
        pairs = sorted(((float(g.vector @ _unit(total)), k, i)
                        for k, g in groups.items() if g.vector is not None
                        for i, total in enumerate(sums) if total is not None),
                       key=lambda t: -t[0])
        linked: dict = {}
        taken: set = set()
        for sim, k, i in pairs:
            if sim < same or k in linked or i in taken:
                continue
            linked[k] = i
            taken.add(i)
            sums[i] = sums[i] + groups[k].vector * weight[k]
        for k, g in groups.items():
            if k not in linked:
                sums.append(None if g.vector is None else g.vector * weight[k])
                linked[k] = len(sums) - 1
            for m in g.members:
                mapping[m.key] = linked[k]
    return mapping


def label(pieces: Sequence[Sequence[PieceSpeaker]], mapping: dict) -> list:
    """The recording's speakers, each with its turns in time order, numbered 1, 2, ... in
    order of first appearance (SPK-2). A speaker with no turn is left out."""
    turns: dict = {}
    members: dict = {}
    for row in pieces:
        for p in row:
            turns.setdefault(mapping[p.key], []).extend(p.turns)
            members.setdefault(mapping[p.key], []).append(p.key)
    order = sorted((min(s for s, _ in t), n) for n, t in turns.items() if t)
    return [Speaker(label=i + 1, turns=sorted(turns[n]), talk_s=sum(e - s for s, e in turns[n]),
                    members=members[n])
            for i, (_, n) in enumerate(order)]

"""Lines and speaker turns: the split when a recording is read, and who holds a line (SPK-4, LIB-2).

PURE: no store, no clock. Times are seconds on the session clock, the clock of
``speaker_turns`` and of the index's lines.

``split`` (SPK-4): each word of a line goes to the speaker whose turn holds the middle of
the word; a word in a gap between turns stays with the word before it (the first word of
a line, with the word after it). The line is cut where the speaker changes, at the words'
own places in the line's text, so punctuation and spacing are the line's own. A line with
no word timings (an engine without words, or a recording from 0.2.10), or none that a
turn holds, is not cut: it goes whole to the speaker who holds most of it. The stored line and the index are never
rewritten: this runs when a recording is read.

``holds_most`` is the person filter's rule (LIB-2): a line is a person's when that
person's turns cover more than half of it (half is not enough). ``main_speaker`` gives a
whole line to the speaker who holds most of it, the one who spoke first on a tie: the
reader's rule for an uncut line, and the Markdown export's for a published line, which
is never split (UI-8).
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from itertools import accumulate
from typing import List, Optional, Sequence, Tuple

Word = Tuple[float, float, str]


@dataclass(frozen=True)
class Turn:
    speaker_id: int
    start_s: float
    end_s: float


@dataclass(frozen=True)
class Piece:
    start_s: float
    end_s: float
    text: str
    speaker_id: Optional[int]


class TurnIndex:
    """A recording's turns in time order, to find the few around a line at once: a
    2,000-line recording must open within 300 ms (NFR-4), so no rule scans every turn."""

    def __init__(self, turns: Sequence[Turn]) -> None:
        self.turns = sorted(turns, key=lambda t: (t.start_s, t.end_s))
        self._starts = [t.start_s for t in self.turns]
        self._reach = list(accumulate((t.end_s for t in self.turns), max))

    def around(self, start: float, end: float) -> List[Turn]:
        """The turns that overlap ``[start, end]`` (a span with no length: that hold it)."""
        hi = bisect_right(self._starts, start) if end <= start else bisect_left(self._starts, end)
        out = []
        j = hi - 1
        while j >= 0 and self._reach[j] > start:   # no turn at or before j reaches the span
            if self.turns[j].end_s > start:
                out.append(self.turns[j])
            j -= 1
        return out[::-1]


def _covered(start: float, end: float, turns: Sequence[Turn]) -> float:
    """Seconds of ``[start, end]`` inside the union of ``turns``."""
    spans = sorted((max(t.start_s, start), min(t.end_s, end)) for t in turns)
    total, reach = 0.0, start
    for lo, hi in spans:
        lo = max(lo, reach)
        if hi > lo:
            total += hi - lo
            reach = hi
    return total


def _holds_point(at: float, turns: Sequence[Turn]) -> bool:
    return any(t.start_s <= at < t.end_s for t in turns)


def holds_most(start: float, end: float, turns: Sequence[Turn]) -> bool:
    """True when ``turns`` cover more than half of the line (a line with no length: when
    one of them holds it)."""
    if end <= start:
        return _holds_point(start, turns)
    return _covered(start, end, turns) > (end - start) / 2


def main_speaker(start: float, end: float, turns: Sequence[Turn]) -> Optional[int]:
    """The speaker holding most of the line; on a tie the one who spoke first; None when
    no turn touches it."""
    best, best_cover, best_first = None, 0.0, None
    for speaker in dict.fromkeys(t.speaker_id for t in turns):
        own = [t for t in turns if t.speaker_id == speaker]
        cover = (1.0 if _holds_point(start, own) else 0.0) if end <= start else _covered(start, end, own)
        first = min(t.start_s for t in own)
        if cover > best_cover or (cover == best_cover and cover > 0 and first < best_first):
            best, best_cover, best_first = speaker, cover, first
    return best


def _speaker_at(at: float, turns: Sequence[Turn]) -> Optional[int]:
    for t in turns:
        if t.start_s <= at < t.end_s:
            return t.speaker_id
    return None


def _cut_points(text: str, words: Sequence[Word]) -> Optional[List[int]]:
    """Where each word starts in ``text``, or None when one of them is not found there."""
    points, cursor = [], 0
    for _start, _end, word in words:
        word = word.strip()
        at = text.find(word, cursor) if word else cursor
        if at < 0:
            return None
        points.append(at)
        cursor = at + len(word)
    return points


def split(start: float, end: float, text: str, words: Sequence[Word], turns: Sequence[Turn]) -> List[Piece]:
    """The line cut where the speaker changes (see the module docstring)."""
    if not words or not turns:
        return [Piece(start, end, text, main_speaker(start, end, turns) if turns else None)]
    owners = [_speaker_at((w[0] + w[1]) / 2, turns) for w in words]
    for i in range(1, len(owners)):            # a gap keeps the word before's speaker
        if owners[i] is None:
            owners[i] = owners[i - 1]
    for i in range(len(owners) - 2, -1, -1):   # a leading gap takes the next word's
        if owners[i] is None:
            owners[i] = owners[i + 1]
    runs = [0] + [i for i in range(1, len(words)) if owners[i] != owners[i - 1]]
    if len(runs) == 1:   # one piece; when no turn holds a word, the line's own speaker, as uncut
        return [Piece(start, end, text, main_speaker(start, end, turns) if owners[0] is None else owners[0])]
    points = _cut_points(text, words)
    pieces = []
    for n, first in enumerate(runs):
        last = (runs[n + 1] if n + 1 < len(runs) else len(words)) - 1
        if points is None:
            piece_text = " ".join(w[2].strip() for w in words[first:last + 1])
        else:
            lo = 0 if n == 0 else points[first]
            hi = points[last + 1] if last + 1 < len(words) else len(text)
            piece_text = text[lo:hi].strip()
        pieces.append(Piece(start if n == 0 else words[first][0],
                            end if last == len(words) - 1 else words[last][1],
                            piece_text, owners[first]))
    return pieces


def resolve_merges(into: dict) -> dict:
    """Each speaker id to the speaker it was merged into, followed to the end
    (``speakers.merged_into``). A target not in ``into`` ends the walk where it is; a
    speaker on a loop of merges stays itself."""
    out = {}
    for ident in into:
        seen, at = {ident}, ident
        while into.get(at) is not None and into[at] in into:
            at = into[at]
            if at in seen:
                at = ident
                break
            seen.add(at)
        out[ident] = at
    return out


def words_for_lines(lines: Sequence[Tuple[float, float]], words: Sequence[Word]) -> List[List[Word]]:
    """Each word, in order, under the line holding its middle (the earlier of two that
    overlap); a word no line holds is dropped. ``lines`` are in start order."""
    starts = [line[0] for line in lines]
    ends = [line[1] for line in lines]
    out: List[List[Word]] = [[] for _ in lines]
    for word in words:
        middle = (word[0] + word[1]) / 2
        i = bisect_right(starts, middle) - 1   # the last line starting at or before the middle
        if i >= 1 and middle < ends[i - 1]:
            out[i - 1].append(word)
        elif i >= 0 and middle <= ends[i]:
            out[i].append(word)
    return out

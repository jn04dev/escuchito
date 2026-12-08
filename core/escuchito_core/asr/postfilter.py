"""What the backend does to the engine's output before it becomes lines (lane L05).

Two engine-neutral filters carried from the 0.2.x backend (ENG-5), and the cut into
lines of at most 15 seconds (ENG-3). Pure functions over the seam's own types
(``asr.backend.Segment`` and ``Word``, times in seconds): no engine, no audio.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from .backend import Segment, Word

log = logging.getLogger(__name__)

# One engine span: a segment and the words inside it, in seconds from the recording's start.
Span = tuple[Segment, Sequence[Word]]

# ENG-3: Parakeet's own segments run up to 30 seconds, too long to read or to give to one
# speaker. A line is at most this long.
LINE_MAX_S = 15.0

# Parakeet gives the last word before a pause the pause's time (measured on the mini: a
# word said in about half a second ran from 2.72 to 9.52 s, then 0.32 s to the next word).
# When the pause after a word is measured, the word counts as speech for at most this long.
WORD_MAX_S = 1.0

# A word that ends a sentence: its last letter is followed by . ? ! or an ellipsis, and
# perhaps a closing quote or bracket (Parakeet attaches punctuation to the word).
_SENTENCE_END = re.compile(r"[.?!…][\"'”’)\]]*$")


@dataclass
class Lines:
    """The lines to store, the words of the lines kept, how many spans or lines the
    filters dropped, how many words the engine placed wholly outside their span and were
    held to its edge, and how many cut spans' text held other words than their words did
    (for the log)."""

    segments: list[Segment] = field(default_factory=list)
    words: list[Word] = field(default_factory=list)
    dropped: int = 0
    words_held: int = 0
    text_differs: int = 0


def clean(spans: Iterable[Span]) -> Lines:
    """The engine's spans, in order, as the lines to store (ENG-3, ENG-5).

    An empty span is skipped and a degenerate one dropped, each with its words (the
    filter judges the engine's whole span, as it judged Whisper's); a span longer than
    ``LINE_MAX_S`` is cut into lines (``_cut``); then the third and later of a run of
    identical lines go. A line's words go with it, so the words stored always belong to
    a stored line, in time order and inside it (``_placed``, ``_held``)."""
    out = Lines()
    kept: list[tuple[Segment, Sequence[Word]]] = []
    for segment, words in spans:
        text = segment.text.strip()
        if not text or degenerate(text):
            out.dropped += 1
            continue
        words = _placed(segment, words, out)
        if segment.end - segment.start <= LINE_MAX_S:
            kept.append((Segment(segment.start, segment.end, text), words))
        else:
            _compare(segment, words, out)
            kept.extend(_cut(segment, words, out))
    for segment, words in _drop_repeats(kept, out):
        out.segments.append(segment)
        out.words.extend(words)
    return out


def _cut(segment: Segment, words: Sequence[Word], out: Lines):
    """A span longer than ``LINE_MAX_S`` as lines of at most that length (ENG-3).

    Each line ends after the word that best ends it, among the words that keep it within
    the limit: a sentence end if there is one, else any word; of those, the one followed
    by the longest pause, and the later one on a tie. A pause is where a speaker most
    likely changed, which is what a line is later given to (SPK-4); with no pause at all
    the line simply runs as long as the limit allows. A single word longer than the
    limit makes a line of its own, held to the limit. A line ends by the time the next one
    starts: the word Parakeet stretches over a pause can end after the next word starts.

    The engine gives Parakeet's words their times. A span with no word times (none has
    been seen) is cut on its words spread evenly over it, and those made-up times are
    used only to place the cut: no word of it is returned. A line whose words are all
    blank is not stored, and counted in ``out.dropped``."""
    timed = list(words) or _spread(segment)
    invented = not words
    i = 0
    while i < len(timed):
        start = timed[i].start
        reach = [max(w.end for w in timed[i:k + 1]) for k in range(i, len(timed))]
        if reach[-1] - start <= LINE_MAX_S or i == len(timed) - 1:
            j = len(timed) - 1  # the rest fits, or one word is left: it ends the span
        else:
            fits = [k for k in range(i, len(timed) - 1) if reach[k - i] - start <= LINE_MAX_S]
            ends = [k for k in fits if _SENTENCE_END.search(timed[k].text.strip())]
            pool = ends or fits or [i]
            j = max(pool, key=lambda k: (_pause_after(timed, k), k))
        chunk = timed[i:j + 1]
        end = min(reach[j - i], start + LINE_MAX_S)
        if j + 1 < len(timed):
            end = min(end, timed[j + 1].start)  # a stretched last word: no overlap with the next line
        text = " ".join(w.text.strip() for w in chunk if w.text.strip())
        if text:
            yield Segment(start, end, text), ([] if invented else [_held(w, start, end) for w in chunk])
        else:
            out.dropped += 1  # blank words only: no line of times without text
        i = j + 1


def _tokens(text: str) -> Counter:
    return Counter(re.findall(r"\w+", text.lower()))


def _compare(segment: Segment, words: Sequence[Word], out: Lines) -> None:
    """A cut span is stored as the text of its words (``_cut``): count and log a span whose
    own text holds words its words do not, or the other way, so a loss shows in the log.
    Times and counts only: no transcript text goes into the log."""
    if not words:
        return  # no word times: the cut places its lines on the span's own words
    said, timed = _tokens(segment.text), _tokens(" ".join(w.text for w in words))
    if said != timed:
        out.text_differs += 1
        log.warning("a span at %.1f-%.1f s: its text holds %d word(s) its timed words lack, and they "
                    "hold %d its text lacks; its lines keep the timed words", segment.start, segment.end,
                    sum((said - timed).values()), sum((timed - said).values()))


def _placed(segment: Segment, words: Sequence[Word], out: Lines) -> list[Word]:
    """The span's words in time order, each held inside the span. A word is stored with
    its line, and SPK-4 (L11) gives a line to a speaker by its words' times, so a word
    outside its line would be counted for the wrong stretch of speech. One the engine
    places wholly outside the span is held to the span's nearer edge and counted
    (``Lines.words_held``), not dropped: a span cut into lines keeps only its words' text."""
    kept = []
    for w in sorted(words, key=lambda w: w.start):
        if w.start > segment.end or max(w.end, w.start) < segment.start:
            out.words_held += 1
        kept.append(_held(w, segment.start, segment.end))
    return kept


def _held(word: Word, start: float, end: float) -> Word:
    """``word`` with its times held to ``[start, end]`` (and its end not before its start):
    a word stretched past its line's held end is held to that end."""
    a = min(max(word.start, start), end)
    b = min(max(word.end, a), end)
    return word if (a, b) == (word.start, word.end) else Word(a, b, word.text)


def _pause_after(words: Sequence[Word], k: int) -> float:
    """The silence between word ``k`` and the next, counting at most ``WORD_MAX_S`` of
    word ``k`` as speech. Rounded to the 10 ms: the engine counts in milliseconds, and
    float noise in the rebased times must not make one of two equal pauses the longer."""
    spoken_until = min(words[k].end, words[k].start + WORD_MAX_S)
    return round(words[k + 1].start - spoken_until, 2)


def _spread(segment: Segment) -> list[Word]:
    """The span's words, spread evenly over its time (only to place a cut)."""
    parts = segment.text.split()
    step = (segment.end - segment.start) / len(parts)
    return [Word(segment.start + n * step, segment.start + (n + 1) * step, part)
            for n, part in enumerate(parts)]


def _drop_repeats(lines, out: Lines):
    """Keep the first two of a run of identical lines (carried from the 0.2.10 backend,
    lines 228-238, which ENG-5 cites): a loop over ambient noise wrote "It's hard."
    thirty times, and real speech almost never says the same line three times running."""
    run_text, run_count = None, 0
    for segment, words in lines:
        norm = segment.text.lower().strip(" .,!?¿¡")
        run_count = run_count + 1 if norm == run_text else 1
        run_text = norm
        if run_count > 2:
            out.dropped += 1
            continue
        yield segment, words


def degenerate(text: str) -> bool:
    """A span that is mostly one repeated word is a loop the engine wrote, not speech.

    Carried unchanged from the 0.2.10 backend, lines 127-133 (ENG-5): eight words or more,
    of which the commonest is over 60%, after punctuation and case are set aside."""
    words = [w.strip(",.!?¿¡-").lower() for w in text.split()]
    if len(words) < 8:
        return False
    top = Counter(words).most_common(1)[0][1]
    return top / len(words) > 0.6

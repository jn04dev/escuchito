"""Post-transcription junk gate for away-capture audio (FR-9, amended 2026-08-31).

WHY THE GATE MOVED. The pre-ASR gate judged input ENERGY, and on this project's own
recordings energy ranks the corpus BACKWARDS: the clearest junk file in it (96 s of
"Thank you. We'll be right back.") scores 839 on max-windowed RMS, HIGHER than a
3,291-character real conversation at 791. No value of that threshold is correct, which
is why the constant was retired rather than retuned. The junk on this device is
hallucination-shaped, not quiet, and a hallucination is visible in the OUTPUT.

THE SIGNAL, AND THE TWO THAT WERE MEASURED AND REJECTED. All three were scored on
2026-08-31 over the labelled 2026-07-29 corpus (11 device files: one real conversation,
ten junk), transcribed with the shipped mlx large-v3-turbo backend.

  * ``no_speech_prob`` -- REJECTED, and it was the signal the amendment first named.
    mlx-whisper emits the key on every span of every file and its value is 0.0 on every
    span of every file. It is present and inert on this backend, so a gate keyed on it
    would have been a gate keyed on a constant.
  * The repetition DROP RATIO (the backend's own degenerate-and-repeated-span filter)
    -- REJECTED, because it also ranks backwards: the real conversation had 73 spans
    dropped, while five junk files had none. Whisper loops a phrase INSIDE one span
    ("and I'll give you one more time and I'll give you one more time and..."), and a
    filter that compares whole spans cannot see it.
  * DISTINCT 4-GRAM COUNT -- ADOPTED. A repeated phrase SATURATES: its distinct-n-gram
    count is bounded by the length of the phrase, not by how many times it repeats, so
    the internal loop above scores the same at twelve repetitions as at two hundred. (It
    saturates after ONE full cycle rather than immediately, because the wrap-around
    position contributes n-1 grams the first time round and never again. A test pins the
    saturation, which is the property that matters, rather than the stricter claim that
    the count never moves.) Genuine content has no such ceiling. Measured: the real
    conversation scores 682; the highest-scoring junk file scores 7. That is a 97x
    margin, against an energy metric that had the sign wrong.

THE RULE, AND WHAT IT DELIBERATELY CANNOT DO. A segment is junk only when it is BOTH
essentially empty of distinct content AND long enough that real speech would have
produced more. Duration is not decoration: a genuinely brief real utterance ("yes, do
it, I'll send the deposit today") has few distinct 4-grams for the same reason a junk
file does, because there is no content to distinguish. Content volume cannot separate
those, and no threshold will; the duration condition is what stops the gate pretending
otherwise. So the gate catches the long-and-empty case, which is the whole junk
population on this corpus, and lets short recordings through whatever they contain.

THE ASYMMETRY THIS INHERITS, unchanged from the energy gate and still the reason the
thresholds sit where they do. A false negative publishes a near-empty transcript nobody
minds, and FR-61 now makes it legible rather than silent. A false positive quarantines a
real conversation. Prefer false negatives: ``MIN_DISTINCT_NGRAMS`` sits AT the observed
junk ceiling, not above the observed speech floor, and the gap between the two is where
the honesty lives.

DO NOT TREAT THESE NUMBERS AS FINAL. They come from one device, one wearer and eleven
files, and Whisper is not deterministic across runs on the same input (the same real
file scored 5,197 characters on one pass and 3,292 on the next, which is exactly why the
threshold sits two orders of magnitude away from both). Plan task 31 is where calibrated
numbers come from. What is settled, and does not need re-deciding, is that energy and
``no_speech_prob`` are not the signal.

Scope is unchanged from the energy gate: ``omi_offline`` drain segments ONLY. Live
capture and deliberate file ingest are never gated, and this module never looks at them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# Word extraction is Unicode-aware and accent-preserving: the corpus is bilingual, and
# "reunión" must count as one word rather than two.
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)

# 4 is the shortest n that survives the observed loops. The junk phrases here are three
# to six words long ("Thank you.", "We'll be right back."), so a 2- or 3-gram window fits
# INSIDE one repetition and counts it once per position rather than once per phrase.
NGRAM_N = 4

# AT the observed junk ceiling (the worst junk file scores 7), not above the observed
# speech floor (682). See the asymmetry note above: this is chosen to under-gate.
MIN_DISTINCT_NGRAMS = 8

# Below this, a near-empty transcript is evidence of nothing: short real recordings are
# short. Every junk file in the corpus that this gate catches ran 32 s or longer.
MIN_DURATION_S = 30.0


@dataclass(frozen=True)
class TranscriptVerdict:
    """The gate's decision plus the measurement behind it, for the row and for tuning."""

    junk: bool
    distinct_ngrams: int
    duration_s: float
    min_distinct_ngrams: int
    min_duration_s: float
    reason: Optional[str] = None


def distinct_ngrams(text: str, n: int = NGRAM_N) -> int:
    """Count distinct word n-grams, case-folded.

    A text shorter than ``n`` words has no n-gram, so it falls back to its distinct WORD
    count. Without that fallback every one- to three-word transcript scores 0 and is
    indistinguishable from silence, which throws away the little signal such a transcript
    has.

    The count a repeating phrase reaches is bounded by that phrase's length; it stops
    growing once the loop has been round once. That bound, not immutability, is what
    makes this metric blind to repetition.
    """
    if n < 1:
        raise ValueError("n must be at least 1")
    words = [w.lower() for w in _WORD_RE.findall(text or "")]
    if len(words) < n:
        return len(set(words))
    return len({tuple(words[i:i + n]) for i in range(len(words) - n + 1)})


def decide_transcript(
    text: str,
    duration_s: float,
    *,
    min_distinct_ngrams: int = MIN_DISTINCT_NGRAMS,
    min_duration_s: float = MIN_DURATION_S,
) -> TranscriptVerdict:
    """Judge one transcribed away-capture segment. Pure: no DB, no filesystem, no clock.

    Both conditions must hold for a junk verdict, and the order they are reported in is
    the order they are checked, so a caller logging ``reason`` gets the binding one.
    """
    if min_distinct_ngrams < 0:
        raise ValueError("min_distinct_ngrams must be >= 0")
    if min_duration_s < 0:
        raise ValueError("min_duration_s must be >= 0")

    score = distinct_ngrams(text)
    duration = float(duration_s or 0.0)
    common = dict(
        distinct_ngrams=score,
        duration_s=duration,
        min_distinct_ngrams=min_distinct_ngrams,
        min_duration_s=min_duration_s,
    )
    if duration < min_duration_s:
        return TranscriptVerdict(junk=False, reason="too_short_to_judge", **common)
    if score > min_distinct_ngrams:
        return TranscriptVerdict(junk=False, reason=None, **common)
    return TranscriptVerdict(
        junk=True,
        reason=f"transcript_junk: {score} distinct {NGRAM_N}-grams in {duration:.0f}s",
        **common,
    )

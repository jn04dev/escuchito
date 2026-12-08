"""Transcript rendering: the FR-36 body and the meetings-schema frontmatter.

PURE. No database, no clock, no filesystem. Everything here takes already-loaded rows
and returns text, which is what makes the format testable without a store and what let
this half separate cleanly from ``publish``: that module owns durability, atomicity,
filename ownership and the row transitions, and it imports these four names.

WHAT THIS MATCHES FROM V1 (omi-scribe/omi_scribe/storage/transcript.py, read at build
time):
  - The meetings-schema FRONTMATTER produced by V1's ``_frontmatter``: the same YAML
    keys in the same order (``date``, ``participants``, ``entity``, ``meeting-type``,
    ``duration``, ``source``), the same ``# heading - date HH:MM`` line, and the same
    four ``- Captured/Duration/Language/Transcribed with`` metadata lines. V2 ADDS
    ``sources`` and ``segments`` inside the YAML block, and conditionally the FR-61
    pair ``quarantined`` / ``discarded``.
  - The per-line body format from V1's ``render_body`` / ``_fmt_ts``:
    ``[H:MM:SS - H:MM:SS] text`` per ASR sub-segment, hours NOT zero-padded, empty-text
    sub-segments skipped, lines joined by ``\n``.

WHAT V2 ADDS (FR-36 structural lines, none of which exist in V1):
  - ``[PAUSED]`` between two consecutive segments only when the WALL-CLOCK gap
    (next.started_at - prev.ended_at) EXCEEDS ``PAUSE_GAP_S`` (60 s). A 30-min rotation
    stops-then-starts at the same instant (gap 0) so it never pauses; a deliberate stop
    then a later resume does.
  - ``[SOURCE mic]`` / ``[SOURCE omi]`` only on a source SWITCH between consecutive
    segments; never on the first segment and never on a same-source boundary, so a
    single-source transcript emits ZERO ``[SOURCE ...]`` lines.
  - ``[TRANSCRIPTION FAILED (audio retained)]`` for a segment whose transcription failed.
  - ``[QUARANTINED: reason (where, length)]`` / ``[DISCARDED: ...]`` for the FR-61
    terminal-but-not-transcribed segments. These are the ONLY structural lines placed by
    ``seq`` rather than by the rebased clock, because the spans they name contribute no
    duration to that clock and therefore have no position on it. See ``render_body``.
  - A truncation note (FR-60) on a segment whose audio is known short of what was
    recorded.
  - A rotation boundary renders NOTHING: two same-source segments with a zero wall-clock
    gap, so neither the pause nor the source rule fires. Rotation is invisible.
  - ``[MARKED HH:MM:SS]`` per marker row. PLACEMENT uses the marker's ``audio_offset_s``
    rebased onto the continuous session clock; DISPLAY uses its ``wall_clock`` time of
    day. The two bases are deliberately different per the frozen schema contract.

REBASED TIMELINE. Each segment's ASR offsets are 0-based within that segment's WAV.
``rebase`` puts them on ONE continuous session clock: segment i starts at the sum of the
audio durations of the segments before it, so the body reads as a single timeline even
though it was captured as many segments and across rotations. ``[PAUSED]`` is the ONLY
place real wall-clock time re-enters.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import List, Optional, Sequence, Tuple

from ._timeutil import parse as _parse

# FR-36: a pause renders only when the inter-segment wall-clock gap EXCEEDS this many
# seconds. Strictly greater-than: a 60.0 s gap does NOT pause; a 60.1 s gap does.
PAUSE_GAP_S = 60.0


# -- timestamp formatting (V1-compatible) --------------------------------------


def _fmt_elapsed(seconds: float) -> str:
    """V1 ``_fmt_ts``: ``H:MM:SS`` with hours NOT zero-padded. This is the elapsed,
    rebased session-clock format used for segment sub-lines."""
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _fmt_wall(wall_clock_iso: str) -> str:
    """A marker's DISPLAY time: the wall-clock time-of-day ``HH:MM:SS`` (zero-padded,
    24h). The schema pins wall_clock as the marker DISPLAY basis, distinct from the
    audio_offset_s PLACEMENT basis used to position the line in the body."""
    return _parse(wall_clock_iso).strftime("%H:%M:%S")


# -- pure body model -----------------------------------------------------------


@dataclass
class Marker:
    """A moment marker attached to a segment. ``audio_offset_s`` is WITHIN the segment
    (placement); ``wall_clock`` is the ISO local tap time (display)."""

    audio_offset_s: float
    wall_clock: str


@dataclass
class Withheld:
    """One terminal segment the pipeline decided not to transcribe (FR-61).

    ``reason`` is ``segments.withheld_reason``, the one column every withholding path
    writes. It is a column of its own because the two obvious candidates are both wrong,
    and the first version of this code used both and printed nothing useful. ``error`` is
    NULL on an FR-9 quarantine by construction (the FR-59 envelope made the reason and
    the measurement alternatives, and FR-9 is the scored gate), so the dominant
    quarantine population rendered with no reason at all. ``end_reason`` is the segment's
    STOP reason and is passed through unchanged whether a segment lands captured or
    discarded, so a micro-discard rendered "session_end" as though the session ending
    were why its audio was thrown away.

    ``retained`` records whether the audio still exists somewhere a human can reach.
    It is NOT inferred from the status: gated audio is copied into the quarantine and
    ``media_path`` is repointed at it, whereas a micro-discard keeps whatever path it
    had. The projection therefore reports presence, never a policy assumption.
    """

    seq: int
    source: str
    status: str
    duration_s: Optional[float]
    reason: Optional[str]
    retained: bool
    incomplete_reason: Optional[str] = None


@dataclass
class Seg:
    """One segment as the projection sees it. ``asr`` is the decoded sub-segment list
    ``[(start_s, end_s, text), ...]`` with offsets 0-based within this segment. ``base``
    is the segment's start on the rebased continuous session clock, assigned by
    ``rebase``."""

    seq: int
    source: str
    status: str
    started_at: str
    ended_at: Optional[str]
    duration_s: Optional[float]
    asr: List[Tuple[float, float, str]] = field(default_factory=list)
    markers: List[Marker] = field(default_factory=list)
    base: float = 0.0
    incomplete_reason: Optional[str] = None
    source_detail: Optional[str] = None

    def audio_len(self) -> float:
        """The segment's contribution to the session clock: the authoritative
        ``duration_s`` when known, else the largest ASR end offset, else 0. A failed
        segment still occupies its retained-audio length on the timeline."""
        if self.duration_s is not None:
            return float(self.duration_s)
        if self.asr:
            return max(e for _, e, _ in self.asr)
        return 0.0


def rebase(segs: Sequence[Seg]) -> None:
    """Assign each segment's ``base`` as the cumulative audio length of the segments
    before it, in order. Mutates in place."""
    clock = 0.0
    for seg in segs:
        seg.base = clock
        clock += seg.audio_len()


def total_duration(segs: Sequence[Seg]) -> float:
    """The session's total audio length on the rebased clock (sum of segment lengths)."""
    return sum(seg.audio_len() for seg in segs)


def _structural(text: str) -> str:
    """Make free text safe to place inside a structural ``[...]`` line.

    ONE constraint, and it is load-bearing rather than cosmetic. A structural line must
    contain no nested ``]``, because ``titling._LEADING_STRUCTURAL_RE`` strips a leading
    bracket group only up to the FIRST ``]``. A nested bracket leaves the tail of the line
    as the first "content" the naming heuristic sees, so a transcript whose body is all
    structural lines takes its FILENAME from one of them.
    """
    return text.replace("]", ")").replace("[", "(").strip()


def render_withheld(item: Withheld) -> str:
    """The FR-61 structural line for one withheld segment.

    The grammar deliberately copies ``[TRANSCRIPTION FAILED (audio retained)]``: this is
    the same idea (name the span, say where its audio is) already applied to the failed
    case, and a reader who has learned one line can read the other.

    ONE constraint on the text is load-bearing rather than cosmetic. The line must contain
    NO nested ``]``, because ``titling._LEADING_STRUCTURAL_RE`` (``^\\s*\\[[^\\]]*\\]\\s*``)
    strips a leading bracket group only up to the FIRST ``]``. A nested bracket would leave
    the tail of this line as the first "content" the naming heuristic sees, and a session
    whose every segment was quarantined would take its FILENAME from the quarantine notice.
    The reason string is sanitised for that reason, not for display.
    """
    reason = _structural(item.reason or "")
    if item.status == "gated":
        head = f"QUARANTINED: {reason}" if reason else "QUARANTINED"
        where = "audio retained in the gated quarantine" if item.retained else "audio no longer present"
    else:
        head = f"DISCARDED: {reason}" if reason else "DISCARDED"
        where = "audio retained" if item.retained else "audio not retained"
    # Sub-second lengths are the micro-discard's whole subject matter, so they must not
    # round to "0s" and read as an empty span that was never there.
    if not item.duration_s:
        length = ""
    elif item.duration_s < 1:
        length = f", {item.duration_s:.1f}s"
    else:
        length = f", {item.duration_s:.0f}s"
    # A withheld segment can ALSO be a known-truncated one (an operator-recovered pull the
    # junk gate then quarantined). The disclosure must survive that transition rather than
    # being replaced by the quarantine notice.
    short = f", {_structural(item.incomplete_reason)}" if item.incomplete_reason else ""
    return f"[{head} ({where}{length}{short})]"


def render_body(segs: Sequence[Seg], withheld: Sequence[Withheld] = ()) -> str:
    """Render the FR-36 body from an ordered, already-rebased segment list. Pure: no DB,
    no clock. The structural rules (each documented at module top) are applied here.

    Within a segment, ASR sub-lines and that segment's markers are merged on the rebased
    audio axis and sorted; on an exact tie a content line precedes a marker line (sort
    key ``(offset, 0|1)``) so placement is deterministic.

    FR-61 withheld segments are placed by ``seq``, NOT by the rebased clock, because they
    contribute no duration to it and so have no position on it: each is emitted just
    before the first projected segment with a higher ``seq``, and any left over after the
    last projected segment are emitted at the end. That keeps capture order visible
    without letting a non-transcribed span move a single timestamp.

    Ordering note: a withheld line is emitted BEFORE the ``[PAUSED]`` / ``[SOURCE ...]``
    lines of the segment it precedes. Those two describe the transition INTO that
    segment, so putting the withheld span after them would read as though the pause
    happened before audio that in fact came first.
    """
    lines: List[str] = []
    pending = sorted(withheld, key=lambda w: w.seq)
    cursor = 0

    def _flush_before(seq: Optional[int]) -> None:
        """Emit every withheld line whose seq precedes ``seq`` (all of them when None)."""
        nonlocal cursor
        while cursor < len(pending) and (seq is None or pending[cursor].seq < seq):
            lines.append(render_withheld(pending[cursor]))
            cursor += 1

    prev: Optional[Seg] = None
    for seg in segs:
        _flush_before(seg.seq)
        if prev is not None:
            gap = (_parse(seg.started_at) - _parse(prev.ended_at)).total_seconds()
            if gap > PAUSE_GAP_S:
                lines.append("[PAUSED]")
            if seg.source != prev.source:
                lines.append(f"[SOURCE {seg.source}]")

        # (rebased_offset, tiebreak, text): tiebreak 0=content, 1=marker.
        events: List[Tuple[float, int, str]] = []
        # FR-60. `incomplete_reason` is how the operator recovery of a truncated pull
        # tells the reader the recording is short and by how much: the words are there,
        # and they stop early.
        #
        # IT READS A TYPED COLUMN, NOT `error`, and the first version of this rule read
        # `error` and was wrong. `controller` stamps `input_overflow xN` and
        # `device_controller` stamps `opus_decode_failed xN` on segments that go on to
        # transcribe SUCCESSFULLY, and the transcribed transition clears neither, so an
        # `error`-keyed rule would insert new structural lines into existing healthy
        # transcripts on any republish -- while its own comment claimed no other traffic.
        # A dedicated column cannot collide, and it is also what makes the same fact
        # machine-readable through `partial` below.
        if seg.incomplete_reason:
            events.append((seg.base, 0, f"[{_structural(seg.incomplete_reason)}]"))
        if seg.status == "failed":
            events.append((seg.base, 0, "[TRANSCRIPTION FAILED (audio retained)]"))
        else:
            for start, end, text in seg.asr:
                if not text.strip():
                    continue  # V1 skips empty-text sub-segments
                events.append(
                    (
                        seg.base + start,
                        0,
                        f"[{_fmt_elapsed(seg.base + start)} - "
                        f"{_fmt_elapsed(seg.base + end)}] {text}",
                    )
                )
        for m in seg.markers:
            events.append(
                (seg.base + m.audio_offset_s, 1, f"[MARKED {_fmt_wall(m.wall_clock)}]")
            )

        events.sort(key=lambda e: (e[0], e[1]))
        lines.extend(text for _, _, text in events)
        prev = seg
    _flush_before(None)
    return "\n".join(lines)


# -- frontmatter (V1 schema + sources/segments) --------------------------------


# Safe YAML scalar formatting for device/source metadata in frontmatter.
_YAML_SPECIAL = re.compile(r"[:#\[\]{},&*!|>'\"%@`?\n\r]")
_YAML_KEYWORDS = frozenset({"true", "false", "null", "yes", "no", "on", "off", "~"})


def _yaml_scalar(value: str) -> str:
    """Format a single-line YAML scalar, double-quoting when required for safe parsing."""
    cleaned = " ".join(str(value).splitlines()).strip()
    if (
        not cleaned
        or cleaned.lower() in _YAML_KEYWORDS
        or cleaned[0] in "-?:"
        or _YAML_SPECIAL.search(cleaned)
    ):
        return json.dumps(cleaned, ensure_ascii=False)
    return cleaned


def _device_label(detail: str) -> str:
    """Extract the human device label from a typed source_detail (e.g. 'usb:Sony ICD-TX660')."""
    if ":" in detail:
        _prefix, rest = detail.split(":", 1)
        if rest.strip():
            return rest.strip()
    return detail.strip()


def build_frontmatter(
    started_at: str,
    total_dur: float,
    language: Optional[str],
    model: Optional[str],
    title: Optional[str],
    sources: Sequence[str],
    seg_count: int,
    quarantined: int = 0,
    discarded: int = 0,
    source_details: Sequence[str] = (),
) -> str:
    """Reproduce V1 ``_frontmatter`` byte-for-byte, then insert the V2 keys inside the
    YAML block. Everything after the closing ``---`` is identical to V1 so a vault
    meeting-note parser treats it the same.

    V2 keys: ``sources`` and ``segments`` (Wave 1), plus the FR-61 pair ``quarantined``
    and ``discarded``, and v1.1 ``device`` / ``source_detail`` (plus ``source_details``
    when multiple distinct details appear). Optional keys are EMITTED ONLY WHEN PRESENT
    AND NONZERO, so every transcript without them is byte-identical to 1.0.0."""
    started = _parse(started_at)
    minutes = round((total_dur or 0) / 60)
    heading = title if title else "Capture"
    primary = sources[0] if sources else "unknown"
    src_list = "[" + ", ".join(sources) + "]"
    details: List[str] = []
    for raw in source_details or ():
        item = " ".join(str(raw).splitlines()).strip()
        if item and item not in details:
            details.append(item)
    detail_lines: List[str] = []
    if details:
        detail_lines.append(f"device: {_yaml_scalar(_device_label(details[0]))}")
        detail_lines.append(f"source_detail: {_yaml_scalar(details[0])}")
        if len(details) > 1:
            detail_lines.append(
                "source_details: [" + ", ".join(_yaml_scalar(d) for d in details) + "]"
            )
    lines = [
        "---",
        f"date: {started.strftime('%Y-%m-%d')}",
        "participants: []",
        "entity: personal",
        "meeting-type: omi-capture",
        f"duration: {minutes}m",
        f"source: {primary}",
        f"sources: {src_list}",
        *detail_lines,
        f"segments: {seg_count}",
        *([f"quarantined: {quarantined}"] if quarantined else []),
        *([f"discarded: {discarded}"] if discarded else []),
        "---",
        "",
        f"# {heading} - {started.strftime('%Y-%m-%d %H:%M')}",
        "",
        f"- Captured: {started_at}",
        f"- Duration: {total_dur:.0f}s" if total_dur else "- Duration: unknown",
        f"- Language (auto-detected): {language or 'unknown'}",
        f"- Transcribed with: {model or 'unknown'}",
        "",
    ]
    return "\n".join(lines)



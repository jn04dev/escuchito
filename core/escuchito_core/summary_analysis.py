"""A recording's summary: its states, how it is made, and when it is made again.

The one home of the summary's status model and retry policy (lane L08, fix round 1, S4).
``review.analyze`` delegates to ``summarise``; ``summary_loop`` and ``summary_service`` read
every state and retry rule from here. The helper's wire values (``kind``) are turned into
exceptions once, in ``summary_helper``; ``summarise`` turns those into piece outcomes.

The state lives in the ``review.<id>`` record:

* ``analysis_status`` (``Status``): SUM-5's ``ready``, ``filtered``, ``incomplete`` and
  ``refused``; ``unavailable`` (SUM-2, with ``analysis_unavailable_reason``; ruling R11);
  0.2.10's ``pending`` (a retry action), ``analyzing``, ``error`` and ``no_conversation``.
* ``analysis_pieces``: each piece's ``Outcome`` (``Piece``), kept only while a piece is
  missing, so the loop's scan over every record stays cheap. A piece with no outcome is
  sent on the next attempt, whatever that attempt sends again (``Unavailable``).
* ``analysis_attempted_at`` (epoch seconds), ``analysis_macos`` (the macOS version),
  ``analysis_auto_retried`` (SUM-5's one automatic retry) and ``analysis_resend`` (the
  outcomes it sends again) of the last attempt (``started``).

When a recording is due (``due``), by ``analysis_status``:

| Status | Due | Pieces sent again |
|---|---|---|
| ``ready``, ``no_conversation`` | never (SUM-3: older summaries stay) | |
| ``incomplete`` | once, an hour after the attempt (SUM-5) | not summarised |
| ``filtered`` | with a piece not summarised: once, an hour after (SUM-5) | not summarised |
| ``filtered``, ``refused``, ``incomplete`` with a filtered piece | once after the macOS version changes (SUM-5) | filtered and not summarised |
| ``unavailable`` | at most once an hour, for as long as it lasts (SUM-2) | not summarised |
| ``unavailable``, on a new macOS version | at most once an hour (SUM-2, SUM-5) | filtered and not summarised |
| ``pending`` (a retry action) | now | filtered and not summarised |
| ``analyzing`` (a quit cut it short) | once per run of the app | those it owed (an older record: not summarised if automatic); filtered too on a new macOS version |
| none, ``error`` | once per run of the app, as in 0.2.10 | filtered and not summarised |

A summarised piece is never sent again. A deleted or edited recording is never due, and
nor is a summary made before the upgrade (SUM-3): a record with a summary and no
``analysis_attempted_at``, whatever its status, unless a retry action asked for it.
"""
from __future__ import annotations

import enum
import hashlib
import re
from dataclasses import dataclass

from . import summary_helper

HOUR_S = 3600
# The text before the piece summaries in a merging call.
MERGE_PROMPT = "Conversation notes in chronological order:\n"
PIECE_CHARS, PIECE_MIN_CHARS, OVERLAP_CHARS = 4500, 3000, 150  # the pieces of a transcript
GROUP_CHARS = 4500     # the notes of one merging call, by their weight (``Merged.weight``)
NOTE_CHARS = 1500      # the part of a model's summary a merging call is sent
SUMMARY_CHARS = 2400   # the final summary, unless it is joined


class Status(enum.StrEnum):
    """A recording's ``analysis_status``."""
    PENDING = "pending"
    ANALYZING = "analyzing"
    READY = "ready"
    FILTERED = "filtered"
    INCOMPLETE = "incomplete"
    REFUSED = "refused"
    UNAVAILABLE = "unavailable"
    ERROR = "error"
    NO_CONVERSATION = "no_conversation"

    @classmethod
    def of(cls, record):
        """The record's status, or None if it has none or one this build does not know."""
        try:
            return cls(record.get("analysis_status"))
        except ValueError:
            return None


class Outcome(enum.StrEnum):
    """A piece's outcome in an attempt (SUM-5)."""
    OK = "ok"              # summarised
    FILTERED = "filtered"  # the model's filter blocked it, or the model refused it
    FAILED = "failed"      # not summarised: the time limit, or any other failure


SEND_ALL = frozenset({Outcome.FILTERED, Outcome.FAILED})  # every piece not summarised
SEND_FAILED = frozenset({Outcome.FAILED})                 # a filtered piece keeps its outcome


@dataclass(frozen=True)
class Piece:
    """One piece's outcome, known by the sha256 of its language and text, never by its
    position; ``result`` is the helper's checked answer for a summarised piece."""
    key: str
    outcome: Outcome
    result: dict | None = None

    @classmethod
    def from_record(cls, item):
        """A piece of the record's ``analysis_pieces``, or None if it is not well formed
        (it is then sent again)."""
        if not isinstance(item, dict) or not isinstance(item.get("sha256"), str):
            return None
        try:
            outcome = Outcome(item.get("state"))
            result = summary_helper.checked(item.get("result")) if outcome is Outcome.OK else None
        except (ValueError, summary_helper.NotSummarised):
            return None
        return cls(item["sha256"], outcome, result)

    def to_record(self):
        return {"sha256": self.key, "state": self.outcome,
                **({"result": self.result} if self.outcome is Outcome.OK else {})}

    def stands(self, resend):
        """Whether this outcome is used again by an attempt that sends again the outcomes
        in ``resend``."""
        return self.outcome is Outcome.OK or self.outcome not in resend


class Unavailable(summary_helper.Unavailable):
    """The model was unavailable for a piece of ``summarise`` (SUM-2). ``pieces`` are what
    the record keeps for the next attempt: the outcomes this attempt recorded before it
    stopped, so a piece it filtered is not sent again before the macOS version changes
    (S3), and, for the pieces it did not reach, the earlier outcomes that stand under its
    ``resend`` (S1). A piece this attempt owed a send keeps no outcome, so the next
    attempt sends it, whatever that attempt sends again: a retry after a macOS version
    change, or a user's retry, that meets an unavailable model is not spent."""

    def __init__(self, cause, pieces):
        super().__init__(cause.reason, str(cause))
        self.pieces = pieces


@dataclass(frozen=True)
class Merged:
    """One entry of a merge level: a summary from the model (a piece's or a merging
    call's), or the notes of a group whose merging call failed, joined (``joined``)."""
    title: str
    summary: str
    joined: bool = False

    @property
    def note(self):
        """The text of this entry that the next merging call is sent: a joined one whole,
        since it holds piece summaries no merging call has seen (S2), else its first
        ``NOTE_CHARS``."""
        return self.summary if self.joined else self.summary[:NOTE_CHARS]

    @property
    def weight(self):
        """This entry's share of a group's ``GROUP_CHARS``: at most ``NOTE_CHARS``, a joined
        one included, so every group of a level but its last holds at least three entries
        and each level is smaller than the last. A joined entry is sent whole (``note``)
        but weighs no more, so after merging calls fail a group's prompt can pass
        ``GROUP_CHARS`` (S2: nothing is lost, and the merge still ends); a merging call sent
        that much that fails is joined again."""
        return min(len(self.summary), NOTE_CHARS)

    @property
    def final(self):
        """This entry's text as the recording's summary: a joined one whole (SUM-5 gives it
        no flag, so it is never cut), else its first ``SUMMARY_CHARS``."""
        return self.summary if self.joined else self.summary[:SUMMARY_CHARS]


def summarise(body, language, invoke, *, previous=(), resend=SEND_ALL):
    """The record's summary fields for the conversation text ``body``.

    ``body`` is cut into bounded pieces, each summarised by one call ``invoke(piece,
    language)`` with a fresh context; the piece summaries are then merged hierarchically.
    No silent truncation of long recordings. A piece the model filters or that is not
    summarised is skipped and the rest is summarised (SUM-5); ``analysis_status`` says
    which. ``summary_helper.Unavailable`` from a piece's call is raised as ``Unavailable``,
    with the pieces the record keeps. A merging call that fails, of any cause (an
    unavailable model included), is joined (``Merged``). Participant suggestions need a
    literal supporting quote in the text.

    ``previous`` is the last attempt's ``analysis_pieces``: a piece it summarised is used
    again, and a filtered or failed one is sent again only if its outcome is in ``resend``.
    """
    resend = frozenset(Outcome(state) for state in resend)
    known = {p.key: p for p in map(Piece.from_record, previous) if p}

    def run(text):
        return summary_helper.checked(invoke(text, language))

    chunks = _split(body)
    keys = [hashlib.sha256(f"{language}\n{chunk}".encode("utf-8")).hexdigest() for chunk in chunks]
    pieces = []
    for n, (key, chunk) in enumerate(zip(keys, chunks)):
        piece = known.get(key)
        if piece is None or not piece.stands(resend):
            try:
                piece = Piece(key, Outcome.OK, run(chunk))
            except summary_helper.Filtered:
                piece = Piece(key, Outcome.FILTERED)
            except summary_helper.NotSummarised:
                piece = Piece(key, Outcome.FAILED)
            except summary_helper.Unavailable as exc:
                later = [known[k] for k in keys[n:] if k in known and known[k].stands(resend)]
                raise Unavailable(exc, pieces + later) from exc
        pieces.append(piece)
    results = [p.result for p in pieces if p.outcome is Outcome.OK]
    kept = {"analysis_status": _status(pieces), "analysis_chunks": len(pieces), "analysis_error": "",
            "analysis_pieces": [p.to_record() for p in pieces] if len(results) < len(pieces) else []}
    if not results:
        return {"title": first_words(body)[:150], "summary": "", "topics": [], "participants": [], **kept}
    # Every result has passed ``summary_helper.checked``, as it came or as it was kept.
    final = _merge([Merged(r["title"], r["summary"]) for r in results], run)
    topics = [t[:120] for r in results for t in r["topics"] if t.strip()]
    return {"title": final.title[:150], "summary": final.final, "topics": list(dict.fromkeys(topics)),
            "participants": _participants(results, body), **kept}


def _split(body):
    """Split on a nearby line or word boundary, keeping all text, with a small overlap."""
    chunks, pos = [], 0
    while pos < len(body):
        end = min(pos + PIECE_CHARS, len(body))
        if end < len(body):
            boundary = max(body.rfind("\n", pos + PIECE_MIN_CHARS, end), body.rfind(" ", pos + PIECE_MIN_CHARS, end))
            if boundary > pos:
                end = boundary
        chunks.append(body[pos:end])
        pos = end if end == len(body) else max(end - OVERLAP_CHARS, pos + 1)
    return chunks


def _status(pieces):
    """SUM-5's outcomes: a filtered piece outranks one not summarised; with no piece
    summarised, every piece filtered is ``refused``, else one was not answered."""
    outcomes = {p.outcome for p in pieces}
    if Outcome.OK not in outcomes:
        return Status.INCOMPLETE if Outcome.FAILED in outcomes else Status.REFUSED
    if Outcome.FILTERED in outcomes:
        return Status.FILTERED
    return Status.INCOMPLETE if Outcome.FAILED in outcomes else Status.READY


def _merge(level, run):
    """Merge bounded groups repeatedly, never cutting off the last part of a meeting."""
    while len(level) > 1:
        groups, current, size = [], [], 0
        for entry in level:
            if current and size + entry.weight > GROUP_CHARS:
                groups.append(current)
                current, size = [], 0
            current.append(entry)
            size += entry.weight
        groups.append(current)
        level = [_merged(group, run) for group in groups]
    return level[0]


def _merged(group, run):
    notes = "\n".join(entry.note for entry in group)
    try:
        answer = run(MERGE_PROMPT + notes)
    except summary_helper.Failure:
        # SUM-5: only the merging call failed, so the notes are joined without it, with no
        # flag of their own.
        return Merged(group[0].title, notes, joined=True)
    return Merged(answer["title"], answer["summary"])


def _participants(results, body):
    people = {}
    for result in results:
        for p in result["participants"]:
            name, quote = p["name"], p["evidence"]
            if name.strip() and quote.strip() and quote in body:
                for line in body.splitlines():
                    if quote in line and re.match(r"^\s*" + re.escape(name.strip()) + r"\s*:", line, re.I):
                        quote = line[:600]
                        break
            if name.strip() and quote.strip() and quote in body and explicit_speaker(name, quote):
                people[name.casefold()] = {"name": name[:100], "evidence": quote[:600]}
    return list(people.values())


def explicit_speaker(name, quote):
    if re.search(r"\b(?:unknown|unidentified|speaker|person|persona|hablante|interlocutor|desconocid[oa]|identificad[oa])\b", name, re.I):
        return False
    name = re.escape(name.strip())
    return bool(re.search(r"(?:^|\n)\s*" + name + r"\s*:", quote, re.I) or
                re.search(r"\b(?:I am|I'm|I’m|My name is|Me llamo|Soy|Mi nombre es)\s+" + name + r"(?:\b|$)", quote, re.I) or
                re.search(r"\bthis is\s+" + name + r"\s+speaking\b", quote, re.I))


def first_words(body, count=8):
    """The title of a recording with no summary (SUM-5): its first words, without the
    time stamps the transcript's lines start with."""
    words = re.sub(r"^\s*\[[^\]]*\]", "", body, flags=re.M).split()
    return " ".join(words[:count]) + ("…" if len(words) > count else "")


# The retry policy.

@dataclass(frozen=True)
class Due:
    """The attempt a recording is owed now: the outcomes it sends again, and whether it is
    SUM-5's one automatic retry of a summary with a piece not summarised."""
    resend: frozenset
    automatic: bool = False


def due(record, *, now, macos, tried_this_run):
    """The attempt ``record`` is owed at ``now`` on ``macos``, or None (the table above).
    ``tried_this_run``: the recording was attempted since the app started."""
    if record.get("deleted") or record.get("edited"):
        return None
    status = Status.of(record)
    at = record.get("analysis_attempted_at")
    # Deliberately also true when the clock was set back past the attempt: the retry then
    # runs at once, once per clock change, rather than waiting until the clock catches up.
    an_hour_on = not isinstance(at, (int, float)) or not 0 <= now - at < HOUR_S
    if status in (Status.READY, Status.NO_CONVERSATION):
        return None
    if status is not Status.PENDING and record.get("summary") and at is None:
        return None  # made before the upgrade (SUM-3)
    if status is Status.ANALYZING and not tried_this_run:
        # An attempt a quit cut short is made again as it was owed, with its automatic flag,
        # so a retry of a missing piece does not send a filtered one on the same version.
        # With no readable ``analysis_resend`` (an older build), the automatic one is SUM-5's.
        automatic, owed = bool(record.get("analysis_auto_retried")), record.get("analysis_resend")
        try:
            resend = frozenset(map(Outcome, owed)) if isinstance(owed, list) else None
        except ValueError:
            resend = None
        if record.get("analysis_macos") != macos:
            resend = SEND_ALL
        elif resend is None:
            resend = SEND_FAILED if automatic else SEND_ALL
        return Due(resend, automatic=automatic)
    if status is Status.UNAVAILABLE:  # SUM-2: at most once an hour, for as long as it lasts
        if not an_hour_on:
            return None
        # SUM-5's one retry after a macOS version change: a piece filtered on the old
        # version, before the model became unavailable, is sent again (S6). The try is the
        # attempt the model was unavailable for, so it keeps that attempt's automatic flag.
        return Due(SEND_ALL if record.get("analysis_macos") != macos else SEND_FAILED,
                   automatic=bool(record.get("analysis_auto_retried")))
    states = {p.get("state") for p in record.get("analysis_pieces") or ()
              if isinstance(p, dict) and isinstance(p.get("state"), str)}
    # SUM-5's version retry is for a filtered piece in any record, an incomplete one too.
    filtered = status in (Status.FILTERED, Status.REFUSED) or (
        status is Status.INCOMPLETE and Outcome.FILTERED in states)
    if filtered and record.get("analysis_macos") != macos:
        return Due(SEND_ALL)
    if status in (Status.INCOMPLETE, Status.FILTERED, Status.REFUSED):
        missing = Outcome.FAILED in states
        retry = status is Status.INCOMPLETE or (status is Status.FILTERED and missing)
        return Due(SEND_FAILED, automatic=True) if retry and an_hour_on and not record.get("analysis_auto_retried") else None
    if tried_this_run and status is not Status.PENDING:
        return None
    return Due(SEND_ALL)


# The record's fields at each step of an attempt, and of a retry action.

def started(due, *, now, macos):
    return {"analysis_status": Status.ANALYZING, "analysis_error": "", "analysis_attempted_at": int(now),
            "analysis_macos": macos, "analysis_auto_retried": due.automatic, "analysis_unavailable_reason": "",
            "analysis_resend": sorted(due.resend)}


def no_conversation():
    return {"analysis_status": Status.NO_CONVERSATION, "analysis_error": "",
            "title": "", "summary": "", "topics": [], "participants": []}


def unavailable(exc):
    """An attempt that met an unavailable model (``summary_helper.Unavailable``): the title
    and summary of an earlier attempt stay as they are, and the pieces are those
    ``Unavailable`` keeps."""
    fields = {"analysis_status": Status.UNAVAILABLE, "analysis_error": str(exc)[:500],
              "analysis_unavailable_reason": exc.reason}
    if isinstance(exc, Unavailable):
        fields["analysis_pieces"] = [p.to_record() for p in exc.pieces]
    return fields


def failed(exc):
    """An attempt that failed as a whole."""
    return {"analysis_status": Status.ERROR, "analysis_error": str(exc)[:500]}


# The states with a retry action: SUM-5's three, an unavailable model (SUM-2) and an
# attempt that failed as a whole.
RETRYABLE = frozenset({Status.FILTERED, Status.INCOMPLETE, Status.REFUSED, Status.UNAVAILABLE, Status.ERROR})


def retry_requested():
    """A retry action's write: the loop takes ``pending`` on its next pass."""
    return {"analysis_status": Status.PENDING, "analysis_error": ""}


def check_retry(record):
    """Refuse a retry action for a recording whose summary has nothing to retry."""
    if record.get("deleted"):
        raise ValueError("Restore this recording before retrying its summary")
    if record.get("edited"):   # a summary edited by hand is never made again
        raise ValueError("This recording's summary was edited by hand, so it is not made again")
    status = Status.of(record)
    # A summary made before the upgrade and left ``analyzing`` is never made again by
    # itself (SUM-3), so it would show as still working for good without this action.
    pre_upgrade = (status is Status.ANALYZING and record.get("summary")
                   and record.get("analysis_attempted_at") is None)
    if status is not Status.PENDING and status not in RETRYABLE and not pre_upgrade:
        raise ValueError(f"This recording's summary has nothing to retry ({record.get('analysis_status') or 'not made yet'})")

"""The library's read model: one recording, the list by logical day, the calendar and search.

``recording_view(conn, session_id, *, day_parts=None)`` is one recording for the reader
(LIB-4), and the export's source (lane L13 calls it, plan 7.1): keep its name and
arguments. ``day_parts`` defaults to the settings default; pass the user's to place the
recording on their day.

What a recording carries (LIB-4, LIB-7, SPK-4, SPK-13; its rows, speakers and audio are
built by ``library.body``):

* ``rows``: every row the published file holds, in its order, from the publisher's own
  loaders and clock: speech lines, and the seven non-speech rows (``paused``, ``source``,
  ``marked``, ``quarantined``, ``discarded``, ``failed``, ``incomplete``), each of those
  with the ``text`` the published file writes. A line is identified by ``segment_id``
  and ``start_s`` (the session clock); its ``pieces`` are the line cut where the speaker
  changes, by word timings (``library.turns``), and its ``speaker`` is who holds most of
  it. Nothing stored is rewritten.
* ``unreadable``: true when its stored lines cannot be read (LIB-6 under L10 row 27's
  reading); it then has no ``rows`` and no audio files (``audio.state`` ``unreadable``).
* ``speakers`` (those not merged into another), each with its name, talk time and clip.
* ``audio``: ``state`` ``kept``, ``pending`` (not kept yet), ``expired``, ``failed`` (the
  copy failed) or ``never`` (no kept audio, a recording from before 1.0.0); ``player``;
  and the kept ``files`` in order on the session clock. ``speakers_reason`` says plainly
  why a recording has no speakers: ``no_audio`` (it never had kept audio, and its speakers
  are not ready), ``not_kept`` (the audio of one of its parts could not be kept, AUD-2) or
  ``expired`` (its audio expired before it was labelled; its labels, names and clips stay).
  Both are read by ``library.audio_view``.
* The title shown (the user's, else the model's, else the file name), the dates recorded
  and imported with where the recorded time came from (the pendant's clock, the Mac's,
  or unknown for an import), the logical day, part and clock, the summary and its state
  (not its topics, which SUM-4 keeps from the front end).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional, Sequence

from ..audio_store import states as kept_audio
from ..settings import Settings
from ..summary_analysis import Status
from . import audio_view, body, days, index
# The visibility rule; ``view_sql`` and ``register_view`` are read here by name too (the tests).
from .visibility import register_view, review_record, view_of, view_sql  # noqa: F401

LISTED = ("published", "failed", "ended")
_FILE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2} \d{4}(?:\d{2})? - ")
_NOT_USERS = ("heuristic", "filename")   # titles the core chose, stored in user_title


def session_times(row) -> dict:
    """LIB-7: an import has no recorded date and a live recording no import date; a pendant
    recording has both, and its time is the pendant's clock, which can be wrong."""
    kind = row["kind"]
    return {"recorded_at": None if kind == "ingest" else row["started_at"],
            "imported_at": row["created_at"] if kind in ("offline", "ingest") else None,
            "recorded_time_source": {"offline": "device", "ingest": "unknown"}.get(kind, "mac")}


def title_of(row, record: dict):
    """``(title, source)``: the user's title, else the model's, else the file name."""
    user = row["user_title"]
    if user and row["title_source"] not in _NOT_USERS:
        return user, "user"
    model = record.get("title")
    if isinstance(model, str) and model.strip():
        return model.strip(), "model"
    if row["transcript_path"]:
        return _FILE_PREFIX.sub("", Path(row["transcript_path"]).stem), "file"
    return (user, "file") if user else (None, None)


def recording_view(conn, session_id: int, *, day_parts: Optional[Sequence[str]] = None,
                   unreadable_ok: bool = False) -> dict:
    """One recording for the reader and the export (see the module docstring), of any status:
    only the Trash is refused (``LookupError``). One whose stored lines cannot be read raises
    ``index.Unreadable``; with ``unreadable_ok`` (the reader's call) it comes back marked
    ``unreadable``, so the export, which does not pass it, never writes an empty file."""
    row = conn.execute(f"SELECT s.*, m.value AS review, {_DURATION} AS duration_s FROM sessions s LEFT JOIN meta m "
                       "ON m.key = 'review.' || s.id WHERE s.id = ?", (session_id,)).fetchone()
    if row is None:
        raise LookupError(f"recording {session_id} not found")
    record = review_record(row["review"])
    view = view_of(record)
    if view == "trashed":
        raise LookupError(f"recording {session_id} is in the Trash")
    try:
        segments, unreadable = index.session_segments(conn, session_id), False
    except index.Unreadable:
        if not unreadable_ok:
            raise
        segments, unreadable = [], True
    extra = {r["id"]: r for r in conn.execute(
        "SELECT id, asr_words, kept_audio_state, kept_audio_path, kept_audio_format FROM segments "
        "WHERE session_id = ?", (session_id,))}
    speakers, refs, index_ = body.speakers_of(conn, [session_id])[session_id]
    status = row["speakers_status"]
    audio, reason = audio_view.of(segments, extra, status)
    if unreadable:   # its parts cannot be read, so its audio state is not known (row 26)
        audio = {"state": "unreadable", "player": False, "files": []}
        reason = "no_audio" if status == "no_audio" else None
    title, source = title_of(row, record)
    placed = days.place(days.stamp_of(row), day_parts or Settings().day_parts)
    return {"id": row["id"], "title": title, "title_source": source, "status": row["status"],
            "partial": bool(row["partial"]), "kind": row["kind"], **session_times(row),
            "day": placed.day.isoformat(), "part": placed.part, "clock": placed.clock,
            "duration_s": row["duration_s"], "language": row["language"],
            "transcript_path": row["transcript_path"], "deleted": view == "deleted",
            "unreadable": unreadable, "speakers": speakers,
            "rows": [] if unreadable else body.rows(conn, session_id, segments, extra, refs, index_),
            "speakers_status": status, "speakers_reason": reason, "audio": audio,
            "summary": {"text": record.get("summary") or "", "status": record.get("analysis_status"),   # no topics: SUM-4
                        "error": record.get("analysis_error") or "", "reason": _unavailable_reason(record)}}


def _unavailable_reason(record) -> Optional[str]:
    """SUM-2's why, the code ``summary_analysis.unavailable`` stored; None unless unavailable,
    and None for a stored value that is not a non-empty string (only a hand edit leaves one)."""
    if record.get("analysis_status") != Status.UNAVAILABLE:
        return None
    value = record.get("analysis_unavailable_reason")
    return value if isinstance(value, str) and value else None


# -- the library by logical day, and the calendar (LIB-3, LIB-6, UI-3) -----------------

# Every character ``str.strip`` removes (``str.isspace``), so a line blank to the index is blank here.
_BLANKS = ("char(9, 10, 11, 12, 13, 28, 29, 30, 31, 32, 133, 160, 5760, 8192, 8193, 8194, 8195, 8196, "
           "8197, 8198, 8199, 8200, 8201, 8202, 8232, 8233, 8239, 8287, 12288)")
# A part whose stored lines the loader may not read: not a JSON array of lines, each with two
# numbers and a text. Until the index has read it (and marks it ``unreadable``), the list
# counts it as speech, so such a recording is never hidden (LIB-6, L10 rows 27 and 35).
_MAYBE_UNREADABLE = """COALESCE(g.asr_segments, '') <> '' AND CASE WHEN NOT json_valid(g.asr_segments) THEN 1
    WHEN json_type(g.asr_segments) <> 'array' THEN 1
    ELSE EXISTS(SELECT 1 FROM json_each(g.asr_segments) e WHERE CASE WHEN e.type <> 'array' THEN 1
      ELSE json_type(e.value, '$[0]') NOT IN ('integer', 'real') OR json_type(e.value, '$[1]') NOT IN
        ('integer', 'real') OR json_type(e.value, '$[2]') IS NULL END) END"""
_STAMP = "CASE WHEN s.kind = 'ingest' THEN s.created_at ELSE s.started_at END"
# The one duration rule, of the list and the reader: every part's stored length but a withheld one's.
_DURATION = ("(SELECT COALESCE(SUM(duration_s), 0) FROM segments WHERE session_id = s.id "
             "AND status NOT IN ('gated', 'discarded'))")
_REVIEWED = "FROM sessions s LEFT JOIN meta m ON m.key = 'review.' || s.id"   # ``m``: the review record
_IN_LIST = f"WHERE s.status IN {LISTED} AND s.logical_day IS NOT NULL"
_FACTS = f"""
SELECT s.id, s.kind, s.status, s.started_at, s.created_at, s.user_title, s.title_source,
       s.transcript_path, s.partial, s.logical_day AS day, m.value AS review,
       substr({_STAMP}, 1, 19) AS wall,
       (SELECT source FROM segments WHERE session_id = s.id ORDER BY seq LIMIT 1) AS first_source,
       {_DURATION} AS duration_s,
       EXISTS(SELECT 1 FROM segments WHERE session_id = s.id AND (incomplete_reason IS NOT NULL
         OR status IN ('gated', 'discarded', 'failed', 'recording', 'captured', 'transcribing'))) AS always,
       EXISTS(SELECT 1 FROM segments WHERE session_id = s.id AND {kept_audio.playable()}) AS audio_kept,
       COALESCE(json_type(x.value, '$.lines') = 'null' AND {index.CURRENT_KEY_SQL}, 0) AS unreadable,
       CASE WHEN json_extract(x.value, '$.lines') IS NOT NULL AND {index.CURRENT_KEY_SQL}
            THEN json_extract(x.value, '$.lines') > 0
            ELSE EXISTS(SELECT 1 FROM segments g, json_each(CASE WHEN json_valid(g.asr_segments)
                          THEN g.asr_segments ELSE '[]' END) j
                        WHERE g.session_id = s.id AND +g.status = 'transcribed'
                          AND CASE WHEN j.type = 'array'   -- a line; text that is not a string is
                                THEN json_type(j.value, '$[2]') <> 'text'   -- never blank to the loader (str())
                                  OR trim(json_extract(j.value, '$[2]'), {_BLANKS}) <> '' END)
              OR EXISTS(SELECT 1 FROM segments g WHERE g.session_id = s.id AND +g.status = 'transcribed'
                          AND {_MAYBE_UNREADABLE}) END AS speech
{_REVIEWED}
LEFT JOIN meta x ON x.key = '{index.KEY_PREFIX}' || s.id
{_IN_LIST}"""


def facts(conn, where: str = "", params=(), *, view: str = "library") -> list:
    """``(row, record)`` of every recording ``view`` shows (``view_of``), with what the list
    shows and filters on, newest day first."""
    rows = conn.execute(f"{_FACTS} {where} ORDER BY s.logical_day DESC, wall", params).fetchall()
    pairs = ((row, review_record(row["review"])) for row in rows)
    return [(row, record) for row, record in pairs if view_of(record) == view]


def visible(conn, where: str = "", params=()) -> list:
    """``id``, ``day`` and ``wall`` of every recording search may show (``view_of``)."""
    rows = conn.execute(f"SELECT s.id, s.logical_day AS day, substr({_STAMP}, 1, 19) AS wall, "
                        f"m.value AS review {_REVIEWED} {_IN_LIST} {where}", params).fetchall()
    return [row for row in rows if view_of(review_record(row["review"])) == "library"]


def shown(row, *, show_no_speech=False, deleted=False) -> bool:
    """LIB-6, for a row of ``facts``: "no speech" (no speech line, and nothing withheld,
    failed, short or waiting) only with the switch on; the Deleted view shows all. One the
    index cannot read (``unreadable``: keyed with no line count under its current key) is
    always listed, with that mark, never hidden (L10 row 27's reading of LIB-6)."""
    return deleted or show_no_speech or not _no_speech(row)


def _no_speech(row) -> bool:
    return not (row["speech"] or row["always"] or row["unreadable"])


def _speaker_summary(conn, ids) -> dict:
    out = {ident: {"count": 0, "names": []} for ident in ids}
    marks = ",".join("?" * len(out))
    for sid, name in conn.execute(
            f"SELECT sp.session_id, p.name FROM speakers sp LEFT JOIN people p ON p.id = sp.person_id "
            f"WHERE sp.merged_into IS NULL AND sp.session_id IN ({marks}) ORDER BY sp.session_id, sp.label",
            tuple(out)):
        out[sid]["count"] += 1
        if name:
            out[sid]["names"].append(name)
    return out


def items(conn, found, day_parts) -> list:
    """What the list shows for each recording of ``found`` (``facts`` rows; LIB-3, LIB-7)."""
    speakers = _speaker_summary(conn, [row["id"] for row, _r in found]) if found else {}
    out = []
    for row, record in found:
        title, source = title_of(row, record)
        placed = days.place(days.stamp_of(row), day_parts)
        out.append({"id": row["id"], "title": title, "title_source": source, **session_times(row),
                    "day": row["day"], "part": placed.part, "clock": placed.clock,
                    "duration_s": row["duration_s"], "source": row["first_source"] or row["kind"],
                    "speakers": speakers[row["id"]], "audio_kept": bool(row["audio_kept"]),
                    "status": row["status"], "partial": bool(row["partial"]),
                    "no_speech": _no_speech(row), "unreadable": bool(row["unreadable"]),
                    "deleted": view_of(record) == "deleted"})
    return out


def _grouped(conn, found, day_parts) -> list:
    out: dict = {}
    for item in items(conn, found, day_parts):
        day = out.setdefault(item["day"], {"day": item["day"], "totals": {"recordings": 0, "duration_s": 0.0},
                                           "parts": {part: [] for part in days.PARTS}})
        day["parts"][item["part"]].append(item)
        day["totals"]["recordings"] += 1
        day["totals"]["duration_s"] += item["duration_s"]
    return list(out.values())


def days_page(conn, *, day_parts, today, before=None, limit=14, show_no_speech=False, deleted=False) -> dict:
    """LIB-3: up to ``limit`` logical days older than ``before``, newest first, each with its
    totals and its recordings under the four parts; ``next_before`` names the next page."""
    days.refresh(conn, day_parts)
    chosen, next_before = [], None
    picked: list = []
    for row, record in facts(conn, *(("AND s.logical_day < ?", (before,)) if before else ()),
                             view="deleted" if deleted else "library"):
        if not shown(row, show_no_speech=show_no_speech, deleted=deleted):
            continue
        if row["day"] not in picked:
            if len(picked) == limit:
                next_before = picked[-1]
                break
            picked.append(row["day"])
        chosen.append((row, record))
    return {"days": _grouped(conn, chosen, day_parts), "next_before": next_before, "today": today.isoformat()}


_MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")


def calendar(conn, month: str, *, day_parts, today, show_no_speech=False) -> dict:
    """UI-3: the month's logical days that hold recordings, with their totals, and today."""
    found = _MONTH.fullmatch(month) if isinstance(month, str) else None
    if not found:
        raise ValueError('month must be "YYYY-MM"')
    days.refresh(conn, day_parts)
    totals: dict = {}
    for row, _record in [(row, rec) for row, rec in facts(conn, "AND s.logical_day GLOB ?", (f"{month}-*",))
                         if shown(row, show_no_speech=show_no_speech)]:
        day = totals.setdefault(row["day"], {"day": row["day"], "recordings": 0, "duration_s": 0.0})
        day["recordings"] += 1
        day["duration_s"] += row["duration_s"]
    return {"month": month, "days": sorted(totals.values(), key=lambda d: d["day"]), "today": today.isoformat()}

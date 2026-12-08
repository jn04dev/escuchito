"""``library.days``, ``library.calendar``, ``library.search`` and ``library.recording`` (LIB-2 to LIB-5; spec appendix B).

A service module of the service list (``services.py``, plan 6.2). Each handler opens its
own connection (``ctx.conn``) and closes it, and answers on the read loop: these are
short calls (NFR-4 times them on 5,000 recordings, ``build/bench_search.py``), not jobs.
``today`` is the logical day of the Mac's clock (``clock``, which tests replace), through
``library.days``, the one rule; the day parts are the user's (``ctx.settings()``), read
at every call, so a change regroups the next read.

Parameters (each optional unless marked; an unknown one is refused):

* ``library.days``: ``before`` ("YYYY-MM-DD": the page holds the days before it),
  ``limit`` (days, 1 to 366, default 14), ``show_no_speech``, ``deleted`` (the Deleted view).
* ``library.calendar``: ``month`` ("YYYY-MM"; absent or null: this month), ``show_no_speech``.
* ``library.search``: ``text`` (required, up to 1,000 characters), ``show_no_speech``,
  ``offset`` and ``limit`` (passages, 1 to 200, default 50; recordings for a date alone).
* ``library.recording``: ``id`` (required): ``library.query.recording_view``; a recording
  whose lines cannot be read comes back marked ``unreadable``. It opens a recording of any
  status by its id, one the list does not show too (still recording, say); only one in
  the Trash, or none, is refused. The front end opens what the list gave it.

THE SEARCH (LIB-2, PD-3). The text is understood (``library.phrases``): dates make a
range of logical days, a known name a person, the rest words. Words find lines through
the index (every word on one line, accents ignored, each a prefix). A person keeps the
lines that person's turns cover more than half of (``library.turns.holds_most``); a
person alone gives every such line. A Deleted or trashed recording is never found. The
result is passages (a line with the lines before and after it) in pages, grouped by
logical day (newest first) and then by recording (in clock order), with the count of
passages of each day and recording on the page and the totals of the whole search;
``hit_days`` lists every day holding a hit, for the calendar's rings (UI-3). A date
alone lists the range's recordings, as the library would, with no passages. With
``understood`` the front end draws one chip per part and removes one by cutting
``text[start:end]`` out of the text (PD-3).
"""
from __future__ import annotations

import re
from datetime import date, datetime

from . import body, days, index, phrases, query, turns


class LibraryError(ValueError):
    """A request the library refuses; the message says why."""


def clock() -> datetime:
    return datetime.now()


def _params(params, allowed: set) -> dict:
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise LibraryError("parameters must be an object")
    unknown = set(params) - allowed
    if unknown:
        raise LibraryError(f"unknown parameter(s): {', '.join(sorted(unknown))}")
    return params


def _flag(params: dict, name: str) -> bool:
    value = params.get(name, False)
    if type(value) is not bool:
        raise LibraryError(f"{name} must be true or false")
    return value


def _number(params: dict, name: str, default: int, low: int, high: int) -> int:
    value = params.get(name, default)
    if type(value) is not int or not low <= value <= high:
        raise LibraryError(f"{name} must be a whole number from {low} to {high}")
    return value


def _day(params: dict, name: str):
    value = params.get(name)
    if value is None:
        return None
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise LibraryError(f'{name} must be a date "YYYY-MM-DD"') from None


def handlers(ctx) -> dict:
    """Method name to handler, each taking the request's params. ``ctx`` is the
    ``services.ServiceContext``."""
    def run(work):
        settings = ctx.settings()
        conn = ctx.conn()
        try:
            return work(conn, settings.day_parts, days.today(clock(), settings.day_parts))
        finally:
            conn.close()

    def library_days(params):
        p = _params(params, {"before", "limit", "show_no_speech", "deleted"})
        args = dict(before=_day(p, "before"), limit=_number(p, "limit", 14, 1, 366),
                    show_no_speech=_flag(p, "show_no_speech"), deleted=_flag(p, "deleted"))
        return run(lambda conn, parts, today: query.days_page(conn, day_parts=parts, today=today, **args))

    def library_calendar(params):
        p = _params(params, {"month", "show_no_speech"})
        flag = _flag(p, "show_no_speech")
        return run(lambda conn, parts, today: query.calendar(
            conn, today.strftime("%Y-%m") if p.get("month") is None else p["month"], day_parts=parts, today=today, show_no_speech=flag))

    def library_search(params):
        p = _params(params, {"text", "show_no_speech", "offset", "limit"})
        text = p.get("text")
        if not isinstance(text, str) or len(text) > 1000:
            raise LibraryError("text must be a string of at most 1,000 characters")
        args = dict(show_no_speech=_flag(p, "show_no_speech"), offset=_number(p, "offset", 0, 0, 10 ** 9),
                    limit=_number(p, "limit", 50, 1, 200))
        return run(lambda conn, parts, today: search(conn, text, day_parts=parts, today=today, **args))

    def library_recording(params):
        p = _params(params, {"id"})
        ident = p.get("id")
        if type(ident) is not int or ident <= 0:
            raise LibraryError("id must be a recording's id")

        def view(conn, parts, _today):
            try:
                return query.recording_view(conn, ident, day_parts=parts, unreadable_ok=True)
            except LookupError as exc:
                raise LibraryError(str(exc)) from None
        return run(view)

    return {"library.days": library_days, "library.calendar": library_calendar,
            "library.search": library_search, "library.recording": library_recording}


# -- the search ---------------------------------------------------------------------


def _part(part) -> dict:
    out = {"kind": part.kind, "start": part.start, "end": part.end, "text": part.text}
    if isinstance(part, phrases.DatePart):
        out.update(first=part.first.isoformat(), last=part.last.isoformat())
    elif isinstance(part, phrases.PersonPart):
        out.update(person_id=part.person_id, name=part.name)
    else:
        out.update(words=part.words)
    return out


def _person_lines(conn, person_id: int, sessions, hits) -> dict:
    """``{session: [rowid, ...]}``: the lines (of ``hits`` when given) that the person's
    turns cover more than half of. ``sessions`` are the recordings the search may show."""
    named = [sid for (sid,) in conn.execute("SELECT DISTINCT session_id FROM speakers WHERE person_id = ? "
                                            "ORDER BY session_id", (person_id,))
             if sid in sessions and (hits is None or sid in hits)]
    out = {}
    for sid, spk in body.speakers_of(conn, named).items():
        own = turns.TurnIndex([t for t in spk.turns.turns   # a turn may name another recording's speaker
                               if (spk.refs.get(t.speaker_id) or {}).get("person_id") == person_id])
        wanted = set(hits[sid]) if hits is not None else None
        kept = [line.rowid for line in index.indexed_lines(conn, sid)
                if (wanted is None or line.rowid in wanted)
                and turns.holds_most(line.start_s, line.end_s, own.around(line.start_s, line.end_s))]
        if kept:
            out[sid] = kept
    return out


def _passage(conn, rowid: int, spk) -> dict:
    """The line at ``rowid`` with the lines before and after it in its recording (None at
    either end), each with the speaker who holds most of it."""
    near = {line.rowid: line for line in index.lines_around(conn, rowid)}

    def shown(at):
        line = near.get(at)
        if line is None:
            return None
        main = turns.main_speaker(line.start_s, line.end_s, spk.turns.around(line.start_s, line.end_s))
        return {"segment_id": line.segment_id, "start_s": line.start_s, "end_s": line.end_s, "text": line.text,
                "speaker": spk.refs.get(main)}
    return {"before": shown(rowid - 1), "line": shown(rowid), "after": shown(rowid + 1)}


def _page(conn, found: dict, order: list, offset: int, limit: int, day_parts) -> list:
    """The passages from ``offset``, grouped by day and recording, with each one's count."""
    wanted, seen = [], 0
    for sid in order:
        rows = found[sid]
        if seen + len(rows) > offset and len(wanted) < limit:
            start = max(0, offset - seen)
            wanted.extend((sid, rowid) for rowid in rows[start:start + limit - len(wanted)])
        seen += len(rows)
    page_ids = list(dict.fromkeys(sid for sid, _r in wanted))
    if not page_ids:
        return []
    facts = query.facts(conn, f"AND s.id IN ({','.join('?' * len(page_ids))})", page_ids)
    items = {item["id"]: item for item in query.items(conn, facts, day_parts)}
    speakers = body.speakers_of(conn, page_ids)
    out: dict = {}
    for sid in page_ids:
        item = items.get(sid)
        if item is None:   # left the library between the two reads
            continue
        passages = [_passage(conn, rowid, speakers[sid]) for s, rowid in wanted if s == sid]
        day = out.setdefault(item["day"], {"day": item["day"], "count": 0, "recordings": []})
        day["recordings"].append({**item, "count": len(found[sid]), "passages": passages})
    return list(out.values())


def search(conn, text: str, *, day_parts, today, show_no_speech=False, offset=0, limit=50) -> dict:
    """LIB-2 (see the module docstring)."""
    people = [(row[0], row[1]) for row in conn.execute("SELECT id, name FROM people ORDER BY id")]
    got = phrases.understand(text, today, people)
    days.refresh(conn, day_parts)
    where, args = ("AND s.logical_day BETWEEN ? AND ?", (got.first.isoformat(), got.last.isoformat())) \
        if got.first else ("", ())
    person = next(({"id": p.person_id, "name": p.name} for p in got.parts if isinstance(p, phrases.PersonPart)), None)
    words = [w for w in got.words if index.fts_query([w])]   # a word with no letter or digit finds nothing
    result = {"understood": [_part(p) for p in got.parts], "words": list(got.words), "person": person,
              "range": {"first": got.first.isoformat(), "last": got.last.isoformat()} if got.first else None}
    if not (words or person):   # a date alone lists its recordings; nothing typed, nothing
        chosen = [(row, rec) for row, rec in query.facts(conn, where, args)   # newest day first, by clock
                  if query.shown(row, show_no_speech=show_no_speech)] if got.first else []
        page = chosen[offset:offset + limit]
        grouped: dict = {}
        for item in query.items(conn, page, day_parts):
            day = grouped.setdefault(item["day"], {"day": item["day"], "count": 0, "recordings": []})
            day["recordings"].append({**item, "count": 0, "passages": []})
        return {**result, "days": list(grouped.values()),
                "total": {"passages": 0, "recordings": len(chosen), "days": len({f[0]["day"] for f in chosen})},
                "hit_days": sorted({f[0]["day"] for f in chosen}, reverse=True),
                "next_offset": offset + limit if offset + limit < len(chosen) else None}
    visible = {row["id"]: row for row in query.visible(conn, where, args)}   # the one rule, ``query.view_of``
    hits = None
    if words:
        hits = {}
        for hit in index.match(conn, words):
            if hit.session_id in visible:
                hits.setdefault(hit.session_id, []).append(hit.rowid)
    found = _person_lines(conn, person["id"], visible, hits) if person else hits
    order = sorted(found, key=lambda sid: visible[sid]["wall"])
    order.sort(key=lambda sid: visible[sid]["day"], reverse=True)
    total = sum(len(rows) for rows in found.values())
    page = _page(conn, found, order, offset, limit, day_parts)
    per_day: dict = {}
    for sid in order:
        per_day[visible[sid]["day"]] = per_day.get(visible[sid]["day"], 0) + len(found[sid])
    for day in page:
        day["count"] = per_day[day["day"]]
    return {**result, "days": page, "total": {"passages": total, "recordings": len(found), "days": len(per_day)},
            "hit_days": list(per_day), "next_offset": offset + limit if offset + limit < total else None}

"""What the search bar understands, in English and Spanish (UI-4; plan PD-3).

``understand`` takes the typed text and returns its parts, each with its kind and its
place in the text (``start``, ``end``: character offsets, end exclusive), so the front
end draws one chip per part and removes a chip by cutting that span out of the text.
Dates, a person and words combine.

Dates (``first`` and ``last``, both logical days, inclusive): today, yesterday, a
weekday (the most recent one before today), "last" with a weekday, this week (from
Monday's logical day to today's; a week starts on Monday), last week, a month, and a day
with a month ("3 october", "october 3", "3rd of october", "3 oct", "3 de octubre", "el
martes pasado", "la semana pasada"). A month or a date later than today means last
year's. A day or a month may name its year ("3 october 2024", "october 3, 2024", "3 de
octubre de 2024", "october 2024", "octubre de 2024", "octubre del 2024"), and a day may
be written ISO "2024-10-03", the form the calendar puts in the bar on a click (UI-3): a
named year (1970 to next year; other four digits stay a word) is that year, never moved
back, and a day that year lacks ("29 february 2025") is no date: its words stay words. A
month's short form ("oct") needs a day, so "mar" (Spanish for sea) stays a word; a full
month name stands alone, "may" too. A preposition just before a date ("in", "on", "en",
"el", "de" and the rest of ``_PREPOSITIONS``) is part of its chip. The first date is the
range; a second date stays words, as a second name does (UI-4 asks for no range between
two dates).

A person: a known person's full name, in any case and with or without accents, or a
first name only one known person has. The first name found is the person; a second
name stays words. Words: everything else, punctuation trimmed. Text in double quotes is
always words, and one phrase.

``today`` is the logical day the caller computed through ``library.days`` (the one rule,
LIB-5), so the clock is injected and the golden table of SAT-14 runs as written.
"""
from __future__ import annotations

import re
import unicodedata
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from typing import ClassVar, Optional, Sequence, Tuple, Union

_WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5,
             "sunday": 6, "lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3, "viernes": 4,
             "sabado": 5, "domingo": 6}
_MONTHS = {name: n for n, names in enumerate((
    ("january", "enero"), ("february", "febrero"), ("march", "marzo"), ("april", "abril"),
    ("may", "mayo"), ("june", "junio"), ("july", "julio"), ("august", "agosto"),
    ("september", "septiembre", "setiembre"), ("october", "octubre"),
    ("november", "noviembre"), ("december", "diciembre")), start=1) for name in names}
_SHORT = {**_MONTHS, "jan": 1, "ene": 1, "feb": 2, "mar": 3, "apr": 4, "abr": 4, "jun": 6,
          "jul": 7, "aug": 8, "ago": 8, "sep": 9, "sept": 9, "set": 9, "oct": 10, "nov": 11, "dec": 12, "dic": 12}
_PREPOSITIONS = {"in", "on", "of", "during", "from", "en", "el", "de", "del", "durante"}
_DAY = re.compile(r"(\d{1,2})(?:st|nd|rd|th|o|a|er|ro)?")
_YEAR = re.compile(r"\d{4}")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_TOKEN = re.compile(r'"[^"]*"?|[^\s"]+')
_EDGE = re.compile(r"^\W+|\W+$")


# A part: where it sits in the typed text (``start``, ``end``), the ``text`` it covers, and
# what it means. ``kind`` names it for the front end's chip.
@dataclass(frozen=True)
class DatePart:
    kind: ClassVar[str] = "date"
    start: int
    end: int
    text: str
    first: date
    last: date


@dataclass(frozen=True)
class PersonPart:
    kind: ClassVar[str] = "person"
    start: int
    end: int
    text: str
    person_id: int
    name: str


@dataclass(frozen=True)
class WordsPart:
    kind: ClassVar[str] = "words"
    start: int
    end: int
    text: str
    words: str                 # composed, punctuation trimmed; a quoted phrase's inner text


Part = Union[DatePart, PersonPart, WordsPart]


@dataclass(frozen=True)
class Understood:
    """The parts in text order; the range, the person and the words are read from them."""
    parts: Tuple[Part, ...]

    def _first(self, kind):
        return next((p for p in self.parts if isinstance(p, kind)), None)

    @property
    def first(self) -> Optional[date]:
        return part.first if (part := self._first(DatePart)) else None

    @property
    def last(self) -> Optional[date]:
        return part.last if (part := self._first(DatePart)) else None

    @property
    def person_id(self) -> Optional[int]:
        return part.person_id if (part := self._first(PersonPart)) else None

    @property
    def words(self) -> Tuple[str, ...]:
        return tuple(p.words for p in self.parts if isinstance(p, WordsPart))


def fold(text: str) -> str:
    """Case and accents folded, so "Miércoles" reads "miercoles" and "1º" reads "1o"."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


@dataclass(frozen=True)
class _Token:
    start: int
    end: int
    raw: str
    word: str    # composed, punctuation trimmed (inner text when quoted)
    key: str     # folded
    quoted: bool


def _tokens(text: str) -> list:
    out = []
    for m in _TOKEN.finditer(text):
        raw = m.group()
        quoted = raw.startswith('"')
        # A bare word is composed before its edges are trimmed, so a last mark typed apart
        # ("мой" as "мои" and a breve) stays in its letter; ``start``, ``end``, ``raw`` are as typed.
        word = " ".join(raw.strip('"').split()) if quoted else _EDGE.sub("", unicodedata.normalize("NFC", raw))
        if word:
            out.append(_Token(m.start(), m.end(), raw, word, fold(word), quoted))
    return out


def _month(year: int, month: int):
    return date(year, month, 1), date(year, month, monthrange(year, month)[1])


def _month_range(month: int, today: date):
    return _month(today.year if date(today.year, month, 1) <= today else today.year - 1, month)


def _exact(year: int, month: int, day: int) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _recent(month: int, day: int, today: date) -> Optional[date]:
    """The latest ``day month`` on or before today; a day the month lacks is no date."""
    for year in range(today.year, today.year - 9, -1):
        candidate = _exact(year, month, day)
        if candidate is not None and candidate <= today:
            return candidate
    return None


def _year(k: list, j: int, today: date):
    """``(tokens, year)`` of a year written at ``k[j]`` ("2024", "de 2024", "del 2024", "of 2024"),
    else ``(0, None)``. A year runs from 1970 to next year; other four digits stay a word."""
    gap = 1 if j < len(k) and k[j] in ("of", "de", "del") else 0
    if j + gap < len(k) and _YEAR.fullmatch(k[j + gap]) and 1970 <= int(k[j + gap]) <= today.year + 1:
        return gap + 1, int(k[j + gap])
    return 0, None


def _day_forms(k: list, i: int, used: int, month: int, day: int, today: date):
    """A day of a month written in ``used`` tokens at ``k[i]``: the latest one on or before
    today, and, when a year follows, that year's (never moved back). A day the named year
    lacks is no date: ``(tokens, None, None)``, so every word of it stays a word."""
    if when := _recent(month, day, today):
        yield used, when, when
    extra, year = _year(k, i + used, today)
    if year:
        when = _exact(year, month, day)
        yield used + extra, when, when


def _weekday(wd: int, today: date) -> date:
    return today - timedelta(days=(today.weekday() - wd) % 7 or 7)


def _day(key: str) -> Optional[int]:
    m = _DAY.fullmatch(key)
    return int(m.group(1)) if m and 1 <= int(m.group(1)) <= 31 else None


def _date_forms(k: list, i: int, today: date):
    """Every date form starting at ``k[i]``: ``(tokens used, first, last)``."""
    at = lambda j: k[i + j] if i + j < len(k) else None   # noqa: E731 - a short local reader
    monday = today - timedelta(days=today.weekday())
    if (at(0), at(1)) in (("this", "week"), ("esta", "semana")):
        yield 2, monday, today
    if (at(0), at(1)) in (("last", "week"), ("semana", "pasada")):
        yield 2, monday - timedelta(days=7), monday - timedelta(days=1)
    if (at(0), at(1), at(2)) == ("la", "semana", "pasada"):
        yield 3, monday - timedelta(days=7), monday - timedelta(days=1)
    if at(0) in ("today", "hoy"):
        yield 1, today, today
    if at(0) in ("yesterday", "ayer"):
        yield 1, today - timedelta(days=1), today - timedelta(days=1)
    if at(0) in ("last", "pasado") and at(1) in _WEEKDAYS:      # "last tuesday", "el pasado martes"
        day = _weekday(_WEEKDAYS[at(1)], today)
        yield 2, day, day
    if at(0) in _WEEKDAYS:                                       # "tuesday", "martes pasado"
        day = _weekday(_WEEKDAYS[at(0)], today)
        yield (2 if at(1) == "pasado" else 1), day, day
    if (iso := _ISO.fullmatch(at(0) or "")) and (when := _exact(*map(int, iso.groups()))):
        yield 1, when, when                                      # "2024-10-03", the calendar's click
    day = _day(at(0) or "")
    if day is not None:
        gap = 1 if at(1) in ("of", "de") else 0
        if at(1 + gap) in _SHORT:                                # "3 oct", "3 de octubre de 2024"
            yield from _day_forms(k, i, 2 + gap, _SHORT[at(1 + gap)], day, today)
    if at(0) in _SHORT and (day := _day(at(1) or "")):           # "october 3", "october 3, 2024"
        yield from _day_forms(k, i, 2, _SHORT[at(0)], day, today)
    if at(0) in _MONTHS:
        yield 1, *_month_range(_MONTHS[at(0)], today)
        extra, year = _year(k, i + 1, today)                            # "october 2024", "octubre de 2024"
        if year:
            yield 1 + extra, *_month(year, _MONTHS[at(0)])


def _date_at(k: list, quoted: list, i: int, today: date):
    """The longest date at ``i`` (a preposition before it included), or None."""
    def longest(j):
        if j >= len(k) or quoted[j]:
            return None
        forms = [f for f in _date_forms(k, j, today) if not any(quoted[j:j + f[0]])]
        return max(forms, key=lambda f: f[0], default=None)
    found = longest(i)
    if found is None and k[i] in _PREPOSITIONS and not quoted[i]:
        found = longest(i + 1)
        return (found[0] + 1, found[1], found[2]) if found else None
    return found


def _people(people: Sequence[Tuple[int, str]]):
    named = ((tuple(k for k in (fold(_EDGE.sub("", w)) for w in (name or "").split()) if k), ident, name)
             for ident, name in people)
    full = sorted((p for p in named if p[0]), key=lambda p: -len(p[0]))
    firsts: dict = {}
    for names, ident, name in full:
        firsts.setdefault(names[0], set()).add((ident, name))
    return full, {first: next(iter(ids)) for first, ids in firsts.items() if len(ids) == 1}


def understand(text: str, today: date, people: Sequence[Tuple[int, str]] = ()) -> Understood:
    """The parts of ``text``, and the range, person and words they make together."""
    toks = _tokens(text)
    keys, quoted = [t.key for t in toks], [t.quoted for t in toks]
    full, firsts = _people(people)
    parts, person, dated = [], None, None
    i = 0
    while i < len(toks):
        found = None
        if not quoted[i]:
            for names, ident, name in full:
                if tuple(keys[i:i + len(names)]) == names and not any(quoted[i:i + len(names)]):
                    found = (len(names), "person", ident, name)
                    break
            if found is None and (date_found := _date_at(keys, quoted, i, today)):
                found = (date_found[0], "date", date_found[1], date_found[2])
            if found is None and keys[i] in firsts:
                found = (1, "person", *firsts[keys[i]])
        if found and (person if found[1] == "person" else dated):
            found = None    # one person filters and one date ranges; another stays words
        if found is None:
            parts.append(WordsPart(toks[i].start, toks[i].end, toks[i].raw, toks[i].word))
            i += 1
            continue
        used, kind, a, b = found
        if kind == "date" and a is None:   # a day its named year lacks: words, every one
            parts.extend(WordsPart(t.start, t.end, t.raw, t.word) for t in toks[i:i + used])
            i += used
            continue
        start, end = toks[i].start, toks[i + used - 1].end
        if kind == "person":
            person = PersonPart(start, end, text[start:end], a, b)
            parts.append(person)
        else:
            dated = DatePart(start, end, text[start:end], a, b)
            parts.append(dated)
        i += used
    return Understood(tuple(parts))

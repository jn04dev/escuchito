"""``library.phrases``: the queued low findings of lane L10 (lane L28, ``DEFERRED - library.md``).

A row that changes a rule of the parser is tested by a sweep that generates its inputs,
with the expected reading taken from the spec's golden table or written out by hand.
"""
import unittest
from calendar import monthrange
from datetime import date

from escuchito_core.library import phrases

from tests.test_library_phrases import GOLDEN, TODAY

FORMS = [(text, first, last) for typed, first, last in GOLDEN for text in typed]
CONNECTORS = ("and", "y", "to", "or")


class SecondDateTests(unittest.TestCase):
    """Row 3: a second date is refused, as a second name is: it stays words."""

    def test_every_pair_of_golden_dates_reads_the_first_and_leaves_the_second_as_words(self):
        for a, first, last in FORMS:
            for b, _f, _l in FORMS:
                for joined in CONNECTORS:
                    text = f"{a} {joined} {b}"
                    with self.subTest(text=text):
                        got = phrases.understand(text, TODAY)
                        self.assertEqual((got.first, got.last), (first, last))
                        self.assertEqual([(p.kind, p.start, p.end) for p in got.parts][0], ("date", 0, len(a)))
                        self.assertEqual([p.kind for p in got.parts[1:]], ["words"] * (1 + len(b.split())))
                        self.assertEqual(got.words, (joined, *b.split()))


FULL_MONTHS = {"january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7,
               "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
               "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7,
               "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12}
SHORT_MONTHS = {"jan": 1, "ene": 1, "feb": 2, "mar": 3, "apr": 4, "abr": 4, "jun": 6, "jul": 7, "aug": 8,
                "ago": 8, "sep": 9, "sept": 9, "set": 9, "oct": 10, "nov": 11, "dec": 12, "dic": 12}


class ShortMonthTests(unittest.TestCase):
    """Row 7, first part: ``sept`` is a short form like the others: alone it is a word."""

    def test_every_short_form_needs_a_day_and_every_full_name_stands_alone(self):
        for word, month in {**FULL_MONTHS, **SHORT_MONTHS}.items():
            with self.subTest(word=word):
                alone = phrases.understand(word, TODAY)
                if word in FULL_MONTHS:
                    self.assertEqual((alone.first.month, alone.first.day, alone.words), (month, 1, ()))
                else:
                    self.assertEqual((alone.first, alone.words), (None, (word,)))
                dated = phrases.understand(f"3 {word}", TODAY)
                self.assertEqual(((dated.first.month, dated.first.day), dated.words), ((month, 3), ()))


class YearConnectorTests(unittest.TestCase):
    """Row 13: "del" before a year ("octubre del 2024") is read as "de" and "of" are."""

    def test_every_month_with_of_de_or_del_before_its_year(self):
        for word, month in FULL_MONTHS.items():
            for gap in ("of", "de", "del"):
                for year in (2024, 2025):
                    for text, first, last in (
                            (f"{word} {gap} {year}", date(year, month, 1), None),
                            (f"3 de {word} {gap} {year}", date(year, month, 3), date(year, month, 3))):
                        with self.subTest(text=text):
                            got = phrases.understand(text, TODAY)
                            self.assertEqual((got.first, got.words), (first, ()))
                            if last:
                                self.assertEqual(got.last, last)
                            self.assertEqual([(p.kind, p.start, p.end) for p in got.parts], [("date", 0, len(text))])


class YearRangeTests(unittest.TestCase):
    """Rows 15 and 20: a typed year is a year only from 1970 to next year; other four digits
    stay a word (row 20), and none of them, ``0000`` included, fails the search (row 15)."""

    def test_every_four_digits_after_a_month_and_after_a_day_and_month(self):
        october, third = (date(2026, 10, 1), date(2026, 10, 31)), (date(2026, 10, 3), date(2026, 10, 3))
        for n in range(10000):
            digits = f"{n:04d}"
            for text, named, recent in ((f"october {digits}", (date(n or 1, 10, 1), date(n or 1, 10, 31)), october),
                                        (f"3 october {digits}", (date(n or 1, 10, 3), date(n or 1, 10, 3)), third)):
                got = phrases.understand(text, TODAY)
                if 1970 <= n <= 2027:
                    if (got.first, got.last, got.words) != (*named, ()):
                        self.fail(f"{text!r}: {got.first}, {got.last}, {got.words}")
                elif (got.first, got.last, got.words) != (*recent, (digits,)):
                    self.fail(f"{text!r}: {got.first}, {got.last}, {got.words}")


class NamedYearTests(unittest.TestCase):
    """Row 16: a day its named year lacks ("29 february 2025") is no date, never the most
    recent year that has it; every word of it stays a word."""

    def test_every_day_of_every_month_with_a_named_year(self):
        for name, month in FULL_MONTHS.items():
            for year in (2024, 2025, 2027):
                last_day = monthrange(year, month)[1]
                for day in range(1, 32):
                    for text in (f"{day} {name} {year}", f"{name} {day} {year}", f"{day} de {name} de {year}"):
                        got = phrases.understand(text, TODAY)
                        if day <= last_day:
                            expected = (date(year, month, day), date(year, month, day), (), ["date"])
                        else:
                            expected = (None, None, tuple(text.split()), ["words"] * len(text.split()))
                        if (got.first, got.last, got.words, [p.kind for p in got.parts]) != expected:
                            self.fail(f"{text!r}: {got.first}, {got.last}, {got.words}")


class TypedPartTests(unittest.TestCase):
    """Row 34: a part is a date, a person or words, each with its own fields, and what the
    text means together (range, person, words) is read from the parts, not kept beside them."""

    def test_each_part_has_its_kind_and_only_its_own_fields(self):
        got = phrases.understand("bravo october the contract", TODAY, [(2, "Bravo")])
        self.assertEqual([type(p) for p in got.parts],
                         [phrases.PersonPart, phrases.DatePart, phrases.WordsPart, phrases.WordsPart])
        self.assertEqual([p.kind for p in got.parts], ["person", "date", "words", "words"])
        person, month, word = got.parts[:3]
        self.assertEqual((person.person_id, person.name), (2, "Bravo"))
        self.assertEqual((month.first, month.last), (date(2026, 10, 1), date(2026, 10, 31)))
        self.assertEqual(word.words, "the")
        self.assertFalse(hasattr(month, "person_id") or hasattr(word, "first") or hasattr(person, "words"))

    def test_the_range_person_and_words_come_from_the_parts(self):
        got = phrases.Understood((phrases.WordsPart(0, 4, "plan", "plan"),
                                  phrases.DatePart(5, 10, "today", TODAY, TODAY),
                                  phrases.PersonPart(11, 16, "bravo", 2, "Bravo")))
        self.assertEqual((got.first, got.last, got.person_id, got.words), (TODAY, TODAY, 2, ("plan",)))
        empty = phrases.Understood(())
        self.assertEqual((empty.first, empty.last, empty.person_id, empty.words), (None, None, None, ()))


if __name__ == "__main__":
    unittest.main()

"""``library.phrases``: what the search bar understands (UI-4, PD-3, SAT-14's golden cases)."""
import unittest
from datetime import date

from escuchito_core.library import phrases

TODAY = date(2026, 11, 17)   # Tuesday 17 November 2026, as SAT-14 says
NOV = 11


def d(month, day, year=2026):
    return date(year, month, day)


# SAT-14's golden table, in both languages, written out from the spec.
GOLDEN = [
    (("tuesday", "martes"), d(NOV, 10), d(NOV, 10)),
    (("last tuesday", "el martes pasado"), d(NOV, 10), d(NOV, 10)),
    (("today", "hoy"), d(NOV, 17), d(NOV, 17)),
    (("yesterday", "ayer"), d(NOV, 16), d(NOV, 16)),
    (("3 october", "october 3", "3rd of october", "3 oct", "3 de octubre"), d(10, 3), d(10, 3)),
    (("october", "octubre"), d(10, 1), d(10, 31)),
    (("december", "diciembre"), d(12, 1, 2025), d(12, 31, 2025)),
    (("this week", "esta semana"), d(NOV, 16), d(NOV, 17)),
    (("last week", "la semana pasada"), d(NOV, 9), d(NOV, 15)),
]


class GoldenTests(unittest.TestCase):
    def test_the_golden_dates_in_english_and_spanish(self):
        for typed, first, last in GOLDEN:
            for text in typed:
                with self.subTest(text=text):
                    got = phrases.understand(text, TODAY)
                    self.assertEqual((got.first, got.last), (first, last))
                    self.assertEqual(got.words, ())
                    self.assertEqual([(p.kind, p.start, p.end) for p in got.parts], [("date", 0, len(text))])

    def test_a_month_and_a_word(self):
        got = phrases.understand("october contract", TODAY)
        self.assertEqual((got.first, got.last), (d(10, 1), d(10, 31)))
        self.assertEqual(got.words, ("contract",))
        self.assertEqual([(p.kind, p.start, p.end, p.text) for p in got.parts],
                         [("date", 0, 7, "october"), ("words", 8, 16, "contract")])

    def test_saturday_3_october_is_a_saturday(self):
        self.assertEqual(phrases.understand("3 oct", TODAY).first.strftime("%A"), "Saturday")


class DateFormTests(unittest.TestCase):
    def first(self, text, today=TODAY):
        got = phrases.understand(text, today)
        return got.first, got.last

    def test_weekdays_are_the_most_recent_one_before_today(self):
        self.assertEqual(self.first("monday"), (d(NOV, 16), d(NOV, 16)))
        self.assertEqual(self.first("Miércoles"), (d(NOV, 11), d(NOV, 11)))
        self.assertEqual(self.first("miercoles"), (d(NOV, 11), d(NOV, 11)))
        self.assertEqual(self.first("sábado"), (d(NOV, 14), d(NOV, 14)))
        self.assertEqual(self.first("last sunday"), (d(NOV, 15), d(NOV, 15)))
        self.assertEqual(self.first("domingo pasado"), (d(NOV, 15), d(NOV, 15)))

    def test_a_date_later_than_today_is_last_years(self):
        self.assertEqual(self.first("20 november"), (d(NOV, 20, 2025), d(NOV, 20, 2025)))
        self.assertEqual(self.first("17 nov"), (d(NOV, 17), d(NOV, 17)))
        self.assertEqual(self.first("november"), (d(NOV, 1), d(NOV, 30)))
        self.assertEqual(self.first("1st of december"), (d(12, 1, 2025), d(12, 1, 2025)))

    def test_more_day_month_forms(self):
        for text in ("october 3rd", "oct 3", "el 3 de octubre", "3 of october", "3 octubre", "3 Oct."):
            with self.subTest(text=text):
                self.assertEqual(self.first(text), (d(10, 3), d(10, 3)))

    def test_29_february_is_the_last_one_that_happened(self):
        self.assertEqual(self.first("29 february"), (d(2, 29, 2024), d(2, 29, 2024)))

    def test_a_day_the_month_does_not_have_is_a_word_before_the_month(self):
        got = phrases.understand("31 november", TODAY)
        self.assertEqual((got.first, got.last, got.words), (d(NOV, 1), d(NOV, 30), ("31",)))

    def test_a_preposition_before_a_date_belongs_to_it(self):
        for text in ("in october", "en octubre", "on monday", "el lunes", "de octubre"):
            with self.subTest(text=text):
                got = phrases.understand(text, TODAY)
                self.assertEqual([(p.kind, p.start, p.end) for p in got.parts], [("date", 0, len(text))])
        got = phrases.understand("in contracts", TODAY)
        self.assertEqual(got.words, ("in", "contracts"))

    def test_abbreviations_need_a_day(self):
        got = phrases.understand("mar", TODAY)
        self.assertEqual((got.first, got.words), (None, ("mar",)))
        got = phrases.understand("may", TODAY)          # a full month name stands alone
        self.assertEqual((got.first, got.last), (d(5, 1), d(5, 31)))

    def test_a_second_date_stays_words(self):   # L10 row 3 (lane L28): no range between two dates
        self.assertEqual(self.first("3 october 10 october"), (d(10, 3), d(10, 3)))
        self.assertEqual(self.first("monday yesterday"), (d(NOV, 16), d(NOV, 16)))
        self.assertEqual(phrases.understand("monday yesterday", TODAY).words, ("yesterday",))

    def test_this_week_on_a_monday_is_one_day(self):
        self.assertEqual(self.first("this week", d(NOV, 16)), (d(NOV, 16), d(NOV, 16)))


class YearTests(unittest.TestCase):
    """The calendar writes a clicked day as ISO ``YYYY-MM-DD`` (UI-3, the coordinator's
    ruling for L10 and L17); a typed date may name its year. A named year is the year, even
    when the date is later than today."""

    def assertOneDate(self, text, first, last):
        got = phrases.understand(text, TODAY)
        self.assertEqual((got.first, got.last, got.words), (first, last, ()))
        self.assertEqual([(p.kind, p.start, p.end) for p in got.parts], [("date", 0, len(text))])

    def test_the_calendars_iso_day(self):
        for text, day in (("2024-10-03", d(10, 3, 2024)), ("2025-11-16", d(NOV, 16, 2025)),
                          ("2026-11-17", d(NOV, 17)), ("2026-12-03", d(12, 3))):
            with self.subTest(text=text):
                self.assertOneDate(text, day, day)
        got = phrases.understand("2024-10-03 contract", TODAY)
        self.assertEqual((got.first, got.last, got.words), (d(10, 3, 2024), d(10, 3, 2024), ("contract",)))

    def test_a_day_with_its_year_in_english_and_spanish(self):
        for text, day in (("3 october 2024", d(10, 3, 2024)), ("16 november 2025", d(NOV, 16, 2025)),
                          ("october 3 2024", d(10, 3, 2024)), ("October 3rd, 2024", d(10, 3, 2024)),
                          ("3rd of october 2024", d(10, 3, 2024)), ("3 oct 2024", d(10, 3, 2024)),
                          ("3 de octubre de 2024", d(10, 3, 2024)), ("3 octubre 2024", d(10, 3, 2024)),
                          ("el 16 de noviembre de 2025", d(NOV, 16, 2025)), ("3 december 2026", d(12, 3))):
            with self.subTest(text=text):
                self.assertOneDate(text, day, day)

    def test_a_month_with_its_year_in_english_and_spanish(self):
        for text, first, last in (("october 2024", d(10, 1, 2024), d(10, 31, 2024)),
                                  ("octubre 2024", d(10, 1, 2024), d(10, 31, 2024)),
                                  ("octubre de 2024", d(10, 1, 2024), d(10, 31, 2024)),
                                  ("en febrero de 2024", d(2, 1, 2024), d(2, 29, 2024)),
                                  ("december 2026", d(12, 1), d(12, 31)),
                                  ("december 2025", d(12, 1, 2025), d(12, 31, 2025))):
            with self.subTest(text=text):
                self.assertOneDate(text, first, last)


class PersonAndWordTests(unittest.TestCase):
    PEOPLE = [(1, "Alpha Quebec"), (2, "Bravo"), (3, "Ñandú Óscar")]

    def test_a_known_name_a_date_and_words_combine(self):
        got = phrases.understand("bravo october the contract", TODAY, self.PEOPLE)
        self.assertEqual(got.person_id, 2)
        self.assertEqual((got.first, got.last), (d(10, 1), d(10, 31)))
        self.assertEqual(got.words, ("the", "contract"))
        self.assertEqual([(p.kind, p.start, p.end) for p in got.parts],
                         [("person", 0, 5), ("date", 6, 13), ("words", 14, 17), ("words", 18, 26)])
        self.assertEqual(got.parts[0].name, "Bravo")

    def test_a_full_name_in_any_case_and_accent_or_a_unique_first_name(self):
        got = phrases.understand("ALPHA quebec budget", TODAY, self.PEOPLE)
        self.assertEqual((got.person_id, got.words), (1, ("budget",)))
        self.assertEqual(got.parts[0].end, 12)
        self.assertEqual(phrases.understand("nandu oscar", TODAY, self.PEOPLE).person_id, 3)
        self.assertEqual(phrases.understand("alpha", TODAY, self.PEOPLE).person_id, 1)

    def test_a_first_name_two_people_share_is_a_word(self):
        people = [(1, "Echo One"), (2, "Echo Two")]
        got = phrases.understand("echo plans", TODAY, people)
        self.assertEqual((got.person_id, got.words), (None, ("echo", "plans")))
        self.assertEqual(phrases.understand("echo two plans", TODAY, people).person_id, 2)

    def test_punctuation_in_a_known_name(self):
        people = [(1, "Golf, Hotel"), (2, "!!!"), (3, "")]
        got = phrases.understand("golf hotel notes", TODAY, people)
        self.assertEqual((got.person_id, got.words), (1, ("notes",)))
        self.assertEqual(phrases.understand("!!! notes", TODAY, people).words, ("notes",))

    def test_only_the_first_person_filters_and_a_second_name_is_words(self):
        got = phrases.understand("bravo alpha quebec", TODAY, self.PEOPLE)
        self.assertEqual((got.person_id, got.words), (2, ("alpha", "quebec")))

    def test_quoted_text_is_always_words_and_one_phrase(self):
        got = phrases.understand('"may day" october', TODAY)
        self.assertEqual(got.words, ("may day",))
        self.assertEqual([(p.kind, p.start, p.end) for p in got.parts], [("words", 0, 9), ("date", 10, 17)])

    def test_punctuation_alone_is_nothing_and_clings_to_its_word(self):
        got = phrases.understand("contract, - review!", TODAY)
        self.assertEqual(got.words, ("contract", "review"))
        self.assertEqual([(p.start, p.end) for p in got.parts], [(0, 9), (12, 19)])

    def test_empty_text(self):
        got = phrases.understand("   ", TODAY)
        self.assertEqual((got.parts, got.first, got.person_id, got.words), ((), None, None, ()))


if __name__ == "__main__":
    unittest.main()

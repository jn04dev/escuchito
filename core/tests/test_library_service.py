"""``library.days``, ``library.calendar`` and ``library.recording`` through the service list,
and one bad recording through every reader of the list (LIB-2 to LIB-5)."""
import threading
import unittest
from datetime import datetime
from unittest import mock

from escuchito_core import services
from escuchito_core.db import open_db
from escuchito_core.library import index, service
from escuchito_core.settings import Settings

from tests._library_store import StoreCase

NOW = datetime(2026, 11, 18, 1, 0)   # 01:00 on Wednesday: still Tuesday's logical day


class ServiceCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.settings = Settings()
        self.ctx = services.ServiceContext(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                           settings=lambda: self.settings, jobs=None, push=lambda *a: None,
                                           blocked_reason=lambda: None, stop=threading.Event())
        self.table = services.collect({}, self.ctx)
        self.enterContext(mock.patch.object(service, "clock", lambda: NOW))

    def call(self, name, params=None):
        return self.table[name](params)

    def recording(self, started_at, text="words", **kwargs):
        ident = self.session(started_at, **kwargs)
        self.segment(ident, [(0.0, 4.0, text)], duration_s=60.0)
        return ident


class WiringTests(ServiceCase):
    def test_the_four_library_methods_are_served(self):
        self.assertEqual(set(service.handlers(self.ctx)),
                         {"library.days", "library.calendar", "library.search", "library.recording"})
        for name in service.handlers(self.ctx):
            self.assertIn(name, self.table)


class DaysTests(ServiceCase):
    def test_today_and_the_users_day_parts(self):
        ident = self.recording("2026-11-18T05:00:00-07:00")
        page = self.call("library.days")
        self.assertEqual((page["today"], page["days"][0]["day"]), ("2026-11-17", "2026-11-18"))
        # SAT-15: a change of Morning reaches the next read, with no restart.
        self.settings = Settings(day_parts=("06:00", "12:00", "17:00", "22:00"))
        page = self.call("library.days", {})
        self.assertEqual([r["id"] for r in page["days"][0]["parts"]["night"]], [ident])
        self.assertEqual(page["days"][0]["day"], "2026-11-17")

    def test_paging_the_deleted_view_and_the_switch(self):
        first = self.recording("2026-11-10T10:00:00-07:00")
        self.recording("2026-11-11T10:00:00-07:00")
        deleted = self.recording("2026-11-12T10:00:00-07:00", review={"deleted": True})
        silent = self.recording("2026-11-13T10:00:00-07:00", text=" ")
        page = self.call("library.days", {"limit": 1, "before": "2026-11-11"})
        self.assertEqual(([d["day"] for d in page["days"]], page["next_before"]), (["2026-11-10"], None))
        self.assertEqual(page["days"][0]["parts"]["morning"][0]["id"], first)
        self.assertEqual(self.call("library.days", {"deleted": True})["days"][0]["parts"]["morning"][0]["id"], deleted)
        shown = self.call("library.days", {"show_no_speech": True, "limit": 1})
        self.assertEqual(shown["days"][0]["parts"]["morning"][0]["id"], silent)

    def test_bad_parameters_are_refused(self):
        for params in ({"limit": 0}, {"limit": 367}, {"limit": "3"}, {"before": "18 Nov"},
                       {"deleted": 1}, {"unknown": True}, [1]):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("library.days", params)


class CalendarAndRecordingTests(ServiceCase):
    def test_the_calendar_defaults_to_this_month(self):
        self.recording("2026-11-03T10:00:00-07:00")
        cal = self.call("library.calendar")
        self.assertEqual((cal["month"], cal["today"], [d["day"] for d in cal["days"]]),
                         ("2026-11", "2026-11-17", ["2026-11-03"]))
        self.assertEqual(self.call("library.calendar", {"month": "2026-10"})["days"], [])
        with self.assertRaises(ValueError):
            self.call("library.calendar", {"month": "October"})

    def test_one_recording_on_the_users_day(self):
        ident = self.recording("2026-11-18T05:00:00-07:00", text="a line")
        self.settings = Settings(day_parts=("06:00", "12:00", "17:00", "22:00"))
        view = self.call("library.recording", {"id": ident})
        self.assertEqual((view["id"], view["day"], view["part"]), (ident, "2026-11-17", "night"))
        self.assertEqual([r["text"] for r in view["rows"]], ["a line"])

    def test_a_missing_or_trashed_recording_and_a_bad_id(self):
        trashed = self.recording("2026-11-16T10:00:00-07:00", review={"deleted": True, "trashed_at": "2026-11-17"})
        for params in ({"id": 999}, {"id": trashed}, {"id": "1"}, {"id": True}, None):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call("library.recording", params)


class BadRecordTests(ServiceCase):
    @staticmethod
    def ids(days):
        return sorted(r["id"] for day in days for part in day["parts"].values() for r in part)

    def test_a_segment_holding_a_bare_string_blocks_no_reader(self):
        good = self.recording("2026-11-10T10:00:00-07:00", text="good words")
        bad = self.recording("2026-11-10T11:00:00-07:00")
        self.conn.execute("UPDATE segments SET asr_segments = '[\"abc\"]' WHERE session_id = ?", (bad,))
        with self.assertLogs("escuchito_core.library.index", "WARNING"):   # indexed with no line count
            while index.index_some(self.conn, 50):
                pass
        # LIB-6 under L10 row 27's choice 1 (lane L28): what the index cannot read is listed
        # with an "unreadable" mark, never hidden; its lines cannot be searched.
        with self.subTest(reader="the list"):
            self.assertEqual(self.ids(self.call("library.days")["days"]), [good, bad])
        with self.subTest(reader="the list, no speech shown"):
            self.assertEqual(self.ids(self.call("library.days", {"show_no_speech": True})["days"]), [good, bad])
        with self.subTest(reader="the calendar"):
            calendar = self.call("library.calendar", {"month": "2026-11"})
            self.assertEqual([(d["day"], d["recordings"]) for d in calendar["days"]], [("2026-11-10", 2)])
        for text, found in (("2026-11-10", [good, bad]), ("good", [good])):   # a date alone, then a word
            with self.subTest(search=text):
                result = self.call("library.search", {"text": text})
                self.assertEqual([r["id"] for d in result["days"] for r in d["recordings"]], found)


if __name__ == "__main__":
    unittest.main()

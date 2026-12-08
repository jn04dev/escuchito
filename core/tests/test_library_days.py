"""``library.days``: the one function that owns the logical-day rule (LIB-5, SAT-15)."""
import os
import time
import unittest
from datetime import date

from escuchito_core.library import change_mark, days

from tests._library_store import StoreCase

DEFAULT = ("04:00", "12:00", "17:00", "22:00")


class PlaceTests(unittest.TestCase):
    def test_half_past_one_on_a_wednesday_is_tuesday_night_and_shows_half_past_one(self):
        # SAT-15: Wednesday 18 November 2026, 01:30, stamped with the Mac's offset then.
        placed = days.place("2026-11-18T01:30:00-07:00", DEFAULT)
        self.assertEqual(placed.day, date(2026, 11, 17))
        self.assertEqual(placed.day.strftime("%A"), "Tuesday")
        self.assertEqual(placed.part, "night")
        self.assertEqual(placed.clock, "01:30")

    def test_each_part_starts_at_its_own_time(self):
        cases = {"2026-11-17T04:00:00-07:00": ("2026-11-17", "morning"),
                 "2026-11-17T11:59:59-07:00": ("2026-11-17", "morning"),
                 "2026-11-17T12:00:00-07:00": ("2026-11-17", "afternoon"),
                 "2026-11-17T17:00:00-07:00": ("2026-11-17", "evening"),
                 "2026-11-17T22:00:00-07:00": ("2026-11-17", "night"),
                 "2026-11-18T03:59:59-07:00": ("2026-11-17", "night"),
                 "2026-11-18T00:00:00-07:00": ("2026-11-17", "night")}
        for stamp, (day, part) in cases.items():
            with self.subTest(stamp=stamp):
                placed = days.place(stamp, DEFAULT)
                self.assertEqual((placed.day.isoformat(), placed.part), (day, part))

    def test_morning_at_six_moves_five_oclock_to_the_day_before(self):
        stamp = "2026-11-18T05:00:00-07:00"
        self.assertEqual(days.place(stamp, DEFAULT).day, date(2026, 11, 18))
        later = ("06:00", "12:00", "17:00", "22:00")
        placed = days.place(stamp, later)
        self.assertEqual((placed.day, placed.part), (date(2026, 11, 17), "night"))

    def test_a_night_that_starts_after_midnight(self):
        parts = ("05:00", "12:00", "18:00", "01:00")
        self.assertEqual(days.place("2026-11-18T00:30:00+01:00", parts).part, "evening")
        placed = days.place("2026-11-18T01:30:00+01:00", parts)
        self.assertEqual((placed.day, placed.part), (date(2026, 11, 17), "night"))

    def test_the_stored_wall_clock_is_read_as_written_whatever_its_offset(self):
        # The same instant written in two zones is two different wall clocks: the stored
        # time is never shifted (lessons L16, L21).
        self.assertEqual(days.place("2026-11-18T01:30:00-07:00", DEFAULT).day, date(2026, 11, 17))
        self.assertEqual(days.place("2026-11-18T09:30:00+01:00", DEFAULT).day, date(2026, 11, 18))
        self.assertEqual(days.place("2026-11-18T01:30:00", DEFAULT).clock, "01:30")

    def test_changing_the_macs_time_zone_regroups_nothing(self):
        stamps = ["2026-11-18T01:30:00-07:00", "2026-11-17T23:10:00-08:00", "2026-11-17T04:00:00+09:00"]
        before = [days.place(s, DEFAULT) for s in stamps]
        old = os.environ.get("TZ")
        try:
            for zone in ("Asia/Tokyo", "Pacific/Honolulu", "UTC"):
                os.environ["TZ"] = zone
                time.tzset()
                with self.subTest(zone=zone):
                    self.assertEqual([days.place(s, DEFAULT) for s in stamps], before)
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_a_recording_takes_its_recorded_time_and_an_import_its_imported_time(self):
        live = {"kind": "live", "started_at": "2026-11-18T01:30:00-07:00", "created_at": "2026-11-18T09:00:00-07:00"}
        imported = {"kind": "ingest", "started_at": "2026-11-18T09:00:00-07:00", "created_at": "2026-11-18T02:00:00-07:00"}
        self.assertEqual(days.stamp_of(live), "2026-11-18T01:30:00-07:00")
        self.assertEqual(days.stamp_of(imported), "2026-11-18T02:00:00-07:00")

    def test_bad_day_parts_are_refused(self):
        for parts in (("12:00", "04:00", "17:00", "22:00"), ("04:00", "12:00", "17:00"), ("4:00", "12:00", "17:00", "22:00")):
            with self.subTest(parts=parts), self.assertRaises(ValueError):
                days.place("2026-11-17T10:00:00-07:00", parts)


class TodayAndRangeTests(unittest.TestCase):
    def test_today_is_the_logical_day_of_the_clock(self):
        from datetime import datetime
        self.assertEqual(days.today(datetime(2026, 11, 18, 1, 30), DEFAULT), date(2026, 11, 17))
        self.assertEqual(days.today(datetime(2026, 11, 17, 9, 0), DEFAULT), date(2026, 11, 17))


class RefreshTests(StoreCase):
    def stored(self):
        return dict(self.conn.execute("SELECT id, logical_day FROM sessions ORDER BY id").fetchall())

    def test_fills_missing_days_from_the_recorded_or_imported_time(self):
        live = self.session("2026-11-18T01:30:00-07:00")
        imported = self.session("2026-11-18T09:00:00-07:00", kind="ingest", created_at="2026-11-18T03:00:00-07:00")
        self.assertEqual(days.refresh(self.conn, DEFAULT), 2)
        self.assertEqual(self.stored(), {live: "2026-11-17", imported: "2026-11-17"})
        self.assertEqual(days.refresh(self.conn, DEFAULT), 0)

    def test_new_day_parts_regroup_every_recording_and_move_the_change_mark(self):
        early = self.session("2026-11-18T05:00:00-07:00")
        late = self.session("2026-11-18T13:00:00-07:00")
        days.refresh(self.conn, DEFAULT)
        mark = change_mark.current(self.conn)
        self.assertEqual(self.stored(), {early: "2026-11-18", late: "2026-11-18"})
        self.assertEqual(days.refresh(self.conn, ("06:00", "12:00", "17:00", "22:00")), 1)
        self.assertEqual(self.stored(), {early: "2026-11-17", late: "2026-11-18"})
        self.assertNotEqual(change_mark.current(self.conn), mark)

    def test_a_stored_day_is_not_recomputed_while_the_parts_are_the_same(self):
        # Only a change of day parts recomputes a stored day: a time zone change, or any
        # other process, does not (LIB-5).
        ident = self.session("2026-11-18T05:00:00-07:00")
        days.refresh(self.conn, DEFAULT)
        self.conn.execute("UPDATE sessions SET logical_day = '2000-01-01' WHERE id = ?", (ident,))
        self.assertEqual(days.refresh(self.conn, DEFAULT), 0)
        self.assertEqual(self.stored(), {ident: "2000-01-01"})

    def test_refresh_session_recomputes_one_row_only_under_the_stored_parts(self):
        ident = self.session("2026-11-18T05:00:00-07:00")
        days.refresh(self.conn, DEFAULT)
        self.conn.execute("UPDATE sessions SET started_at = '2026-11-18T03:00:00-07:00' WHERE id = ?", (ident,))
        days.refresh_session(self.conn, ident, ("06:00", "12:00", "17:00", "22:00"))   # not the stored parts
        self.assertEqual(self.stored(), {ident: "2026-11-18"})
        days.refresh_session(self.conn, ident, DEFAULT)
        self.assertEqual(self.stored(), {ident: "2026-11-17"})

    def test_an_unreadable_stored_time_is_left_alone(self):
        good = self.session("2026-11-17T10:00:00-07:00")
        bad = self.session("not a time")
        days.refresh(self.conn, DEFAULT)
        self.assertEqual(self.stored(), {good: "2026-11-17", bad: None})


if __name__ == "__main__":
    unittest.main()

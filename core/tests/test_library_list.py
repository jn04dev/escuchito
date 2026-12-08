"""``library.query``: the library by logical day and the calendar (LIB-3, LIB-5, LIB-6, UI-3, SAT-15, SAT-33)."""
import unittest
from datetime import date

from escuchito_core.library import index, query

from tests._library_store import StoreCase

DEFAULT = ("04:00", "12:00", "17:00", "22:00")
TODAY = date(2026, 11, 17)


class ListCase(StoreCase):
    def recording(self, started_at, *texts, segment_status="transcribed", **kwargs):
        ident = self.session(started_at, **kwargs)
        self.segment(ident, [(i * 5.0, i * 5.0 + 4.0, t) for i, t in enumerate(texts)],
                     status=segment_status, duration_s=60.0)
        return ident

    def page(self, **kwargs):
        kwargs.setdefault("day_parts", DEFAULT)
        kwargs.setdefault("today", TODAY)
        return query.days_page(self.conn, **kwargs)

    def ids(self, page):
        return [[r["id"] for part in day["parts"].values() for r in part] for day in page["days"]]


class DaysTests(ListCase):
    def test_half_past_one_on_wednesday_is_listed_under_tuesday_night_at_half_past_one(self):
        ident = self.recording("2026-11-18T01:30:00-07:00", "late words")
        day = self.page()["days"][0]
        self.assertEqual(day["day"], "2026-11-17")
        [item] = day["parts"]["night"]
        self.assertEqual((item["id"], item["clock"], item["part"]), (ident, "01:30", "night"))

    def test_morning_at_six_regroups_without_a_restart(self):
        ident = self.recording("2026-11-18T05:00:00-07:00", "early words")
        self.assertEqual(self.page()["days"][0]["day"], "2026-11-18")
        later = self.page(day_parts=("06:00", "12:00", "17:00", "22:00"))["days"][0]
        self.assertEqual((later["day"], [r["id"] for r in later["parts"]["night"]]), ("2026-11-17", [ident]))

    def test_days_newest_first_parts_in_order_and_recordings_by_clock(self):
        night_late = self.recording("2026-11-18T01:00:00-07:00", "a")
        night = self.recording("2026-11-17T23:00:00-07:00", "b")
        morning = self.recording("2026-11-17T09:00:00-07:00", "c")
        evening = self.recording("2026-11-17T18:00:00-07:00", "d")
        older = self.recording("2026-11-15T13:00:00-07:00", "e")
        page = self.page()
        self.assertEqual([d["day"] for d in page["days"]], ["2026-11-17", "2026-11-15"])
        self.assertEqual(list(page["days"][0]["parts"]), ["morning", "afternoon", "evening", "night"])
        self.assertEqual(self.ids(page), [[morning, evening, night, night_late], [older]])
        self.assertEqual(page["days"][0]["totals"], {"recordings": 4, "duration_s": 240.0})
        self.assertEqual(page["today"], "2026-11-17")

    def test_pages_of_days(self):
        idents = [self.recording(f"2026-11-{d:02d}T10:00:00-07:00", "w") for d in (10, 11, 12, 13, 14)]
        first = self.page(limit=2)
        self.assertEqual(self.ids(first), [[idents[4]], [idents[3]]])
        self.assertEqual(first["next_before"], "2026-11-13")
        second = self.page(limit=2, before=first["next_before"])
        self.assertEqual(self.ids(second), [[idents[2]], [idents[1]]])
        last = self.page(limit=2, before=second["next_before"])
        self.assertEqual((self.ids(last), last["next_before"]), ([[idents[0]]], None))

    def test_the_item_shown_for_a_recording(self):
        ident = self.session("2026-11-16T22:30:00-07:00", kind="offline", created_at="2026-11-17T09:00:00-07:00",
                             title="Plans", title_source="rename")
        self.segment(ident, [(0.0, 1.0, "words")], source="omi_offline", duration_s=90.0, kept_state="kept",
                     kept_path="/kept/1.m4a")
        alpha = self.person("Alpha")
        self.speaker(ident, 1, person_id=alpha)
        self.speaker(ident, 2)
        self.speaker(ident, 3, merged_into=None)
        [item] = self.page()["days"][0]["parts"]["night"]
        self.assertEqual({k: item[k] for k in ("title", "title_source", "recorded_at", "imported_at",
                                               "recorded_time_source", "duration_s", "source", "audio_kept",
                                               "speakers", "no_speech", "deleted")},
                         {"title": "Plans", "title_source": "user", "recorded_at": "2026-11-16T22:30:00-07:00",
                          "imported_at": "2026-11-17T09:00:00-07:00", "recorded_time_source": "device",
                          "duration_s": 90.0, "source": "omi_offline", "audio_kept": True,
                          "speakers": {"count": 3, "names": ["Alpha"]}, "no_speech": False, "deleted": False})


class VisibilityTests(ListCase):
    def test_a_deleted_recording_is_only_in_the_deleted_view_and_a_trashed_one_nowhere(self):
        kept = self.recording("2026-11-17T09:00:00-07:00", "kept words")
        deleted = self.recording("2026-11-17T10:00:00-07:00", "deleted words", review={"deleted": True})
        self.recording("2026-11-17T11:00:00-07:00", "trashed", review={"deleted": True, "trashed_at": "2026-11-17"})
        page = self.page()
        self.assertEqual(self.ids(page), [[kept]])
        self.assertEqual(page["days"][0]["totals"]["recordings"], 1)
        bin_ = self.page(deleted=True)
        self.assertEqual(self.ids(bin_), [[deleted]])
        self.assertTrue(bin_["days"][0]["parts"]["morning"][0]["deleted"])

    def test_no_speech_is_hidden_unless_the_switch_is_on(self):
        # LIB-6 and SAT-33: a recording whose only content is a quarantined segment is listed.
        speech = self.recording("2026-11-17T09:00:00-07:00", "words")
        silent = self.recording("2026-11-17T09:10:00-07:00")
        blank = self.recording("2026-11-17T09:20:00-07:00", "   ")
        quarantined = self.recording("2026-11-17T09:30:00-07:00", segment_status="gated")
        discarded = self.recording("2026-11-17T09:40:00-07:00", segment_status="discarded")
        failed = self.recording("2026-11-17T09:50:00-07:00", segment_status="failed")
        waiting = self.recording("2026-11-17T10:00:00-07:00", segment_status="captured", status="ended")
        short = self.session("2026-11-17T10:10:00-07:00")
        self.segment(short, [], incomplete="truncated pull recovered by operator: 3s short", duration_s=5.0)
        shown = [speech, quarantined, discarded, failed, waiting, short]
        self.assertEqual(self.ids(self.page()), [shown])
        everything = self.ids(self.page(show_no_speech=True))[0]
        self.assertEqual(sorted(everything), sorted(shown + [silent, blank]))
        flags = {r["id"]: r["no_speech"] for p in self.page(show_no_speech=True)["days"][0]["parts"].values() for r in p}
        self.assertEqual({i for i, f in flags.items() if f}, {silent, blank})

    def test_the_index_and_its_absence_agree_on_no_speech(self):
        speech = self.recording("2026-11-17T09:00:00-07:00", "words")
        silent = self.recording("2026-11-17T09:10:00-07:00", "  ")
        before = self.ids(self.page())
        while index.index_some(self.conn, 10):
            pass
        self.assertEqual(before, self.ids(self.page()))
        self.assertEqual(before, [[speech]])
        self.assertNotIn(silent, before[0])

    def test_open_and_void_recordings_are_not_listed(self):
        self.recording("2026-11-17T09:00:00-07:00", "a", status="open")
        self.recording("2026-11-17T09:10:00-07:00", "b", status="void")
        self.assertEqual(self.page()["days"], [])


class CalendarTests(ListCase):
    def test_each_day_of_the_month_with_its_totals(self):
        self.recording("2026-11-03T09:00:00-07:00", "a")
        self.recording("2026-11-03T10:00:00-07:00", "b")
        self.recording("2026-11-04T01:00:00-07:00", "c")           # the night of 3 November
        self.recording("2026-11-05T10:00:00-07:00", "d", review={"deleted": True})
        self.recording("2026-10-31T10:00:00-07:00", "e")
        self.recording("2026-11-06T10:00:00-07:00")                # no speech, hidden
        cal = query.calendar(self.conn, "2026-11", day_parts=DEFAULT, today=TODAY)
        self.assertEqual(cal["days"], [{"day": "2026-11-03", "recordings": 3, "duration_s": 180.0}])
        self.assertEqual((cal["month"], cal["today"]), ("2026-11", "2026-11-17"))
        shown = query.calendar(self.conn, "2026-11", day_parts=DEFAULT, today=TODAY, show_no_speech=True)
        self.assertEqual([d["day"] for d in shown["days"]], ["2026-11-03", "2026-11-06"])

    def test_a_bad_month_is_refused(self):
        for month in ("2026-13", "November", "2026-1"):
            with self.subTest(month=month), self.assertRaises(ValueError):
                query.calendar(self.conn, month, day_parts=DEFAULT, today=TODAY)


if __name__ == "__main__":
    unittest.main()

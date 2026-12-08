"""One visibility rule (LIB-1, LIB-3): a Deleted or trashed recording is found by none of the
library's readers (the list, the calendar, the day totals and search), whatever the path.

Each record is written twice: plainly, and as the app's own writer stores it when a field
holds a float that is not a number (``review.update`` uses ``json.dumps``, which writes it
as ``NaN``). Every reader must read both the same way.
"""
import json
import threading
import unittest
from datetime import datetime
from unittest import mock

from escuchito_core import services
from escuchito_core.db import open_db
from escuchito_core.library import index, service
from escuchito_core.settings import Settings

from tests._library_store import StoreCase

NOW = datetime(2026, 11, 17, 15, 0)   # Tuesday 17 November 2026
TRASHED_AT = "2026-11-16T10:00:00-07:00"


def both_forms(**record):
    return [json.dumps(record), json.dumps({**record, "score": float("nan")})]


class VisibilityTests(StoreCase):
    def setUp(self):
        super().setUp()
        ctx = services.ServiceContext(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                      settings=Settings, jobs=None, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=threading.Event())
        self.call = services.collect({}, ctx)
        self.enterContext(mock.patch.object(service, "clock", lambda: NOW))
        self.person_id = self.person("Person Kilo")
        self.minute = 0

    def recording(self, review=None):
        """A recording last Tuesday saying "shared words", all of it spoken by Person Kilo."""
        self.minute += 1
        ident = self.session(f"2026-11-10T10:{self.minute:02d}:00-07:00", review=review)
        self.segment(ident, [(0.0, 4.0, "shared words")], duration_s=60.0)
        self.turn(ident, self.speaker(ident, 1, person_id=self.person_id), 0.0, 4.0)
        return ident

    @staticmethod
    def ids(days):
        return sorted(r["id"] for day in days for part in day["parts"].values() for r in part)

    def test_a_deleted_and_a_trashed_recording_are_found_by_none_of_the_four(self):
        listed = self.recording()
        deleted = [self.recording(review=r) for r in both_forms(deleted=True)]
        trashed = [self.recording(review=r) for r in both_forms(deleted=True, trashed_at=TRASHED_AT)]
        while index.index_some(self.conn, 50):
            pass
        page = self.call["library.days"]({})
        self.assertEqual(self.ids(page["days"]), [listed])                                  # the list
        self.assertEqual([d["totals"]["recordings"] for d in page["days"]], [1])            # the day totals
        calendar = self.call["library.calendar"]({"month": "2026-11"})
        self.assertEqual([(d["day"], d["recordings"]) for d in calendar["days"]], [("2026-11-10", 1)])  # calendar
        for text in ("shared", "Person Kilo", "Person Kilo shared", "tuesday", "tuesday shared",
                     "last week Person Kilo", "2026-11-10 shared"):
            with self.subTest(search=text):
                result = self.call["library.search"]({"text": text})
                self.assertEqual(sorted(r["id"] for d in result["days"] for r in d["recordings"]), [listed])
                self.assertEqual((result["total"]["recordings"], result["hit_days"]), (1, ["2026-11-10"]))
        self.assertEqual(self.ids(self.call["library.days"]({"deleted": True})["days"]), sorted(deleted))


if __name__ == "__main__":
    unittest.main()

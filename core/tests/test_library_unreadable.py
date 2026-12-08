"""A recording the index cannot read (LIB-6 under L10 row 27's choice 1; rows 26, 31 and 35 follow).

Row 27's ruling: a recording the
index cannot read is always listed, with an "unreadable" mark, and never hidden. Every
recording here is synthetic.
"""
import json
import threading
import unittest
from datetime import datetime
from unittest import mock

from escuchito_core import services
from escuchito_core.db import open_db
from escuchito_core.library import index, query, service
from escuchito_core.settings import Settings

from tests._library_store import StoreCase

DAY = "2026-11-10T{}:00:00-07:00"


class UnreadableCase(StoreCase):
    def setUp(self):
        super().setUp()
        ctx = services.ServiceContext(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                      settings=Settings, jobs=None, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=threading.Event())
        self.table = service.handlers(ctx)
        self.enterContext(mock.patch.object(service, "clock", lambda: datetime(2026, 11, 18, 12)))

    def call(self, name, params=None):
        return self.table[name](params)

    def recording(self, hour, asr_segments):
        """A published recording whose one segment holds ``asr_segments`` as stored."""
        ident = self.session(DAY.format(hour))
        part = self.segment(ident, [(0.0, 4.0, "placeholder")], duration_s=60.0)
        self.conn.execute("UPDATE segments SET asr_segments = ? WHERE id = ?", (asr_segments, part))
        return ident

    def fill(self):
        with self.assertLogs("escuchito_core.library.index", "WARNING"):
            while index.index_some(self.conn, 50):
                pass

    def listed(self, **params):
        return {r["id"]: r for day in self.call("library.days", params)["days"]
                for part in day["parts"].values() for r in part}


class ListedTests(UnreadableCase):
    """Row 27: what the index cannot read is listed with a mark, whichever entries are bad."""

    def test_an_unreadable_recording_is_listed_marked_and_counted(self):
        good = self.recording(10, '[[0, 4, "good words", "en"]]')
        bare = self.recording(11, '["abc"]')                                   # no line at all
        mixed = self.recording(12, '[[0, 4, "more words", "en"], "abc"]')     # a line beside a bad entry
        silent = self.recording(13, '[[0, 4, "   ", "en"]]')                  # readable, no speech
        self.fill()
        listed = self.listed()
        self.assertEqual(sorted(listed), [good, bare, mixed])
        self.assertEqual({i: (r["unreadable"], r["no_speech"]) for i, r in listed.items()},
                         {good: (False, False), bare: (True, False), mixed: (True, False)})
        self.assertEqual(self.listed(show_no_speech=True)[silent]["no_speech"], True)
        calendar = self.call("library.calendar", {"month": "2026-11"})
        self.assertEqual([(d["day"], d["recordings"]) for d in calendar["days"]], [("2026-11-10", 3)])
        found = self.call("library.search", {"text": "2026-11-10"})
        self.assertEqual(sorted(r["id"] for d in found["days"] for r in d["recordings"]), [good, bare, mixed])
        words = self.call("library.search", {"text": "words"})              # its lines cannot be searched
        self.assertEqual([r["id"] for d in words["days"] for r in d["recordings"]], [good])


class OpenTests(UnreadableCase):
    """Row 26: opening such a recording raised ``ValueError`` from the frozen loader."""

    def test_the_reader_opens_it_marked_unreadable(self):
        bad = self.recording(11, '["abc"]')
        view = self.call("library.recording", {"id": bad})
        self.assertEqual((view["id"], view["unreadable"], view["rows"], view["day"]), (bad, True, [], "2026-11-10"))
        self.assertEqual(view["audio"], {"state": "unreadable", "player": False, "files": []})
        self.assertEqual(view["duration_s"], 60.0)
        good = self.recording(10, '[[0, 4, "good words", "en"]]')
        self.assertFalse(self.call("library.recording", {"id": good})["unreadable"])

    def test_the_export_still_refuses_it(self):
        # The export reads the same view without the mark, so it never writes an empty file.
        bad = self.recording(11, '[[0, 4, "words", "en"], "abc"]')
        with self.assertRaises(index.Unreadable):
            query.recording_view(self.conn, bad)


class FallbackTests(UnreadableCase):
    """Before the index has read a recording, the list reads its parts in SQL (``query._FACTS``)."""

    def test_a_line_whose_text_is_not_a_string_is_read_as_the_loader_reads_it(self):
        """Row 31: JSON ``null`` read as no text there, while the frozen loader reads ``str(None)``."""
        values = [None, 0, 5, 1.5, True, False, [], {}, "", "   ", "\n", "x"]
        stored = {self.recording(10, json.dumps([[0, 4, value, "en"]])): value for value in values}
        expected = sorted(ident for ident, value in stored.items() if str(value).strip())   # the loader's text
        self.assertEqual(sorted(self.listed()), expected)
        while index.index_some(self.conn, 50):
            pass
        self.assertEqual(sorted(self.listed()), expected)


    def test_entries_the_loader_cannot_read_are_listed_before_indexing_and_marked_after(self):
        """Row 35: a bad entry was speech or no speech to the fallback depending on its text,
        and unreadable to the index; now it is listed throughout, and marked once indexed."""
        unreadable = ['["abc"]', "[[0, 4]]", '[["bad", 1, "hello", "en"]]', '[[null, 1, "x", "en"]]', "[5]",
                      '{"a": 1}', '"text"', "null", "not json", '[[0, 4, "fine", "en"], {"a": 1}]']
        bad = {self.recording(10, value): value for value in unreadable}
        for value in ('[[0, 4, "  ", "en"]]', "[]"):                 # readable, no speech: hidden
            self.recording(11, value)
        self.assertEqual(sorted(self.listed()), sorted(bad))
        self.fill()
        listed = self.listed()
        self.assertEqual(sorted(listed), sorted(bad))
        self.assertEqual({bad[i]: r["unreadable"] for i, r in listed.items()}, {value: True for value in unreadable})


if __name__ == "__main__":
    unittest.main()

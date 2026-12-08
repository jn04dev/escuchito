"""``library.search`` through its handler: words, a date range, a person, the switch (LIB-2, UI-4, PD-3, SAT-14)."""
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


class SearchCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.settings = Settings()
        ctx = services.ServiceContext(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                      settings=lambda: self.settings, jobs=None, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=threading.Event())
        self.handlers = service.handlers(ctx)
        self.enterContext(mock.patch.object(service, "clock", lambda: NOW))

    def recording(self, started_at, *texts, review=None):
        ident = self.session(started_at, review=review)
        self.segment(ident, [(i * 10.0, i * 10.0 + 8.0, t) for i, t in enumerate(texts)], duration_s=600.0)
        return ident

    def indexed(self):
        while index.index_some(self.conn, 50):
            pass

    def search(self, text, **params):
        return self.handlers["library.search"]({"text": text, **params})

    def found(self, text, **params):
        result = self.search(text, **params)
        return [(r["id"], p["line"]["text"]) for d in result["days"] for r in d["recordings"] for p in r["passages"]]


class WordTests(SearchCase):
    def test_accents_are_ignored_and_a_word_finds_longer_words(self):
        ident = self.recording("2026-11-16T10:00:00-07:00", "before it", "the revisión of contracts", "after it")
        self.indexed()
        self.assertEqual(self.found("revision"), [(ident, "the revisión of contracts")])
        self.assertEqual(self.found("contract"), [(ident, "the revisión of contracts")])
        passage = self.search("contract")["days"][0]["recordings"][0]["passages"][0]
        self.assertEqual((passage["before"]["text"], passage["after"]["text"]), ("before it", "after it"))
        self.assertEqual((passage["line"]["start_s"], passage["line"]["segment_id"] > 0), (10.0, True))

    def test_a_date_and_a_word_narrow_to_that_range(self):
        october = self.recording("2026-10-03T10:00:00-07:00", "the contract terms")
        self.recording("2026-11-10T10:00:00-07:00", "another contract")
        self.indexed()
        self.assertEqual(self.found("october contract"), [(october, "the contract terms")])
        self.assertEqual(self.found("3 de octubre contrato"), [])
        result = self.search("october contract")
        self.assertEqual((result["range"], result["words"]), ({"first": "2026-10-01", "last": "2026-10-31"}, ["contract"]))

    def test_a_deleted_recording_is_not_found_and_a_trashed_one_neither(self):
        kept = self.recording("2026-11-16T10:00:00-07:00", "shared word")
        self.recording("2026-11-16T11:00:00-07:00", "shared word", review={"deleted": True})
        trashed = self.recording("2026-11-16T12:00:00-07:00", "shared word")
        self.indexed()
        self.set_review(trashed, {"deleted": True, "trashed_at": "2026-11-17T00:00:00+00:00"})  # rows not yet cleared
        self.assertEqual(self.found("shared"), [(kept, "shared word")])

    def test_what_was_understood_and_where(self):
        result = self.search("yesterday contract")
        self.assertEqual([(u["kind"], u["start"], u["end"]) for u in result["understood"]],
                         [("date", 0, 9), ("words", 10, 18)])
        self.assertEqual(result["understood"][0]["first"], "2026-11-16")

    def test_grouped_by_day_then_recording_with_counts_in_pages(self):
        old = self.recording("2026-11-10T09:00:00-07:00", "plan one", "plan two")
        morning = self.recording("2026-11-16T09:00:00-07:00", "plan three")
        evening = self.recording("2026-11-16T19:00:00-07:00", "plan four", "other", "plan five")
        self.indexed()
        result = self.search("plan", limit=2)
        self.assertEqual(result["total"], {"passages": 5, "recordings": 3, "days": 2})
        self.assertEqual(result["hit_days"], ["2026-11-16", "2026-11-10"])
        [day] = result["days"]
        self.assertEqual((day["day"], day["count"]), ("2026-11-16", 3))
        self.assertEqual([(r["id"], r["count"], len(r["passages"])) for r in day["recordings"]],
                         [(morning, 1, 1), (evening, 2, 1)])
        self.assertEqual(result["next_offset"], 2)
        rest = self.search("plan", limit=2, offset=2)
        self.assertEqual([p for p in self.found("plan", limit=2, offset=2)],
                         [(evening, "plan five"), (old, "plan one")])
        self.assertEqual(rest["next_offset"], 4)
        self.assertIsNone(self.search("plan", limit=2, offset=4)["next_offset"])
        self.assertEqual(rest["days"][0]["recordings"][0]["title"], None)

    def test_quoted_words_are_one_phrase(self):
        ident = self.recording("2026-11-16T10:00:00-07:00", "a big deal today", "big and a deal")
        self.indexed()
        self.assertEqual(self.found('"big deal"'), [(ident, "a big deal today")])


class PersonTests(SearchCase):
    def setUp(self):
        super().setUp()
        self.alpha = self.person("Alpha")
        self.ident = self.recording("2026-11-16T10:00:00-07:00", "budget plan", "budget review", "other words")
        a = self.speaker(self.ident, 1, person_id=self.alpha)
        b = self.speaker(self.ident, 2)
        merged = self.speaker(self.ident, 3, merged_into=a)
        self.turn(self.ident, a, 0.0, 6.4)        # line 1 (0 to 8 s): 80% Alpha
        self.turn(self.ident, b, 6.4, 10.0)
        self.turn(self.ident, merged, 10.0, 13.2)  # line 2 (10 to 18 s): 40% Alpha, through a merge
        self.turn(self.ident, b, 13.2, 20.0)
        self.turn(self.ident, merged, 20.0, 28.0)  # line 3: all Alpha
        self.indexed()

    def test_a_person_and_a_word_keep_the_lines_the_person_speaks_more_than_half_of(self):
        self.assertEqual(self.found("alpha budget"), [(self.ident, "budget plan")])
        result = self.search("alpha budget")
        self.assertEqual(result["person"], {"id": self.alpha, "name": "Alpha"})
        line = result["days"][0]["recordings"][0]["passages"][0]["line"]
        self.assertEqual((line["speaker"]["label"], line["speaker"]["name"]), (1, "Alpha"))

    def test_a_person_alone_gives_their_lines(self):
        self.assertEqual(self.found("Alpha"), [(self.ident, "budget plan"), (self.ident, "other words")])


class DateOnlyAndEmptyTests(SearchCase):
    def test_a_date_alone_lists_that_ranges_recordings(self):
        mon = self.recording("2026-11-16T10:00:00-07:00", "words")
        self.recording("2026-11-16T11:00:00-07:00")                    # no speech
        self.recording("2026-11-15T10:00:00-07:00", "words")
        result = self.search("monday")
        self.assertEqual([[r["id"] for r in d["recordings"]] for d in result["days"]], [[mon]])
        self.assertEqual(result["days"][0]["recordings"][0]["passages"], [])
        self.assertEqual(result["total"], {"passages": 0, "recordings": 1, "days": 1})
        self.assertEqual(len(self.search("monday", show_no_speech=True)["days"][0]["recordings"]), 2)

    def test_nothing_typed_finds_nothing(self):
        self.recording("2026-11-16T10:00:00-07:00", "words")
        result = self.search("  ")
        self.assertEqual((result["days"], result["total"]["passages"], result["understood"]), ([], 0, []))

    def test_bad_parameters_are_refused(self):
        for params in ({"text": 3}, {"text": "a", "limit": 0}, {"text": "a", "offset": -1},
                       {"text": "a", "show_no_speech": "yes"}, {"text": "x" * 1001}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.handlers["library.search"](params)


class UnpublishedTests(SearchCase):
    """A recording still being transcribed, or stalled, is ``ended`` until it publishes: the
    lines of its transcribed parts are found like a published one's (LIB-1, H1)."""

    def unpublished(self):
        return self.session("2026-11-16T10:00:00-07:00", status="ended")

    def transcribe(self, part, text):
        """The transcriber's terminal write alone (``pipeline/transcribe.py:337``): the session's
        ``transcript_sha256`` and ``updated_at`` stay as they are, as they may."""
        self.conn.execute("UPDATE segments SET status = 'transcribed', asr_segments = ?, asr_language = 'en', "
                          "asr_words = NULL WHERE id = ?", (json.dumps([[0.0, 8.0, text, "en"]]), part))

    def lines(self, text):
        """``(text, start_s)`` of the line of every passage a search finds."""
        return [(p["line"]["text"], p["line"]["start_s"])
                for d in self.search(text)["days"] for r in d["recordings"] for p in r["passages"]]

    def test_a_transcribed_part_is_found_by_a_word_and_by_its_person(self):
        alpha = self.person("Alpha")
        ident = self.unpublished()
        self.segment(ident, [(0.0, 8.0, "budget plan")], duration_s=30.0)
        self.segment(ident, status="captured", duration_s=30.0)      # still waiting
        self.turn(ident, self.speaker(ident, 1, person_id=alpha), 0.0, 8.0)
        self.indexed()
        self.assertEqual(self.found("budget"), [(ident, "budget plan")])
        self.assertEqual(self.found("alpha"), [(ident, "budget plan")])

    def test_a_part_transcribed_later_is_found_after_the_next_index_step_and_no_line_twice(self):
        ident = self.unpublished()
        self.segment(ident, [(0.0, 8.0, "first words")], duration_s=30.0)
        later = self.segment(ident, status="captured", duration_s=30.0)
        self.indexed()
        self.transcribe(later, "second words")
        self.indexed()
        self.assertEqual(self.found("words"), [(ident, "first words"), (ident, "second words")])

    def test_once_published_each_line_is_found_once_from_the_published_rows(self):
        ident = self.unpublished()
        self.segment(ident, [(0.0, 8.0, "first words")], duration_s=30.0)
        later = self.segment(ident, status="captured", duration_s=30.0)
        self.indexed()
        self.assertEqual(self.found("words"), [(ident, "first words")])
        self.transcribe(later, "second words")      # one worker tick: its drain, then its publish
        self.conn.execute("UPDATE sessions SET status = 'published', transcript_sha256 = 'digest', "
                          "updated_at = '2026-11-16T11:00:00-07:00' WHERE id = ?", (ident,))
        self.indexed()
        self.assertEqual(self.lines("words"), [("first words", 0.0), ("second words", 30.0)])
        self.assertEqual(index.index_some(self.conn, 1), 0)    # keyed as published: not taken again

    def test_one_with_no_part_transcribed_adds_no_rows_and_holds_up_no_other(self):
        older = self.unpublished()
        self.segment(older, [(0.0, 8.0, "older words")], duration_s=30.0)
        waiting = self.session("2026-11-16T12:00:00-07:00", status="ended")   # the newest, taken first
        part = self.segment(waiting, status="captured", duration_s=30.0)
        self.indexed()
        self.assertEqual(self.found("words"), [(older, "older words")])
        self.assertEqual((index.indexed_lines(self.conn, waiting), index.pending(self.conn)), ([], 0))
        self.transcribe(part, "newer words")   # listed at once, before the next index step (LIB-6)
        listed = self.handlers["library.days"]({})["days"][0]["parts"]
        self.assertEqual(sorted(item["id"] for items in listed.values() for item in items), [older, waiting])

    def test_a_failed_part_put_back_for_a_retry_moves_the_later_lines_and_search_follows(self):
        ident = self.unpublished()
        failed = self.segment(ident, status="failed", duration_s=30.0)    # its 30 s stay on the clock
        self.segment(ident, [(2.0, 8.0, "later words")], duration_s=30.0)
        self.segment(ident, status="captured", duration_s=30.0)          # stalled: not published
        self.indexed()
        self.assertEqual(self.lines("later"), [("later words", 32.0)])
        # The retry puts the part back to be transcribed again (``pipeline/worker_commands.py:120``).
        self.conn.execute("UPDATE segments SET status = 'captured', error = NULL WHERE id = ?", (failed,))
        self.indexed()
        reader = self.handlers["library.recording"]({"id": ident})["rows"]
        self.assertEqual([r["start_s"] for r in reader if r["type"] == "line"], [2.0])
        self.assertEqual(self.lines("later"), [("later words", 2.0)])


if __name__ == "__main__":
    unittest.main()

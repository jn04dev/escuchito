"""The library's readers: the queued low findings of lane L10 (lane L28, ``DEFERRED - library.md``).

Each test names its row. Every recording is synthetic, as in ``tests._library_store``.
"""
import itertools
import sqlite3
import threading
import unittest
from datetime import date, datetime
from unittest import mock

from escuchito_core import services

from escuchito_core.db import open_db
from escuchito_core.library import days, index, query, service, turns
from escuchito_core.settings import Settings

from tests._library_store import StoreCase

DEFAULT = ("04:00", "12:00", "17:00", "22:00")
TODAY = date(2026, 11, 17)


class ReadCase(StoreCase):
    def recording(self, started_at="2026-11-17T10:00:00-07:00", *texts, **kwargs):
        ident = self.session(started_at, **kwargs)
        self.segment(ident, [(i * 5.0, i * 5.0 + 4.0, t) for i, t in enumerate(texts)], duration_s=60.0)
        return ident

    def page(self, **kwargs):
        return query.days_page(self.conn, day_parts=DEFAULT, today=TODAY, **kwargs)

    def listed(self, **kwargs):
        return [r["id"] for day in self.page(**kwargs)["days"] for part in day["parts"].values() for r in part]

    def held_write_lock(self):
        """Another connection holding the store's write lock, and this one not waiting for it."""
        other = open_db(self.paths.store)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        self.addCleanup(other.execute, "ROLLBACK")
        self.conn.execute("PRAGMA busy_timeout = 0")


class UnreadableStoredTimeTests(ReadCase):
    """Row 1: one unreadable stored time made every read of the list take the write lock."""

    def test_a_read_after_an_unreadable_stored_time_takes_no_write_lock(self):
        good = self.recording("2026-11-17T10:00:00-07:00", "good words")
        self.recording("not a time", "other words")
        days.refresh(self.conn, DEFAULT)
        self.held_write_lock()
        try:
            self.assertEqual(days.refresh(self.conn, DEFAULT), 0)
            self.assertEqual(self.listed(), [good])
        except sqlite3.OperationalError as exc:
            self.fail(f"a read waited for the write lock: {exc}")


class SearchCase(ReadCase):
    def search(self, text, **kwargs):
        while index.index_some(self.conn, 50):
            pass
        return service.search(self.conn, text, day_parts=DEFAULT, today=TODAY, **kwargs)

    @staticmethod
    def found(result):
        return [r["id"] for day in result["days"] for r in day["recordings"]]


class PersonSearchTests(SearchCase):
    def test_a_turn_whose_speaker_belongs_to_another_recording(self):
        """Row 2: such a turn raised ``KeyError`` from the person search."""
        person = self.person("Kilo Lima")
        first = self.recording("2026-11-16T10:00:00-07:00", "first words")
        second = self.recording("2026-11-17T10:00:00-07:00", "second words")
        own = self.speaker(first, 0, person_id=person)
        self.speaker(second, 0, person_id=person)
        self.turn(first, own, 0.0, 4.0)
        self.turn(second, own, 0.0, 4.0)      # names the first recording's speaker
        self.assertEqual(self.found(self.search("kilo lima")), [first])

    def test_a_quoted_word_with_no_letter_or_digit_is_dropped_not_required(self):
        """Row 29: ``"..."`` beside a person emptied the search."""
        person = self.person("Kilo Lima")
        ident = self.recording("2026-11-16T10:00:00-07:00", "their words")
        self.turn(ident, self.speaker(ident, 0, person_id=person), 0.0, 4.0)
        for text in ('kilo lima "..."', 'kilo lima "--" "?"'):
            with self.subTest(text=text):
                result = self.search(text)
                self.assertEqual(self.found(result), [ident])
                self.assertEqual(result["total"]["passages"], 1)


class NoAudioReasonTests(ReadCase):
    """Row 4: SPK-13's ``no_audio`` reason also for a 1.0.0 recording whose audio was never
    kept, while its speakers are not ready; one whose copy failed reads AUD-2's ``not_kept``
    (L09 row 28)."""

    def reason(self, kept_state, speakers_status):
        ident = self.session(speakers_status=speakers_status)
        self.segment(ident, [(0.0, 1.0, "a line")], duration_s=30.0, kept_state=kept_state)
        return query.recording_view(self.conn, ident)["speakers_reason"]

    def test_the_reason_for_each_audio_state_and_speakers_status(self):
        for kept_state, status, reason in (("failed", "failed", "not_kept"), ("failed", None, "not_kept"),
                                           ("legacy", None, "no_audio"), ("legacy", "none", "no_audio"),
                                           ("legacy", "no_audio", "no_audio"), ("failed", "ready", None),
                                           ("legacy", "ready", None), (None, "pending", None),
                                           ("kept", "ready", None), ("expired", "pending", "expired")):
            with self.subTest(kept_state=kept_state, status=status):
                self.assertEqual(self.reason(kept_state, status), reason)


class DurationTests(ReadCase):
    """Row 6: the list and the reader show one duration for a recording."""

    def test_the_list_and_the_reader_agree(self):
        ended = self.session("2026-11-17T09:00:00-07:00", status="ended")
        self.segment(ended, [(0.0, 4.0, "first part")], duration_s=60.0)
        self.segment(ended, status="captured", duration_s=30.0)          # not transcribed yet
        self.segment(ended, status="gated", withheld="junk gate", duration_s=8.0)
        published = self.session("2026-11-17T10:00:00-07:00")
        self.segment(published, [(0.0, 4.0, "a line")], duration_s=20.0)
        self.segment(published, status="failed", duration_s=5.0)
        listed = {r["id"]: r["duration_s"] for day in self.page()["days"]
                  for part in day["parts"].values() for r in part}
        self.assertEqual(listed, {ended: 90.0, published: 25.0})
        for ident in (ended, published):
            with self.subTest(ident=ident):
                self.assertEqual(query.recording_view(self.conn, ident)["duration_s"], listed[ident])


WHITESPACE = [chr(c) for c in range(0x110000) if chr(c).isspace()]


class SmallReaderTests(ReadCase):
    """Row 7, its other three parts."""

    def test_a_line_of_any_whitespace_is_no_speech_before_and_after_indexing(self):
        # The list's fallback trimmed spaces only; the index strips all whitespace (``str.strip``).
        good = self.recording("2026-11-17T09:00:00-07:00", "words")
        blanks = {c: self.recording("2026-11-17T10:00:00-07:00", f"{c}{c}") for c in WHITESPACE}
        self.assertEqual(self.listed(), [good])
        self.assertEqual(sorted(self.listed(show_no_speech=True)), sorted([good, *blanks.values()]))
        while index.index_some(self.conn, 100):
            pass
        self.assertEqual(self.listed(), [good])

    def test_the_calendar_takes_a_null_month_as_this_month(self):
        ctx = services.ServiceContext(conn=lambda: open_db(self.paths.store), paths=lambda: self.paths,
                                      settings=Settings, jobs=None, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=threading.Event())
        handlers = service.handlers(ctx)
        with mock.patch.object(service, "clock", lambda: datetime(2026, 11, 17, 12)):
            self.assertEqual(handlers["library.calendar"]({"month": None})["month"], "2026-11")

    def test_the_read_model_carries_no_topics(self):
        # SUM-4: the front end must not show topics, so the reader is not given them.
        ident = self.recording(review={"summary": "A summary.", "analysis_status": "done", "topics": ["budget"]})
        self.assertEqual(query.recording_view(self.conn, ident)["summary"],
                         {"text": "A summary.", "status": "done", "error": "", "reason": None})


class StaleCountTests(ReadCase):
    def test_a_retried_recording_is_listed_before_the_index_reads_it_again(self):
        """Row 18: the stored line count was read although its key no longer matched."""
        ident = self.session(transcript_path="/out/a.md")
        part = self.segment(ident, status="failed", duration_s=60.0)
        while index.index_some(self.conn, 10):
            pass
        self.assertEqual(self.listed(), [ident])                    # a failed part is always listed
        self.conn.execute("UPDATE segments SET status = 'transcribed', asr_segments = "
                          "'[[0, 4, \"words at last\", \"en\"]]' WHERE id = ?", (part,))
        self.conn.execute("UPDATE sessions SET transcript_sha256 = 'republished', "
                          "updated_at = '2026-11-17T13:00:00-07:00' WHERE id = ?", (ident,))
        self.assertEqual(self.listed(), [ident])                    # before the index step
        index.index_some(self.conn, 10)
        self.assertEqual(self.listed(), [ident])


def nested(depth, kinds, leaf="1"):
    """JSON text ``depth`` levels deep, level n a list or an object by ``kinds[n]``, built as
    text (``json.dumps`` itself recurses), and the depth of objects from the top."""
    opened = "".join("[" if kind == "list" else '{"k": ' for kind in kinds[:depth])
    closed = "".join("]" if kind == "list" else "}" for kind in reversed(kinds[:depth]))
    return opened + leaf + closed


def chain_depth(record) -> int:
    """How deep a record made by ``nested`` reads, walked without recursion."""
    depth, node = 0, record
    while isinstance(node, (list, dict)) and node:
        node, depth = (node[0] if isinstance(node, list) else node["k"]), depth + 1
    return depth


class DeepReviewRecordTests(SearchCase):
    """Fix round 1, P2: a record nested too deep for the decoder raised ``RecursionError`` from
    ``review_record``, inside the SQL function too, so the index, its count and the Deleted
    count failed for every recording. It reads as empty, as every other unreadable record."""

    def test_a_record_too_deep_to_decode_reads_as_empty_beside_healthy_recordings(self):
        from escuchito_core.library import counts
        plain = self.recording("2026-11-17T10:00:00-07:00", "plain words")
        deleted = self.recording("2026-11-17T10:01:00-07:00", "deleted words", review={"deleted": True})
        doomed = self.recording("2026-11-17T10:02:00-07:00", "doomed words")
        deep = self.recording("2026-11-17T10:03:00-07:00", "deep words", review="[" * 100000 + "]" * 100000)
        self.assertEqual(index.pending(self.conn), 4)
        self.assertEqual(index.index_some(self.conn, 10), 4)
        self.set_review(doomed, {"trashed_at": "2026-11-17T11:00:00-07:00"})
        self.assertEqual(index.pending(self.conn), 1)
        self.assertEqual(index.index_some(self.conn, 10), 1)       # the Trash's rows cleared
        self.assertEqual(sorted({h.session_id for h in index.match(self.conn, ["words"])}), [plain, deleted, deep])
        self.assertEqual(counts.deleted_count(self.conn), 1)
        self.assertEqual(sorted(self.listed()), [plain, deep])
        self.assertEqual(self.listed(deleted=True), [deleted])
        self.assertEqual(sorted(self.found(self.search("words"))), [plain, deep])
        self.assertFalse(query.recording_view(self.conn, deep, day_parts=DEFAULT)["deleted"])

    def test_every_generated_record_reads_as_what_it_holds_or_as_empty(self):
        """The sweep: nested lists, objects and mixtures around the recursion limit and far past
        it, strings, numbers and text that is not JSON (pinned seeds). ``review_record`` gives
        the object built, or ``{}`` (a top that is no object, or too deep to decode), and never
        raises; the SQL readers' function gives what ``view_of`` gives for it."""
        import random
        import sys
        query.register_view(self.conn)
        limit = sys.getrecursionlimit()
        cases = ['"text"', '"\\ud800"', "5", "-0", "1e999", "NaN", "null", "true", "", None, "{not json",
                 '{"k": }', "[" * 50, '{"deleted": true' + "}" * 3, '{"trashed_at": "x"}', '{"deleted": 1}']
        for seed in range(8):
            rng = random.Random(seed)
            for depth in [1, 2, 50, 200, *rng.sample(range(limit - 60, limit + 60), 12), limit * 10, limit * 100]:
                kinds = [rng.choice(["list", "dict"]) if seed % 3 == 2 else ("list", "dict")[seed % 3]
                         for _ in range(depth)]
                cases.append((nested(depth, kinds, rng.choice(["1", '"s"', "{}", "[]", "NaN"])), depth, kinds))
        for case in cases:
            text, depth, kinds = case if isinstance(case, tuple) else (case, None, None)
            with self.subTest(record=(text or repr(text))[:40], depth=depth):
                try:
                    record = query.review_record(text)
                    in_sql = self.conn.execute(f"SELECT {query.view_sql('?1')}", (text,)).fetchone()[0]
                except RecursionError as exc:
                    self.fail(f"raised {exc!r}")
                self.assertIsInstance(record, dict)
                self.assertEqual(in_sql, query.view_of(record))
                if depth is None:
                    continue
                if kinds[0] == "list" or depth >= limit * 10:
                    self.assertEqual(record, {})
                elif depth <= 200:
                    self.assertEqual(chain_depth(record), depth)
                else:                                   # around the limit: decoded whole, or empty
                    self.assertIn(chain_depth(record), (0, depth))


class StoredFormTests(SearchCase):
    """Fix round 2, ADV1: a line stored decomposed (NFD) with a mark the index keeps apart (a
    kana's voicing mark) was no longer found by its own text, typed in either form."""

    def test_a_line_stored_in_either_form_is_found_by_its_text_typed_in_either_form(self):
        """A line holding only the first of two words, in either form, is not found."""
        import unicodedata
        for text, typed in [("がっこう", "がっこう"), ("ぎんこう で まつ", '"ぎんこう で まつ"'),
                            ("ばんごはん たべる", "ばんごはん たべる"), ("canción", "canción"),
                            ("pequeño café", '"pequeño café"'),
                            ("brą\u0301sta", "brą\u0301sta"),    # an accent no letter takes, kept in NFC
                            ("ἀγορές", "ἀγορές")]:                    # a breathing mark the index keeps apart
            with self.subTest(text=text):
                self.setUp()
                first = text.split()[0] if " " in text else "words"
                for n, form in enumerate(("NFC", "NFD")):
                    self.recording(f"2026-11-17T09:0{n}:00-07:00", f"other {unicodedata.normalize(form, first)}")
                stored = [self.recording(f"2026-11-17T1{n}:00:00-07:00", f"x {unicodedata.normalize(form, text)} y")
                          for n, form in enumerate(("NFC", "NFD"))]
                self.assertEqual({form: sorted(self.found(self.search(unicodedata.normalize(form, typed))))
                                  for form in ("NFC", "NFD")}, {"NFC": stored, "NFD": stored})

    def test_a_word_ending_in_a_mark_finds_no_word_that_only_starts_with_its_letters(self):
        """The index holds a line composed and the word is read composed, so its last mark
        stays in its letter: "かぎ" finds "かぎ" and "かぎり" in either form and no "かきごおり";
        "мой" no "моим"."""
        import unicodedata
        for word, found, other in [("かぎ", ("かぎ", "かぎり"), "かきごおり"), ("мой", ("мой",), "моим")]:
            with self.subTest(word=word):
                self.setUp()
                stored = [self.recording(f"2026-11-17T1{n}:00:00-07:00", f"x {unicodedata.normalize(form, text)} y")
                          for n, (text, form) in enumerate(itertools.product(found, ("NFC", "NFD")))]
                for n, form in enumerate(("NFC", "NFD")):
                    self.recording(f"2026-11-17T09:0{n}:00-07:00", unicodedata.normalize(form, f"x {other} y"))
                typed = '"' + word + '"'    # bare: test_library_polish_forms
                self.assertEqual({form: sorted(self.found(self.search(unicodedata.normalize(form, typed))))
                                  for form in ("NFC", "NFD")}, {"NFC": stored, "NFD": stored})

    def test_a_word_still_finds_longer_words_in_a_line_stored_in_either_form(self):
        import unicodedata
        stored = [self.recording(f"2026-11-17T1{n}:00:00-07:00", unicodedata.normalize(form, "x がっこうに y"))
                  for n, form in enumerate(("NFC", "NFD"))]
        self.assertEqual({form: sorted(self.found(self.search(unicodedata.normalize(form, "がっこう"))))
                          for form in ("NFC", "NFD")}, {"NFC": stored, "NFD": stored})

    def test_a_word_holding_a_nul_or_a_quote_is_searched_not_refused(self):
        """A NUL would end the FTS query's string, and a lone quote would end its phrase."""
        ident = self.recording("2026-11-17T10:00:00-07:00", 'がっこう x "y"')
        for text in ("がっこう\x00x", '"がっこう\x00x"'):
            self.assertEqual(self.found(self.search(text)), [ident], repr(text))
        while index.index_some(self.conn, 50):
            pass
        self.assertEqual([hit.session_id for hit in index.match(self.conn, ['x "y'])], [ident])

    def test_every_decomposable_kana_in_either_stored_form_by_either_typed_form(self):
        """The gate's 58 cases: each kana of U+3040 to U+30FF with a decomposed form, inside a word."""
        import unicodedata
        kana = "がぎぐげござじずぜぞだぢづでどばぱびぴぶぷべぺぼぽゔゞガギグゲゴザジズゼゾダヂヅデドバパビピブプベペボポヴヷヸヹヺヾ"
        words = [f"の{k}く" for k in kana]
        stored = [self.recording(f"2026-11-17T1{n}:00:00-07:00", *[unicodedata.normalize(form, w) for w in words])
                  for n, form in enumerate(("NFC", "NFD"))]
        while index.index_some(self.conn, 50):
            pass
        for n, word in enumerate(words):
            for form in ("NFC", "NFD"):
                hits = {hit.rowid for hit in index.match(self.conn, [unicodedata.normalize(form, word)])}
                self.assertLessEqual({index.first_rowid(ident) + n for ident in stored}, hits,
                                     f"{word!r} typed {form}")


class OnePieceTests(unittest.TestCase):
    def test_a_line_whose_words_fall_after_the_turn_gives_its_one_piece_the_lines_speaker(self):
        """Row 19: a line from 10.0 to 12.0, one turn of speaker 7 from 10.0 to 11.9, and both
        words' middles after 11.9: the line went to speaker 7 and its one piece to nobody."""
        line_turns = [turns.Turn(7, 10.0, 11.9)]
        words = [(11.9, 12.0, "late"), (11.95, 12.0, "words")]
        self.assertEqual(turns.main_speaker(10.0, 12.0, line_turns), 7)
        self.assertEqual(turns.split(10.0, 12.0, "late words", words, line_turns),
                         [turns.Piece(10.0, 12.0, "late words", 7)])


if __name__ == "__main__":
    unittest.main()

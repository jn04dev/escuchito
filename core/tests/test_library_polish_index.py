"""``library.index`` and the visibility rule's SQL readers: the queued low findings of lane L10
(lane L28, ``DEFERRED - library.md``). Each test names its row; every recording is synthetic."""
import itertools
import json
import sqlite3
import threading
import unicodedata
import unittest
from unittest import mock

from escuchito_core import services
from escuchito_core.db import open_db
from escuchito_core.jobs import JobRunner
from escuchito_core.settings import Settings

from escuchito_core.library import change_mark, counts, days, index, query

from tests._library_store import StoreCase

T0 = "2026-11-17T10:00:00-07:00"
NAN = float("nan")
_ABSENT = object()
VALUES = [_ABSENT, None, "", 0, 0.0, -0.0, False, True, 1, 1.0, 2, "x", " ", "0", "1", [], {}, [0], NAN,
          float("inf"), 10 ** 30]
RAW = ["{not json", "", "[1]", '"text"', "5", "null", "[]", '{"trashed_at": NaN}', '{"deleted": true, "x": NaN}',
       '{"deleted": 1, "trashed_at": Infinity}', '{"deleted": true, "trashed_at": -Infinity}']


def records():
    """Review records as stored text: every pair of the values above for ``trashed_at`` and
    ``deleted`` (Python's ``json.dumps`` writes ``NaN`` and ``Infinity``), and some raw text."""
    for trashed, deleted in itertools.product(VALUES, VALUES):
        record = {"title": "t"}
        if trashed is not _ABSENT:
            record["trashed_at"] = trashed
        if deleted is not _ABSENT:
            record["deleted"] = deleted
        yield json.dumps(record)
    yield from RAW


class IndexCase(StoreCase):
    def recording(self, *texts, status="published", review=None):
        ident = self.session(T0, status=status, review=review)
        self.segment(ident, [(i * 5.0, i * 5.0 + 4.0, t) for i, t in enumerate(texts)], duration_s=60.0)
        return ident

    def fill(self):
        while index.index_some(self.conn, 500):
            pass


class VisibilityRuleTests(IndexCase):
    """Rows 9 and 17: the index's Trash and the Deleted count read a record as ``view_of`` does."""

    def test_every_generated_record_is_read_as_view_of_reads_it(self):
        stored = {self.recording("some words"): value for value in records()}
        self.fill()                                     # indexed before any record moves it
        for ident, value in stored.items():
            self.set_review(ident, value)
        self.fill()
        views = {ident: query.view_of(query.review_record(value)) for ident, value in stored.items()}
        self.assertEqual(set(views.values()), {"trashed", "deleted", "library"})
        for ident, value in stored.items():
            with self.subTest(record=value):
                self.assertEqual(bool(index.indexed_lines(self.conn, ident)), views[ident] != "trashed")
        self.assertEqual(counts.deleted_count(self.conn), sum(v == "deleted" for v in views.values()))


class BadRecordTests(IndexCase):
    def bad(self, asr_segments):
        ident = self.recording("placeholder")
        self.conn.execute("UPDATE segments SET asr_segments = ? WHERE session_id = ?", (asr_segments, ident))
        return ident

    def test_any_error_reading_a_record_costs_that_record_only(self):
        """Row 10: an ``OverflowError`` or ``RecursionError`` rolled back the whole call."""
        good = self.recording("good words")
        huge = self.bad(f'[[{"9" * 400}, 1, "huge time", "en"]]')           # float() of it overflows
        deep = self.bad("[" * 100000 + "]" * 100000)                         # too deep to decode
        with self.assertLogs("escuchito_core.library.index", "WARNING"):
            self.assertEqual(index.index_some(self.conn, 10), 3)
        self.assertEqual(sorted({h.session_id for h in index.match(self.conn, ["words"])}), [good])
        self.assertEqual(index.pending(self.conn), 0)
        for ident in (huge, deep):
            self.assertEqual(index.indexed_lines(self.conn, ident), [])


def refusing(conn, *idents):
    """The store refuses to record these recordings as indexed (a database error, as a full
    disk gives); a temporary trigger, so on this connection only."""
    for ident in idents:
        conn.execute(f"CREATE TEMP TRIGGER refuse_{ident} BEFORE INSERT ON meta WHEN NEW.key = "
                     f"'{index.KEY_PREFIX}{ident}' BEGIN SELECT RAISE(ABORT, 'store failure'); END")
    return conn


class FillJobTests(IndexCase):
    def test_a_fill_that_meets_a_database_error_still_moves_the_change_mark(self):
        """Row 11: the batch was committed but the front end was not told to refresh."""
        good = [self.recording(f"word{i} common") for i in range(3)]
        bad = self.recording("refused words")
        pushes = []
        jobs = JobRunner(lambda name, payload: pushes.append(payload), start=lambda target, name: target())
        ctx = services.ServiceContext(conn=lambda: refusing(open_db(self.paths.store), bad), paths=lambda: self.paths,
                                      settings=Settings, jobs=jobs, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=threading.Event())
        days.refresh(self.conn, Settings().day_parts)     # the days' own first fill moves the mark too
        before = change_mark.current(self.conn)[0]
        with mock.patch.object(index, "FILL_BATCH", 10):
            index.fill_job(ctx)
        self.assertEqual(pushes[-1]["state"], "failed")
        self.assertEqual(sorted({h.session_id for h in index.match(self.conn, ["common"])}), good)
        self.assertNotEqual(change_mark.current(self.conn)[0], before)

    def test_a_store_busy_at_start_still_starts_the_fill(self):
        """Row 30: ``days.refresh`` raised on a busy store and no fill job was started."""
        ident = self.recording("busy words")
        started, pushes = [], []
        jobs = JobRunner(lambda name, payload: pushes.append(payload), start=lambda target, name: started.append(target))

        def conn():
            new = open_db(self.paths.store)
            new.execute("PRAGMA busy_timeout = 0")     # the 30 s wait, run out at once
            return new
        ctx = services.ServiceContext(conn=conn, paths=lambda: self.paths, settings=Settings, jobs=jobs,
                                      push=lambda *a: None, blocked_reason=lambda: None, stop=threading.Event())
        other = open_db(self.paths.store)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        with self.assertLogs("escuchito_core.library.index", "WARNING"):
            index.fill_job(ctx)
        other.execute("ROLLBACK")
        self.assertEqual(len(started), 1)
        started[0]()                                      # the job runs once the store is free
        self.assertEqual(pushes[-1]["result"], {"indexed": 1, "remaining": 0})
        self.assertEqual(sorted({h.session_id for h in index.match(self.conn, ["busy"])}), [ident])


class EndedTransactionTests(IndexCase):
    def test_an_error_that_ends_the_transaction_is_raised_as_itself(self):
        """Row 12: on a full disk SQLite ends the transaction, and the error raised was
        ``no such savepoint``. ``RAISE(ROLLBACK)`` ends it the same way."""
        self.recording("first words")
        refused = self.recording("second words")
        self.conn.execute(f"CREATE TEMP TRIGGER full_disk BEFORE INSERT ON meta WHEN NEW.key = "
                          f"'{index.KEY_PREFIX}{refused}' BEGIN SELECT RAISE(ROLLBACK, 'database or disk is full'); END")
        with self.assertRaisesRegex(sqlite3.Error, "^database or disk is full$"):
            index.index_some(self.conn, 10)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(index.pending(self.conn), 2)      # the whole call is undone


class RefusedRecordingTests(IndexCase):
    def test_recordings_the_store_keeps_refusing_hold_up_no_other(self):
        """Row 14: one spare was read, so two refused recordings held up every other."""
        good = self.recording("older words")
        refused = [self.recording("newer words") for _ in range(3)]    # newest first: tried first
        refusing(self.conn, *refused)
        with self.assertRaisesRegex(sqlite3.Error, "store failure"):
            index.index_some(self.conn, 1)
        self.assertEqual(sorted({h.session_id for h in index.match(self.conn, ["words"])}), [good])
        self.assertEqual(index.pending(self.conn), 3)


def attempts(conn, refused, tried, stop=None):
    """Note in ``tried`` every attempt to record a recording as indexed, and refuse those in
    ``refused`` (a database error, as ``refusing``); ``stop`` is set past 2,000 attempts, so a
    fill that never ends fails its test instead of hanging it."""
    def note(key):
        tried.append(int(key[len(index.KEY_PREFIX):]))
        if stop is not None and len(tried) > 2000:
            stop.set()
        return tried[-1] in refused
    conn.create_function("note_attempt", 1, note)
    conn.execute(f"CREATE TEMP TRIGGER attempt BEFORE INSERT ON meta WHEN NEW.key LIKE '{index.KEY_PREFIX}%' "
                 "AND note_attempt(NEW.key) BEGIN SELECT RAISE(ABORT, 'store failure'); END")
    return conn


class RefusedBacklogTests(IndexCase):
    """Fix round 1, P1: row 14's call read past every refused recording, under the write lock,
    so one call asking for one unit could try the whole library. A call tries at most its
    limit and ``index.SPARE`` units, starting after where the last call stopped."""

    def tick(self, tried):
        """One worker tick's call: (the recordings it tried, what it did or "refused")."""
        before = len(tried)
        try:
            did = index.index_some(self.conn, 1)
        except sqlite3.Error as exc:
            self.assertEqual(str(exc), "store failure")
            did = "refused"
        return tried[before:], did

    def test_a_backlog_of_refused_recordings_is_walked_past_a_spare_at_a_time(self):
        old = self.recording("old words")
        refused = [self.recording("refused words") for _ in range(20)]    # newer: first in the order
        tried = []
        attempts(self.conn, set(refused), tried)
        newest_first = refused[::-1]
        self.assertEqual(self.tick(tried), (newest_first[:9], "refused"))   # its 1 unit and the spare 8
        self.conn.execute("DELETE FROM segments WHERE session_id = ?", (newest_first[8],))
        self.conn.execute("DELETE FROM sessions WHERE id = ?", (newest_first[8],))   # where it stopped: gone
        self.assertEqual(self.tick(tried), (newest_first[9:18], "refused"))
        self.assertEqual(index.match(self.conn, ["old"]), [])
        self.assertEqual(self.tick(tried), (newest_first[18:] + [old], "refused"))   # done, and refused ones
        self.assertEqual([h.session_id for h in index.match(self.conn, ["old"])], [old])

    def test_after_the_last_recording_the_walk_wraps_to_the_trash_then_the_newest(self):
        old = self.recording("old words")
        refused = [self.recording("refused words") for _ in range(20)]
        tried = []
        attempts(self.conn, set(refused), tried)
        for _ in range(3):
            self.tick(tried)                            # as above: ``old`` done on the third
        new = self.recording("new words")
        self.set_review(old, {"trashed_at": "2026-11-17T11:00:00-07:00"})
        self.assertEqual(self.tick(tried), ([old], 1))  # past the end: the Trash first
        self.assertEqual(self.tick(tried), ([new], 1))  # then the newest
        self.assertEqual(self.tick(tried), (refused[::-1][:9], "refused"))
        self.assertEqual(index.match(self.conn, ["old"]), [])
        self.assertEqual([h.session_id for h in index.match(self.conn, ["new"])], [new])

    def fill(self, good, refused, on_push=lambda payload: None):
        """``fill_job`` in batches of 2 (each call tries up to 10) on a store refusing ``refused``:
        (its last push, every attempt). ``good`` are all indexed by its end."""
        tried, pushes, stop = [], [], threading.Event()
        jobs = JobRunner(lambda name, payload: (pushes.append(payload), on_push(payload)),
                         start=lambda target, name: target())
        ctx = services.ServiceContext(conn=lambda: attempts(open_db(self.paths.store), set(refused), tried, stop),
                                      paths=lambda: self.paths, settings=Settings, jobs=jobs, push=lambda *a: None,
                                      blocked_reason=lambda: None, stop=stop)
        with mock.patch.object(index, "FILL_BATCH", 2):
            index.fill_job(ctx)
        self.assertFalse(stop.is_set(), "the fill did not end")
        self.assertEqual(sorted({h.session_id for h in index.match(self.conn, ["good"])}), sorted(good))
        return pushes[-1], tried

    def test_the_fill_ends_after_a_whole_pass_that_does_nothing_with_all_some_and_none_refused(self):
        """A call that does nothing is not the end: 30 refused recordings come first in the
        order, and the good ones after them are still done."""
        good = [self.recording("good words") for _ in range(5)]
        refused = [self.recording("refused words") for _ in range(30)]
        last, tried = self.fill([], refused + good)                         # all refused
        self.assertEqual((last["state"], len(set(tried))), ("failed", 35))
        self.assertLessEqual(len(tried), 35 + 10)       # one whole pass, then one call's worth again
        last, tried = self.fill(good, refused)                              # some refused
        self.assertEqual(last["state"], "failed")
        self.assertIn("store failure", last["error"])
        self.assertEqual(index.pending(self.conn), 30)
        self.assertLessEqual(max(tried.count(r) for r in refused), 3)
        last, _tried = self.fill(good, [])                                  # none refused
        self.assertEqual((last["state"], last["result"]), ("done", {"indexed": 30, "remaining": 0}))
        self.assertEqual(index.pending(self.conn), 0)
        few = [self.recording("refused words") for _ in range(3)]          # fewer than one call reads
        last, tried = self.fill(good, few)
        self.assertEqual((last["state"], tried), ("failed", few[::-1]))    # each tried once

    def test_a_recording_that_changes_during_the_fill_is_done_again_before_it_ends(self):
        """The whole walk that does nothing is counted from the last call that did a unit."""
        good = self.recording("good words")
        refused = [self.recording("refused words") for _ in range(30)]     # first: three calls' worth
        changed = []

        def change(payload):
            if payload["state"] == "running" and not changed:                # once ``good`` is done
                changed.append(good)
                self.conn.execute("UPDATE sessions SET updated_at = '2026-11-18T09:00:00-07:00' WHERE id = ?", (good,))
        last, tried = self.fill([good], refused, on_push=change)
        self.assertEqual((last["state"], tried.count(good)), ("failed", 2))
        self.assertEqual(index.pending(self.conn), 30)


class LineLimitTests(IndexCase):
    def test_a_recording_with_exactly_as_many_lines_as_its_rowid_range_holds_is_indexed(self):
        """Row 22: a recording's rowid range holds ``1 << ROWID_BITS`` lines (``n`` from 0), and
        one with exactly that many was refused. The range is cut to 8 here, as building a
        million lines is not a unit test."""
        with mock.patch.object(index, "_SPAN", 8):
            full = self.recording(*[f"line{n} full" for n in range(8)])
            over = self.recording(*[f"line{n} over" for n in range(9)])
            with self.assertLogs("escuchito_core.library.index", "WARNING") as logs:
                self.assertEqual(index.index_some(self.conn, 10), 2)
            self.assertEqual(len(index.indexed_lines(self.conn, full)), 8)
            self.assertEqual(index.indexed_lines(self.conn, over), [])
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"recording {over} cannot be read", logs.output[0])


DECOMPOSABLE = [chr(c) for c in [*range(0xC0, 0x250), *range(0x370, 0x500), *range(0x1E00, 0x1F00)]
                if unicodedata.normalize("NFD", chr(c)) != chr(c)]


class DecomposedWordTests(IndexCase):
    def nfd(self, text):
        return unicodedata.normalize("NFD", text)

    def test_a_pasted_decomposed_word_finds_what_the_typed_word_finds(self):
        """Row 28: a word in NFD (the accent its own character) was cut at the accent."""
        self.recording(*[f"q{c}q" for c in DECOMPOSABLE], "हिन्दी शब्द", "がっこう")
        index.index_some(self.conn, 1)
        found = 0
        for word in [f"q{c}q" for c in DECOMPOSABLE] + ["हिन्दी", "がっこう"]:
            typed = index.match(self.conn, [word])
            if typed != index.match(self.conn, [self.nfd(word)]):
                self.fail(f"{word!r} ({[hex(ord(c)) for c in self.nfd(word)]}): typed {typed}, "
                          f"pasted {index.match(self.conn, [self.nfd(word)])}")
            found += bool(typed)
        self.assertGreater(found, 500)     # all but a sign or two the tokenizer reads apart from \w


class PartsKeyTests(IndexCase):
    def test_two_sets_of_parts_with_the_same_count_and_id_sums_are_two_keys(self):
        """Row 38: an ``ended`` recording keyed by its parts' count and id sums kept stale lines
        when its failed and transcribed parts swapped with equal sums."""
        ident = self.session(T0, status="ended")
        parts = [self.segment(ident, status="failed", duration_s=10.0) for _ in range(4)]

        def state(transcribed):
            for n, part in enumerate(parts):
                if part in transcribed:
                    self.conn.execute("UPDATE segments SET status = 'transcribed', asr_segments = ? WHERE id = ?",
                                      (json.dumps([[0, 4, f"word{n} said", "en"]]), part))
                else:
                    self.conn.execute("UPDATE segments SET status = 'failed', asr_segments = NULL WHERE id = ?",
                                      (part,))
        state({parts[1], parts[2]})
        self.fill()
        self.assertEqual(len(index.match(self.conn, ["said"])), 2)
        state({parts[0], parts[3]})              # the same count, and the same sums of ids
        self.assertEqual(index.pending(self.conn), 1)
        self.fill()
        self.assertEqual([line.text for line in index.indexed_lines(self.conn, ident)], ["word0 said", "word3 said"])

    def test_a_recording_whose_parts_all_went_back_to_waiting_has_a_key(self):
        ident = self.session(T0, status="ended")
        part = self.segment(ident, [(0, 4, "first words")], duration_s=10.0)
        self.fill()
        self.conn.execute("UPDATE segments SET status = 'captured', asr_segments = NULL WHERE id = ?", (part,))
        self.fill()
        self.assertEqual(index.pending(self.conn), 0)
        self.assertEqual(index.indexed_lines(self.conn, ident), [])


if __name__ == "__main__":
    unittest.main()

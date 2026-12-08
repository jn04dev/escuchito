"""``library.index``: the reconciler's index step and the first fill (LIB-1, LIB-9, MIG-1)."""
import threading
import unittest
from datetime import datetime
from unittest import mock

from escuchito_core import reconciler, services
from escuchito_core.db import open_db
from escuchito_core.jobs import JobRunner
from escuchito_core.library import index
from escuchito_core.settings import Settings

from tests._library_store import StoreCase

T0 = "2026-11-17T10:00:00-07:00"


class IndexCase(StoreCase):
    def ctx(self, settings=None):
        return reconciler.ReconcileContext(
            conn=self.conn, paths=self.paths, settings=settings or Settings(),
            clock=lambda: datetime(2026, 11, 17, 12), first_tick=False, transcription_waiting=False,
            between_units=lambda: None, stop=threading.Event())

    def recording(self, *texts, status="published", review=None, started_at=T0):
        ident = self.session(started_at, status=status, review=review)
        self.segment(ident, [(i * 5.0, i * 5.0 + 4.0, t) for i, t in enumerate(texts)], duration_s=60.0)
        return ident

    def found(self, *words):
        return sorted({hit.session_id for hit in index.match(self.conn, list(words))})


class StepTests(IndexCase):
    def test_indexes_a_published_recording_so_its_words_are_found(self):
        ident = self.recording("the revisión of the contracts", "nothing else here")
        self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(self.found("revision"), [ident])     # accents ignored
        self.assertEqual(self.found("contract"), [ident])     # a word's prefix
        self.assertEqual(self.found("REVISIÓN", "contracts"), [ident])
        self.assertEqual(self.found("revision", "nothing"), [])   # every word on one line
        self.assertEqual(self.found("zebra"), [])

    def test_one_recording_per_call_until_none_is_left(self):
        first, second = self.recording("alpha words"), self.recording("bravo words")
        self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(index.reconcile_step(self.ctx()), 0)
        self.assertEqual(self.found("words"), [first, second])
        self.assertFalse(self.conn.in_transaction)

    def test_a_recording_not_yet_published_waits_for_its_first_transcribed_part(self):
        ident = self.session(T0, status="ended")
        self.segment(ident, status="failed", duration_s=60.0)
        part = self.segment(ident, status="captured", duration_s=60.0)
        self.assertEqual(index.reconcile_step(self.ctx()), 0)
        self.conn.execute("UPDATE segments SET status = 'transcribed', asr_segments = "
                          "'[[0, 4, \"pending words\", \"en\"]]' WHERE id = ?", (part,))
        self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(self.found("pending"), [ident])

    def test_a_trashed_recording_loses_its_rows_and_a_deleted_one_keeps_them(self):
        trashed, deleted = self.recording("shared word"), self.recording("shared word")
        while index.reconcile_step(self.ctx()):
            pass
        self.set_review(trashed, {"deleted": True, "trashed_at": T0})
        self.set_review(deleted, {"deleted": True})
        self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(index.reconcile_step(self.ctx()), 0)
        self.assertEqual(self.found("shared"), [deleted])

    def test_a_republished_recording_is_indexed_again(self):
        ident = self.recording("first take")
        index.reconcile_step(self.ctx())
        self.conn.execute("UPDATE segments SET asr_segments = '[[0, 4, \"second take\", \"en\"]]' WHERE session_id = ?", (ident,))
        self.assertEqual(index.reconcile_step(self.ctx()), 0)   # not republished yet
        self.conn.execute("UPDATE sessions SET updated_at = '2026-11-17T11:00:00-07:00' WHERE id = ?", (ident,))
        self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(self.found("second"), [ident])
        self.assertEqual(self.found("first"), [])

    def test_only_speech_lines_are_indexed_on_the_session_clock(self):
        ident = self.session(T0)
        self.segment(ident, [(1.0, 3.0, "opening words"), (4.0, 5.0, "   ")], duration_s=30.0)
        self.segment(ident, status="failed", duration_s=20.0)
        self.segment(ident, status="gated", withheld="junk")
        self.segment(ident, [(2.0, 6.0, "closing words")], duration_s=10.0)
        index.reconcile_step(self.ctx())
        lines = index.session_lines(self.conn, ident)
        self.assertEqual([(l.text, l.start_s, l.end_s) for l in lines],
                         [("opening words", 1.0, 3.0), ("closing words", 52.0, 56.0)])
        self.assertEqual(self.found("transcription"), [])   # no notice row is indexed
        self.assertEqual(index.indexed_lines(self.conn, ident), lines)
        hit = index.match(self.conn, ["closing"])[0]
        self.assertEqual(index.lines_around(self.conn, hit.rowid), lines)

    def test_the_step_fills_the_recordings_logical_day_under_the_stored_parts(self):
        from escuchito_core.library import days
        days.refresh(self.conn, Settings().day_parts)
        ident = self.recording("late words", started_at="2026-11-18T01:30:00-07:00")
        index.reconcile_step(self.ctx())
        self.assertEqual(self.conn.execute("SELECT logical_day FROM sessions WHERE id = ?", (ident,)).fetchone()[0],
                         "2026-11-17")

    def test_an_idle_step_takes_no_write_lock(self):
        self.recording("already indexed")
        index.reconcile_step(self.ctx())
        other = open_db(self.paths.store)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")          # the supervisor writing, say
        self.addCleanup(lambda: other.in_transaction and other.execute("ROLLBACK"))
        self.conn.execute("PRAGMA busy_timeout = 50")
        self.assertEqual(index.reconcile_step(self.ctx()), 0)

    def test_a_recording_that_cannot_be_read_does_not_hold_up_the_others(self):
        good = self.recording("good words")
        bad = self.recording("bad words")
        self.conn.execute("UPDATE segments SET asr_segments = '[[0, 1' WHERE session_id = ?", (bad,))
        with self.assertLogs("escuchito_core.library.index", "WARNING"):
            self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(index.reconcile_step(self.ctx()), 0)    # not tried again until it changes
        self.assertEqual(self.found("words"), [good])
        self.conn.execute("UPDATE segments SET asr_segments = '[[0, 1, \"mended words\", \"en\"]]' "
                          "WHERE session_id = ?", (bad,))
        self.conn.execute("UPDATE sessions SET updated_at = '2026-11-17T11:00:00-07:00' WHERE id = ?", (bad,))
        self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(self.found("mended"), [bad])

    def test_a_republished_recording_that_cannot_be_read_loses_its_old_lines(self):
        ident = self.recording("alpha words")
        index.reconcile_step(self.ctx())
        self.conn.execute("UPDATE segments SET asr_segments = '[[0, 1' WHERE session_id = ?", (ident,))
        self.conn.execute("UPDATE sessions SET updated_at = '2026-11-17T11:00:00-07:00' WHERE id = ?", (ident,))
        with self.assertLogs("escuchito_core.library.index", "WARNING"):
            self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual(self.found("alpha"), [])    # no line search shows is gone from the transcript
        self.assertEqual(index.reconcile_step(self.ctx()), 0)    # not tried again until it changes

    def test_a_trash_clear_the_store_refuses_holds_up_no_other_recording(self):
        trashed = self.recording("old words")
        index.reconcile_step(self.ctx())
        self.set_review(trashed, {"deleted": True, "trashed_at": T0})
        # The store refuses to record the clear: a database error that leaves the transaction
        # open (a full disk ends it instead: test_library_polish_index, L10 row 12).
        self.conn.execute(
            "CREATE TEMP TRIGGER refuse_clear BEFORE INSERT ON meta WHEN NEW.key = ? || ? "
            "AND json_extract(NEW.value, '$.key') = 'trashed' BEGIN SELECT RAISE(ABORT, 'store failure'); END"
            .replace("? || ?", f"'{index.KEY_PREFIX}{trashed}'"))
        fresh = self.recording("fresh words")
        with self.assertLogs("escuchito_core", "WARNING") as logs:
            reconciler.Reconciler(self.conn, self.paths, settings=Settings()).tick()
        self.assertEqual(self.found("fresh"), [fresh])                    # the next recording is indexed
        self.assertTrue(any("reconciler step index failed" in line and "store failure" in line
                            for line in logs.output))                     # the error reaches the tick
        self.assertEqual(index.pending(self.conn), 1)                     # the clear is not marked done
        self.conn.execute("DROP TRIGGER refuse_clear")                   # the store recovers
        self.assertEqual(index.reconcile_step(self.ctx()), 1)
        self.assertEqual((self.found("old"), index.pending(self.conn)), ([], 0))

    def test_the_reconciler_runs_the_step(self):
        ident = self.recording("through the reconciler")
        done = reconciler.Reconciler(self.conn, self.paths, settings=Settings()).tick()
        self.assertEqual(done["index"], 1)
        self.assertEqual(self.found("reconciler"), [ident])


class FillJobTests(IndexCase):
    def service_ctx(self, pushes, stop=None):
        def conn():
            from escuchito_core.db import open_db
            return open_db(self.paths.store)
        jobs = JobRunner(lambda name, payload: pushes.append((name, payload)), start=lambda target, name: target())
        return services.ServiceContext(conn=conn, paths=lambda: self.paths, settings=Settings, jobs=jobs,
                                       push=lambda *a: None, blocked_reason=lambda: None,
                                       stop=stop or threading.Event())

    def test_builds_the_whole_index_and_every_day_reporting_progress(self):
        idents = [self.recording(f"word{i} common") for i in range(7)]
        pushes = []
        with mock.patch.object(index, "FILL_BATCH", 3):
            index.fill_job(self.service_ctx(pushes))
        self.assertEqual(self.found("common"), idents)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sessions WHERE logical_day IS NULL").fetchone()[0], 0)
        states = [p["state"] for name, p in pushes if name == "job_progress"]
        self.assertEqual(states[-1], "done")
        self.assertIn("running", states)
        self.assertEqual(pushes[-1][1]["result"], {"indexed": 7, "remaining": 0})

    def test_a_stopped_fill_resumes_where_it_stopped(self):
        idents = [self.recording(f"word{i} common") for i in range(5)]
        stop = threading.Event()
        pushes = []

        def stop_after_first_batch(name, payload):
            pushes.append(payload)
            if payload["state"] == "running":
                stop.set()
        ctx = self.service_ctx([], stop)
        ctx.jobs._push = stop_after_first_batch
        with mock.patch.object(index, "FILL_BATCH", 2):
            index.fill_job(ctx)
        self.assertEqual(len(self.found("common")), 2)
        self.assertEqual(pushes[-1]["result"], {"indexed": 2, "remaining": 3})
        with mock.patch.object(index, "FILL_BATCH", 2):
            index.fill_job(self.service_ctx([]))
        self.assertEqual(self.found("common"), idents)

    def test_nothing_to_fill_starts_no_job(self):
        pushes = []
        index.fill_job(self.service_ctx(pushes))
        self.assertEqual(pushes, [])


if __name__ == "__main__":
    unittest.main()

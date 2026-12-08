"""``library.counts`` (the Deleted count of ``status``) and ``library.change_mark``."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from escuchito_core import review, summary_loop
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.library import change_mark, counts
from escuchito_core.settings import Settings

NOW = "2026-11-19T12:00:00+00:00"


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = Paths(home=Path(tmp.name) / "home", transcripts_dir=Path(tmp.name) / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)

    def session(self, status="published", meta=None, updated=NOW):
        n = self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        ident = self.conn.execute(
            "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            (f"s{n}", "live", status, NOW, NOW, updated)).lastrowid
        if meta is not None:
            value = meta if isinstance(meta, str) else json.dumps(meta)
            self.conn.execute("INSERT INTO meta(key,value) VALUES (?,?)", (f"review.{ident}", value))
        return ident


class DeletedCountTests(StoreCase):
    def test_counts_deleted_listed_recordings_that_are_not_in_the_trash(self):
        counted = [self.session("published", {"deleted": True}),
                   self.session("failed", {"deleted": True, "deleted_at": NOW}),
                   self.session("ended", {"deleted": True, "trash_plan": {"files": []}})]
        for status, meta in (("published", {"deleted": False}),            # restored
                             ("published", None),                          # never reviewed
                             ("published", {}),
                             ("published", {"deleted": True, "trashed_at": NOW}),  # in the Trash
                             ("open", {"deleted": True}),                  # still recording
                             ("void", {"deleted": True}),
                             ("published", "{not json")):                  # unreadable record
            self.session(status, meta)
        self.assertEqual(len(counted), 3)
        self.assertEqual(counts.deleted_count(self.conn), 3)

    def test_empty_store(self):
        self.assertEqual(counts.deleted_count(self.conn), 0)


class ChangeMarkTests(StoreCase):
    def test_a_bump_moves_the_mark(self):
        watcher = change_mark.Watcher()
        self.assertFalse(watcher.changed(self.conn))   # the first look sets the baseline
        change_mark.bump(self.conn)
        self.assertTrue(watcher.changed(self.conn))
        self.assertFalse(watcher.changed(self.conn))
        change_mark.bump(self.conn)
        change_mark.bump(self.conn)
        self.assertTrue(watcher.changed(self.conn))

    def test_changes_made_by_frozen_code_move_the_mark(self):
        ident = self.session("ended")
        watcher = change_mark.Watcher()
        watcher.changed(self.conn)
        steps = [
            ("a new recording", lambda: self.session("ended")),
            ("published", lambda: self.conn.execute(
                "UPDATE sessions SET status='published' WHERE id=?", (ident,))),
            ("renamed", lambda: self.conn.execute(
                "UPDATE sessions SET user_title='t', updated_at='2026-11-19T13:00:00+00:00' WHERE id=?", (ident,))),
            ("touched in the other time format", lambda: self.conn.execute(
                "UPDATE sessions SET updated_at='2026-11-19 21:00:00' WHERE id=?", (ident,))),
            ("moved to the Trash", lambda: self.conn.execute(
                "INSERT INTO meta(key,value) VALUES (?,?)", (f"review.{ident}", json.dumps({"trashed_at": NOW})))),
        ]
        for name, change in steps:
            with self.subTest(name):
                change()
                self.assertTrue(watcher.changed(self.conn))

    def test_writes_outside_the_library_do_not_move_it(self):
        ident = self.session("published")
        watcher = change_mark.Watcher()
        watcher.changed(self.conn)
        self.conn.execute("INSERT INTO meta(key,value) VALUES ('standby.battery','40')")
        self.conn.execute("INSERT INTO events(kind,payload,created_at) VALUES ('x',NULL,?)", (NOW,))
        self.conn.execute("INSERT INTO segments(session_id,seq,source,status,started_at,start_reason) VALUES (?,1,'mic','captured',?,'user_start')",
                          (ident, NOW))
        self.assertFalse(watcher.changed(self.conn))

    def test_review_update_bumps_it_in_the_same_write(self):
        ident = self.session("published")
        watcher = change_mark.Watcher()
        watcher.changed(self.conn)
        review.update(self.conn, ident, {"deleted": True})
        self.assertTrue(watcher.changed(self.conn))
        review.update(self.conn, ident, {"analysis_status": "error"})
        review.update(self.conn, ident, {"analysis_status": "ready"})   # same length: the bump finds it
        self.assertTrue(watcher.changed(self.conn))

    def test_an_equal_length_rewrite_of_a_review_record_moves_the_mark(self):
        # C4: the Trash writes review records directly, without the bump.
        ident = self.session("published", {"title": "aaaa", "trashed_at": None})
        watcher = change_mark.Watcher()
        watcher.changed(self.conn)
        self.conn.execute("UPDATE meta SET value=? WHERE key=?",
                          (json.dumps({"title": "bbbb", "trashed_at": None}), f"review.{ident}"))
        self.assertTrue(watcher.changed(self.conn))

    def test_a_rename_beneath_a_newer_updated_at_moves_the_mark(self):
        # C4: one session's clock ran ahead; a rename stamped with today's time is still seen.
        self.session("published", updated="2031-01-01T00:00:00+00:00")
        ident = self.session("published")
        watcher = change_mark.Watcher()
        watcher.changed(self.conn)
        self.conn.execute("UPDATE sessions SET user_title='Renamed', title_source='rename', "
                          "updated_at='2026-11-19T13:00:00+00:00' WHERE id=?", (ident,))
        self.assertTrue(watcher.changed(self.conn))


class SummaryCompletionTests(StoreCase):
    def test_an_equal_length_summary_replacement_moves_the_mark(self):
        # C4: a retried summary whose record keeps its length ("analyzing" to "ready" takes
        # four characters; the new title and summary add four). The completion bumps the mark.
        self.paths.transcripts_dir.mkdir(parents=True, exist_ok=True)
        path = self.paths.transcripts_dir / "conversation.md"
        path.write_text("Speaker 1: a synthetic line about a repair estimate.\n", encoding="utf-8")
        ident = self.session("published", {"title": "Old", "summary": "Old one", "topics": [],
                                           "participants": [], "analysis_status": "pending"})
        self.conn.execute("UPDATE sessions SET transcript_path=? WHERE id=?", (str(path), ident))
        key = f"review.{ident}"
        watcher, seen = change_mark.Watcher(), {}

        def analyze(text, language, **_):  # runs after the loop's "analyzing" write
            watcher.changed(self.conn)
            seen["mark"] = change_mark.current(self.conn)[0]
            seen["size"] = len(self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0])
            return {"analysis_status": "ready", "analysis_error": "", "title": "New12",
                    "summary": "New one!!", "topics": [], "participants": []}
        stop = mock.Mock()
        stop.wait.side_effect = [False, True]
        ctx = SimpleNamespace(stop=stop, settings=lambda: Settings(consent_accepted=True),
                              conn=lambda: open_db(self.paths.store), paths=lambda: self.paths)
        with mock.patch.object(review, "analyze", side_effect=analyze):
            summary_loop.run(ctx)
        record = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0]
        self.assertEqual((json.loads(record)["analysis_status"], len(record)), ("ready", seen["size"]))
        self.assertTrue(watcher.changed(self.conn))
        self.assertGreater(int(change_mark.current(self.conn)[0]), int(seen["mark"]))


if __name__ == "__main__":
    unittest.main()

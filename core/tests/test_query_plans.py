"""Every lookup of one recording's segments uses the recording's index, not the claim index.

SQLite, with no statistics to go by, prefers ``idx_segments_claim`` (``status`` first) for
``session_id = ? AND status = 'transcribed'``: it then walks every transcribed segment in
the library for each recording. At 3,000 recordings that made the voiceprint step's search
13 s where the recording's own index takes 23 ms. The queries write ``+status`` to rule the
claim index out; this runs them for real, traces the SQL and checks each plan, so a query
that loses its hint, or a new one without it, fails here rather than in a large library.
"""
from __future__ import annotations

import re
import unittest
from types import SimpleNamespace
from unittest import mock

from escuchito_core import worker
from escuchito_core.app_service import AppService
from escuchito_core.db import open_db
from escuchito_core.library import query
from escuchito_core.speakers import store as speaker_store
from escuchito_core.speakers import voice_job

from tests._voices_fakes import VoicesTestCase

_ONE_RECORDING = re.compile(r"session_id\s*=\s*(\?|\d+|\w+\.id)")


def bad_plans(conn, statements) -> list:
    """The traced statements that look up one recording's segments by the claim index."""
    bad = []
    for sql in statements:
        if not re.match(r"\s*(SELECT|WITH)\b", sql, re.I) or not _ONE_RECORDING.search(sql):
            continue
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        if any("idx_segments_claim" in step for step in plan):
            bad.append((sql, plan))
    return bad


class QueryPlanTests(VoicesTestCase):
    def setUp(self):
        super().setUp()
        self.switch(True)
        self.sid, self.ids = self.labelled([[(0, 6)], [(6, 12)]], kept=False)
        person = self.call("speakers.name", {"speaker_id": self.ids[0], "name": "Ana"})
        self.assertTrue(person)
        self.stored_print(self.speaker(self.ids[0])["person_id"], self.ids[0])

    def traced(self, work) -> list:
        """The SQL ``work()`` runs on ``self.conn``."""
        seen: list = []
        self.conn.set_trace_callback(seen.append)
        try:
            work()
        finally:
            self.conn.set_trace_callback(None)
        return seen

    def assertPlans(self, work, *, holds):
        seen = self.traced(work)
        self.assertTrue(any(holds in sql for sql in seen), f"{holds!r} did not run")
        self.assertEqual(bad_plans(self.conn, seen), [])

    def test_the_check_sees_a_lookup_without_the_hint(self):
        bare = "SELECT 1 FROM segments WHERE session_id = 1 AND status = 'transcribed'"
        self.assertEqual(len(bad_plans(self.conn, [bare])), 1)
        self.assertEqual(bad_plans(self.conn, [bare.replace("status", "+status")]), [])

    def test_the_voiceprint_steps_search(self):
        self.labelled([[(0, 40)]], kept=True)   # a voice to hear, so its audio is looked for
        self.assertPlans(lambda: voice_job._next_unit(self.conn), holds="IS NOT 'kept'")

    def test_the_speaker_steps_queue_and_decision(self):
        self.conn.execute("UPDATE sessions SET speakers_status = 'pending' WHERE id = ?", (self.sid,))
        self.assertPlans(lambda: speaker_store.next_pending(self.conn), holds="kept_audio_state IS NULL")
        self.conn.execute("UPDATE sessions SET speakers_status = NULL WHERE id = ?", (self.sid,))
        self.assertPlans(lambda: speaker_store.decide(self.conn), holds="FROM segments")

    def test_the_library_page(self):
        self.assertPlans(lambda: query.facts(self.conn), holds="EXISTS")

    def test_the_publish_search(self):
        me = SimpleNamespace(conn=self.conn, publish_enabled=True)
        self.assertPlans(lambda: worker.WorkerCoordinator._publish_ready(me), holds="status='ended'")

    def test_the_status_push(self):
        app = AppService(home=self.paths.home, transcripts_dir=self.root / "out")
        seen: list = []
        conn = open_db(self.paths.store)
        conn.set_trace_callback(seen.append)
        with mock.patch.object(app, "_conn", lambda: conn):   # _snapshot closes it
            app._snapshot()
        self.assertTrue(any("NOT EXISTS" in sql for sql in seen))
        self.assertEqual(bad_plans(self.conn, seen), [])


if __name__ == "__main__":
    unittest.main()

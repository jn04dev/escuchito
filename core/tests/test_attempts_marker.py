"""PD-4's deliberate-stop marker in ``asr.attempts`` (ENG-7, SPK-1; plan 6.2), filled by lane L04.

Before the app stops the worker on purpose it writes the marker; a reclaim at the next
worker start counts nothing while it is there; the worker's first reconciler pass clears
it. These tests drive the four functions of the seam on a real store in a scratch home.
"""
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from escuchito_core import config
from escuchito_core import real_home_guard as guard
from escuchito_core.asr import attempts
from escuchito_core.config import Paths
from escuchito_core.db import open_db
from tests.test_real_home_gate_inputs import GateInputCase

NOW = "2026-11-20T12:00:00+00:00"


def files(root: Path) -> set:
    return {str(p.relative_to(root)) for p in root.rglob("*") if not p.is_dir()}


class MarkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = Paths(home=root / "home", transcripts_dir=root / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        self.session = self.conn.execute(
            "INSERT INTO sessions(uuid,kind,status,started_at,created_at,updated_at) "
            "VALUES ('s-1','live','ended',?,?,?)", (NOW, NOW, NOW)).lastrowid
        self.segment = self.conn.execute(
            "INSERT INTO segments(session_id,seq,source,status,started_at,start_reason) "
            "VALUES (?,0,'mic','transcribing',?,'user_start')", (self.session, NOW)).lastrowid

    def counts(self):
        return (self.conn.execute("SELECT asr_attempts FROM segments WHERE id=?", (self.segment,)).fetchone()[0],
                self.conn.execute("SELECT speaker_attempts FROM sessions WHERE id=?", (self.session,)).fetchone()[0])

    def test_a_reclaim_after_a_deliberate_stop_counts_nothing_for_either_kind(self):
        attempts.mark_deliberate_stop(self.paths)
        self.assertEqual(attempts.count_reclaim(self.conn, "segment", self.segment, self.paths), "not_counted")
        self.assertEqual(attempts.count_reclaim(self.conn, "speakers", self.session, self.paths), "not_counted")
        self.assertEqual(self.counts(), (0, 0))

    def test_once_cleared_a_reclaim_counts_again(self):
        attempts.mark_deliberate_stop(self.paths)
        attempts.clear_stop_marker(self.paths)
        self.assertEqual(attempts.count_reclaim(self.conn, "segment", self.segment, self.paths), "requeued")
        self.assertEqual(attempts.count_reclaim(self.conn, "speakers", self.session, self.paths), "requeued")
        self.assertEqual(self.counts(), (1, 1))

    def test_without_paths_the_marker_is_found_from_the_store_s_own_file(self):
        # reclaim_transcribing gets only the connection and the lock from the frozen startup.py.
        attempts.mark_deliberate_stop(self.paths)
        self.assertEqual(attempts.count_reclaim(self.conn, "segment", self.segment, None), "not_counted")
        attempts.clear_stop_marker(self.paths)
        self.assertEqual(attempts.count_reclaim(self.conn, "segment", self.segment, None), "requeued")

    def test_the_marker_is_one_file_beside_the_role_locks(self):
        before = files(self.paths.home)
        attempts.mark_deliberate_stop(self.paths)
        attempts.mark_deliberate_stop(self.paths)
        added = files(self.paths.home) - before
        self.assertEqual(added, {str(Path("locks") / attempts.STOP_MARKER)})
        attempts.clear_stop_marker(self.paths)
        attempts.clear_stop_marker(self.paths)   # clearing an absent marker is not an error
        self.assertEqual(files(self.paths.home), before)

    def test_a_marker_written_while_the_worker_runs_is_not_cleared_by_the_counting(self):
        # Counting only reads it: the app may stop the worker again before the first pass clears it.
        attempts.mark_deliberate_stop(self.paths)
        attempts.count_reclaim(self.conn, "segment", self.segment, self.paths)
        self.assertTrue((self.paths.locks_dir / attempts.STOP_MARKER).exists())


class MarkerRealHomeTests(GateInputCase):
    """PD-5: the marker is a new write into the home, so it is checked like the lock files."""

    def test_a_link_at_the_marker_into_the_protected_home_is_refused_before_the_write(self):
        paths = config.load()
        paths.ensure_dirs()
        target = self.default_home / "locks" / "synthetic.lock"
        target.parent.mkdir(exist_ok=True)
        link = paths.locks_dir / attempts.STOP_MARKER
        link.symlink_to(target)
        self.addCleanup(lambda: link.unlink() if os.path.lexists(link) else None)
        with self.assertRaises(guard.RealHomeRefused):
            attempts.mark_deliberate_stop(paths)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()

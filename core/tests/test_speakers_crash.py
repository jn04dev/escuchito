"""SAT-13's counting at the core: a process running a speaker job is killed (SIGKILL, no
clean-up of any kind) in the middle of it, twice. At each next start the step counts the
cut-short job: ``speaker_attempts`` reads 1 after the first kill and the job is queued
again; after the second it ends ``failed``. The decoded audio the dead process left is
removed at each start. (Restarting the worker itself is lane L04's.)
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from escuchito_core.config import Paths
from escuchito_core.db import open_db
from escuchito_core.speakers import job

from tests._speakers_fakes import Store, ToneModels, context

CORE = Path(__file__).resolve().parents[1]


def child(home: str, out: str, flag: str) -> None:
    """Run one speaker step whose labelling blocks until the process is killed."""
    paths = Paths(home=Path(home), transcripts_dir=Path(out))
    conn = open_db(paths.store)

    def block(pcm):
        Path(flag).write_text("labelling")
        while True:
            time.sleep(1)

    job.MODELS = ToneModels(on_diarize=block)
    job.reconcile_step(context(conn, paths))


class KillDuringAJobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = Paths(home=self.root / "home", transcripts_dir=self.root / "out")
        self.paths.ensure_dirs()
        self.conn = open_db(self.paths.store)
        self.addCleanup(self.conn.close)
        (self.root / "work").mkdir()
        self.store = Store(self.conn, self.paths, self.root / "work")

    def kill_during_the_job(self, n):
        flag = self.root / f"labelling-{n}"
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; from tests.test_speakers_crash import child; child(*sys.argv[1:])",
             str(self.paths.home), str(self.paths.transcripts_dir), str(flag)],
            cwd=CORE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.monotonic() + 120
        while not flag.exists():
            if proc.poll() is not None:
                self.fail(f"the child stopped before labelling: {proc.stderr.read().decode()[-2000:]}")
            if time.monotonic() > deadline:
                self.fail("the child never reached the labelling")
            time.sleep(0.05)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
        proc.stderr.close()
        self.assertEqual(proc.returncode, -signal.SIGKILL)

    def start_up(self):
        models = ToneModels()
        job.MODELS, saved = models, job.MODELS
        try:
            with self.assertLogs("escuchito_core.speakers.store", "WARNING"):
                job.reconcile_step(context(self.conn, self.paths, first_tick=True))
        finally:
            job.MODELS = saved

    def status(self, sid):
        return self.store.status(sid)

    def test_two_kills_during_one_job_count_one_then_fail_it(self):
        sid = self.store.recording([(60.0, [(0, 20, 0), (21, 38, 1)])])
        self.kill_during_the_job(1)
        self.assertEqual(self.status(sid), ("running", 0))
        self.assertTrue((self.paths.home / job.TEMP_DIR).exists())   # the dead job's audio
        self.start_up()
        self.assertEqual(self.status(sid), ("pending", 1))
        self.assertFalse((self.paths.home / job.TEMP_DIR).exists())

        self.kill_during_the_job(2)
        self.assertEqual(self.status(sid), ("running", 1))
        self.start_up()
        self.assertEqual(self.status(sid), ("failed", 2))
        self.assertFalse((self.paths.home / job.TEMP_DIR).exists())
        self.assertEqual(self.store.speakers(sid), [])


if __name__ == "__main__":
    unittest.main()

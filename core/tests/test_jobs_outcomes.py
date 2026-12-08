"""``jobs``: a job's last push says what the job did.

A cancel that comes after the job's last look at ``cancelled`` cannot stop it: the job
finished its work, so its push is ``done`` with its result, not ``cancelled``. A job whose
thread cannot be started is forgotten and reported ``failed``, so nothing waits on it.
"""
import threading
import unittest

from escuchito_core import jobs
from tests.test_jobs import Pushes


class JobOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.pushes = Pushes()
        self.runner = jobs.JobRunner(self.pushes)

    def test_a_cancel_after_the_job_s_last_look_reports_done_with_the_result(self):
        looked, finish = threading.Event(), threading.Event()

        def work(job):
            stopped = job.cancelled.is_set()   # its last look: not cancelled yet
            looked.set()
            finish.wait(5)                     # the rest of its work, which reads no flag
            return {"installed": not stopped}
        job_id = self.runner.submit("models.download", work)
        self.assertTrue(looked.wait(5))
        self.assertTrue(self.runner.cancel(job_id))   # the job is still running
        finish.set()
        final = self.pushes.wait_for("done")[-1]
        self.assertEqual((final["job_id"], final["result"]), (job_id, {"installed": True}))
        self.assertNotIn("cancelled", [p["state"] for _n, p in self.pushes.items])

    def test_a_job_that_reads_the_cancel_and_stops_reports_cancelled(self):
        for read in ("is_set", "wait"):
            running = threading.Event()

            def work(job, read=read):
                running.set()
                if read == "wait":
                    job.cancelled.wait(10)
                else:
                    while not job.cancelled.is_set():
                        job.cancelled.wait(0.01)
                return {"done": 0}
            with self.subTest(read=read):
                self.pushes.items.clear()
                job_id = self.runner.submit("library.fill", work)
                self.assertTrue(running.wait(5))
                self.assertTrue(self.runner.cancel(job_id))
                final = self.pushes.wait_for("cancelled")[-1]
                self.assertEqual(final["job_id"], job_id)
                self.assertNotIn("done", [p["state"] for _n, p in self.pushes.items])

    def test_a_job_whose_thread_cannot_start_is_forgotten_and_reported_failed(self):
        def start(target, name):
            raise RuntimeError("can't start new thread")
        runner = jobs.JobRunner(self.pushes, start=start)
        with self.assertRaises(RuntimeError):
            runner.submit("export", lambda job: None)
        self.assertEqual(runner._running, {})
        self.assertFalse(runner.cancel(1))
        final = self.pushes.wait_for("failed", timeout=0.1)[-1]
        self.assertEqual((final["job_id"], final["kind"]), (1, "export"))
        self.assertIn("can't start new thread", final["error"])


if __name__ == "__main__":
    unittest.main()

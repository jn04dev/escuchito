"""``jobs``: long calls run off the RPC read loop and report through ``job_progress``."""
import threading
import time
import unittest

from escuchito_core import jobs


class Pushes:
    def __init__(self):
        self.items, self.cond = [], threading.Condition()

    def __call__(self, name, payload):
        with self.cond:
            self.items.append((name, payload))
            self.cond.notify_all()

    def wait_for(self, state, timeout=5.0):
        deadline = time.monotonic() + timeout
        with self.cond:
            while not any(p["state"] == state for _n, p in self.items):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"no {state} push in {self.items}")
                self.cond.wait(left)
        return [p for _n, p in self.items]


class JobRunnerTests(unittest.TestCase):
    def setUp(self):
        self.pushes = Pushes()
        self.runner = jobs.JobRunner(self.pushes)

    def joined_runner(self, push):
        """A runner whose job threads the test can join, so a job's last log line
        lands inside the test that expects it."""
        threads = []

        def start(target, name):
            threads.append(threading.Thread(target=target, name=name, daemon=True))
            threads[-1].start()
        return jobs.JobRunner(push, start=start), threads

    def test_submit_returns_at_once_and_reports_progress_then_the_result(self):
        release = threading.Event()

        def work(job):
            job.progress(done=1, total=2)
            release.wait(5)
            return {"written": 2}
        started = time.monotonic()
        job_id = self.runner.submit("export", work)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIsInstance(job_id, int)
        self.pushes.wait_for("running")
        release.set()
        payloads = self.pushes.wait_for("done")
        self.assertTrue(all(name == "job_progress" for name, _p in self.pushes.items))
        self.assertTrue(all(p["job_id"] == job_id and p["kind"] == "export" for p in payloads))
        self.assertEqual([p["state"] for p in payloads], ["running", "done"])
        self.assertEqual(payloads[0]["progress"], {"done": 1, "total": 2})
        self.assertEqual(payloads[1]["result"], {"written": 2})

    def test_a_raising_job_reports_failed_with_the_error(self):
        def work(job):
            raise OSError("disk full")
        with self.assertLogs("escuchito_core.jobs", "WARNING"):
            job_id = self.runner.submit("export", work)
            final = self.pushes.wait_for("failed")[-1]
        self.assertEqual(final["job_id"], job_id)
        self.assertIn("disk full", final["error"])

    def test_cancel_sets_the_flag_the_job_reads_and_reports_cancelled(self):
        running = threading.Event()

        def work(job):
            running.set()
            job.cancelled.wait(10)
            return None
        job_id = self.runner.submit("models.download", work)
        self.assertTrue(running.wait(5))
        self.assertTrue(self.runner.cancel(job_id))
        self.assertEqual(self.pushes.wait_for("cancelled")[-1]["job_id"], job_id)
        self.assertFalse(self.runner.cancel(job_id))   # finished: nothing to cancel
        self.assertFalse(self.runner.cancel(12345))

    def test_ids_are_unique_and_jobs_run_side_by_side(self):
        gate = threading.Barrier(3, timeout=5)
        ids = {self.runner.submit("k", lambda job: gate.wait()) for _ in range(2)}
        gate.wait()
        self.assertEqual(len(ids), 2)
        deadline = time.monotonic() + 5
        while sum(p["state"] == "done" for _n, p in self.pushes.items) < 2:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def test_a_failing_push_never_stops_the_job(self):
        finished = threading.Event()

        def push(name, payload):
            raise BrokenPipeError("the front end went away")
        runner, threads = self.joined_runner(push)
        with self.assertLogs("escuchito_core.jobs", "WARNING") as logs:
            runner.submit("k", lambda job: (job.progress(step=1), finished.set()))
            threads[0].join(5)
        self.assertTrue(finished.is_set())
        self.assertTrue(any("running push not sent" in line for line in logs.output))

    def test_a_result_the_push_cannot_encode_reports_failed(self):
        seen = []

        def push(name, payload):
            if payload["state"] == "done":
                raise TypeError("Object of type bytes is not JSON serializable")
            seen.append(payload)
        runner, threads = self.joined_runner(push)
        with self.assertLogs("escuchito_core.jobs", "WARNING"):
            runner.submit("k", lambda job: b"raw")
            threads[0].join(5)
        self.assertEqual(seen[-1]["state"], "failed")

    def test_kind_must_be_a_name(self):
        for kind in ("", None, 3):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.runner.submit(kind, lambda job: None)


if __name__ == "__main__":
    unittest.main()

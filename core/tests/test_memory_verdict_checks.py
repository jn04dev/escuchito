"""build/memory_verdict.py: each check NFR-2's evidence needs fails the run alone (PKG-4, SAT-2).

Each test fails when one check is removed or weakened (deferred L14 row 17, after the
budgets): with the shell, a sample with no WebKit helper is not complete evidence; a run
with speakers whose labelling did not end ``ready`` fails. The refusal lines re-gate 2 found unpinned (row 22): the after deadline
is measured from the after phase's start, not from the run's; a sampler that failed (its
last log write) fails the run though every sample it took is good. Played with
``test_smoke_memory``'s fake ``ps`` and ``footprint``.
"""
import unittest
from pathlib import Path
from unittest import mock

from tests.test_smoke_memory import FULL, VIEW, WEBKIT, FullLog, SamplerCase, Step, smoke_memory, without


def failed(result):
    return {name for name, held in result["checks"].items() if not held}


class RequiredRolesTest(SamplerCase):
    def test_a_working_sample_with_no_webkit_helper_fails(self):
        sampler = self.sampled(Step("idle-before"), Step("working", without(FULL, WEBKIT)), Step("after"), Step("after"))
        self.assertEqual(failed(self.verdict(sampler)), {"every_sample_complete"})


class SpeakersTest(SamplerCase):
    def test_a_run_with_speakers_that_did_not_end_ready_fails(self):
        sampler = self.sampled(Step("idle-before"), Step("working"), Step("after"), Step("after"))
        for status in ("failed", "no_audio"):
            with self.subTest(status):
                result = smoke_memory.verdict(sampler, app_mode=True, speakers=True, kept_audio=True,
                                              view={**VIEW, "speakers_status": status})
                self.assertEqual(failed(result), {"speakers_labelled"})


class AfterDeadlineTest(SamplerCase):
    def test_the_deadline_runs_from_the_after_phases_start(self):
        # After from t=50 for 100 s: the deadline is 150, and the last reading begins at 100.
        sampler = self.sampled(Step("idle-before", at=0), Step("working", at=2), Step("working", at=40),
                               Step("after", at=50), Step("after", at=100), Step("after"))
        result = self.verdict(sampler, after=100, interval=30)
        self.assertEqual((result["after_deadline_s"], failed(result)), (150.0, {"samples_reach_the_after_deadline"}))


class SamplerFaultTest(SamplerCase):
    def test_a_sampler_whose_last_log_write_failed_fails_the_run_alone(self):
        real_open = Path.open

        def opener(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            return FullLog(handle) if path.name == "samples.jsonl" else handle
        with mock.patch.object(Path, "open", opener):
            sampler = self.sampled(Step("idle-before"), Step("working"), Step("after"), Step("after"))
        self.assertIn("No space left on device", sampler.error or "")
        self.assertEqual(failed(self.verdict(sampler)), {"sampler_completed"})


if __name__ == "__main__":
    unittest.main()

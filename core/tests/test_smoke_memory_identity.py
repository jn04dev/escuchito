"""build/memory_sampler.py: a process found from the top is measured until it exits (ADV3-1, PKG-4).

A converter whose worker exits is re-parented to PID 1, so a walk down from the top
process no longer finds it, while a replacement worker fills the ``worker`` role. The
sampler keeps each process it has found by its pid and its start time (which ``ps`` gives)
and reads it, and anything it starts, until it exits; a pid that another process takes up
later is not taken for it. Each case is played through the real ``Sampler.take()``,
``tracked()`` and ``verdict()`` from ``test_smoke_memory``'s fake ``ps`` and ``footprint``;
the footprints are made up for the case, not measured.
"""
import unittest

from tests.test_smoke_memory import (APP, CONVERTER, CORE, FULL, MIB, SHELL, SUPERVISOR, WEBKIT, WORKER, SamplerCase,
                                     Step, without)

REPLACEMENT, CHILD = 990007, 990008
CONVERTING = "/usr/bin/afconvert -f caff -d opus in.wav out.caf"
UNDER_THE_WORKER = {**FULL, CONVERTER: (WORKER, CONVERTING)}
# The worker has exited and a replacement runs; the converter lives on under PID 1.
LEFT = {**without(FULL, WORKER), REPLACEMENT: (APP, f"{CORE} worker"), CONVERTER: (1, CONVERTING)}
FIRST = {SHELL: 100, APP: 200, WORKER: 400, SUPERVISOR: 80, WEBKIT: 200, CONVERTER: 20}       # 1,000 MiB
WORKING = {SHELL: 100, APP: 200, REPLACEMENT: 400, SUPERVISOR: 80, WEBKIT: 200, CONVERTER: 100}  # 1,080 MiB
AFTER = {SHELL: 60, APP: 100, REPLACEMENT: 80, SUPERVISOR: 40, WEBKIT: 70, CONVERTER: 100}       # 450 MiB


def pids(sample):
    return {row["pid"] for row in sample["processes"]} | {row["pid"] for row in sample["unmeasured"]}


class LeftUnderPid1Test(SamplerCase):
    def test_a_converter_left_under_pid_1_by_its_worker_is_still_counted_and_the_budgets_fail(self):
        sampler = self.sampled(Step("idle-before"), Step("working", UNDER_THE_WORKER, FIRST),
                               Step("working", LEFT, WORKING), Step("after", LEFT, AFTER))
        self.assertIn({"pid": CONVERTER, "role": "converter", "bytes": 100 * MIB}, sampler.samples[2]["processes"])
        result = self.verdict(sampler)
        self.assertEqual((result["peak"]["total_mib"], result["after"]["total_mib"]), (1080.0, 450.0), result)
        self.assertEqual({name for name, held in result["checks"].items() if not held},
                         {"peak_within_1024_mib", "after_within_400_mib"}, result)

    def test_a_process_the_kept_converter_starts_is_counted_too(self):
        started = {**LEFT, CHILD: (CONVERTER, "/usr/bin/afconvert -f WAVE in.caf check.wav")}
        sampler = self.sampled(Step("idle-before"), Step("working", UNDER_THE_WORKER, FIRST),
                               Step("working", started, {**WORKING, CHILD: 30}), Step("after", LEFT, AFTER))
        self.assertIn({"pid": CHILD, "role": "converter", "bytes": 30 * MIB}, sampler.samples[2]["processes"])
        self.assertEqual(self.verdict(sampler)["peak"]["total_mib"], 1110.0)


class ExitedTest(SamplerCase):
    def test_a_kept_converter_that_has_exited_is_dropped(self):
        small = {**WORKING, CONVERTER: 20}  # 1,000 MiB with the converter
        sampler = self.sampled(Step("idle-before"), Step("working", UNDER_THE_WORKER, FIRST),
                               Step("working", LEFT, small), Step("after", without(LEFT, CONVERTER), AFTER))
        self.assertIn(CONVERTER, pids(sampler.samples[2]))
        self.assertNotIn(CONVERTER, pids(sampler.samples[3]), sampler.samples[3])
        result = self.verdict(sampler)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["peak"]["total_mib"], result["after"]["total_mib"]), (1000.0, 350.0))

    def test_a_pid_another_process_takes_up_later_is_not_taken_for_the_converter(self):
        reused = {**LEFT, CONVERTER: (1, "/usr/libexec/an-unrelated-daemon", "S", "Sun Nov 22 23:58:30 2026")}
        sampler = self.sampled(Step("idle-before"), Step("working", UNDER_THE_WORKER, FIRST),
                               Step("working", LEFT, WORKING), Step("after", reused, {**AFTER, CONVERTER: 500}))
        self.assertIn(CONVERTER, pids(sampler.samples[2]))
        self.assertNotIn(CONVERTER, pids(sampler.samples[3]), sampler.samples[3])
        self.assertEqual(self.verdict(sampler)["after"]["total_mib"], 350.0)


if __name__ == "__main__":
    unittest.main()

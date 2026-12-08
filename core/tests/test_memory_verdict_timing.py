"""build/memory_sampler.py and memory_verdict.py: when a reading counts (PKG-4, SAT-2).

Each sample records when its reading began (``start_t``) as well as when it ended
(``t``). The after period is covered only by a reading that began at or past its end, so
a slow last reading that began before the deadline and ended after it no longer passes
(deferred L14 row 24). The spacing check also pairs the last idle-before sample with the
first working one, so a slow reading across the switch into working is a wide spacing
like any other (re-gate 4's note H). Played with ``test_smoke_memory``'s fake ``ps`` and
``footprint``; a slow reading moves the fake clock while ``footprint`` runs.
"""
import random
import types
import unittest

from tests.test_smoke_memory import VIEW, FakeMac, SamplerCase, Step, smoke_memory


class SlowReadings(FakeMac):
    """``footprint`` takes ``slow[i]`` seconds on step ``i``: the clock moves on while it reads."""

    slow: dict = {}

    def footprint(self, argv, step):
        self.clock.now += self.slow.get(self.index, 0)
        return FakeMac.footprint(argv, step)


class LastReadingTest(SamplerCase):
    """In a played run a reading begins where the one before it ended (``at`` moves the
    clock when a step's process list is read), and a slow one ends ``slow`` seconds on."""

    mac = SlowReadings

    def test_a_last_reading_begun_before_the_deadline_does_not_cover_the_after_period(self):
        # After period 100 s from t=4 (deadline 104); the last reading begins at 62 and
        # ends at 112, within a 30 s interval's spacing limit of 61 s.
        SlowReadings.slow = {4: 50}
        steps = (Step("idle-before", at=0), Step("working", at=2), Step("after", at=4), Step("after", at=62),
                 Step("after"))
        sampler = self.sampled(*steps)
        self.assertEqual((sampler.samples[-1]["start_t"], sampler.samples[-1]["t"]), (62.0, 112.0))
        result = self.verdict(sampler, after=100, interval=30)
        self.assertFalse(result["ok"], result)
        self.assertEqual({name for name, held in result["checks"].items() if not held},
                         {"samples_reach_the_after_deadline"})

    def test_a_last_reading_begun_at_the_deadline_covers_it(self):
        SlowReadings.slow = {}
        steps = (Step("idle-before", at=0), Step("working", at=2), Step("after", at=4), Step("after", at=50),
                 Step("after", at=104), Step("after"))
        sampler = self.sampled(*steps)
        self.assertEqual(sampler.samples[-1]["start_t"], 104.0)
        result = self.verdict(sampler, after=100, interval=30)
        self.assertTrue(result["ok"], result)


class EntryIntoWorkingTest(SamplerCase):
    mac = SlowReadings

    def setUp(self):
        super().setUp()
        SlowReadings.slow = {}

    def test_a_40_s_gap_across_the_switch_into_working_fails_naming_it(self):
        sampler = self.sampled(Step("idle-before", at=0), Step("working", at=40), Step("working", at=42),
                               Step("after", at=44), Step("after"))
        result = self.verdict(sampler)
        self.assertEqual({name for name, held in result["checks"].items() if not held}, {"samples_every_interval"})
        self.assertEqual(result["first_wide_spacings"], [{"from_t": 0.0, "to_t": 40.0, "apart_s": 40.0}])

    def test_samples_at_the_interval_across_the_switch_pass(self):
        sampler = self.sampled(Step("idle-before", at=0), Step("idle-before", at=2), Step("working", at=4),
                               Step("after", at=6), Step("after"))
        self.assertTrue(self.verdict(sampler)["ok"])


class StopDuringAReadingTest(SamplerCase):
    """A stop that lands while a reading runs is followed by one more reading, begun after the stop."""

    def test_the_last_reading_begins_after_a_stop_made_during_the_one_before(self):
        class StopMidReading(FakeMac):
            def footprint(mac, argv, step):
                if mac.index == 2:
                    mac.sampler.stop.set()  # the run's stop, while the third reading runs
                    mac.clock.now = 5.0     # and made at t=5, before that reading ends
                return FakeMac.footprint(argv, step)
        self.mac = StopMidReading
        sampler = self.sampled(Step("idle-before", at=0), Step("working", at=2), Step("after", at=4), Step("after"))
        self.assertEqual(len(sampler.samples), 4)
        self.assertGreaterEqual(sampler.samples[-1]["start_t"], 5.0)

def _timeline(rng):
    """Samples of a run: idle-before, working and after readings, each with a start and an
    end, the gaps between them mostly near the interval and now and then long."""
    samples, now, entered = [], 0.0, {"idle-before": 0.0}
    for phase, count in (("idle-before", rng.randint(1, 3)), ("working", rng.randint(1, 4)), ("after", rng.randint(1, 4))):
        if phase != "idle-before":
            entered[phase] = round(now + rng.choice([0.0, 0.5, 1.0]), 1)
        for _ in range(count):
            start = round(now + rng.choice([0.0, 0.3, 1.0, 2.0, 2.0, 7.0, 40.0]), 1)
            end = round(start + rng.choice([0.2, 0.2, 1.5, 4.0, 30.0]), 1)
            procs = [{"pid": 1, "role": "shell", "bytes": 0}, {"pid": 2, "role": "app", "bytes": 0},
                     {"pid": 3, "role": "worker", "bytes": 0}, {"pid": 4, "role": "supervisor", "bytes": 0},
                     {"pid": 5, "role": "webkit WebContent", "bytes": 0}]
            samples.append({"t": end, "start_t": start, "phase": phase, "total_mib": 100.0, "processes": procs,
                            "unmeasured": [], "gap": None})
            now = end
    return samples, entered


class VerdictTimingSweepTest(unittest.TestCase):
    """A seeded sweep of sample timelines (pinned seeds and a fresh one, printed). Oracle:
    the deadline is the after phase's start plus ``after``, met by the last after
    reading's start; the spacing limit is twice the interval and a second, held between
    consecutive working and after samples and from the last idle-before sample to the
    first working one, by their end times."""

    def test_a_generated_sweep_of_timelines(self):
        fresh = random.SystemRandom().randrange(2 ** 32)
        print(f"timeline sweep seeds 0, 1, 2 and fresh {fresh}")
        for seed in (0, 1, 2, fresh):
            rng = random.Random(seed)
            for _ in range(200):
                samples, entered = _timeline(rng)
                after, interval = rng.choice([0, 3, 30, 300]), rng.choice([1, 2, 15])
                sampler = types.SimpleNamespace(samples=samples, entered=entered, error=None, is_alive=lambda: False)
                result = smoke_memory.verdict(sampler, app_mode=True, speakers=False, kept_audio=True, view=VIEW,
                                              after=after, interval=interval)
                limit = 2 * interval + 1
                last_idle = [s for s in samples if s["phase"] == "idle-before"][-1]
                held = [last_idle] + [s for s in samples if s["phase"] != "idle-before"]
                spaced = all(round(b["t"] - a["t"], 1) <= limit for a, b in zip(held, held[1:]))
                reached = samples[-1]["start_t"] >= round(entered["after"] + after, 1)
                with self.subTest(seed=seed, after=after, interval=interval):
                    self.assertEqual((result["checks"]["samples_reach_the_after_deadline"],
                                      result["checks"]["samples_every_interval"]), (reached, spaced))


if __name__ == "__main__":
    unittest.main()

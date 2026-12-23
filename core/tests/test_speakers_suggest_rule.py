"""The suggestion rule (spec section 2, SPK-10, OD-5): ``suggest.choose`` on a
``profile.match``.

Expected values come from the spec's words, not from ``constants``: a suggestion needs a
score of at least 0.46 and a margin of at least 0.38 over the second-best person, or (since
2026-12-23) a score of at least 0.70 and a margin of at least 0.10; with one person there
is no margin, so the score alone must be at least 0.70. Since v1.3 a person's score is the similarity to
the weighted, outlier-trimmed centroid of their voiceprints (``profile``), not to the best
single one. Vectors are built with a known cosine to the voice under test."""
import math
import unittest

import numpy as np

from escuchito_core.speakers import constants, profile, suggest

VOICE = np.array([1.0, 0.0, 0.0, 0.0], np.float32)


def like(cosine: float, axis: int = 1) -> np.ndarray:
    """A unit vector whose cosine with ``VOICE`` is ``cosine``."""
    v = np.zeros(4, np.float32)
    v[0], v[axis] = cosine, math.sqrt(1.0 - cosine ** 2)
    return v


def choose(prints: dict):
    """``suggest.choose`` for ``VOICE`` against people given as ``{person: [vectors]}``,
    each voiceprint from a recording of its own and a speaker with full weight."""
    profiles = {pid: profile.build(pid, [profile.Stored(v, n, 600.0) for n, v in enumerate(vs)])
                for pid, vs in prints.items()}
    return suggest.choose(profile.match(VOICE, profiles))


class RuleTests(unittest.TestCase):
    def test_the_values_are_the_specs(self):
        self.assertEqual((constants.SUGGEST_MIN_SCORE, constants.SUGGEST_MIN_MARGIN), (0.46, 0.38))

    def test_one_person_needs_the_high_score(self):
        self.assertEqual(choose({7: [like(0.71)]})[0], 7)
        self.assertAlmostEqual(choose({7: [like(0.8)]})[1], 0.8, places=5)
        self.assertIsNone(choose({7: [like(0.69)]}))   # as a stranger's can be

    def test_the_best_person_must_beat_the_second_by_the_margin(self):
        self.assertEqual(choose({1: [like(0.9)], 2: [like(0.5, 2)]})[0], 1)
        self.assertIsNone(choose({1: [like(0.69)], 2: [like(0.32, 2)]}))
        self.assertIsNone(choose({1: [like(0.45)], 2: [like(0.0, 2)]}))

    def test_a_high_score_needs_only_a_small_lead(self):
        self.assertEqual(choose({1: [like(0.9)], 2: [like(0.53, 2)]})[0], 1)
        self.assertEqual(choose({1: [like(0.705)], 2: [like(0.60, 2)]})[0], 1)
        self.assertIsNone(choose({1: [like(0.695)], 2: [like(0.59, 2)]}))   # not high enough
        self.assertIsNone(choose({1: [like(0.9)], 2: [like(0.81, 2)]}))     # two people too alike

    def test_a_persons_score_is_their_profile_not_their_best_voiceprint(self):
        # Two voiceprints, one close and one far: the centroid lies between them, so the
        # score is below the best single voiceprint's (0.8) and above the other's.
        got = choose({1: [like(0.2), like(0.8, 2)], 2: [like(0.0, 3)]})
        self.assertEqual(got[0], 1)
        self.assertLess(got[1], 0.8)
        self.assertGreater(got[1], 0.2)

    def test_nobody_to_compare_with_gives_no_suggestion(self):
        self.assertIsNone(suggest.choose(None))
        self.assertIsNone(choose({}))


if __name__ == "__main__":
    unittest.main()

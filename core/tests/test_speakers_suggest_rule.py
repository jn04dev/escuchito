"""The suggestion rule (spec section 2, SPK-10, OD-5): ``suggest.choose``.

Expected values come from the spec's words, not from ``constants``: a suggestion needs a
score of at least 0.46 and a margin of at least 0.38 over the second-best person; with
one person the margin test is passed; a person's score is the highest of their
voiceprints. Vectors are built with a known cosine to the voice under test."""
import math
import unittest
import unittest.mock

import numpy as np

from escuchito_core.speakers import constants, suggest

VOICE = np.array([1.0, 0.0, 0.0, 0.0], np.float32)


def like(cosine: float, axis: int = 1) -> np.ndarray:
    """A unit vector whose cosine with ``VOICE`` is ``cosine``."""
    v = np.zeros(4, np.float32)
    v[0], v[axis] = cosine, math.sqrt(1.0 - cosine ** 2)
    return v


class RuleTests(unittest.TestCase):
    def test_the_values_are_the_specs(self):
        self.assertEqual((constants.SUGGEST_MIN_SCORE, constants.SUGGEST_MIN_MARGIN), (0.46, 0.38))

    def test_one_person_needs_only_the_score(self):
        self.assertEqual(suggest.choose(VOICE, {7: [like(0.46)]}), (7, unittest.mock.ANY))
        self.assertAlmostEqual(suggest.choose(VOICE, {7: [like(0.5)]})[1], 0.5, places=5)
        self.assertIsNone(suggest.choose(VOICE, {7: [like(0.45)]}))

    def test_the_best_person_must_beat_the_second_by_the_margin(self):
        self.assertEqual(suggest.choose(VOICE, {1: [like(0.9)], 2: [like(0.5, 2)]})[0], 1)
        self.assertIsNone(suggest.choose(VOICE, {1: [like(0.9)], 2: [like(0.53, 2)]}))
        self.assertIsNone(suggest.choose(VOICE, {1: [like(0.45)], 2: [like(0.0, 2)]}))

    def test_a_persons_score_is_their_best_voiceprint(self):
        got = suggest.choose(VOICE, {1: [like(0.2), like(0.8, 2)], 2: [like(0.3, 3)]})
        self.assertEqual(got[0], 1)
        self.assertAlmostEqual(got[1], 0.8, places=5)
        self.assertIsNone(suggest.choose(VOICE, {1: [like(0.8)], 2: [like(0.1, 2), like(0.7, 3)]}))

    def test_nobody_to_compare_with_gives_no_suggestion(self):
        self.assertIsNone(suggest.choose(VOICE, {}))


if __name__ == "__main__":
    unittest.main()

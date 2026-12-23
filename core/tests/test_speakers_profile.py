"""A person's voice profile (v1.3, ``speakers.profile``): the weight of each voiceprint,
the trim of the ones that disagree, the centroid, and ``match``'s best person, margin and
diagnostics. The expected numbers are worked from the module docstring's words."""
import math
import sqlite3
import unittest
from unittest import mock

import numpy as np

from escuchito_core.speakers import constants, profile, suggest


def unit(*xs) -> np.ndarray:
    v = np.array(xs, np.float32)
    return v / np.linalg.norm(v)


def at(cosine: float, axis: int = 1, dim: int = 6) -> np.ndarray:
    """A unit vector whose cosine with the first axis is ``cosine``."""
    v = np.zeros(dim, np.float32)
    v[0], v[axis] = cosine, math.sqrt(max(0.0, 1.0 - cosine ** 2))
    return v


E0 = at(1.0)


def stored(v, session=None, talk=600.0):
    return profile.Stored(np.asarray(v, np.float32), session, talk)


class WeightTests(unittest.TestCase):
    def test_talk_over_300_s_clipped_to_a_quarter_and_to_one(self):
        self.assertEqual(profile.weight(600.0), 1.0)
        self.assertEqual(profile.weight(300.0), 1.0)
        self.assertAlmostEqual(profile.weight(150.0), 0.5)
        self.assertEqual(profile.weight(30.0), constants.PROFILE_WEIGHT_FLOOR)
        self.assertEqual(profile.weight(0.0), 0.25)

    def test_a_voiceprint_whose_speaker_is_gone_counts_fully(self):
        self.assertEqual(profile.weight(None), 1.0)

    def test_the_values(self):
        self.assertEqual((constants.PROFILE_WEIGHT_TALK_S, constants.PROFILE_WEIGHT_FLOOR,
                          constants.PROFILE_TRIM_MIN_PRINTS, constants.PROFILE_TRIM_BELOW,
                          constants.PROFILE_KEEP_AT_LEAST), (300.0, 0.25, 4, 0.60, 3))
        self.assertEqual(constants.PROFILE_MAX_RECORDINGS, 20)


class BuildTests(unittest.TestCase):
    def test_no_voiceprints_no_profile(self):
        self.assertIsNone(profile.build(1, []))

    def test_the_centroid_is_the_unit_weighted_mean(self):
        a, b = unit(1, 0, 0), unit(0, 1, 0)
        p = profile.build(1, [stored(a, 1, 300.0), stored(b, 2, 75.0)])   # weights 1 and 0.25
        want = unit(1.0, 0.25, 0)
        np.testing.assert_allclose(p.centroid, want, atol=1e-6)
        self.assertAlmostEqual(float(np.linalg.norm(p.centroid)), 1.0, places=5)
        self.assertEqual((p.prints, len(p.kept), p.sessions), (2, 2, 2))

    def test_an_outlier_is_left_out_with_four_or_more(self):
        good = [stored(at(0.98, 1), 1), stored(at(0.98, 2), 2), stored(at(0.98, 3), 3)]
        noisy = stored(at(0.1, 4), 4)   # far from the other three
        p = profile.build(1, [*good, noisy])
        self.assertEqual((p.prints, len(p.kept), p.sessions), (4, 3, 3))
        self.assertFalse(any(k is noisy for k in p.kept))
        self.assertGreater(float(p.centroid @ E0), 0.99)

    def test_with_three_nothing_is_trimmed(self):
        p = profile.build(1, [stored(at(0.98, 1), 1), stored(at(0.98, 2), 2), stored(at(0.1, 4), 4)])
        self.assertEqual(len(p.kept), 3)

    def test_the_trim_never_leaves_fewer_than_three(self):
        # Four voiceprints that all disagree with each other: trimming would leave none.
        p = profile.build(1, [stored(unit(*np.eye(6)[i]), i) for i in range(4)])
        self.assertEqual(len(p.kept), 4)

    def test_sessions_count_distinct_recordings_of_the_kept_voiceprints(self):
        p = profile.build(1, [stored(E0, 7), stored(E0, 7), stored(E0, None)])
        self.assertEqual(p.sessions, 1)

    def test_a_recording_with_two_voiceprints_counts_once(self):
        a, b = unit(1, 0, 0), unit(0, 1, 0)
        p = profile.build(1, [stored(a, 1), stored(a, 1), stored(a, 1), stored(b, 2)])
        np.testing.assert_allclose(p.centroid, unit(1, 1, 0), atol=1e-6)
        self.assertEqual((p.prints, len(p.kept), p.sessions), (4, 2, 2))

    def test_two_short_talks_of_one_recording_are_weighed_by_their_sum(self):
        a, b = unit(1, 0, 0), unit(0, 1, 0)
        p = profile.build(1, [stored(a, 1, 75.0), stored(a, 1, 75.0), stored(b, 2, 300.0)])   # 0.5 and 1
        np.testing.assert_allclose(p.centroid, unit(0.5, 1, 0), atol=1e-6)

    def test_the_newest_twenty_recordings_count(self):
        old, new = at(0.9, 1), at(0.9, 2)   # 0.81 alike, so none is an outlier
        p = profile.build(1, [*(stored(new, 100 + i) for i in range(20)), *(stored(old, i) for i in range(1, 6))])
        self.assertEqual((p.prints, len(p.kept), p.sessions), (25, 20, 20))
        np.testing.assert_allclose(p.centroid, new, atol=1e-6)

    def test_an_outlier_takes_no_place_among_the_twenty(self):
        p = profile.build(1, [*(stored(at(0.9, 1), i) for i in range(1, 22)), stored(at(0.0, 3), 99)])
        self.assertEqual((len(p.kept), {k.session_id for k in p.kept}), (20, set(range(2, 22))))

    def test_a_voiceprint_that_cannot_be_compared_is_left_out(self):
        p = profile.build(1, [stored(E0, 1), stored(np.full(6, np.nan), 2), stored(np.zeros(6), 3)])
        self.assertEqual((p.prints, len(p.kept)), (3, 1))
        self.assertIsNone(profile.build(1, [stored(np.zeros(6), 3)]))

    def test_every_comparison_goes_through_suggest_similarity(self):
        calls = []
        real = suggest.similarity

        def spy(a, b):
            calls.append(1)
            return real(a, b)
        with mock.patch.object(suggest, "similarity", spy):
            profile.build(1, [stored(at(0.98, i), i) for i in range(1, 5)])
        self.assertEqual(len(calls), 4)   # one leave-one-out check per voiceprint


class MatchTests(unittest.TestCase):
    def profiles(self, people: dict) -> dict:
        return {pid: profile.build(pid, [stored(v, n) for n, v in enumerate(vs)]) for pid, vs in people.items()}

    def test_none_without_profiles(self):
        self.assertIsNone(profile.match(E0, {}))

    def test_best_person_margin_runner_up_and_prototype(self):
        m = profile.match(E0, self.profiles({1: [at(0.9, 1), at(0.7, 2)], 2: [at(0.5, 3)]}))
        self.assertEqual((m.person_id, m.runner_up), (1, 2))
        self.assertAlmostEqual(m.runner_up_score, 0.5, places=5)
        self.assertAlmostEqual(m.margin, m.score - 0.5, places=5)
        self.assertAlmostEqual(m.prototype, 0.9, places=5)
        self.assertEqual((m.prints, m.kept, m.sessions), (2, 2, 2))

    def test_one_person_has_the_whole_score_as_its_margin(self):
        m = profile.match(E0, self.profiles({4: [at(0.8, 1)]}))
        self.assertEqual((m.person_id, m.runner_up, m.runner_up_score), (4, None, None))
        self.assertAlmostEqual(m.margin, m.score, places=6)

    def test_a_tie_goes_to_the_lower_person_id(self):
        m = profile.match(E0, self.profiles({9: [at(0.6, 1)], 3: [at(0.6, 2)]}))
        self.assertEqual((m.person_id, m.runner_up), (3, 9))

    def test_diagnostics_are_plain_json_values(self):
        d = profile.match(E0, self.profiles({1: [at(0.9, 1)], 2: [at(0.5, 3)]})).to_dict()
        self.assertEqual(set(d), {"person", "score", "margin", "runner_up", "runner_up_score", "prototype",
                                  "prints", "kept", "sessions"})
        self.assertTrue(all(isinstance(v, (int, float)) for v in d.values()))


class LoadTests(unittest.TestCase):
    def test_load_reads_the_models_voiceprints_with_their_speakers_talk(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE speakers (id INTEGER PRIMARY KEY, talk_s REAL)")
        conn.execute("CREATE TABLE voiceprints (id INTEGER PRIMARY KEY, person_id INTEGER, model TEXT, vector BLOB, "
                     "source_session_id INTEGER, source_speaker_id INTEGER, talk_s REAL, speech_s REAL)")
        conn.execute("INSERT INTO speakers VALUES (10, 75.0)")
        blob = lambda v: np.asarray(v, "<f4").tobytes()
        conn.executemany("INSERT INTO voiceprints(person_id, model, vector, source_session_id, source_speaker_id) "
                         "VALUES (?, ?, ?, ?, ?)",
                         [(1, "m", blob(unit(1, 0, 0)), 5, None), (1, "m", blob(unit(0, 1, 0)), 6, 10),
                          (2, "other", blob(unit(0, 0, 1)), 7, None)])
        got = profile.load(conn, "m")
        self.assertEqual(set(got), {1})
        np.testing.assert_allclose(got[1].centroid, unit(1.0, 0.25, 0), atol=1e-6)   # speaker 10's talk weighs 0.25
        self.assertEqual(got[1].sessions, 2)
        # The talk stored with the voiceprint comes first: its speaker may have none left now.
        conn.execute("UPDATE voiceprints SET talk_s = 150.0 WHERE source_speaker_id = 10")
        np.testing.assert_allclose(profile.load(conn, "m")[1].centroid, unit(1.0, 0.5, 0), atol=1e-6)


if __name__ == "__main__":
    unittest.main()

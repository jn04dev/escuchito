"""SPK-14 steps 3 to 5 (fold, merge, link across pieces) and SPK-2 (numbering).

Worked examples with vectors whose similarities are set by hand, then a comparison with
the measured method itself: ``link_repair`` of ``build/research/speaker/spk_round2.py``
(issue #17, lane L24), run at the SPK-14 values on random pieces.
"""
import dataclasses
import importlib
import math
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from escuchito_core.speakers import link
from escuchito_core.speakers.link import PieceSpeaker

RESEARCH = Path(__file__).resolve().parents[2] / "build" / "research" / "speaker"


def vec(*xs):
    v = np.array(xs, dtype=np.float32)
    return v / np.linalg.norm(v)


def at(cos):
    """A unit vector in the plane whose similarity with (1, 0, 0) is ``cos``."""
    return vec(cos, math.sqrt(max(0.0, 1 - cos * cos)), 0.0)


def spk(piece, speaker, turns, vector=None):
    return PieceSpeaker(piece, speaker, tuple(turns), vector)


def groups(mapping):
    """The partition: which piece speakers ended up as one speaker."""
    out = {}
    for key, g in mapping.items():
        out.setdefault(g, set()).add(key)
    return sorted((sorted(s) for s in out.values()), key=lambda s: s[0])


class OnePieceTests(unittest.TestCase):
    def test_two_distinct_speakers_stay_two(self):
        m = link.link_pieces([[spk(0, 0, [(0, 20)], vec(1, 0, 0)),
                               spk(0, 1, [(20, 40)], vec(0, 1, 0))]])
        self.assertEqual(groups(m), [[(0, 0)], [(0, 1)]])

    def test_a_small_speaker_folds_into_the_most_similar_larger_one(self):
        m = link.link_pieces([[spk(0, 0, [(0, 20)], vec(1, 0, 0)),
                               spk(0, 1, [(20, 23)], at(0.3)),        # 3 s, nearer speaker 0
                               spk(0, 2, [(30, 50)], vec(0, 0, 1))]])
        self.assertEqual(groups(m), [[(0, 0), (0, 1)], [(0, 2)]])

    def test_a_small_speaker_without_a_voiceprint_folds_into_the_nearest_in_time(self):
        m = link.link_pieces([[spk(0, 0, [(0, 20)], vec(1, 0, 0)),
                               spk(0, 1, [(48, 49)]),                  # no voiceprint
                               spk(0, 2, [(50, 70)], vec(0, 0, 1))]])
        self.assertEqual(groups(m), [[(0, 0)], [(0, 1), (0, 2)]])

    def test_by_time_also_when_no_larger_speaker_has_a_voiceprint(self):
        m = link.link_pieces([[spk(0, 0, [(0, 20)]), spk(0, 1, [(21, 22)], vec(1, 0, 0)),
                               spk(0, 2, [(60, 80)])]])
        self.assertEqual(groups(m), [[(0, 0), (0, 1)], [(0, 2)]])

    def test_nothing_is_folded_when_no_speaker_has_five_seconds(self):
        m = link.link_pieces([[spk(0, 0, [(0, 4)], vec(1, 0, 0)),
                               spk(0, 1, [(4, 8)], vec(0, 1, 0))]])
        self.assertEqual(groups(m), [[(0, 0)], [(0, 1)]])

    def test_exactly_five_seconds_is_not_folded(self):
        m = link.link_pieces([[spk(0, 0, [(0, 20)], vec(1, 0, 0)),
                               spk(0, 1, [(20, 25)], vec(0, 1, 0))]])
        self.assertEqual(groups(m), [[(0, 0)], [(0, 1)]])

    def test_speakers_at_least_half_similar_are_merged(self):
        merged = link.link_pieces([[spk(0, 0, [(0, 20)], vec(1, 0, 0)),
                                    spk(0, 1, [(20, 40)], at(0.6))]])
        apart = link.link_pieces([[spk(0, 0, [(0, 20)], vec(1, 0, 0)),
                                   spk(0, 1, [(20, 40)], at(0.4))]])
        self.assertEqual(groups(merged), [[(0, 0), (0, 1)]])
        self.assertEqual(groups(apart), [[(0, 0)], [(0, 1)]])

    def test_a_piece_of_the_main_labeller_merges_only_what_is_surely_one_person(self):
        def piece(alike, main):
            return [dataclasses.replace(p, main=main) for p in
                    (spk(0, 0, [(0, 20)], vec(1, 0, 0)), spk(0, 1, [(20, 40)], at(alike)))]
        self.assertEqual(groups(link.link_pieces([piece(0.7, True)])), [[(0, 0)], [(0, 1)]])
        self.assertEqual(groups(link.link_pieces([piece(0.7, False)])), [[(0, 0), (0, 1)]])
        self.assertEqual(groups(link.link_pieces([piece(0.85, True)])), [[(0, 0), (0, 1)]])

    def test_the_most_similar_pair_merges_first_on_the_weighted_voiceprint(self):
        # a~b 0.9 merge first; the merged print (weighted 10:30 toward b) is then too far
        # from c, though a and c alone would be 0.5 similar.
        a, b = vec(1, 0, 0), at(0.9)
        c = vec(0.5, -math.sqrt(0.75), 0)                 # a.c = 0.5, b.c < 0.5
        m = link.link_pieces([[spk(0, 0, [(0, 10)], a), spk(0, 1, [(10, 40)], b),
                               spk(0, 2, [(40, 60)], c)]])
        self.assertEqual(groups(m), [[(0, 0), (0, 1)], [(0, 2)]])

    def test_a_speaker_with_no_voiceprint_that_is_not_folded_stays_its_own(self):
        m = link.link_pieces([[spk(0, 0, [(0, 3)]), spk(0, 1, [(5, 8)], vec(1, 0, 0))]])
        self.assertEqual(groups(m), [[(0, 0)], [(0, 1)]])


class AcrossPiecesTests(unittest.TestCase):
    def test_a_speaker_links_to_the_most_similar_earlier_one_at_half_or_more(self):
        m = link.link_pieces([
            [spk(0, 0, [(0, 300)], vec(1, 0, 0)), spk(0, 1, [(300, 600)], vec(0, 0, 1))],
            [spk(1, 0, [(600, 900)], vec(0.1, 0, 1)), spk(1, 1, [(900, 1200)], at(0.7))],
        ])
        self.assertEqual(groups(m), [[(0, 0), (1, 1)], [(0, 1), (1, 0)]])

    def test_a_piece_of_the_main_labeller_links_at_more(self):
        first = [spk(0, 0, [(0, 300)], vec(1, 0, 0))]
        for alike, main, linked in ((0.55, True, False), (0.55, False, True), (0.65, True, True)):
            with self.subTest(alike=alike, main=main):
                m = link.link_pieces([first, [dataclasses.replace(spk(1, 0, [(600, 900)], at(alike)), main=main)]])
                self.assertEqual(len(set(m.values())), 1 if linked else 2)

    def test_under_half_is_a_new_speaker(self):
        m = link.link_pieces([[spk(0, 0, [(0, 300)], vec(1, 0, 0))],
                              [spk(1, 0, [(600, 900)], at(0.45))]])
        self.assertEqual(groups(m), [[(0, 0)], [(1, 0)]])

    def test_links_are_one_to_one_best_pair_first(self):
        # Both speakers of piece 1 are nearest the one earlier speaker (0.8 and 0.75): the
        # better links, the other becomes new (the two are 0.2 alike, so they do not merge).
        m = link.link_pieces([[spk(0, 0, [(0, 300)], vec(1, 0, 0))],
                              [spk(1, 0, [(600, 700)], at(0.8)),
                               spk(1, 1, [(700, 800)], vec(0.75, -math.sqrt(1 - 0.75 ** 2), 0))]])
        self.assertEqual(groups(m), [[(0, 0), (1, 0)], [(1, 1)]])

    def test_a_linked_voiceprint_is_the_speech_weighted_mean_of_its_pieces(self):
        # Piece 2's speaker links to piece 1's (0.6); the linked print then lies between
        # them, so piece 3's speaker, 0.3 from the first print alone, links too.
        a = vec(1, 0, 0)
        b = at(0.6)
        mid = (a + b) / np.linalg.norm(a + b)
        c = mid * 0.55 + vec(0, 0, 1) * math.sqrt(1 - 0.55 ** 2)   # mid.c = 0.55
        self.assertLess(float(a @ c), 0.5)
        m = link.link_pieces([[spk(0, 0, [(0, 300)], a)], [spk(1, 0, [(600, 900)], b)],
                              [spk(2, 0, [(1200, 1500)], c)]])
        self.assertEqual(groups(m), [[(0, 0), (1, 0), (2, 0)]])

    def test_a_speaker_without_a_voiceprint_never_links(self):
        m = link.link_pieces([[spk(0, 0, [(0, 300)], vec(1, 0, 0))],
                              [spk(1, 0, [(600, 602)])]])
        self.assertEqual(groups(m), [[(0, 0)], [(1, 0)]])


class NumberingTests(unittest.TestCase):
    def test_speakers_are_numbered_by_first_appearance(self):
        pieces = [[spk(0, 0, [(30, 60)], vec(1, 0, 0)), spk(0, 1, [(0, 25)], vec(0, 1, 0))],
                  [spk(1, 0, [(600, 650)], vec(0, 0, 1)), spk(1, 1, [(650, 700)], vec(0, 1, 0))]]
        speakers = link.label(pieces, link.link_pieces(pieces))
        self.assertEqual([(s.label, s.turns) for s in speakers],
                         [(1, [(0, 25), (650, 700)]), (2, [(30, 60)]), (3, [(600, 650)])])
        self.assertEqual([s.talk_s for s in speakers], [75, 30, 50])


def _reference_link_repair():
    """``link_repair`` from the research scripts. ``spk_common`` reads two environment
    variables at import, so they point at an empty folder for the import."""
    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.dict(os.environ, {"RESEARCH_PROBE_DIR": tmp, "RESEARCH_FIELD_DIR": tmp}), \
            mock.patch.object(sys, "path", [str(RESEARCH), *sys.path]):
        saved = {name: sys.modules.pop(name) for name in ("spk_common", "spk_score", "spk_round2")
                 if name in sys.modules}
        try:
            return importlib.import_module("spk_round2").link_repair
        finally:
            for name in ("spk_common", "spk_score", "spk_round2"):
                sys.modules.pop(name, None)
            sys.modules.update(saved)


class SameAsTheMeasuredMethodTests(unittest.TestCase):
    """On random pieces, ``link_pieces`` groups exactly as #17's ``link_repair`` does at
    L = 0.5, N = 5 with merging (the setting SPK-14 adopted)."""

    def test_random_pieces_group_as_link_repair_does(self):
        link_repair = _reference_link_repair()
        rng = random.Random(17)
        centres = [vec(*np.random.default_rng(i).normal(size=8)) for i in range(5)]
        for trial in range(300):
            pieces, d = [], {"pieces": [], "turns": []}
            for p in range(rng.randint(1, 4)):
                row, prints, names = [], {}, []
                t = p * 600.0
                for k in range(rng.randint(1, 5)):
                    turns = []
                    for _ in range(rng.randint(1, 3)):
                        length = rng.choice((0.4, 1.5, 3.0, 6.0, 20.0, 60.0)) * rng.random()
                        turns.append((round(t, 3), round(t + length, 3)))
                        t += length + rng.random() * 5
                    v = None
                    if rng.random() < 0.85:
                        noise = np.random.default_rng(trial * 100 + p * 10 + k).normal(size=8)
                        v = vec(*(centres[rng.randrange(5)] + noise * rng.choice((0.2, 0.6, 1.2))))
                    row.append(spk(p, k, turns, v))
                    name = f"{p}:{k}"
                    names.append(name)
                    d["turns"] += [[s, e, name, None] for s, e in turns]
                    if v is not None:
                        prints[name] = {"vec": [float(x) for x in v]}
                pieces.append(row)
                d["pieces"].append({"speakers": sorted(names), "voiceprints": prints})
            ref, _ = link_repair(d, 0.5, 5, True)
            want = {}
            for name, tag in ref.items():
                p, k = (int(x) for x in name.split(":"))
                want[(p, k)] = tag
            with self.subTest(trial=trial):
                self.assertEqual(groups(link.link_pieces(pieces)), groups(want))


if __name__ == "__main__":
    unittest.main()

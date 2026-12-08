"""The SAT-5 checker itself (``tests/_sat5_check.py``), lane L05: no model, so it runs in
the core suite."""
import unittest

from tests._sat5_check import sat5_report


class Fixture:
    """A made-up three-turn manifest with pieces cut at 9 s and 19 s, and good lines for it."""

    MANIFEST = {"seconds": 30.0, "speakers": [{"id": "S1", "language": "en"}, {"id": "S2", "language": "es"}],
                "turns": [{"speaker": "S1", "start_s": 0.0, "end_s": 8.0, "text": "One two three."},
                          {"speaker": "S2", "start_s": 10.0, "end_s": 18.0, "text": "Uno dos tres."},
                          {"speaker": "S1", "start_s": 20.0, "end_s": 28.0, "text": "Four five six."}]}
    GOOD = [[0.3, 7.9, "One two three.", None], [9.8, 17.5, "Uno dos tres.", None], [19.7, 27.6, "Four five six.", None]]

    def check(self, lines):
        return sat5_report(lines, self.MANIFEST, [9.0, 19.0], 1.0)


class Sat5CheckTest(Fixture, unittest.TestCase):
    """The SAT-5 checker passes good lines and catches a piece whose times were not moved
    onto the recording's clock, or moved by a wrong amount."""

    def test_good_lines_pass_and_every_word_is_found(self):
        r = self.check(self.GOOD)
        self.assertEqual((r["over_15s"], r["out_of_order"], r["outside"], r["jumps"], r["cross_turn"]), ([], [], [], [], []))
        self.assertEqual((r["word_share_by_language"], r["turns_under_half"]), ({"en": 1.0, "es": 1.0}, 0))

    def test_a_piece_left_on_its_own_clock_is_caught(self):
        r = self.check(self.GOOD[:2] + [[0.7, 8.6, "Four five six.", None]])
        self.assertEqual(len(r["out_of_order"]), 1)
        self.assertEqual([j[0] for j in r["jumps"]], [19.0])

    def test_a_piece_moved_by_a_wrong_amount_is_caught(self):
        r = self.check([self.GOOD[0], [14.8, 22.5, "Uno dos tres.", None], self.GOOD[2]])
        self.assertEqual([j[0] for j in r["jumps"]], [9.0, 19.0])

    def test_long_lines_lines_past_the_end_and_lines_across_two_turns_are_listed(self):
        r = self.check(self.GOOD + [[28.5, 31.0, "six", None]])
        self.assertEqual(r["outside"], [[28.5, 31.0, "six"]])
        r = self.check([[0.3, 15.4, "One two three uno", None], self.GOOD[1], self.GOOD[2]])
        self.assertEqual(r["over_15s"], [[0.3, 15.4, "One two three uno"]])
        self.assertEqual(r["cross_turn"], [[0.3, 15.4, "One two three uno"]])


class Sat5ContentTest(Fixture, unittest.TestCase):
    """E4: SAT-5 fails on content lost or doubled, not only on times. Words are counted as a
    multiset, so a word said twice and found once is a word lost."""

    def failures(self, lines):
        r = self.check(lines)
        return {k: r[k] for k in ("turns_under_floor", "at_cuts", "doubled", "jumps") if r[k]}

    def test_good_lines_fail_none_of_the_content_checks(self):
        self.assertEqual(self.failures(self.GOOD), {})

    def test_a_turn_with_too_few_of_its_words_found_fails(self):
        r = self.check([self.GOOD[0], [9.8, 17.5, "Uno.", None], self.GOOD[2]])
        self.assertEqual([t[0] for t in r["turns_under_floor"]], [10.0])

    def test_a_word_said_twice_and_found_once_counts_as_lost(self):
        manifest = dict(self.MANIFEST, turns=[dict(self.MANIFEST["turns"][0], text="One one one one five.")]
                        + self.MANIFEST["turns"][1:])
        r = sat5_report([[0.3, 7.9, "One five.", None]] + self.GOOD[1:], manifest, [9.0, 19.0], 1.0)
        self.assertEqual([t[0] for t in r["turns_under_floor"]], [0.0])

    def test_a_word_missing_at_a_cut_is_caught(self):
        r = self.check([[0.3, 7.9, "One two.", None]] + self.GOOD[1:])
        self.assertEqual(r["at_cuts"], [[9.0, "missing", ["three"]]])

    def test_a_word_doubled_at_a_cut_is_caught(self):
        r = self.check([self.GOOD[0], [9.8, 17.5, "Three. Uno dos tres.", None], self.GOOD[2]])
        self.assertEqual(r["at_cuts"], [[9.0, "doubled", ["three"]]])

    def test_a_word_stored_as_a_short_line_of_its_own_after_a_cut_is_not_lost(self):
        """The 180-minute run stored a turn's first word as a 0.4 s line, overlapping its
        turn by 0.2 s: it still counts for that turn."""
        lines = [self.GOOD[0], [9.8, 10.2, "Uno", None], [10.4, 17.5, "dos tres.", None], self.GOOD[2]]
        self.assertEqual(self.failures(lines), {})

    def test_a_line_stored_twice_is_caught(self):
        r = self.check(self.GOOD[:2] + [self.GOOD[1]] + self.GOOD[2:])
        self.assertTrue(r["doubled"])

    def test_a_piece_moved_half_a_second_or_more_later_is_caught(self):
        """The gate's probe: moved +0.5, +1.0 or +1.4 s, the middle piece passed the old 1.5 s
        tolerance. Lines after a cut started 0.2 to 0.4 s before the next turn in the long run."""
        for shift in (0.5, 1.0, 1.4):
            with self.subTest(shift=shift):
                r = self.check([self.GOOD[0], [9.8 + shift, 17.5 + shift, "Uno dos tres.", None], self.GOOD[2]])
                self.assertEqual([j[0] for j in r["jumps"]], [9.0])

if __name__ == "__main__":
    unittest.main()
